#!/usr/bin/env python3
"""Virtual-clock fast-forward exam-prep replay, dumb RandomDropBen & 8-fault sandbox chaos drill.

Implements Blueprint v1.3 Section 7.3 & Step 5:
- Uses `STUDY_CLOCK=mock` + `STUDY_CLOCK_FILE` virtual clock to fast-forward 14 days of exam prep
  (including planned rest day, 3-day silent drop triggering D4 power_save & D5 auto-degrade).
- Simulates Ben strictly as a dumb random-drop generator (`RandomDropBen`, no behavioral modeling).
- Executes ALL 8 real-fault sandbox chaos injections strictly using `synthetic: true` probes:
  1. Sync disconnect -> Y3 mechanical auto-heal retry recovers
  2. Sync remote tamper -> Y4 refuses auto-heal & alerts
  3. Corrupt backup bytes -> B2 blocks remote overwrite
  4. Missing mechanism output -> D3 fixed-threshold + grace (watchlist -> overdue)
  5. Active material 15d zero use -> M6 triggers 3-way disposition
  6. L1 alert undelivered >6h -> D5 triggers single aggregated Healthchecks POST /fail
  7. Learning station error -> TransitionGate physically rejects auto-healer
  8. Remote ahead 1 commit -> X5 anti-overwrite blocks push
- Runs subject/question-type threshold rationality check (hard 0 KP-level thresholds).
- Asserts 0 uncaught crashes and 0 synthetic leakage across all 19 business projection tables.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.adapters import get_adapters
from core.clock import TZ_SHANGHAI, now_dt
from core.events import EventStore
from core.gate import SelfHealForbiddenError, TransitionGate
from core.projections import rebuild_all, verify_synthetic_isolation
from core.runtime import CONFIG_DIR, get_runtime
from flows.backup_flow import BackupFlow, BackupFlowError
from flows.materials_flow import MaterialsFlow
from flows.session_flow import SessionFlow, compute_file_sha256
from flows.sync_flow import SyncFlow, SyncFlowError
from flows.syschange_flow import SysChangeError, SysChangeFlow
from flows.vocab_flow import VocabFlow
from flows.watch_flow import WatchFlow


def _set_mock_clock(clock_file: Path, dt: datetime) -> None:
    clock_file.parent.mkdir(parents=True, exist_ok=True)
    clock_file.write_text(json.dumps({"now": dt.isoformat()}), encoding="utf-8")


def run_simulation(*, work_dir: Path, seed: int = 20261209) -> dict:
    work_dir.mkdir(parents=True, exist_ok=True)
    os.environ["STUDY_ENV"] = "sandbox"
    clock_file = work_dir / "clock.json"
    os.environ["STUDY_CLOCK"] = "mock"
    os.environ["STUDY_CLOCK_FILE"] = str(clock_file)

    try:
        ctx = get_runtime(work_dir / "data")
        store = EventStore(ctx.events_db)
        vocab = VocabFlow(store)
        session = SessionFlow(store)
        materials = MaterialsFlow(store)
        sync = SyncFlow(store, ctx)
        backup = BackupFlow(store, ctx)
        watch = WatchFlow(store, ctx)
        syschange = SysChangeFlow(store, ctx)
        gate = TransitionGate(store)
        adapters = get_adapters(ctx)

        proto = work_dir / "protocol_sim.md"
        proto.write_text("两条腿协议沙箱演练版", encoding="utf-8")
        proto_sha = compute_file_sha256(proto)

        start = datetime(2026, 12, 10, 20, 0, tzinfo=TZ_SHANGHAI)
        _set_mock_clock(clock_file, start)

        # Seed minimal baseline words & material
        for w, t in (("until", 1), ("method", 1), ("culture", 2)):
            vocab.v1_ingest_word(word=w, tier=t, meaning=f"释义_{w}", now=now_dt())

        mat_file = work_dir / "lesson11_sim.md"
        mat_file.write_text("# 第11课 函数级别转换\n", encoding="utf-8")
        materials.m1_ingest_material(material_id="mat_sim_l11", file_path=mat_file, subject="math", now=now_dt())
        materials.m2_quality_and_completeness_gate(
            material_id="mat_sim_l11", syllabus_checked=True, complete=True, role="active_binding", now=now_dt()
        )
        materials.m3_bind_triggers(material_id="mat_sim_l11", triggers={"kp_ids": ["kp_sim_1"]}, now=now_dt())

        # === Part A: 14-day virtual-clock replay with dumb RandomDropBen ===
        rng = random.Random(seed)
        silence_state = "normal"
        days_run = 0
        days_dropped = 0
        degrade_triggered = False
        power_save_reached = False
        no_ben_streak = 0

        for day_idx in range(14):
            cur = start + timedelta(days=day_idx)
            _set_mock_clock(clock_file, cur)
            d_str = cur.date().isoformat()
            # Force days 5,6,7 as a 3-day silent drop (deterministic verification of 48h/72h/degrade!)
            dropped = (day_idx in (5, 6, 7)) or (day_idx > 7 and rng.random() < 0.2)
            if dropped:
                days_dropped += 1
                no_ben_streak += 1
            else:
                days_run += 1
                no_ben_streak = 0
                sid = f"ses_sim_{day_idx:02d}"
                session.l1_open_session(
                    session_id=sid, session_type="vocab", protocol_file=proto, expected_protocol_sha256=proto_sha, now=cur
                )
                # 生产节律：每天先 V2 装配（fan-out 把词卡送出 V2），再评级。
                # 2026-12-10 当前站校验后，不装配则 V3 直调以站序错位被拒。
                vocab.v2_assemble_daily_queue(
                    day=d_str, daily_new_quota=20, due_fwd_words=["until"], due_rev_words=[],
                    new_candidates=[], rev_new_candidates=[],
                )
                vocab.v3_grade_forward(word="until", rating=3, now=cur)
                session.l3_record_units(session_id=sid, grid_entries=[{"grid": "grid5", "minutes": 15.0}], now=cur)
                session.l4_prefill_and_log_closing(
                    session_id=sid, subject="vocab", summary="模拟背词", metric_name="sim_done", metric_value=1.0, now=cur
                )
                session.l5_closing_audit(session_id=sid, day=d_str, now=cur)
                session.l6_archive_summary(session_id=sid, day=d_str, now=cur)

            d4 = watch.d4_silence_state_machine(run_id=f"sil_sim_{day_idx:02d}", prev_state=silence_state, now=cur + timedelta(hours=1, minutes=42))
            silence_state = d4["next_state"]
            if silence_state == "power_save":
                power_save_reached = True
            if no_ben_streak >= 3:
                d5_deg = watch.d5_govern_alerts_and_aggregate_heartbeat(
                    run_id=f"d5_deg_{day_idx:02d}",
                    alerts=[
                        {"title": "低优提示", "tier": 2, "category": "运维", "remediation_action": "观察"},
                        {"title": "断档高优", "tier": 0, "category": "提分", "remediation_action": "明晚切省电只清到期词"},
                    ],
                    local_missing_events=[],
                    days_without_ben_input=no_ben_streak,
                    now=cur + timedelta(hours=2),
                )
                if d5_deg["degraded_mode"] and d5_deg["sent_l1_count"] == 1:
                    degrade_triggered = True

        rebuild_all(ctx.events_db, ctx.projections_db)

        # === Part B: All 8 Chaos Fault Injections (strictly sandbox + synthetic probes) ===
        t_chaos = start + timedelta(days=15)
        _set_mock_clock(clock_file, t_chaos)
        fault_results: dict[str, bool] = {}

        # Fault 1: Sync disconnect -> Y3 mechanical retry recovers
        y1 = sync.y1_build_snapshot(run_id="sim_f1", weekly_quota_markdown="# 周定额", daily_todo_markdown="# 今日", now=t_chaos)
        y2 = sync.y2_chunk_and_sign(run_id="sim_f1", snapshot=y1["snapshot"], notion_payload=y1["notion_payload"], now=t_chaos)
        adapters.notion.set_fault("weekly_quota", fail_times=1)
        y3 = sync.y3_deliver(run_id="sim_f1", parts=y2["parts"], notion_payload=y1["notion_payload"], notion_hashes=y2["notion_hashes"], now=t_chaos)
        fault_results["1_sync_disconnect_auto_heal"] = (y3["retries_used"] == 1)

        # Fault 2: Sync remote tamper -> Y4 refuses auto-heal & alerts
        adapters.notion.write_page("weekly_quota", "TAMPERED_BY_CHAOS")
        f2_caught = False
        try:
            sync.y4_mechanical_verify(run_id="sim_f1", expected_snapshot_sha256=y2["snapshot_sha256"], expected_notion_hashes=y2["notion_hashes"], now=t_chaos)
        except SyncFlowError:
            f2_caught = True
        fault_results["2_sync_tamper_blocks_auto_heal"] = f2_caught

        # Fault 3: Corrupt backup bytes -> B2 blocks remote push
        bad_db = work_dir / "corrupt_sim.db"
        bad_db.write_bytes(b"CORRUPTED_BYTES")
        f3_caught = False
        try:
            backup.b2_verify_integrity(backup_id="sim_bkp", backup_path=bad_db, expected_rows=1, expected_max_seq=1, now=t_chaos)
        except BackupFlowError:
            f3_caught = True
        fault_results["3_corrupt_backup_blocked_by_b2"] = f3_caught

        # Fault 4: Missing mechanism output -> D3 watchlist then overdue
        d3 = watch.d3_duty_checkup(
            report_id="sim_f4",
            mechanism_readings=[
                {"id": "kp_mastered", "value": 0.0, "min_threshold": 1.0, "overdue_grace_exceeded": False},
                {"id": "weak_hook", "value": 0.5, "min_threshold": 1.0, "overdue_grace_exceeded": True},
            ],
            now=t_chaos,
        )
        fault_results["4_duty_watchlist_and_overdue"] = (d3["watchlist"] == ["kp_mastered"] and d3["overdue"] == ["weak_hook"])

        # Fault 5: Active material 15d zero use -> M6 triggers 3-way disposition
        dormant = materials.m6_audit_dormant_materials(now=t_chaos)
        fault_results["5_dormant_material_15d_flagged"] = any(d["material_id"] == "mat_sim_l11" for d in dormant)

        # Fault 6: L1 alert undelivered >6h -> D5 triggers single aggregated Healthchecks POST /fail
        d5_f6 = watch.d5_govern_alerts_and_aggregate_heartbeat(
            run_id="sim_f6",
            alerts=[{"title": "L1滞留", "tier": 0, "category": "运维", "remediation_action": "排查主聊天通道"}],
            local_missing_events=[],
            l1_undelivered_hours=7.0,
            now=t_chaos,
        )
        fault_results["6_l1_undelivered_6h_triggers_fail"] = (d5_f6["external_check_count"] == 1 and d5_f6["external_endpoint"] == "POST /fail")

        # Fault 7: Learning station error -> Gate physically rejects auto-healer
        f7_blocked = False
        try:
            gate.register_auto_healer("vocab", "V3", lambda: None)
        except SelfHealForbiddenError:
            f7_blocked = True
        fault_results["7_learning_station_forbids_auto_heal"] = f7_blocked

        # Fault 8: Remote ahead 1 commit -> X5 blocks overwrite push
        f8_blocked = False
        try:
            syschange.x5_launch_gate_and_publish(change_id="sim_f8", git_sha="deadbeef", remote_ahead_commits=1, backup_verified_sha="bkp")
        except SysChangeError:
            f8_blocked = True
        fault_results["8_remote_ahead_blocked_by_x5"] = f8_blocked

        # Record sandbox chaos drill experiment via D6 (synthetic ONLY)
        d6 = watch.d6_run_drill(
            drill_id="sim_chaos_8faults",
            fault_kind="8_class_chaos_suite",
            steady_state_hypothesis="全部8类故障均触发预期阻断/机械自愈/单聚合报警且业务投影0污染",
            announced=False,
            now=t_chaos,
        )

        # === Part C: Subject/Question-Type Threshold Rationality Check (0 KP-level thresholds!) ===
        kp_rejected = False
        try:
            syschange.x3_verify_tests_replay_and_thresholds(
                change_id="sim_thr_bad",
                credential_tests_passed=True,
                threshold_checks=[{"name": "kp_bad", "granularity": "kp", "historical_trigger_rate": 0.1}],
            )
        except SysChangeError:
            kp_rejected = True

        rebuild_all(ctx.events_db, ctx.projections_db)
        syn_violations = verify_synthetic_isolation(ctx.events_db, ctx.projections_db)

        all_passed = (
            power_save_reached
            and degrade_triggered
            and all(fault_results.values())
            and d6["alert_received"]
            and kp_rejected
            and len(syn_violations) == 0
        )
        return {
            "passed": all_passed,
            "virtual_clock_days": 14,
            "days_studied": days_run,
            "days_dropped": days_dropped,
            "power_save_reached": power_save_reached,
            "degrade_3d_no_ben_triggered": degrade_triggered,
            "fault_injections": fault_results,
            "kp_level_threshold_rejected": kp_rejected,
            "synthetic_isolation_violations": syn_violations,
        }
    finally:
        os.environ.pop("STUDY_CLOCK", None)
        os.environ.pop("STUDY_CLOCK_FILE", None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Step 5 virtual-clock replay & 8-fault sandbox chaos drill")
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--seed", type=int, default=20261209)
    args = parser.parse_args(argv)

    if args.work_dir:
        args.work_dir.mkdir(parents=True, exist_ok=True)
        res = run_simulation(work_dir=args.work_dir, seed=args.seed)
    else:
        with tempfile.TemporaryDirectory(prefix="sim_replay_") as tmp:
            res = run_simulation(work_dir=Path(tmp), seed=args.seed)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
