"""Flow 9: Backup Flow (备份流 B1-B5) — Blueprint v1.3.

- B1 (auto_heal=False): SQLite Online Backup API (`con.backup()`) on `events.db` (NEVER raw copy),
  computes SHA256, retains rolling last 4 archives.
- B2 (auto_heal=False): `PRAGMA integrity_check == 'ok'` + exact row count & max(seq) match;
  immediately aborts on ANY corruption (never overwrites remote with corrupt DB).
- B3 (auto_heal=True): Exports 7-day offline due vocab pack (fwd + rev) from projections.db.
- B4 (auto_heal=True): Pushes to BOTH LOCAL bare repos under `PACKAGE_ROOT/remotes/`
  (`learn-data.git` & `muse-backup.git`) and verifies `git ls-remote` HEAD SHA == local HEAD
  SHA. This is a local bare-repo push, NOT a GitHub remote push; the GitHub push is done
  separately by the biweekly sync (learn-data private repo, every 14 days), not by this flow.
- B5 (auto_heal=False): Pulls backup from the LOCAL bare repo learn-data into an isolated temp dir, rebuilds ALL `proj_*` tables,
  HARD ASSERTS `replayed_global_sha256 == online_global_sha256`, injects 1 `synthetic: true`
  end-to-end probe AND asserts `verify_synthetic_isolation() == []` across all 19 business tables
  BEFORE stamping `backup.restore_verified`!
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from core.adapters import get_adapters
from core.clock import now_dt
from core.events import EventRecord, EventStore
from core.gate import TransitionGate
from core.projections import compute_projection_hashes, rebuild_all, verify_synthetic_isolation
from core.runtime import FLOWS_DIR, RuntimeContext


class BackupFlowError(RuntimeError):
    """Raised when hot backup, integrity verification, remote push, or restore drill fails."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class BackupFlow:
    def __init__(self, store: EventStore, ctx: RuntimeContext, *, flows_dir: Path | None = None):
        self.store = store
        self.ctx = ctx
        self.adapters = get_adapters(ctx)
        self.flows_dir = flows_dir or FLOWS_DIR
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, backup_id: str) -> str:
        return f"card_backup_{backup_id}"

    def _backups_dir(self) -> Path:
        return self.ctx.data_dir / "backups"

    def b1_online_hot_backup(self, *, backup_id: str, now: datetime | None = None) -> dict:
        """B1 在线一致热备 (SQLite Online Backup API, rolling keep 4)."""
        if not self.ctx.events_db.exists():
            raise BackupFlowError(f"B1 失败：源事件库不存在 {self.ctx.events_db}")
        cur = now or now_dt()
        bdir = self._backups_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        out_db = bdir / f"events_{backup_id}.db"

        src = sqlite3.connect(self.ctx.events_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
        dst = sqlite3.connect(out_db, timeout=10.0)
        try:
            src.backup(dst)
            row_count, max_seq = src.execute("SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM events").fetchone()
        finally:
            dst.close()
            src.close()

        sha = _sha256_file(out_db)
        # Keep rolling last 4 backup files
        existing = sorted(bdir.glob("events_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in existing[4:]:
            old.unlink(missing_ok=True)

        self.store.append(
            flow_id="backup",
            entity_id=backup_id,
            card_id=self._card_id(backup_id),
            event_type="backup.hot_created",
            station_from="B1",
            station_to="B1",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "backup_id": backup_id,
                "backup_path": str(out_db.resolve()),
                "sha256": sha,
                "source_rows": int(row_count),
                "source_max_seq": int(max_seq),
            },
        )
        self.gate.try_advance(
            flow_id="backup", entity_id=backup_id, card_id=self._card_id(backup_id), from_station="B1", to_station="B2"
        )
        return {
            "backup_id": backup_id,
            "backup_path": out_db,
            "sha256": sha,
            "source_rows": int(row_count),
            "source_max_seq": int(max_seq),
        }

    def b2_verify_integrity(
        self,
        *,
        backup_id: str,
        backup_path: Path,
        expected_rows: int,
        expected_max_seq: int,
        now: datetime | None = None,
    ) -> dict:
        """B2 完整性与数额核验 (auto_heal=False): PRAGMA integrity_check + exact count/seq match."""
        cur = now or now_dt()
        if not backup_path.exists():
            raise BackupFlowError(f"B2 拦截：热备文件不存在 {backup_path}")
        try:
            con = sqlite3.connect(backup_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
            try:
                chk = con.execute("PRAGMA integrity_check").fetchone()[0]
                rows, max_seq = con.execute("SELECT COUNT(*), COALESCE(MAX(seq), 0) FROM events").fetchone()
            finally:
                con.close()
        except sqlite3.DatabaseError as exc:
            raise BackupFlowError(f"B2 拦截（坏库严禁覆盖远端）：SQLite 读取损坏: {exc}") from exc

        if chk != "ok":
            raise BackupFlowError(f"B2 拦截（坏库严禁覆盖远端）：PRAGMA integrity_check={chk!r}")
        if int(rows) != int(expected_rows) or int(max_seq) != int(expected_max_seq):
            raise BackupFlowError(
                f"B2 拦截：数额不符 (backup rows={rows}/seq={max_seq} != expected {expected_rows}/{expected_max_seq})"
            )

        self.store.append(
            flow_id="backup",
            entity_id=backup_id,
            card_id=self._card_id(backup_id),
            event_type="backup.integrity_verified",
            station_from="B2",
            station_to="B2",
            actor="gate",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"backup_id": backup_id, "integrity": "ok", "rows": int(rows), "max_seq": int(max_seq)},
        )
        self.gate.try_advance(
            flow_id="backup", entity_id=backup_id, card_id=self._card_id(backup_id), from_station="B2", to_station="B4"
        )
        return {"backup_id": backup_id, "integrity": "ok", "rows": int(rows), "max_seq": int(max_seq)}

    def b3_export_offline_vocab_pack(self, *, backup_id: str, now: datetime | None = None) -> dict:
        """B3 离线降级包生成 (auto_heal=True): next 7 days due fwd/rev words from projections.db."""
        cur = now or now_dt()
        horizon = (cur.date() + timedelta(days=7)).isoformat()
        fwd_due: list[dict] = []
        rev_due: list[dict] = []
        if self.ctx.projections_db.exists():
            con = sqlite3.connect(self.ctx.projections_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
            con.row_factory = sqlite3.Row
            try:
                for r in con.execute("SELECT word, meaning, due, rev_due, tier FROM proj_vocab"):
                    if r["due"] and str(r["due"])[:10] <= horizon:
                        fwd_due.append({"word": r["word"], "meaning": r["meaning"], "due": r["due"], "tier": r["tier"]})
                    if r["rev_due"] and str(r["rev_due"])[:10] <= horizon and int(r["tier"]) == 1:
                        rev_due.append({"word": r["word"], "meaning": r["meaning"], "rev_due": r["rev_due"]})
            finally:
                con.close()

        pack_path = self._backups_dir() / f"offline_vocab_7d_{backup_id}.json"
        pack_path.parent.mkdir(parents=True, exist_ok=True)
        pack = {"backup_id": backup_id, "generated_at": cur.isoformat(), "horizon": horizon, "fwd_due": fwd_due, "rev_due": rev_due}
        pack_path.write_text(json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8")

        self.store.append(
            flow_id="backup",
            entity_id=backup_id,
            card_id=self._card_id(backup_id),
            event_type="backup.offline_pack_built",
            station_from="B3",
            station_to="B3",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"backup_id": backup_id, "path": str(pack_path.resolve()), "fwd_count": len(fwd_due), "rev_count": len(rev_due)},
        )
        return {"path": pack_path, "fwd_count": len(fwd_due), "rev_count": len(rev_due)}

    def b4_push_dual_sandbox_remotes(self, *, backup_id: str, backup_path: Path, now: datetime | None = None) -> dict:
        """B4 本地双裸仓推送 (auto_heal=True): pushes to BOTH local bare repos under
        PACKAGE_ROOT/remotes/ & verifies git ls-remote SHA.

        Step 6 接线（2026-12-09）：prod 的双仓 = 本地裸仓（PACKAGE_ROOT/remotes，
        GitRemoteAdapter prod 根），与 sandbox 同一代码路径；GitHub 远端推送不走本流，
        由每 14 天一次的半月同步（learn-data 私有仓）另行走，不在本流。
        """
        cur = now or now_dt()
        remotes_verified: dict[str, str] = {}

        for repo_name in ("learn-data", "muse-backup"):
            bare = self.adapters.git_remote.ensure_bare_remote(repo_name)
            with tempfile.TemporaryDirectory(prefix=f"b4_push_{repo_name}_") as work:
                wpath = Path(work)
                subprocess.run(["git", "init", "-b", "main", str(wpath)], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(wpath), "config", "user.email", "sandbox@local"], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(wpath), "config", "user.name", "Sandbox Backup"], check=True, capture_output=True)
                shutil.copy2(backup_path, wpath / "events.db")
                (wpath / "backup_meta.json").write_text(
                    json.dumps({"backup_id": backup_id, "repo": repo_name, "ts": cur.isoformat()}, ensure_ascii=False),
                    encoding="utf-8",
                )
                subprocess.run(["git", "-C", str(wpath), "add", "."], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(wpath), "commit", "-m", f"backup {backup_id}"], check=True, capture_output=True)
                local_sha = subprocess.run(
                    ["git", "-C", str(wpath), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
                ).stdout.strip()
                subprocess.run(["git", "-C", str(wpath), "remote", "add", "origin", str(bare)], check=True, capture_output=True)
                subprocess.run(["git", "-C", str(wpath), "push", "--force", "origin", "main"], check=True, capture_output=True)
                remote_sha = self.adapters.git_remote.ls_remote_head(str(bare), "main")
                if remote_sha != local_sha:
                    raise BackupFlowError(f"B4 SHA 核对失败 ({repo_name}): remote={remote_sha} != local={local_sha}")
                remotes_verified[repo_name] = remote_sha

        self.store.append(
            flow_id="backup",
            entity_id=backup_id,
            card_id=self._card_id(backup_id),
            event_type="backup.remote_pushed",
            station_from="B4",
            station_to="B4",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"backup_id": backup_id, "remotes": remotes_verified},
        )
        self.gate.try_advance(
            flow_id="backup", entity_id=backup_id, card_id=self._card_id(backup_id), from_station="B4", to_station="B5"
        )
        return {"backup_id": backup_id, "remotes": remotes_verified}

    def b5_restore_drill_and_probe(
        self,
        *,
        backup_id: str,
        online_projections_db: Path,
        now: datetime | None = None,
    ) -> dict:
        """B5 周期真恢复演练 (Mandatory Gate #8): pull from the local bare repo learn-data -> rebuild -> assert hash == online -> run synthetic probe -> assert 0 business pollution!

        Step 6 接线（2026-12-09）：prod 拉取源 = 本地裸仓 learn-data（B4 推送目标），只读 clone。
        """
        cur = now or now_dt()
        bare = self.adapters.git_remote.ensure_bare_remote("learn-data")

        # Baseline online projection hash (rebuilt from backup snapshot boundary)
        online_global_hash, _ = compute_projection_hashes(online_projections_db)

        with tempfile.TemporaryDirectory(prefix="b5_restore_drill_") as tmp:
            tpath = Path(tmp)
            clone_dir = tpath / "restored_repo"
            subprocess.run(["git", "clone", "-b", "main", str(bare), str(clone_dir)], check=True, capture_output=True)
            restored_events = clone_dir / "events.db"
            if not restored_events.exists():
                raise BackupFlowError("B5 恢复失败：远端备份中缺少 events.db")

            restored_proj = tpath / "projections_restored.db"
            rebuild_all(restored_events, restored_proj)
            replayed_global_hash, _ = compute_projection_hashes(restored_proj)

            # HARD ASSERTION (v1.2/v1.3 Mandatory Gate #8): replayed projection hash == online projection hash!
            if replayed_global_hash != online_global_hash:
                raise BackupFlowError(
                    f"B5 硬断言失败：重放投影哈希 ({replayed_global_hash[:12]}) != 线上投影哈希 ({online_global_hash[:12]})"
                )

            # Inject 1 synthetic probe into restored copy -> rebuild -> verify 0 business leakage!
            r_store = EventStore(restored_events)
            r_store.append(
                flow_id="vocab",
                entity_id="word:__b5_syn_probe__:fwd",
                card_id="card_b5_syn_probe",
                event_type="vocab.graded",
                actor="clock",
                evidence_kind="system",
                synthetic=True,
                ts=cur.isoformat(),
                payload={
                    "id": 999998,
                    "word": "__b5_syn_probe__",
                    "direction": "fwd",
                    "review_time": int(cur.timestamp()),
                    "review_rating": 3,
                },
            )
            rebuild_all(restored_events, restored_proj)
            syn_violations = verify_synthetic_isolation(restored_events, restored_proj)
            if syn_violations:
                raise BackupFlowError(f"B5 探针隔离失败：{syn_violations}")

        self.store.append(
            flow_id="backup",
            entity_id=backup_id,
            card_id=self._card_id(backup_id),
            event_type="backup.restore_verified",
            station_from="B5",
            station_to="B5",
            actor="gate",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "backup_id": backup_id,
                "online_hash": online_global_hash,
                "replayed_hash": replayed_global_hash,
                "synthetic_probe_passed": True,
                "synthetic_isolation_violations": 0,
            },
        )
        self.gate.try_advance(
            flow_id="backup", entity_id=backup_id, card_id=self._card_id(backup_id), from_station="B5", to_station="END"
        )
        return {
            "backup_id": backup_id,
            "hash_matched": True,
            "global_sha256": replayed_global_hash,
            "synthetic_probe_passed": True,
        }
