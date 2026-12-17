"""Append-only event ledger (events.db) — single writer with file lock & readback gate.

Implements v1.3 core invariants:
- Single-writer WAL SQLite database with cross-platform file lock (.events.lock).
- Strict append-only (no UPDATE/DELETE on events); idempotent by UNIQUE event_id.
- Day-1 synthetic probe isolation (Build Note #1): `is_synthetic` column and
  payload['synthetic'] are kept strictly synchronized so every business projection
  physically excludes synthetic events.
- Reserved fields for downgraded v1.2/v1.3 mechanisms are preserved on events so
  zero data is lost if enabled later.
- Separate read-only connection readback gate after commit (fails loudly on mismatch).
"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .clock import now_iso_ms
from .upcasters import latest_ver, upcast_event

VALID_ACTORS = frozenset({"ben", "model", "script", "clock", "gate", "migration"})
VALID_EVIDENCE_KINDS = frozenset({"verified", "self_report", "system"})

# Reserved fields for mechanisms downgraded in v1.2/v1.3 (data preserved, zero migration later)
RESERVED_FIELD_KEYS = (
    "burn_rate_meta",
    "audit_sampled",
    "audit_passed",
    "calibration_delta",
    "score_adjustment_ref",
)

EVENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
  seq            INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id       TEXT NOT NULL UNIQUE,
  ts             TEXT NOT NULL,
  flow_id        TEXT NOT NULL,
  entity_id      TEXT NOT NULL,
  card_id        TEXT NOT NULL,
  event_type     TEXT NOT NULL,
  station_from   TEXT,
  station_to     TEXT,
  actor          TEXT NOT NULL,
  evidence_kind  TEXT NOT NULL,
  source_tag     TEXT NOT NULL DEFAULT '',
  is_synthetic   INTEGER NOT NULL DEFAULT 0 CHECK (is_synthetic IN (0, 1)),
  payload_json   TEXT NOT NULL,
  schema_ver     INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_events_flow_entity ON events(flow_id, entity_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_flow_card    ON events(flow_id, card_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_type_ts     ON events(event_type, ts);
CREATE INDEX IF NOT EXISTS idx_events_synthetic   ON events(is_synthetic, seq);
"""


class EventLedgerError(RuntimeError):
    """Base error for event ledger operations."""


class ReadbackError(EventLedgerError):
    """Raised when separate read-only readback verification fails."""


class LockTimeoutError(EventLedgerError):
    """Raised when writer file lock cannot be acquired within timeout."""


@dataclass(frozen=True)
class EventRecord:
    seq: int
    event_id: str
    ts: str
    flow_id: str
    entity_id: str
    card_id: str
    event_type: str
    station_from: str | None
    station_to: str | None
    actor: str
    evidence_kind: str
    source_tag: str
    is_synthetic: bool
    payload: dict
    schema_ver: int


def build_reserved_fields(overrides: dict | None = None) -> dict:
    """Return canonical reserved field block with all 4 v1.2/v1.3 downgraded groups."""
    base = {k: None for k in RESERVED_FIELD_KEYS}
    if overrides:
        for k, v in overrides.items():
            if k in base:
                base[k] = v
    return base


def _encode_payload(payload: dict, *, synthetic: bool, reserved: dict | None = None) -> str:
    if not isinstance(payload, dict):
        raise EventLedgerError(f"payload 必须是 dict，收到 {type(payload).__name__}")
    data = dict(payload)
    # Day-1 synthetic flag synchronization
    if synthetic:
        data["synthetic"] = True
    else:
        data.setdefault("synthetic", False)
    if bool(data.get("synthetic")) != bool(synthetic):
        raise EventLedgerError("synthetic 标志在参数与 payload 内冲突")

    # Ensure reserved fields exist when caller supplies or on self_report/duty/calibration events
    if reserved is not None or "reserved" in data:
        merged = build_reserved_fields(data.get("reserved") if isinstance(data.get("reserved"), dict) else None)
        if reserved:
            for k, v in reserved.items():
                if k in merged:
                    merged[k] = v
        data["reserved"] = merged

    try:
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except ValueError as exc:
        raise EventLedgerError(f"payload 含非法 JSON 数值（如 NaN/Infinity）: {exc}") from exc


@contextlib.contextmanager
def _file_lock(lock_path: Path, timeout_sec: float = 10.0) -> Iterator[None]:
    """Cross-platform exclusive writer lock (msvcrt on Windows, fcntl on POSIX)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_sec
    fh = open(lock_path, "a+b")
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            if fh.tell() == 0 and os.fstat(fh.fileno()).st_size == 0:
                fh.write(b"0")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise LockTimeoutError(f"获取事件账写锁超时 ({timeout_sec}s): {lock_path}")
                    time.sleep(0.05)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise LockTimeoutError(f"获取事件账写锁超时 ({timeout_sec}s): {lock_path}")
                    time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


class EventStore:
    """Append-only event store backed by SQLite WAL with readback verification."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.lock_path = self.db_path.with_name(f".{self.db_path.stem}.lock")

    def init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with _file_lock(self.lock_path):
            con = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                con.execute("PRAGMA journal_mode=WAL;")
                con.execute("PRAGMA synchronous=FULL;")
                con.executescript(EVENTS_SCHEMA)
                con.commit()
            finally:
                con.close()

    def _connect_ro(self) -> sqlite3.Connection:
        if not self.db_path.exists():
            raise EventLedgerError(f"事件库不存在: {self.db_path}（先初始化 events.db）")
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=10.0)
        con.row_factory = sqlite3.Row
        return con

    def append(
        self,
        *,
        flow_id: str,
        entity_id: str,
        card_id: str,
        event_type: str,
        actor: str,
        evidence_kind: str,
        payload: dict,
        event_id: str | None = None,
        ts: str | None = None,
        station_from: str | None = None,
        station_to: str | None = None,
        source_tag: str = "",
        synthetic: bool = False,
        reserved: dict | None = None,
        schema_ver: int | None = None,
        allow_gate_event: bool = False,
        verify_readback: bool = True,
    ) -> tuple[EventRecord, bool]:
        """Append one event atomically. Returns (EventRecord, inserted: bool).

        If event_id already exists, returns the existing record with inserted=False
        (idempotent skip, never overwrites).
        """
        if event_type == "station.passed" and not allow_gate_event:
            raise EventLedgerError("禁止绕过过站机 (core/gate.py) 直接写入 station.passed 事件")
        if actor not in VALID_ACTORS:
            raise EventLedgerError(f"非法 actor: {actor!r}，允许: {sorted(VALID_ACTORS)}")
        if evidence_kind not in VALID_EVIDENCE_KINDS:
            raise EventLedgerError(f"非法 evidence_kind: {evidence_kind!r}")
        for fname, val in (("flow_id", flow_id), ("entity_id", entity_id), ("card_id", card_id), ("event_type", event_type)):
            if not isinstance(val, str) or not val.strip():
                raise EventLedgerError(f"{fname} 必须是非空字符串")

        # Always guarantee reserved downgraded-mechanism fields on every event (v1.3)
        if reserved is None:
            reserved = build_reserved_fields()

        eid = event_id or f"evt_{uuid.uuid4().hex[:16]}"
        ets = ts or now_iso_ms()
        sver = int(schema_ver) if schema_ver is not None else latest_ver(event_type)
        is_syn = 1 if synthetic else 0
        payload_str = _encode_payload(payload, synthetic=synthetic, reserved=reserved)

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        inserted = False
        seq = -1
        with _file_lock(self.lock_path):
            con = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                con.execute("PRAGMA journal_mode=WAL;")
                con.execute("PRAGMA synchronous=FULL;")
                con.executescript(EVENTS_SCHEMA)
                cur = con.execute(
                    """
                    INSERT OR IGNORE INTO events (
                        event_id, ts, flow_id, entity_id, card_id, event_type,
                        station_from, station_to, actor, evidence_kind, source_tag,
                        is_synthetic, payload_json, schema_ver
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        eid, ets, flow_id, entity_id, card_id, event_type,
                        station_from, station_to, actor, evidence_kind, source_tag,
                        is_syn, payload_str, sver,
                    ),
                )
                inserted = cur.rowcount == 1
                if inserted:
                    seq = cur.lastrowid
                else:
                    row = con.execute("SELECT seq FROM events WHERE event_id = ?", (eid,)).fetchone()
                    if row is None:
                        raise EventLedgerError(f"幂等查重失败: {eid}")
                    seq = row[0]
                con.commit()
            finally:
                con.close()

        # Separate read-only connection readback gate
        rec = self.get_by_seq(seq, upcast=False)
        if verify_readback and inserted:
            actual_str = json.dumps(rec.payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            if (
                rec.event_id != eid
                or rec.flow_id != flow_id
                or rec.entity_id != entity_id
                or rec.event_type != event_type
                or rec.is_synthetic != bool(is_syn)
                or actual_str != payload_str
            ):
                raise ReadbackError(f"事件写入回读不一致: seq={seq}, event_id={eid}")
        return rec, inserted

    def append_batch(self, rows: list[dict]) -> tuple[int, int]:
        """Atomically append a batch of idempotent events (used by migration).

        Returns (inserted_count, skipped_count). Performs separate RO count & tail
        readback verification after commit.
        """
        if not rows:
            return 0, 0
        prepared = []
        for r in rows:
            ev_type = r["event_type"]
            if ev_type == "station.passed" and not r.get("allow_gate_event", False):
                raise EventLedgerError("批量写入同样禁止绕过 gate 写入 station.passed")
            actor = r["actor"]
            ev_kind = r["evidence_kind"]
            if actor not in VALID_ACTORS or ev_kind not in VALID_EVIDENCE_KINDS:
                raise EventLedgerError(f"批量事件 actor/evidence_kind 非法: {actor}/{ev_kind}")
            syn = bool(r.get("synthetic", False))
            reserved = r.get("reserved")
            if ev_kind == "self_report" and reserved is None:
                reserved = build_reserved_fields()
            payload_str = _encode_payload(r["payload"], synthetic=syn, reserved=reserved)
            sver = int(r["schema_ver"]) if r.get("schema_ver") is not None else latest_ver(ev_type)
            prepared.append(
                (
                    r["event_id"],
                    r.get("ts") or now_iso_ms(),
                    r["flow_id"],
                    r["entity_id"],
                    r["card_id"],
                    ev_type,
                    r.get("station_from"),
                    r.get("station_to"),
                    actor,
                    ev_kind,
                    r.get("source_tag", ""),
                    1 if syn else 0,
                    payload_str,
                    sver,
                )
            )

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        inserted_ids: list[str] = []
        skipped = 0
        with _file_lock(self.lock_path):
            con = sqlite3.connect(self.db_path, timeout=10.0)
            try:
                con.execute("PRAGMA journal_mode=WAL;")
                con.execute("PRAGMA synchronous=FULL;")
                con.executescript(EVENTS_SCHEMA)
                before_total = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                for tup in prepared:
                    cur = con.execute(
                        """
                        INSERT OR IGNORE INTO events (
                            event_id, ts, flow_id, entity_id, card_id, event_type,
                            station_from, station_to, actor, evidence_kind, source_tag,
                            is_synthetic, payload_json, schema_ver
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        tup,
                    )
                    if cur.rowcount == 1:
                        inserted_ids.append(tup[0])
                    else:
                        skipped += 1
                con.commit()
            finally:
                con.close()

        # Separate RO readback check on total count + boundary records
        ro = self._connect_ro()
        try:
            after_total = ro.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            if after_total != before_total + len(inserted_ids):
                raise ReadbackError(
                    f"批量写入回读总数不一致: expected {before_total + len(inserted_ids)}, got {after_total}"
                )
            if inserted_ids:
                for check_id in (inserted_ids[0], inserted_ids[-1]):
                    if ro.execute("SELECT 1 FROM events WHERE event_id = ?", (check_id,)).fetchone() is None:
                        raise ReadbackError(f"批量写入回读缺失边界事件: {check_id}")
        finally:
            ro.close()
        return len(inserted_ids), skipped

    def _row_to_record(self, row: sqlite3.Row, *, upcast: bool = True) -> EventRecord:
        raw_payload = json.loads(row["payload_json"])
        sver = int(row["schema_ver"])
        if upcast:
            sver, raw_payload = upcast_event(row["event_type"], sver, raw_payload)
        return EventRecord(
            seq=int(row["seq"]),
            event_id=row["event_id"],
            ts=row["ts"],
            flow_id=row["flow_id"],
            entity_id=row["entity_id"],
            card_id=row["card_id"],
            event_type=row["event_type"],
            station_from=row["station_from"],
            station_to=row["station_to"],
            actor=row["actor"],
            evidence_kind=row["evidence_kind"],
            source_tag=row["source_tag"],
            is_synthetic=bool(row["is_synthetic"]) or bool(raw_payload.get("synthetic")),
            payload=raw_payload,
            schema_ver=sver,
        )

    def get_by_seq(self, seq: int, *, upcast: bool = True) -> EventRecord:
        ro = self._connect_ro()
        try:
            row = ro.execute("SELECT * FROM events WHERE seq = ?", (seq,)).fetchone()
            if row is None:
                raise EventLedgerError(f"查无事件 seq={seq}")
            return self._row_to_record(row, upcast=upcast)
        finally:
            ro.close()

    def iter_events(
        self,
        *,
        since_seq: int = 0,
        include_synthetic: bool = True,
        upcast: bool = True,
    ) -> list[EventRecord]:
        ro = self._connect_ro()
        try:
            sql = "SELECT * FROM events WHERE seq > ?"
            params: list = [since_seq]
            if not include_synthetic:
                sql += " AND is_synthetic = 0"
            sql += " ORDER BY seq ASC"
            rows = ro.execute(sql, params).fetchall()
            out = [self._row_to_record(r, upcast=upcast) for r in rows]
            if not include_synthetic:
                out = [e for e in out if not e.is_synthetic]
            return out
        finally:
            ro.close()

    def latest_card_station_passed(
        self,
        flow_id: str,
        card_id: str,
        *,
        include_synthetic: bool = True,
    ) -> EventRecord | None:
        """该卡最近一条 `station.passed`（按 seq 倒序取 1 条，走 idx_events_flow_card）。

        卡是站状态的单位（`proj_cards` 以 card_id 为键）：同一卡的过站记录可能
        分属不同 entity（如 vocab 的 `word:{w}` 与 `word:{w}:fwd`），故站推导必须
        按卡查、不能只按 entity 查。无记录返回 None（卡不存在）。
        """
        if not self.db_path.exists():
            return None
        ro = self._connect_ro()
        try:
            sql = (
                "SELECT * FROM events WHERE flow_id = ? AND card_id = ? "
                "AND event_type = 'station.passed'"
            )
            params: list = [flow_id, card_id]
            if not include_synthetic:
                sql += " AND is_synthetic = 0"
            sql += " ORDER BY seq DESC LIMIT 1"
            row = ro.execute(sql, params).fetchone()
            if row is None:
                return None
            return self._row_to_record(row, upcast=True)
        finally:
            ro.close()

    def iter_entity_events(
        self,
        flow_id: str,
        entity_id: str,
        *,
        include_synthetic: bool = True,
        upcast: bool = True,
    ) -> list[EventRecord]:
        """Indexed per-entity event query using idx_events_flow_entity(flow_id, entity_id, seq)."""
        ro = self._connect_ro()
        try:
            sql = "SELECT * FROM events WHERE flow_id IN (?, 'system') AND entity_id = ?"
            params: list = [flow_id, entity_id]
            if not include_synthetic:
                sql += " AND is_synthetic = 0"
            sql += " ORDER BY seq ASC"
            rows = ro.execute(sql, params).fetchall()
            out = [self._row_to_record(r, upcast=upcast) for r in rows]
            if not include_synthetic:
                out = [e for e in out if not e.is_synthetic]
            return out
        finally:
            ro.close()

    def count_events(self, *, include_synthetic: bool = True) -> int:
        ro = self._connect_ro()
        try:
            if include_synthetic:
                return int(ro.execute("SELECT COUNT(*) FROM events").fetchone()[0])
            return int(ro.execute("SELECT COUNT(*) FROM events WHERE is_synthetic = 0").fetchone()[0])
        finally:
            ro.close()

    def max_seq(self) -> int:
        """只读：events 表当前最大 seq（空表返回 0）。

        2026-12-15 原子性 ①⑤（v3 §5.5.3）：seq 区间守卫的下界读数。
        注意：不要用 count_events() 代替 max_seq()——append-only 下两者
        数值上恰好相等只是巧合，不是契约。
        """
        ro = self._connect_ro()
        try:
            row = ro.execute("SELECT MAX(seq) FROM events").fetchone()
            return int(row[0]) if row is not None and row[0] is not None else 0
        finally:
            ro.close()
