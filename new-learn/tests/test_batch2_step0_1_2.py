"""Batch 2 comprehensive tests: Step 0 + Step 1 (adapters/sweeper/metrics) + Step 2 (rules/syschange/intake)."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.adapters import AdapterFaultError, get_adapters
from core.clock import TZ_SHANGHAI
from core.events import EventStore
from core.handoff import ack_handoff
from core.projections import rebuild_all, verify_synthetic_isolation
from core.runtime import CONFIG_DIR, SandboxViolationError, get_runtime
from core.station_metrics import compute_station_flow_metrics
from core.sweeper import (
    check_expected_events,
    evaluate_prompt_delivery,
    sweep_cards_and_handoffs,
)
from flows.intake_flow import IntakeFlow, IntakeFlowError
from flows.rules_flow import RulesFlow, RulesFlowError
from flows.syschange_flow import SysChangeError, SysChangeFlow, scan_repo_hygiene
from scripts.extract_contracts import extract_contracts


class TestBatch2Step0And1(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_b2_s01_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sandbox_adapters_offline_and_fault_injection(self) -> None:
        ad = get_adapters(self.ctx)
        # Notion write + read SHA256 + injected fault
        rec = ad.notion.write_page("weekly_quota", "# 周定额\n英语 30 题")
        read_back = ad.notion.read_page("weekly_quota")
        self.assertEqual(read_back["sha256"], rec["sha256"])

        ad.notion.set_fault("weekly_quota", fail_times=1)
        with self.assertRaises(AdapterFaultError):
            ad.notion.write_page("weekly_quota", "attempt 1")
        # 2nd attempt succeeds (mechanical retry pattern)
        rec2 = ad.notion.write_page("weekly_quota", "attempt 2")
        self.assertEqual(rec2["content"], "attempt 2")

        # Git bare remote stub + hard block on real https URL in sandbox
        bare = ad.git_remote.ensure_bare_remote("learn-data")
        self.assertTrue(bare.exists())
        self.assertIsNone(ad.git_remote.ls_remote_head(str(bare), "main"))
        with self.assertRaises(SandboxViolationError):
            ad.git_remote.ls_remote_head("https://github.com/benb078150-wq/learn-data.git", "main")

        # Healthchecks single aggregated check
        hc_ok = ad.healthchecks.ping(ok=True, summary="all green")
        hc_fail = ad.healthchecks.ping(ok=False, summary="1 missing", missing_count=1)
        self.assertEqual(hc_ok["external_check_count"], 1)
        self.assertEqual(hc_fail["endpoint"], "POST /fail")

        # Exam site fixture + Chat outbox
        ad.exam_site.write_fixture("sdzk_2027", "<html>2027大纲</html>")
        self.assertIn("2027大纲", ad.exam_site.fetch_html("sdzk_2027"))
        ad.chat.send("main_chat", "测试消息")
        self.assertTrue((self.ctx.stubs_dir / "chat_outbox" / "main_chat.jsonl").exists())

    def test_prompt_policy_calendar_avoidance_and_daily_cap(self) -> None:
        cal = [
            {"kind": "class", "label": "高数课", "start": "2026-12-10T08:00:00+08:00", "end": "2026-12-10T10:00:00+08:00"},
            {"kind": "sleep", "label": "睡眠", "start": "2026-12-10T23:30:00+08:00", "end": "2026-12-11T07:00:00+08:00"},
        ]
        good_prompt = "如果今晚 21:30 有空，我就按开场清单先跑 15 分钟？[一键确认成约]"

        # Reject routine learning trigger
        r_bad_trig = evaluate_prompt_delivery(
            prompt_text=good_prompt,
            trigger_kind="routine_learning",
            now=datetime(2026, 12, 10, 21, 30, tzinfo=TZ_SHANGHAI),
            calendar_blocks=cal,
            prompts_sent_today=0,
        )
        self.assertEqual(r_bad_trig["decision"], "reject")

        # Reject non-if-then phrasing
        r_bad_phrase = evaluate_prompt_delivery(
            prompt_text="记得背单词哦",
            trigger_kind="fixed_time",
            now=datetime(2026, 12, 10, 21, 30, tzinfo=TZ_SHANGHAI),
            calendar_blocks=cal,
            prompts_sent_today=0,
        )
        self.assertEqual(r_bad_phrase["decision"], "reject")

        # Defer during class window (09:00)
        r_class = evaluate_prompt_delivery(
            prompt_text=good_prompt,
            trigger_kind="fixed_time",
            now=datetime(2026, 12, 10, 9, 0, tzinfo=TZ_SHANGHAI),
            calendar_blocks=cal,
            prompts_sent_today=0,
        )
        self.assertEqual(r_class["decision"], "defer_to_opening")
        self.assertIn("class", r_class["reason"])

        # Defer during sleep window (23:45)
        r_sleep = evaluate_prompt_delivery(
            prompt_text=good_prompt,
            trigger_kind="event_moment",
            now=datetime(2026, 12, 10, 23, 45, tzinfo=TZ_SHANGHAI),
            calendar_blocks=cal,
            prompts_sent_today=0,
        )
        self.assertEqual(r_sleep["decision"], "defer_to_opening")
        self.assertIn("sleep", r_sleep["reason"])

        # Defer when daily cap reached
        r_cap = evaluate_prompt_delivery(
            prompt_text=good_prompt,
            trigger_kind="fixed_time",
            now=datetime(2026, 12, 10, 21, 30, tzinfo=TZ_SHANGHAI),
            calendar_blocks=cal,
            prompts_sent_today=3,
            daily_cap=3,
        )
        self.assertEqual(r_cap["decision"], "defer_to_opening")

        # Send when free window + valid if-then + under cap
        r_ok = evaluate_prompt_delivery(
            prompt_text=good_prompt,
            trigger_kind="fixed_time",
            now=datetime(2026, 12, 10, 21, 30, tzinfo=TZ_SHANGHAI),
            calendar_blocks=cal,
            prompts_sent_today=1,
            daily_cap=3,
        )
        self.assertEqual(r_ok["decision"], "send_now")

    def test_expected_events_conditional_skip_and_first_7_days_tightening(self) -> None:
        base_now = datetime(2026, 12, 10, 12, 0, tzinfo=TZ_SHANGHAI)
        # Emit sync.stamped 18 hours ago (within steady grace 12+9=21h, OUTSIDE first-7d grace 12+4=16h!)
        eighteen_h_ago = (base_now - timedelta(hours=18)).isoformat()
        self.store.append(
            flow_id="sync",
            entity_id="sync_hourly",
            card_id="card_sync_1",
            event_type="sync.stamped",
            actor="script",
            evidence_kind="verified",
            ts=eighteen_h_ago,
            payload={"status": "ok"},
        )
        rep_steady = check_expected_events(self.store, now=base_now, first_7_days=False)
        rep_first7 = check_expected_events(self.store, now=base_now, first_7_days=True)

        # Conditional FSRS fit & sparse KP review MUST be skipped when condition unmet
        self.assertIn("exp_cond_fsrs_param_fit", rep_steady["skipped_condition_unmet"])
        self.assertIn("exp_cond_kp_review_sparse", rep_steady["skipped_condition_unmet"])

        steady_missing_ids = {m["id"] for m in rep_steady["missing"]}
        first7_missing_ids = {m["id"] for m in rep_first7["missing"]}
        self.assertNotIn("exp_sync_dashboard_hourly", steady_missing_ids)
        self.assertIn("exp_sync_dashboard_hourly", first7_missing_ids)

    def test_expected_events_cold_start_not_yet_due(self) -> None:
        # 冷启动规则（2026-12-10）：切换点 2026-12-09T21:26+08:00（config/runtime.json）。
        # 空账本上，切换后 13 小时（2026-12-10 10:20）：从未出现过的长周期项
        # 首个截止期未到 -> not_yet_due，不报 missing；同步事件 2026-12-10 改为一日两次
        # （周期 12h＋头7天宽限 4h=16h），13 小时未到首个截止期 -> 同样 not_yet_due。
        early_now = datetime(2026, 12, 10, 10, 20, tzinfo=TZ_SHANGHAI)
        rep = check_expected_events(self.store, now=early_now, first_7_days=True)
        missing_ids = {m["id"] for m in rep["missing"]}
        not_yet_due_ids = {m["id"] for m in rep["not_yet_due"]}
        self.assertIn("exp_biweekly_review", not_yet_due_ids)
        self.assertIn("exp_monthly_announced_drill", not_yet_due_ids)
        self.assertIn("exp_weekly_duty_report", not_yet_due_ids)
        self.assertNotIn("exp_biweekly_review", missing_ids)
        self.assertNotIn("exp_monthly_announced_drill", missing_ids)
        self.assertIn("exp_sync_dashboard_hourly", not_yet_due_ids)
        self.assertNotIn("exp_sync_dashboard_hourly", missing_ids)
        # 切换点起 53 天后仍未出现：长周期项也报 missing（不是永久豁免）。
        late_now = datetime(2027, 2, 1, 10, 20, tzinfo=TZ_SHANGHAI)
        rep_late = check_expected_events(self.store, now=late_now, first_7_days=False)
        late_missing = {m["id"] for m in rep_late["missing"]}
        self.assertIn("exp_biweekly_review", late_missing)
        self.assertIn("exp_monthly_announced_drill", late_missing)
        self.assertEqual(rep_late["not_yet_due"], [])

    def test_contract_extraction_on_new_learn_code(self) -> None:
        rep = extract_contracts(PACKAGE_ROOT / "core", include_legacy_destroy_list=True)
        self.assertGreaterEqual(rep["python_files_scanned"], 10)
        self.assertIn("STUDY_ENV", rep["unique_env_vars"])
        self.assertEqual(len(rep["legacy_destroy_list"]), 4)


class TestBatch2Step2Flows(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_b2_s2_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self.rules = RulesFlow(self.store)
        self.syschange = SysChangeFlow(self.store, self.ctx)
        self.intake = IntakeFlow(self.store)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_rules_flow_full_lifecycle_and_negative_gates(self) -> None:
        # Negative 1: adding rule without cutting old rule rejected at R1
        with self.assertRaises(RulesFlowError):
            self.rules.r1_propose(proposal_id="prop_bad_cap", target_flow="vocab", reason="加条新规矩", net_rule_delta=1)

        # Negative 2: out-of-syllabus rejected at R2 (loops back to R1)
        self.rules.r1_propose(proposal_id="prop_oos", target_flow="kp", reason="超纲测试", cut_old_rule="old_c5")
        with self.assertRaises(RulesFlowError):
            self.rules.r2_quality_review(proposal_id="prop_oos", syllabus_in_scope=False, conflict_check="pass", single_source_ok=True)

        # Negative 3: session_style_only skips R2/R3 straight to R4
        p_style = self.rules.r1_propose(
            proposal_id="prop_style", target_flow="session", reason="数学用排版卡片", session_style_only=True
        )
        self.assertEqual(p_style.station_to, "R4")

        # Positive full lifecycle R1 -> R2 -> R3 -> R4 -> R5 -> END
        pid = "prop_001"
        self.assertEqual(
            self.rules.r1_propose(proposal_id=pid, target_flow="session", reason="收尾统一预填草稿", cut_old_rule="旧手工复述规矩").station_to,
            "R2",
        )
        self.assertEqual(
            self.rules.r2_quality_review(proposal_id=pid, syllabus_in_scope=True, conflict_check="pass", single_source_ok=True).station_to,
            "R3",
        )
        # Negative 4: rule cap > 19 rejected at R3
        with self.assertRaises(RulesFlowError):
            self.rules.r3_compile_and_verify(proposal_id=pid, current_rule_count=20)
        # Negative 5: unauthorized new station without graduated intake rejected at R3
        with self.assertRaises(RulesFlowError):
            self.rules.r3_compile_and_verify(proposal_id=pid, current_rule_count=18, proposed_new_stations=1)

        r3_ev, pointer_md, hashes = self.rules.r3_compile_and_verify(proposal_id=pid, current_rule_count=18)
        self.assertEqual(r3_ev.station_to, "R4")
        self.assertIn("69", pointer_md)
        self.assertEqual(len(hashes), 12)

        r4_ev, ho = self.rules.r4_ben_decide(
            proposal_id=pid,
            approved=True,
            ben_note="Ben 确认生效",
            target_flow="session",
            target_station="L1",
            section_hash=hashes["session"],
        )
        self.assertEqual(r4_ev.station_to, "R5")
        self.assertEqual(r4_ev.evidence_kind, "self_report")
        self.assertFalse(r4_ev.payload["cross_checkable"])
        hid = ho.payload["handoff_id"]

        # Negative 6: R5 blocks before target flow acks
        live_ev, _ = self.store.append(
            flow_id="session",
            entity_id="ses_20261210",
            card_id="card_ses_20261210",
            event_type="session.draft_prefilled",
            actor="script",
            evidence_kind="verified",
            payload={"ok": True},
        )
        with self.assertRaises(RulesFlowError):
            self.rules.r5_verify_activation(proposal_id=pid, handoff_id=hid, first_evidence_event_id=live_ev.event_id)

        # Negative 7: R5 blocks synthetic evidence
        ack_handoff(self.store, handoff_id=hid, to_flow="session", to_station="L1")
        syn_ev, _ = self.store.append(
            flow_id="session",
            entity_id="ses_syn",
            card_id="card_ses_syn",
            event_type="session.draft_prefilled",
            actor="clock",
            evidence_kind="system",
            synthetic=True,
            payload={"ok": True},
        )
        with self.assertRaises(RulesFlowError):
            self.rules.r5_verify_activation(proposal_id=pid, handoff_id=hid, first_evidence_event_id=syn_ev.event_id)

        # Positive R5 activation -> END
        r5_ev = self.rules.r5_verify_activation(proposal_id=pid, handoff_id=hid, first_evidence_event_id=live_ev.event_id)
        self.assertEqual(r5_ev.station_to, "END")

        # Regression probe 2x triggers escalation
        self.assertIsNone(self.rules.r5_record_regression_check(proposal_id=pid, consecutive_failures=1))
        reg = self.rules.r5_record_regression_check(proposal_id=pid, consecutive_failures=2)
        self.assertEqual(reg.event_type, "rule.regressed")

        # Verify projections & synthetic isolation
        rebuild_all(self.ctx.events_db, self.ctx.projections_db)
        self.assertEqual(verify_synthetic_isolation(self.ctx.events_db, self.ctx.projections_db), [])

    def test_intake_window_graduate_unlocks_r3_and_retire_cleans_up(self) -> None:
        # Negative 1: missing duty_checklist rejected
        with self.assertRaises(IntakeFlowError):
            self.intake.n1_register(
                item_id="bad_1", name="空壳工具", category="运维", syllabus_relevant=True, duty_checklist=[]
            )
        # Negative 2: out of syllabus rejected
        with self.assertRaises(IntakeFlowError):
            self.intake.n1_register(
                item_id="bad_2", name="考研政治", category="提分", syllabus_relevant=False, duty_checklist=["产出1条"]
            )

        # Positive graduate lifecycle
        iid = "pilot_ok_01"
        self.assertEqual(
            self.intake.n1_register(
                item_id=iid, name="错题拍照切题器", category="提分", syllabus_relevant=True, duty_checklist=["产出>=1条有效卡点"]
            ).station_to,
            "N2",
        )
        self.assertEqual(
            self.intake.n2_record_pilot_output(item_id=iid, output_summary="切出1道高数题", evidence_ref="evt_demo").station_to,
            "N3",
        )
        # Negative 3: 0 measured outputs cannot graduate
        with self.assertRaises(IntakeFlowError):
            self.intake.n3_review(item_id=iid, measured_outputs=0, maintenance_cost_note="低", recommendation="graduate")

        self.assertEqual(
            self.intake.n3_review(item_id=iid, measured_outputs=3, maintenance_cost_note="低", recommendation="graduate").station_to,
            "N4",
        )
        n4_ev, ho = self.intake.n4_ben_decide(item_id=iid, decision="graduate", ben_note="Ben 拍板转正")
        self.assertEqual(n4_ev.station_to, "handoff:syschange:X1")
        self.assertIsNotNone(ho)

        # Now R3 accepts proposed_new_stations=1 with this graduated_intake_id!
        self.rules.r1_propose(proposal_id="prop_with_intake", target_flow="materials", reason="新件转正加站", cut_old_rule="旧手动录入")
        self.rules.r2_quality_review(proposal_id="prop_with_intake", syllabus_in_scope=True, conflict_check="pass", single_source_ok=True)
        r3_ok, _, _ = self.rules.r3_compile_and_verify(
            proposal_id="prop_with_intake",
            current_rule_count=18,
            proposed_new_stations=1,
            graduated_intake_id=iid,
        )
        self.assertEqual(r3_ok.station_to, "R4")

        # Retire lifecycle (e.g. broken seed-source stop-loss)
        rid = "pilot_retire_01"
        self.intake.n1_register(
            item_id=rid, name="B站讲稿自动抓", category="提分", syllabus_relevant=True, duty_checklist=["抓1条讲稿"]
        )
        self.intake.n2_pause_stop_loss(item_id=rid, reason="B站风控拦音频下载，立即止损不挂空转cron")
        self.intake.n3_review(item_id=rid, measured_outputs=0, maintenance_cost_note="高", recommendation="retire")
        with self.assertRaises(IntakeFlowError):
            self.intake.n4_ben_decide(item_id=rid, decision="retire", ben_note="下架", residual_entries_cleaned=False)
        ret_ev, _ = self.intake.n4_ben_decide(item_id=rid, decision="retire", ben_note="下架清理完成", residual_entries_cleaned=True)
        self.assertEqual(ret_ev.station_to, "END")

    def test_syschange_flow_full_lifecycle_kp_cap_blackout_and_launch_gate(self) -> None:
        # Branch: rule_text_only redirects to rules.R1
        r_txt = self.syschange.x1_open_and_extract_contracts(change_id="chg_txt", title="只改提示文案", rule_text_only=True)
        self.assertEqual(r_txt.station_to, "handoff:rules:R1")

        cid = "chg_001"
        self.assertEqual(
            self.syschange.x1_open_and_extract_contracts(change_id=cid, title="第二批底座", target_code_dir=PACKAGE_ROOT / "core").station_to,
            "X2",
        )
        # Negative X2: alert poka-yoke without explanation rejected
        with self.assertRaises(SysChangeError):
            self.syschange.x2_sandbox_build_check(
                change_id=cid,
                poka_yoke_reviews=[{"station": "D3", "level": "alert", "why_not_control": ""}],
                upcaster_version_safe=True,
            )
        self.assertEqual(
            self.syschange.x2_sandbox_build_check(
                change_id=cid,
                poka_yoke_reviews=[
                    {"station": "R3", "level": "control"},
                    {"station": "D3", "level": "alert", "why_not_control": "周级体检属观测型，无法事前阻断"},
                ],
                upcaster_version_safe=True,
            ).station_to,
            "X3",
        )

        # Negative X3: KP-level threshold PHYSICALLY REJECTED (v1.3 Revision Item 1)
        with self.assertRaises(SysChangeError) as cm:
            self.syschange.x3_verify_tests_replay_and_thresholds(
                change_id=cid,
                credential_tests_passed=True,
                threshold_checks=[{"name": "kp_weak_warn", "granularity": "kp", "historical_trigger_rate": 0.1}],
            )
        self.assertIn("KP", str(cm.exception))

        # Positive X3: subject & question_type granularity allowed
        self.assertEqual(
            self.syschange.x3_verify_tests_replay_and_thresholds(
                change_id=cid,
                credential_tests_passed=True,
                threshold_checks=[
                    {"name": "brake_valve", "granularity": "subject", "historical_trigger_rate": 0.15},
                    {"name": "reading_gate", "granularity": "question_type", "historical_trigger_rate": 0.25},
                ],
            ).station_to,
            "X4",
        )
        self.assertEqual(
            self.syschange.x4_reconcile_and_hygiene(
                change_id=cid, reconcile_passed=True, current_rule_count=18, code_dir=PACKAGE_ROOT
            ).station_to,
            "X5",
        )

        # Negative X5a: remote ahead rejected (anti-overwrite)
        with self.assertRaises(SysChangeError):
            self.syschange.x5_launch_gate_and_publish(
                change_id=cid, git_sha="abc123", remote_ahead_commits=1, backup_verified_sha="bkp1"
            )
        # Negative X5b: Mock-2 blackout window (2027-01-13) rejected
        with self.assertRaises(SysChangeError):
            self.syschange.x5_launch_gate_and_publish(
                change_id=cid, git_sha="abc123", is_major_cutover=True, cutover_date="2027-01-13", backup_verified_sha="bkp1"
            )
        # Negative X5c: Launch Gate rejects when capabilities were NEVER attempted
        with self.assertRaises(SysChangeError):
            self.syschange.x5_launch_gate_and_publish(
                change_id=cid, git_sha="abc123", backup_verified_sha="bkp1"
            )

        # Record attempts for all 15 declared capabilities (FSRS fit skipped_with_reason -> ALLOWED per v1.2/v1.3!)
        exp_cfg = json.loads((CONFIG_DIR / "expected_events.json").read_text(encoding="utf-8"))
        for item in exp_cfg["expected_events"]:
            if item["id"] == "exp_cond_fsrs_param_fit":
                self.syschange.record_capability_attempt(
                    capability_id=item["id"], outcome="skipped_with_reason", reason="样本158<400且现环境无torch/pandas"
                )
            else:
                self.syschange.record_capability_attempt(capability_id=item["id"], outcome="succeeded")

        x5_ev = self.syschange.x5_launch_gate_and_publish(
            change_id=cid, git_sha="abc123", is_major_cutover=True, cutover_date="2027-01-05", backup_verified_sha="bkp_sha_01"
        )
        self.assertEqual(x5_ev.station_to, "X6")

        # Test X6 first run pass AND event-compensated rollback rebuild
        x6_ev = self.syschange.x6_verify_first_run(change_id=cid, observed_event_id=x5_ev.event_id)
        self.assertEqual(x6_ev.station_to, "END")

        rb_ev, counts = self.syschange.x6_rollback_via_compensation(
            change_id=cid, rollback_git_sha="d33fa32", reason="演练事件补偿回退", projections_db=self.ctx.projections_db
        )
        self.assertEqual(rb_ev.event_type, "syschange.rolled_back")
        self.assertGreaterEqual(counts["proj_syschanges"], 1)

        # Sweep & station metrics integration check
        sweep_res = sweep_cards_and_handoffs(
            self.store,
            self.ctx.projections_db,
            now=datetime(2026, 12, 20, 21, 30, tzinfo=TZ_SHANGHAI),
        )
        self.assertIn("wip_metrics", sweep_res)
        self.assertIsInstance(compute_station_flow_metrics(self.ctx.projections_db), list)
        self.assertEqual(scan_repo_hygiene(PACKAGE_ROOT), [])


if __name__ == "__main__":
    unittest.main()
