"""Batch 1 (Disease 3) tests: all 5 core/evaluators.py self-evaluators & ops.py watch-audit ok=False."""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.clock import TZ_SHANGHAI
from core.evaluators import (
    compute_calendar_and_prompt_count,
    compute_condition_states,
    compute_duty_readings,
    compute_silence_inputs,
    compute_w1_inputs,
)
from core.events import EventStore
from core.projections import rebuild_all
from core.runtime import CONFIG_DIR
from scripts import ops


class TestEvaluatorsAndOpsWiring(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_fix_b1_"))
        self.data_dir = self.tmp / "data"
        self.stubs_dir = self.tmp / "stubs"
        self.events_db = self.data_dir / "events.db"
        self.proj_db = self.data_dir / "projections.db"
        self.store = EventStore(self.events_db)
        self.now = datetime(2026, 12, 10, 20, 0, tzinfo=TZ_SHANGHAI)
        self.day = "2026-12-10"
        self._orig_env = {
            k: os.environ.get(k)
            for k in ("STUDY_ENV", "NEW_LEARN_DATA_DIR", "NEW_LEARN_STUBS_DIR", "NEW_LEARN_EVENTS_DB", "NEW_LEARN_PROJ_DB")
        }
        os.environ["STUDY_ENV"] = "sandbox"
        os.environ["NEW_LEARN_DATA_DIR"] = str(self.data_dir)
        os.environ["NEW_LEARN_STUBS_DIR"] = str(self.stubs_dir)
        os.environ.pop("NEW_LEARN_EVENTS_DB", None)
        os.environ.pop("NEW_LEARN_PROJ_DB", None)

    def tearDown(self) -> None:
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_evaluator_1_compute_condition_states(self) -> None:
        # Empty ledger -> normal day (vocab expected), no due recheck, monthly due (0 metrics), fsrs fit False
        c0 = compute_condition_states(self.events_db, self.proj_db, now=self.now)
        self.assertTrue(c0["exp_cond_vocab_graded"])
        self.assertFalse(c0["exp_cond_kp_review_sparse"])
        self.assertTrue(c0["exp_cond_monthly_two_metrics"])
        self.assertFalse(c0["exp_cond_fsrs_param_fit"])

        # Add due rechecking stuck + recent cold_test & full_essay (<28d) + planned pause stage
        self.store.append(
            flow_id="stuck", entity_id="stk_due", card_id="card_stk_due", event_type="stuck.upserted",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"id": "stk_due", "kp_id": None, "subject": "math", "title": "极限", "status": "rechecking",
                     "created_at": "2026-12-07T20:00:00+08:00", "recheck_at": "2026-12-10"},
        )
        self.store.append(
            flow_id="session", entity_id="m_cold", card_id="card_m1", event_type="metric.logged",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"id": 1, "name": "word_cold_test", "value": 0.9, "day": "2026-12-05", "created_at": "2026-12-05T20:00:00+08:00"},
        )
        self.store.append(
            flow_id="session", entity_id="m_essay", card_id="card_m2", event_type="metric.logged",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"id": 2, "name": "full_essay_timed", "value": 24.0, "day": "2026-12-06", "created_at": "2026-12-06T20:00:00+08:00"},
        )
        self.store.append(
            flow_id="weekly", entity_id="pause_1", card_id="card_p1", event_type="weekly.stage_switched",
            actor="ben", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"stage": "planned_pause", "start_day": "2026-12-10", "end_day": "2026-12-10"},
        )
        rebuild_all(self.events_db, self.proj_db)

        c1 = compute_condition_states(self.events_db, self.proj_db, now=self.now)
        self.assertFalse(c1["exp_cond_vocab_graded"])       # paused today!
        self.assertTrue(c1["exp_cond_kp_review_sparse"])    # due rechecking stuck!
        self.assertFalse(c1["exp_cond_monthly_two_metrics"]) # both done within 28d!
        self.assertFalse(c1["exp_cond_fsrs_param_fit"])     # <400 samples!

    def test_evaluator_2_compute_duty_readings(self) -> None:
        self.store.append(
            flow_id="kp", entity_id="kp_m1", card_id="card_kp_m1", event_type="kp.upserted",
            actor="gate", evidence_kind="verified", ts=(self.now - timedelta(days=1)).isoformat(),
            payload={"kp_id": "kp_m1", "title": "极限", "subject": "math", "status": "已掌握",
                     "created_at": "2026-12-01", "updated_at": "2026-12-09"},
        )
        self.store.append(
            flow_id="kp", entity_id="kp_m1", card_id="card_kp_m1", event_type="kp.review_state_upserted",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"kp_id": "kp_m1", "last_reviewed_at": self.now.isoformat(), "fsrs_card": "{}"},
        )
        self.store.append(
            flow_id="vocab", entity_id="word:warm", card_id="card_v_warm", event_type="vocab.word_upserted",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"word": "warm", "tier": 1, "meaning": "温暖", "hook": "", "example": ""},
        )
        self.store.append(
            flow_id="vocab", entity_id="word:warm:fwd", card_id="card_v_warm", event_type="vocab.graded",
            actor="ben", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"id": 1, "word": "warm", "direction": "fwd", "review_time": int(self.now.timestamp() * 1000),
                     "review_rating": 1, "due_after": self.day},
        )
        self.store.append(
            flow_id="materials", entity_id="mat_1", card_id="card_mat_1", event_type="material.registered",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"material_id": "mat_1", "path": "/a.md", "role": "active_binding", "complete": True, "sha256": "a" * 64},
        )
        self.store.append(
            flow_id="materials", entity_id="mat_1", card_id="card_mat_1", event_type="material.used",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"material_id": "mat_1", "session_id": "s1"},
        )
        rebuild_all(self.events_db, self.proj_db)

        readings = compute_duty_readings(self.events_db, self.proj_db, now=self.now)
        by_id = {r["id"]: r for r in readings}
        self.assertEqual(len(readings), 9)
        self.assertEqual(by_id["kp_mastered_count"]["value"], 1.0)
        self.assertEqual(by_id["kp_fsrs_fed_cards"]["value"], 1.0)
        self.assertEqual(by_id["vocab_fsrs_same_day_pull"]["value"], 1.0)
        self.assertEqual(by_id["weak_word_hook_example_rate"]["value"], 0.0)  # warm missing hook/example
        self.assertEqual(by_id["active_materials_14d_usage_rate"]["value"], 1.0)

    def test_evaluator_3_compute_silence_inputs(self) -> None:
        t_old = self.now - timedelta(days=4)
        self.store.append(
            flow_id="vocab", entity_id="word:a:fwd", card_id="card_a", event_type="vocab.graded",
            actor="ben", evidence_kind="verified", ts=t_old.isoformat(),
            payload={"id": 1, "word": "a", "direction": "fwd", "review_time": int(t_old.timestamp() * 1000), "review_rating": 3},
        )
        self.store.append(
            flow_id="watch", entity_id="sil_prev", card_id="card_sil", event_type="watch.silence_state_updated",
            actor="clock", evidence_kind="verified", ts=(self.now - timedelta(days=1)).isoformat(),
            payload={"prev_state": "silent_48h_asked", "next_state": "power_save"},
        )
        rebuild_all(self.events_db, self.proj_db)

        inp = compute_silence_inputs(self.events_db, self.proj_db, now=self.now)
        self.assertEqual(inp["prev_state"], "power_save")
        self.assertFalse(inp["is_planned_pause_or_rest"])
        self.assertEqual(inp["days_without_ben_input"], 4)

        # Mock-2 date automatically recognized as planned pause
        inp_m2 = compute_silence_inputs(self.events_db, self.proj_db, now=datetime(2027, 1, 13, 20, 0, tzinfo=TZ_SHANGHAI))
        self.assertTrue(inp_m2["is_planned_pause_or_rest"])

    def test_evaluator_4_compute_calendar_and_prompt_count(self) -> None:
        blocks = [{"kind": "class", "label": "英语", "start": "2026-12-10T08:00:00+08:00", "end": "2026-12-10T10:00:00+08:00"}]
        self.store.append(
            flow_id="materials", entity_id="mat_cal", card_id="card_cal", event_type="material.calendar_updated",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"material_id": "mat_cal", "calendar_blocks": blocks},
        )
        self.store.append(
            flow_id="watch", entity_id="p1", card_id="card_p1", event_type="watch.prompt_queued",
            actor="clock", evidence_kind="system", ts=self.now.isoformat(),
            payload={"decision": "send_now"},
        )
        self.store.append(
            flow_id="watch", entity_id="p2", card_id="card_p2", event_type="watch.prompt_queued",
            actor="clock", evidence_kind="system", ts=self.now.isoformat(),
            payload={"decision": "defer_to_opening"},
        )
        res = compute_calendar_and_prompt_count(self.events_db, day=self.day)
        self.assertEqual(res["calendar_blocks"], blocks)
        self.assertEqual(res["prompts_sent_today"], 1)

    def test_evaluator_5_compute_w1_inputs(self) -> None:
        self.store.append(
            flow_id="kp", entity_id="kp_math1", card_id="card_km1", event_type="kp.upserted",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"kp_id": "kp_math1", "title": "导数", "subject": "math", "status": "练习中", "created_at": self.day, "updated_at": self.day},
        )
        self.store.append(
            flow_id="kp", entity_id="kp_math1", card_id="card_km1", event_type="kp.review_state_upserted",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"kp_id": "kp_math1", "next_due_at": "2026-12-12", "last_reviewed_at": self.now.isoformat(),
                     "fsrs_card": json.dumps({"stability": 3.0, "last_review": self.now.isoformat()})},
        )
        self.store.append(
            flow_id="vocab", entity_id="word:able", card_id="card_va", event_type="vocab.word_upserted",
            actor="script", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"word": "able", "tier": 1, "introduced": 1, "due": "2026-12-11", "meaning": "能够",
                     "fsrs_card": json.dumps({"stability": 4.0, "last_review": self.now.isoformat()})},
        )
        self.store.append(
            flow_id="vocab", entity_id="word:able:fwd", card_id="card_va", event_type="vocab.graded",
            actor="ben", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"id": 1, "word": "able", "direction": "fwd", "review_time": int(self.now.timestamp() * 1000), "review_rating": 3},
        )
        self.store.append(
            flow_id="vocab", entity_id="word:able:fwd", card_id="card_va", event_type="vocab.graded",
            actor="ben", evidence_kind="verified", ts=self.now.isoformat(),
            payload={"id": 2, "word": "able", "direction": "fwd", "review_time": int(self.now.timestamp() * 1000), "review_rating": 1},
        )
        rebuild_all(self.events_db, self.proj_db)

        w1 = compute_w1_inputs(self.proj_db, day=self.day, now=self.now)
        self.assertEqual(len(w1["subject_states"]), 4)
        self.assertIn("2026-12-11", w1["due_dates_14d"])
        self.assertIn("2026-12-12", w1["due_dates_14d"])
        self.assertEqual(w1["thermometer_stats"]["sample_count"], 2)
        self.assertEqual(w1["thermometer_stats"]["accuracy_7d"], 0.5)

    def test_ops_watch_audit_rerun_after_midflight_card_uses_new_card(self) -> None:
        """2026-12-15 晚：上一轮卡停在 D5（10:20 轮 d2 后中断），22:20 重跑
        d1 不许再被站序校验拒——卡有任何过站记录就换新 run_id、整轮走新卡。

        复现：先直接跑一轮 d1（预期事件缺席 → D1->D5，卡停 D5，不跑 d5），
        再把预期事件补齐、整轮重跑；旧口径复用 run_id 会在 d1 被拒。
        station.passed 不许绕过门卫直写，故 d1 必须真跑出来。
        """
        from core.runtime import get_runtime
        from flows.watch_flow import WatchFlow

        # 缺席一个预期事件，让 d1 真走到 D5。
        self.store.append(
            flow_id="sync", entity_id="sync_stale", card_id="card_sync_stale", event_type="sync.stamped",
            actor="script", evidence_kind="verified", ts="2026-12-09T00:00:00+08:00",
            payload={"status": "ok"},
        )
        rebuild_all(self.events_db, self.proj_db)
        today = ops.today_ymd()
        run_id = f"canary_{today}"
        ctx = get_runtime(self.data_dir)
        wf = WatchFlow(self.store, ctx)
        d1 = wf.d1_audit_and_probe(
            run_id=run_id, observed_cron_ids=[], first_7_days=True,
            condition_states=compute_condition_states(self.events_db, self.proj_db),
            run_synthetic_probe=True,
        )
        self.assertEqual(d1["next_station"], "D5")
        stamp = self.store.latest_card_station_passed("watch", f"card_watch_{run_id}")
        self.assertEqual((stamp.station_from, stamp.station_to), ("D1", "D5"))

        # 补齐全部预期事件，整轮重跑应走新卡、干净通过。
        exp_cfg = json.loads((CONFIG_DIR / "expected_events.json").read_text(encoding="utf-8"))
        seen_types: set[str] = set()
        for idx, item in enumerate(exp_cfg["expected_events"]):
            et = item["event_type"]
            if et in seen_types:
                continue
            seen_types.add(et)
            pl: dict = {"status": "ok"}
            if et == "vocab.graded":
                pl = {"id": idx + 1, "word": "seed", "direction": "fwd", "review_time": int(datetime.now(TZ_SHANGHAI).timestamp() * 1000), "review_rating": 3}
            elif et == "kp.review_logged":
                pl = {"id": idx + 1, "kp_id": "kp_1", "rating": 3, "result": "right", "hint_level": 0, "created_at": datetime.now(TZ_SHANGHAI).isoformat()}
            elif et == "metric.logged":
                pl = {"id": idx + 1, "name": "word_cold_test", "value": 0.9, "day": datetime.now(TZ_SHANGHAI).date().isoformat(), "created_at": datetime.now(TZ_SHANGHAI).isoformat()}
            self.store.append(
                flow_id=item["producer_flow"],
                entity_id=f"seed_{idx}",
                card_id=f"card_seed_{idx}",
                event_type=et,
                actor="script",
                evidence_kind="verified",
                payload=pl,
            )
        rebuild_all(self.events_db, self.proj_db)

        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = ops.main(["watch-audit"])
        self.assertEqual(rc, 0, f"卡在 D5 时重跑 watch-audit 不许被站序校验拒；stderr={err_buf.getvalue()}")
        payload = json.loads(out_buf.getvalue())
        self.assertTrue(payload["heartbeat_ok"])
        self.assertNotEqual(payload["run_id"], run_id, "重跑必须换新 run_id、整轮走新卡")
        self.assertTrue(payload["run_id"].startswith(run_id + "_"))

    def test_ops_watch_audit_missing_expected_event_triggers_fail_ping_and_exit_1(self) -> None:
        """Mandatory Batch 1 acceptance test: artificially missing expected event MUST send ok=False (POST /fail) & exit 1!"""
        # Seed only 1 business event + 1 STALE sync.stamped, so the sync expected event is genuinely missing:
        # 2026-12-10 sync cadence is twice-daily (period 12h, first-7d max age 16h), so a stamp from
        # 2026-12-09 00:00 is >16h old at any run time on/after 2026-12-10 and must fail deterministically
        # (absence alone is NOT missing inside the cold-start window).
        self.store.append(
            flow_id="vocab", entity_id="word:seed", card_id="card_seed", event_type="vocab.word_upserted",
            actor="script", evidence_kind="verified", payload={"word": "seed", "tier": 1, "meaning": "种子"},
        )
        self.store.append(
            flow_id="sync", entity_id="sync_stale", card_id="card_sync_stale", event_type="sync.stamped",
            actor="script", evidence_kind="verified", ts="2026-12-09T00:00:00+08:00",
            payload={"status": "ok"},
        )
        rebuild_all(self.events_db, self.proj_db)

        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = ops.main(["watch-audit"])

        self.assertEqual(rc, 1, "watch-audit MUST exit 1 when expected events are missing")
        self.assertIn("watch-audit", err_buf.getvalue())
        payload = json.loads(out_buf.getvalue())
        self.assertFalse(payload["heartbeat_ok"])
        self.assertEqual(payload["external_endpoint"], "POST /fail")
        self.assertGreater(len(payload["missing_expected"]), 0)

        # Verify sandbox Healthchecks stub actually received status=="fail" (ok=False), NOT ok=True!
        hc_lines = (self.stubs_dir / "healthchecks.jsonl").read_text(encoding="utf-8").strip().splitlines()
        last_hc = json.loads(hc_lines[-1])
        self.assertEqual(last_hc["status"], "fail")
        self.assertEqual(last_hc["endpoint"], "POST /fail")
        self.assertEqual(last_hc["external_check_count"], 1)

    def test_ops_watch_audit_all_present_sends_ok_and_unregistered_cron_sends_fail(self) -> None:
        # Seed EVERY expected event type with fresh timestamp so nothing is missing
        exp_cfg = json.loads((CONFIG_DIR / "expected_events.json").read_text(encoding="utf-8"))
        seen_types: set[str] = set()
        for idx, item in enumerate(exp_cfg["expected_events"]):
            et = item["event_type"]
            if et in seen_types:
                continue
            seen_types.add(et)
            pl: dict = {"status": "ok"}
            if et == "vocab.graded":
                pl = {"id": idx + 1, "word": "seed", "direction": "fwd", "review_time": int(datetime.now(TZ_SHANGHAI).timestamp() * 1000), "review_rating": 3}
            elif et == "kp.review_logged":
                pl = {"id": idx + 1, "kp_id": "kp_1", "rating": 3, "result": "right", "hint_level": 0, "created_at": datetime.now(TZ_SHANGHAI).isoformat()}
            elif et == "metric.logged":
                pl = {"id": idx + 1, "name": "word_cold_test", "value": 0.9, "day": datetime.now(TZ_SHANGHAI).date().isoformat(), "created_at": datetime.now(TZ_SHANGHAI).isoformat()}
            self.store.append(
                flow_id=item["producer_flow"],
                entity_id=f"seed_{idx}",
                card_id=f"card_seed_{idx}",
                event_type=et,
                actor="script",
                evidence_kind="verified",
                payload=pl,
            )
        rebuild_all(self.events_db, self.proj_db)

        out_buf, err_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc = ops.main(["watch-audit"])
        self.assertEqual(rc, 0, f"Expected exit 0 when all expected events fresh; stderr={err_buf.getvalue()}")
        payload = json.loads(out_buf.getvalue())
        self.assertTrue(payload["heartbeat_ok"])
        self.assertEqual(payload["external_endpoint"], "GET /")

        # Unregistered cron via --observed-crons-file MUST fail loudly & ping POST /fail
        cron_file = self.tmp / "host_crons.txt"
        cron_file.write_text("dashboard-sync\nrogue-unregistered-cron\n", encoding="utf-8")
        out2, err2 = io.StringIO(), io.StringIO()
        with redirect_stdout(out2), redirect_stderr(err2):
            rc2 = ops.main(["watch-audit", "--observed-crons-file", str(cron_file)])
        self.assertEqual(rc2, 1)
        self.assertIn("rogue-unregistered-cron", err2.getvalue())
        hc_lines = (self.stubs_dir / "healthchecks.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(json.loads(hc_lines[-1])["status"], "fail")

    def test_ops_new_subcommands_duty_silence_sweep_weekly_quota(self) -> None:
        self.store.append(
            flow_id="vocab", entity_id="word:test", card_id="card_vt", event_type="vocab.word_upserted",
            actor="script", evidence_kind="verified", payload={"word": "test", "tier": 1, "meaning": "测试"},
        )
        rebuild_all(self.events_db, self.proj_db)

        for cmd_argv in (
            ["watch-duty"],
            ["watch-silence"],
            ["watch-sweep"],
            ["weekly-quota", "--day", "2026-12-10"],
        ):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = ops.main(cmd_argv)
            self.assertEqual(rc, 0, f"ops {cmd_argv} failed: {err_buf.getvalue()}")
            data = json.loads(out_buf.getvalue())
            self.assertIsInstance(data, dict)


if __name__ == "__main__":
    unittest.main()
