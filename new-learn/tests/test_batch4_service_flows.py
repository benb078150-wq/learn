"""Batch 4 comprehensive tests for all 4 external service flows (Step 4, 22 stations, 100% sandbox stubs).

Covers:
- Flow 7 Materials (M1-M6): weekly class schedule M1 ingestion, duplicate SHA256 rejection,
  M2 incomplete page lock (e.g. 名词卷第5页), archive_source exempt from M6, M3 triggerless
  active_binding hard rejection, M4 auto-routing (第11课 / 第6章), M5 usage + anti-redrawn episode,
  M6 14-day dormancy audit + 3-way disposition.
- Flow 8 Sync (Y1-Y5): 00:00-06:00 quiet window -> Y5 skipped_window, Y2 <=8000B chunking & >8000B
  single-line rejection, Y3 payload-file delivery with mechanical retry recovering from a Notion
  payload-file fault (both daily_todo & weekly_quota payload files written, unchanged SHA256
  skipped), Y4 payload-file tamper detection refuses auto-heal, Y5 escalation at 3 consecutive failures.
- Flow 9 Backup (B1-B5): SQLite Online Backup API + rolling keep 4, B2 rejects corrupted DB bytes,
  B3 7-day offline vocab pack, B4 dual LOCAL bare-repo push (learn-data & muse-backup, NOT GitHub) + ls-remote
  SHA verification, B5 isolated temp-dir restore asserting replayed_hash == online_hash + synthetic
  probe 0 business pollution across all 19 tables.
- Flow 10 Watch (D1-D6): 16-cron registry audit rejecting unregistered cron, conditional expected-event
  exemption, daily synthetic probe 0 leakage, D3 fixed-threshold + grace (healthy/watchlist/overdue),
  D4 real-study-only silence state machine (ignores synthetic), D5 mandatory remediation_action +
  L1 daily budget <=5 digest + >=3d no-Ben-input degrade + STRICTLY ONE aggregated Healthchecks ping
  (non_study never triggers /fail), D6 sandbox chaos 0 pollution + prod random-fault prohibition.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.adapters import get_adapters
from core.clock import TZ_SHANGHAI
from core.events import EventStore
from core.projections import rebuild_all, verify_synthetic_isolation
from core.runtime import CONFIG_DIR, RuntimeContext, get_runtime
from flows.backup_flow import BackupFlow, BackupFlowError
from flows.materials_flow import MaterialsFlow, MaterialsFlowError
from flows.sync_flow import SyncFlow, SyncFlowError, split_into_parts
from flows.watch_flow import WatchFlow, WatchFlowError


class TestBatch4ServiceFlows(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_b4_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self.materials = MaterialsFlow(self.store)
        self.sync = SyncFlow(self.store, self.ctx)
        self.backup = BackupFlow(self.store, self.ctx)
        self.watch = WatchFlow(self.store, self.ctx)
        self.day0 = datetime(2026, 12, 9, 14, 0, tzinfo=TZ_SHANGHAI)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_materials_flow_m1_to_m6_and_weekly_schedule_calendar(self) -> None:
        # M1: weekly class schedule goes straight through M1 -> calendar_updated (no separate mechanism!)
        sched_img = self.tmp / "week50_schedule.png"
        sched_img.write_bytes(b"fake-png-week50-schedule")
        m1_cal = self.materials.m1_ingest_material(
            material_id="mat_sched_w50",
            file_path=sched_img,
            subject="general",
            weekly_calendar_blocks=[
                {"kind": "class", "label": "高数", "start": "2026-12-10T08:00:00+08:00", "end": "2026-12-10T10:00:00+08:00"}
            ],
            now=self.day0,
        )
        self.assertEqual(m1_cal["calendar_blocks_ingested"], 1)
        # Archive schedule image as archive_source -> END (exempt from M6 dormancy!)
        self.assertEqual(
            self.materials.m2_quality_and_completeness_gate(
                material_id="mat_sched_w50", syllabus_checked=True, complete=True, role="archive_source", now=self.day0
            )["next_station"],
            "END",
        )

        # Duplicate SHA256 rejected at M1
        dup_file = self.tmp / "dup_schedule.png"
        dup_file.write_bytes(b"fake-png-week50-schedule")
        with self.assertRaises(MaterialsFlowError):
            self.materials.m1_ingest_material(material_id="mat_dup", file_path=dup_file, subject="general", now=self.day0)

        # M2: incomplete page lock (e.g. 名词复习卷第5页未提取)
        noun_pdf = self.tmp / "noun_review.pdf"
        noun_pdf.write_bytes(b"noun-review-pages-1-to-5")
        self.materials.m1_ingest_material(material_id="mat_noun", file_path=noun_pdf, subject="english", now=self.day0)
        with self.assertRaises(MaterialsFlowError):
            self.materials.m2_quality_and_completeness_gate(
                material_id="mat_noun",
                syllabus_checked=True,
                complete=False,
                role="active_binding",
                missing_pages_note="第5页图片未提取",
                now=self.day0,
            )

        # M1 -> M2 -> M3 -> M4 -> M5 -> M6 lifecycle (e.g. 高数第11课板书索引)
        l11 = self.tmp / "lesson11_index.md"
        l11.write_text("# 第11课 函数级别转换 65页索引\n", encoding="utf-8")
        self.materials.m1_ingest_material(material_id="mat_l11", file_path=l11, subject="math", now=self.day0)
        self.materials.m2_quality_and_completeness_gate(
            material_id="mat_l11", syllabus_checked=True, complete=True, role="active_binding", index_ref="P12-P18", now=self.day0
        )
        # M3 hard gate: triggerless active_binding MUST be rejected
        with self.assertRaises(MaterialsFlowError):
            self.materials.m3_bind_triggers(material_id="mat_l11", triggers={}, now=self.day0)

        self.materials.m3_bind_triggers(material_id="mat_l11", triggers={"kp_ids": ["kp_func_level"]}, now=self.day0)
        # M4 auto-routing brings out 第11课 when kp_func_level is scheduled!
        routed = self.materials.m4_route_for_context(session_id="ses_1", kp_ids=["kp_func_level"], now=self.day0)
        self.assertEqual([r["material_id"] for r in routed], ["mat_l11"])
        self.assertEqual(routed[0]["index_ref"], "P12-P18")

        # M5 usage evidencing + duplicate episode guard
        self.materials.m5_record_usage(material_id="mat_l11", session_id="ses_1", kp_id="kp_func_level", episode_id="ep_01", now=self.day0)
        with self.assertRaises(MaterialsFlowError):
            self.materials.m5_record_usage(material_id="mat_l11", session_id="ses_2", kp_id="kp_func_level", episode_id="ep_01", now=self.day0)

        # M6 dormancy audit after 15 days -> flags mat_l11 (does NOT flag archive_source mat_sched_w50!)
        dormant = self.materials.m6_audit_dormant_materials(now=self.day0 + timedelta(days=15))
        self.assertEqual([d["material_id"] for d in dormant], ["mat_l11"])
        self.assertEqual(
            self.materials.m6_dispose_dormant(material_id="mat_l11", choice="rebind", now=self.day0 + timedelta(days=15)).station_to,
            "M3",
        )
        self.assertIn("mat_l11", self.materials.render_index_markdown())

    def test_materials_routed_unused_marked_on_superseding_route(self) -> None:
        # M5 produces material.routed_unused: a routing superseded by a new
        # routing without any usage is marked unused (for M6 review) and the
        # card returns M5->M4 so the new routing stamps a real M4->M5.
        f = self.tmp / "ru_note.md"
        f.write_text("# 未取用复盘材料\n", encoding="utf-8")
        self.materials.m1_ingest_material(material_id="mat_ru", file_path=f, subject="math", now=self.day0)
        self.materials.m2_quality_and_completeness_gate(
            material_id="mat_ru", syllabus_checked=True, complete=True, role="active_binding", index_ref="P1", now=self.day0
        )
        self.materials.m3_bind_triggers(material_id="mat_ru", triggers={"kp_ids": ["kp_ru"]}, now=self.day0)
        routed1 = self.materials.m4_route_for_context(session_id="ses_1", kp_ids=["kp_ru"], now=self.day0)
        self.assertEqual([r["material_id"] for r in routed1], ["mat_ru"])
        # No usage in ses_1. Routing again for ses_2 marks ses_1 unused.
        routed2 = self.materials.m4_route_for_context(session_id="ses_2", kp_ids=["kp_ru"], now=self.day0 + timedelta(days=1))
        self.assertEqual([r["material_id"] for r in routed2], ["mat_ru"])
        unused = [ev for ev in self.store.iter_entity_events("materials", "mat_ru", include_synthetic=False, upcast=False)
                  if ev.event_type == "material.routed_unused"]
        self.assertEqual(len(unused), 1)
        self.assertEqual(unused[0].payload["session_id"], "ses_1")
        # Card is back out for ses_2 (M5); using it in ses_2 returns it to M4.
        self.materials.m5_record_usage(material_id="mat_ru", session_id="ses_2", kp_id="kp_ru", now=self.day0 + timedelta(days=1))
        # Guards: used routing cannot be marked unused; unknown session cannot;
        # double-marking cannot.
        with self.assertRaises(MaterialsFlowError):
            self.materials.m5_mark_routed_unused(material_id="mat_ru", session_id="ses_2")
        with self.assertRaises(MaterialsFlowError):
            self.materials.m5_mark_routed_unused(material_id="mat_ru", session_id="ses_9")
        with self.assertRaises(MaterialsFlowError):
            self.materials.m5_mark_routed_unused(material_id="mat_ru", session_id="ses_1")

    def test_sync_flow_quiet_window_retry_notion_both_pages_and_y4_tamper(self) -> None:
        # Seed 1 business event & build projections
        self.store.append(
            flow_id="vocab", entity_id="word:able", card_id="card_v_able", event_type="vocab.word_upserted",
            actor="script", evidence_kind="verified", payload={"word": "able", "tier": 1, "meaning": "能够", "due": "2026-12-10"}
        )
        rebuild_all(self.ctx.events_db, self.ctx.projections_db)

        # Y1 quiet window (03:00) branches straight to Y5 skipped_window
        q_res = self.sync.y1_build_snapshot(
            run_id="sync_quiet", weekly_quota_markdown="# 周定额", daily_todo_markdown="# 今日待办",
            now=datetime(2026, 12, 10, 3, 0, tzinfo=TZ_SHANGHAI),
        )
        self.assertTrue(q_res["skipped_window"])
        self.sync.y5_stamp_result(run_id="sync_quiet", status="skipped_window", now=datetime(2026, 12, 10, 3, 0, tzinfo=TZ_SHANGHAI))

        # 06:00 不再是静默窗（2026-12-10 一日两次后，窗口收为 00:00-06:00）：必须真建快照
        six_res = self.sync.y1_build_snapshot(
            run_id="sync_0600", weekly_quota_markdown="# 周定额", daily_todo_markdown="# 今日待办",
            now=datetime(2026, 12, 10, 6, 0, tzinfo=TZ_SHANGHAI),
        )
        self.assertFalse(six_res["skipped_window"])
        self.assertIn("snapshot", six_res)

        # Y2 single line > 8000B rejected
        with self.assertRaises(SyncFlowError):
            split_into_parts("a" * 8001, 8000)

        # Full Y1 -> Y2 -> Y3 (inject 1 Notion fault -> mechanical auto-heal retry succeeds!) -> Y4 -> Y5
        y1 = self.sync.y1_build_snapshot(
            run_id="sync_01", weekly_quota_markdown="# 周定额\n英语 30 题", daily_todo_markdown="# 今日待办\n背词 20", now=self.day0
        )
        y2 = self.sync.y2_chunk_and_sign(run_id="sync_01", snapshot=y1["snapshot"], notion_payload=y1["notion_payload"], now=self.day0)
        adapters = get_adapters(self.ctx)
        adapters.notion.set_fault("weekly_quota", fail_times=1)  # Y3 mechanical retry recovers!
        y3 = self.sync.y3_deliver(
            run_id="sync_01", parts=y2["parts"], notion_payload=y1["notion_payload"], notion_hashes=y2["notion_hashes"], now=self.day0
        )
        self.assertEqual(y3["retries_used"], 1)
        self.assertEqual(set(y3["pushed_pages"]), {"daily_todo", "weekly_quota"})

        # Y4 passes with 0 diff
        y4 = self.sync.y4_mechanical_verify(
            run_id="sync_01", expected_snapshot_sha256=y2["snapshot_sha256"], expected_notion_hashes=y2["notion_hashes"], now=self.day0
        )
        self.assertTrue(y4["verified"])
        self.sync.y5_stamp_result(run_id="sync_01", status="ok", now=self.day0)

        # Y4 detects payload-file tamper and REFUSES to swallow error!
        adapters.notion.write_page("weekly_quota", "TAMPERED_CONTENT")
        with self.assertRaises(SyncFlowError):
            self.sync.y4_mechanical_verify(
                run_id="sync_01", expected_snapshot_sha256=y2["snapshot_sha256"], expected_notion_hashes=y2["notion_hashes"], now=self.day0
            )

    def test_backup_flow_online_hot_corrupt_block_dual_remotes_and_b5_restore_hash_probe(self) -> None:
        # Seed real data & build online projections.db
        self.store.append(
            flow_id="vocab", entity_id="word:until", card_id="card_v_until", event_type="vocab.word_upserted",
            actor="script", evidence_kind="verified",
            payload={"word": "until", "tier": 1, "meaning": "直到", "due": "2026-12-10", "rev_due": "2026-12-11"},
        )
        rebuild_all(self.ctx.events_db, self.ctx.projections_db)

        # B1 online hot backup (snapshots events.db BEFORE B1 event is appended, so rebuild online proj at that exact snapshot!)
        b1 = self.backup.b1_online_hot_backup(backup_id="bkp_01", now=self.day0)
        self.assertTrue(b1["backup_path"].exists())

        # B2 rejects corrupted DB bytes!
        corrupt = self.tmp / "corrupt.db"
        corrupt.write_bytes(b"NOT_A_VALID_SQLITE_DATABASE_CORRUPTED_BYTES")
        with self.assertRaises(BackupFlowError):
            self.backup.b2_verify_integrity(
                backup_id="bkp_01", backup_path=corrupt, expected_rows=b1["source_rows"], expected_max_seq=b1["source_max_seq"], now=self.day0
            )

        # B2 passes on valid hot backup
        b2 = self.backup.b2_verify_integrity(
            backup_id="bkp_01", backup_path=b1["backup_path"], expected_rows=b1["source_rows"], expected_max_seq=b1["source_max_seq"], now=self.day0
        )
        self.assertEqual(b2["integrity"], "ok")

        # B3 offline 7-day vocab pack
        b3 = self.backup.b3_export_offline_vocab_pack(backup_id="bkp_01", now=self.day0)
        self.assertEqual(b3["fwd_count"], 1)
        self.assertEqual(b3["rev_count"], 1)

        # B4 dual sandbox bare-repo push (learn-data & muse-backup) + ls-remote SHA match
        b4 = self.backup.b4_push_dual_sandbox_remotes(backup_id="bkp_01", backup_path=b1["backup_path"], now=self.day0)
        self.assertEqual(set(b4["remotes"].keys()), {"learn-data", "muse-backup"})

        # B5 full restore drill in isolated temp dir: replayed hash == online hash + synthetic probe 0 pollution!
        b5 = self.backup.b5_restore_drill_and_probe(
            backup_id="bkp_01", online_projections_db=self.ctx.projections_db, now=self.day0
        )
        self.assertTrue(b5["hash_matched"])
        self.assertTrue(b5["synthetic_probe_passed"])

    def test_watch_flow_24_crons_single_heartbeat_silence_sm_and_drill_rules(self) -> None:
        sched_cfg = json.loads((CONFIG_DIR / "schedules.json").read_text(encoding="utf-8"))
        all_registered_ids = [s["id"] for s in sched_cfg["schedules"]]
        self.assertEqual(len(all_registered_ids), 24)
        self.assertIn("weekly-muse-backup", all_registered_ids)

        # D1 rejects unregistered cron!
        with self.assertRaises(WatchFlowError):
            self.watch.d1_audit_and_probe(run_id="w_bad", observed_cron_ids=all_registered_ids + ["rogue-unregistered-cron"], now=self.day0)

        # D1 passes with all 24 crons + daily synthetic probe (0 leakage across all 19 business tables)
        d1 = self.watch.d1_audit_and_probe(run_id="w_01", observed_cron_ids=all_registered_ids, now=self.day0)
        self.assertEqual(d1["registered_crons"], 24)
        self.assertTrue(d1["synthetic_probe_ok"])
        self.assertIn("exp_cond_fsrs_param_fit", d1["expected_report"]["skipped_condition_unmet"])

        # D2 WIP & timeout sweep
        self.watch.d2_sweep_wip_and_timeouts(run_id="w_01", now=self.day0)

        # D3 fixed-threshold + grace duty check (healthy / watchlist / overdue)
        d3 = self.watch.d3_duty_checkup(
            report_id="duty_01",
            mechanism_readings=[
                {"id": "vocab_fsrs", "value": 1.0, "min_threshold": 0.95, "overdue_grace_exceeded": False},
                {"id": "kp_mastered", "value": 0.0, "min_threshold": 1.0, "overdue_grace_exceeded": False},  # watchlist!
                {"id": "weak_hook", "value": 0.7, "min_threshold": 1.0, "overdue_grace_exceeded": True},    # overdue!
            ],
            now=self.day0,
        )
        self.assertEqual(d3["watchlist"], ["kp_mastered"])
        self.assertEqual(d3["overdue"], ["weak_hook"])
        self.assertEqual(d3["next_station"], "D5")

        # D4 silence state machine: ignores synthetic events; transitions 48h (ask once!) -> 72h power_save -> recovery -> normal
        self.store.append(
            flow_id="vocab", entity_id="word:real_study:fwd", card_id="card_rs", event_type="vocab.graded",
            actor="ben", evidence_kind="verified", ts=self.day0.isoformat(),
            payload={"id": 1, "word": "real_study", "direction": "fwd", "review_time": int(self.day0.timestamp()), "review_rating": 3},
        )
        # 50h later -> silent_48h_asked (ask_now=True first time, ask_now=False second time!)
        s48_1 = self.watch.d4_silence_state_machine(run_id="sil_1", prev_state="normal", now=self.day0 + timedelta(hours=50))
        self.assertEqual(s48_1["next_state"], "silent_48h_asked")
        self.assertTrue(s48_1["ask_now"])
        s48_2 = self.watch.d4_silence_state_machine(run_id="sil_2", prev_state="silent_48h_asked", now=self.day0 + timedelta(hours=52))
        self.assertFalse(s48_2["ask_now"])
        # 75h later -> power_save
        s72 = self.watch.d4_silence_state_machine(run_id="sil_3", prev_state="silent_48h_asked", now=self.day0 + timedelta(hours=75))
        self.assertEqual(s72["next_state"], "power_save")
        # Study resumes -> recovery_d1 -> recovery_d2 -> normal
        t_res = self.day0 + timedelta(hours=80)
        self.store.append(
            flow_id="vocab", entity_id="word:real_study:fwd", card_id="card_rs", event_type="vocab.graded",
            actor="ben", evidence_kind="verified", ts=t_res.isoformat(),
            payload={"id": 2, "word": "real_study", "direction": "fwd", "review_time": int(t_res.timestamp()), "review_rating": 3},
        )
        rec1 = self.watch.d4_silence_state_machine(run_id="sil_4", prev_state="power_save", now=t_res + timedelta(hours=1))
        self.assertEqual(rec1["next_state"], "recovery_d1")
        rec2 = self.watch.d4_silence_state_machine(run_id="sil_5", prev_state="recovery_d1", now=t_res + timedelta(hours=2))
        self.assertEqual(rec2["next_state"], "recovery_d2")

        # D5 alert governance: rejects alert missing remediation_action!
        with self.assertRaises(WatchFlowError):
            self.watch.d5_govern_alerts_and_aggregate_heartbeat(
                run_id="d5_bad", alerts=[{"title": "坏报警", "remediation_action": ""}], local_missing_events=[], now=self.day0
            )
        # D5 budget (7 alerts -> 5 sent + 2 merged into digest), non_study missing NEVER triggers /fail, STRICTLY 1 external ping!
        many_alerts = [{"title": f"a{i}", "tier": 1, "category": "运维", "remediation_action": "检查日志"} for i in range(7)]
        d5_ok = self.watch.d5_govern_alerts_and_aggregate_heartbeat(
            run_id="d5_ok",
            alerts=many_alerts,
            local_missing_events=[{"id": "github-daily-hot", "group": "non_study"}],
            now=self.day0,
        )
        self.assertEqual(d5_ok["sent_l1_count"], 5)
        self.assertEqual(d5_ok["merged_digest_count"], 2)
        self.assertEqual(d5_ok["external_check_count"], 1)
        self.assertEqual(d5_ok["external_endpoint"], "GET /")

        # D5 auto-degrade (>=3d without Ben input -> suppresses non-Tier0/non-提分 alerts) + study missing triggers POST /fail
        d5_deg = self.watch.d5_govern_alerts_and_aggregate_heartbeat(
            run_id="d5_deg",
            alerts=[
                {"title": "低优运维", "tier": 2, "category": "运维", "remediation_action": "忽略"},
                {"title": "高优提分", "tier": 0, "category": "提分", "remediation_action": "立刻处理"},
            ],
            local_missing_events=[{"id": "exp_weekly_backup_push", "group": "study"}],
            days_without_ben_input=3,
            now=self.day0,
        )
        self.assertTrue(d5_deg["degraded_mode"])
        self.assertEqual(d5_deg["sent_l1_count"], 1)
        self.assertEqual(d5_deg["external_endpoint"], "POST /fail")

        # D6 sandbox chaos drill passes with 0 business pollution; prod context FORBIDS unannounced drill!
        d6 = self.watch.d6_run_drill(
            drill_id="drill_01", fault_kind="sync_tamper", steady_state_hypothesis="Y4报警通道15分钟内真响", announced=False, now=self.day0
        )
        self.assertTrue(d6["alert_received"])
        self.assertEqual(d6["business_pollution"], 0)
        self.assertEqual(verify_synthetic_isolation(self.ctx.events_db, self.ctx.projections_db), [])

        prod_ctx = RuntimeContext(
            env="prod", data_dir=self.tmp / "pdata", events_db=self.ctx.events_db, projections_db=self.ctx.projections_db, stubs_dir=self.ctx.stubs_dir
        )
        prod_watch = WatchFlow(self.store, prod_ctx)
        with self.assertRaises(WatchFlowError):
            prod_watch.d6_run_drill(
                drill_id="drill_prod_bad", fault_kind="random", steady_state_hypothesis="x", announced=False, now=self.day0
            )


if __name__ == "__main__":
    unittest.main()
