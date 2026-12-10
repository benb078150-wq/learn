"""Flow 8: Sync Flow (同步流 Y1-Y5) — Blueprint v1.3.

- Y1 (auto_heal=True): Pure projection snapshot build (dashboard + Notion daily_todo & weekly_quota);
  00:00-06:00 quiet window branches to Y5 (`skipped_window`).
- Y2 (auto_heal=True): Atomic <=8000B UTF-8 chunking (rejects single line >8000B) + Notion SHA256.
- Y3 (auto_heal=True): Payload-file delivery (载荷文件层投递) with up to 2 retries on
  AdapterFaultError; writes the dashboard snapshot to `data/dashboard_remote.json` and BOTH
  Notion pages (`daily_todo`, `weekly_quota`) as payload files under `data/notion_payloads/`.
  The real push to the 复习空间 / Notion goes through the dashboard-sync / daily-todo-refresh
  cron route — this flow never calls an external API.
- Y4 (auto_heal=False): Payload-file verification (载荷文件级核对): re-reads the payload files
  Y3 just wrote (dashboard_remote.json SHA vs snapshot SHA; notion_payloads/*.json SHA vs
  expected). It verifies the files this flow wrote, NOT the external space / Notion.
  NEVER swallows mismatch or falls back to eyeball check.
- Y5 (auto_heal=False): Stamps `sync.stamped` (ok/skipped_window/failed); escalates to watch.D5
  after 3 consecutive failures.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from core.adapters import AdapterFaultError, get_adapters
from core.clock import now_dt
from core.events import EventRecord, EventStore
from core.gate import TransitionGate
from core.handoff import create_handoff
from core.runtime import FLOWS_DIR, RuntimeContext
from core.station_metrics import compute_station_flow_metrics

MAX_PART_BYTES = 8000


class SyncFlowError(RuntimeError):
    """Raised when sync chunking, payload-file delivery, or payload-file verification fails."""


def split_into_parts(text: str, max_bytes: int = MAX_PART_BYTES) -> list[str]:
    """Split text along line boundaries so EVERY part is <= max_bytes UTF-8."""
    parts: list[str] = []
    cur_lines: list[str] = []
    cur_size = 0
    for line in text.splitlines(keepends=True):
        lb = len(line.encode("utf-8"))
        if lb > max_bytes:
            raise SyncFlowError(f"Y2 切段拒收：单行字节数 {lb}B > 上限 {max_bytes}B")
        if cur_lines and cur_size + lb > max_bytes:
            parts.append("".join(cur_lines))
            cur_lines = [line]
            cur_size = lb
        else:
            cur_lines.append(line)
            cur_size += lb
    if cur_lines:
        parts.append("".join(cur_lines))
    return parts or [""]


class SyncFlow:
    def __init__(self, store: EventStore, ctx: RuntimeContext, *, flows_dir: Path | None = None):
        self.store = store
        self.ctx = ctx
        self.adapters = get_adapters(ctx)
        self.flows_dir = flows_dir or FLOWS_DIR
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, run_id: str) -> str:
        return f"card_sync_{run_id}"

    def _dashboard_stub_path(self) -> Path:
        # sandbox: stubs/dashboard_remote.json; prod: data/dashboard_remote.json
        # (payload-file layer — the real space push stays on the dashboard-sync cron route)
        if self.ctx.is_sandbox:
            return self.ctx.stubs_dir / "dashboard_remote.json"
        return self.ctx.data_dir / "dashboard_remote.json"

    def y1_build_snapshot(
        self,
        *,
        run_id: str,
        weekly_quota_markdown: str,
        daily_todo_markdown: str,
        now: datetime | None = None,
    ) -> dict:
        """Y1 投影生成快照 (auto_heal=True): pure projection read; 00:00-06:00 quiet window -> Y5."""
        cur = now or now_dt()
        if 0 <= cur.hour < 6:
            self.store.append(
                flow_id="sync",
                entity_id=run_id,
                card_id=self._card_id(run_id),
                event_type="sync.snapshot_built",
                station_from="Y1",
                station_to="Y1",
                actor="clock",
                evidence_kind="verified",
                ts=cur.isoformat(),
                payload={"run_id": run_id, "status": "skipped_window"},
            )
            self.gate.try_advance(
                flow_id="sync", entity_id=run_id, card_id=self._card_id(run_id), from_station="Y1", to_station="Y5"
            )
            return {"run_id": run_id, "skipped_window": True, "next_station": "Y5"}

        # Read directly from projections.db (ZERO regex parsing)
        counts: dict[str, int] = {}
        if self.ctx.projections_db.exists():
            uri = self.ctx.projections_db.resolve().as_uri() + "?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=10.0)
            try:
                for tbl in ("proj_kps", "proj_attempts", "proj_stuck", "proj_vocab", "proj_vocab_log", "proj_sessions", "proj_metrics"):
                    counts[tbl] = int(con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
            finally:
                con.close()
        wip = compute_station_flow_metrics(self.ctx.projections_db, self.flows_dir, now=cur)
        snapshot = {
            "generated_at": cur.isoformat(),
            "counts": counts,
            "workflow_health": {"wip_stations": len(wip), "overdue_total": sum(x["overdue_count"] for x in wip)},
        }
        notion_payload = {
            "daily_todo": daily_todo_markdown,
            "weekly_quota": weekly_quota_markdown,
        }
        self.store.append(
            flow_id="sync",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="sync.snapshot_built",
            station_from="Y1",
            station_to="Y1",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"run_id": run_id, "generated_at": cur.isoformat(), "counts": counts},
        )
        self.gate.try_advance(
            flow_id="sync", entity_id=run_id, card_id=self._card_id(run_id), from_station="Y1", to_station="Y2"
        )
        return {"run_id": run_id, "skipped_window": False, "snapshot": snapshot, "notion_payload": notion_payload}

    def y2_chunk_and_sign(self, *, run_id: str, snapshot: dict, notion_payload: dict, now: datetime | None = None) -> dict:
        """Y2 原子切段与签名 (auto_heal=True): <=8000B parts + SHA256 for both Notion pages."""
        cur = now or now_dt()
        snap_text = json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True)
        parts = split_into_parts(snap_text, MAX_PART_BYTES)
        snap_sha = hashlib.sha256(snap_text.encode("utf-8")).hexdigest()
        notion_hashes = {
            "daily_todo": hashlib.sha256(notion_payload["daily_todo"].encode("utf-8")).hexdigest(),
            "weekly_quota": hashlib.sha256(notion_payload["weekly_quota"].encode("utf-8")).hexdigest(),
        }
        # Atomic staging under sandbox/data dir.
        # 根治 2026-12-10 碰撞：SyncFlow 切段用独立目录 data/sync_parts/，
        # 不再与 dashboard_export_next.py 共用 data/dashboard_parts/
        # （旧目录会被 Y2 的 rmtree+rename 清空导出段 p0..p4）。
        parts_dir = self.ctx.data_dir / "sync_parts"
        tmp_dir = self.ctx.data_dir / f".sync_parts_tmp_{run_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        for idx, body in enumerate(parts):
            (tmp_dir / f"part_{idx:03d}.txt").write_text(body, encoding="utf-8")
        manifest = {"run_id": run_id, "part_count": len(parts), "snapshot_sha256": snap_sha, "notion_hashes": notion_hashes}
        (tmp_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        if parts_dir.exists():
            import shutil

            shutil.rmtree(parts_dir)
        tmp_dir.rename(parts_dir)

        self.store.append(
            flow_id="sync",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="sync.parts_signed",
            station_from="Y2",
            station_to="Y2",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload=manifest,
        )
        self.gate.try_advance(
            flow_id="sync", entity_id=run_id, card_id=self._card_id(run_id), from_station="Y2", to_station="Y3"
        )
        return {"run_id": run_id, "parts": parts, "snapshot_sha256": snap_sha, "notion_hashes": notion_hashes}

    def y3_deliver(
        self,
        *,
        run_id: str,
        parts: list[str],
        notion_payload: dict,
        notion_hashes: dict[str, str],
        max_retries: int = 2,
        now: datetime | None = None,
    ) -> dict:
        """Y3 载荷文件层投递 (auto_heal=True): mechanical retry <=2x; writes the dashboard snapshot
        to dashboard_remote.json + BOTH Notion pages as payload files under notion_payloads/.
        The real space/Notion push stays on the dashboard-sync/daily-todo-refresh cron route;
        this flow makes no external API call."""
        cur = now or now_dt()
        # Step 6 接线（2026-12-09）：prod 投递 = 载荷文件层（仪表盘拼装文件写 data/，
        # Notion 两页走 NotionAdapter 的 payload 文件）；真实空间/Notion 推送仍走
        # 已验通的 cron 路线，本流不直连外部 API。
        # 1. Deliver dashboard parts to the payload file (explicit UTF-8 bytes to avoid Windows CRLF drift)
        self._dashboard_stub_path().parent.mkdir(parents=True, exist_ok=True)
        full_text = "".join(parts)
        self._dashboard_stub_path().write_bytes(full_text.encode("utf-8"))

        # 2. Deliver Notion daily_todo & weekly_quota (skip if remote SHA256 already matches!)
        pushed_pages: list[str] = []
        skipped_unchanged: list[str] = []
        retries_used = 0
        for page_key in ("daily_todo", "weekly_quota"):
            existing = self.adapters.notion.read_page(page_key)
            if existing and existing.get("sha256") == notion_hashes[page_key]:
                skipped_unchanged.append(page_key)
                continue
            last_err: Exception | None = None
            for attempt in range(max_retries + 1):
                try:
                    self.adapters.notion.write_page(page_key, notion_payload[page_key])
                    pushed_pages.append(page_key)
                    last_err = None
                    break
                except AdapterFaultError as exc:
                    last_err = exc
                    retries_used += 1
            if last_err is not None:
                self.store.append(
                    flow_id="sync",
                    entity_id=run_id,
                    card_id=self._card_id(run_id),
                    event_type="sync.verify_failed",
                    station_from="Y3",
                    station_to="Y5",
                    actor="script",
                    evidence_kind="verified",
                    ts=cur.isoformat(),
                    payload={"run_id": run_id, "error": str(last_err), "retries_used": retries_used},
                )
                raise SyncFlowError(f"Y3 投递重试 {max_retries} 次后仍失败: {last_err}") from last_err

        self.store.append(
            flow_id="sync",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="sync.delivered",
            station_from="Y3",
            station_to="Y3",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "run_id": run_id,
                "dashboard_parts": len(parts),
                "pushed_pages": pushed_pages,
                "skipped_unchanged": skipped_unchanged,
                "retries_used": retries_used,
            },
        )
        self.gate.try_advance(
            flow_id="sync", entity_id=run_id, card_id=self._card_id(run_id), from_station="Y3", to_station="Y4"
        )
        return {"run_id": run_id, "pushed_pages": pushed_pages, "skipped_unchanged": skipped_unchanged, "retries_used": retries_used}

    def y4_mechanical_verify(
        self,
        *,
        run_id: str,
        expected_snapshot_sha256: str,
        expected_notion_hashes: dict[str, str],
        now: datetime | None = None,
    ) -> dict:
        """Y4 载荷文件级核对 (auto_heal=False): re-reads the payload files Y3 just wrote —
        dashboard_remote.json SHA == snapshot SHA and both notion_payloads/*.json SHA == expected.
        Verifies the files this flow wrote, not the external space/Notion; NEVER swallows mismatch."""
        cur = now or now_dt()
        diffs: list[str] = []

        remote_dash_path = self._dashboard_stub_path()
        if not remote_dash_path.exists():
            diffs.append("dashboard_remote_missing")
        else:
            remote_sha = hashlib.sha256(remote_dash_path.read_bytes()).hexdigest()
            if remote_sha != expected_snapshot_sha256:
                diffs.append(f"dashboard_sha_mismatch:{remote_sha[:10]}!={expected_snapshot_sha256[:10]}")

        for page_key in ("daily_todo", "weekly_quota"):
            remote_page = self.adapters.notion.read_page(page_key)
            if not remote_page:
                diffs.append(f"notion_{page_key}_missing")
            elif remote_page.get("sha256") != expected_notion_hashes[page_key]:
                diffs.append(f"notion_{page_key}_sha_mismatch")

        if diffs:
            self.store.append(
                flow_id="sync",
                entity_id=run_id,
                card_id=self._card_id(run_id),
                event_type="sync.verify_failed",
                station_from="Y4",
                station_to="Y5",
                actor="gate",
                evidence_kind="verified",
                ts=cur.isoformat(),
                payload={"run_id": run_id, "diffs": diffs},
            )
            raise SyncFlowError(f"Y4 载荷文件级核对不通过（禁止自愈吞错）: {diffs}")

        self.store.append(
            flow_id="sync",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="sync.verified",
            station_from="Y4",
            station_to="Y4",
            actor="gate",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"run_id": run_id, "dashboard_sha256": expected_snapshot_sha256, "notion_hashes": expected_notion_hashes},
        )
        self.gate.try_advance(
            flow_id="sync", entity_id=run_id, card_id=self._card_id(run_id), from_station="Y4", to_station="Y5"
        )
        return {"run_id": run_id, "verified": True}

    def y5_stamp_result(
        self,
        *,
        run_id: str,
        status: str,
        consecutive_failures: int = 0,
        now: datetime | None = None,
    ) -> EventRecord:
        """Y5 同步留戳与告警: stamps ok/skipped_window/failed; >=3 failures escalates to watch.D5."""
        if status not in ("ok", "skipped_window", "failed"):
            raise SyncFlowError(f"Y5 非法状态 {status!r}")
        cur = now or now_dt()
        self.store.append(
            flow_id="sync",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="sync.stamped",
            station_from="Y5",
            station_to="Y5",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"run_id": run_id, "status": status, "consecutive_failures": int(consecutive_failures)},
        )
        if status == "failed" and consecutive_failures >= 3:
            create_handoff(
                self.store,
                from_flow="sync",
                from_station="Y5",
                to_flow="watch",
                to_station="D5",
                kind="escalation",
                payload={
                    "run_id": run_id,
                    "tier": 1,
                    "remediation_action": "检查仪表盘/Notion同步桩与切段日志并重跑 Y1-Y5",
                },
            )
        return self.gate.try_advance(
            flow_id="sync", entity_id=run_id, card_id=self._card_id(run_id), from_station="Y5", to_station="END"
        )
