"""Ops 新增命令接线测试（2026-12-10，复扫报告第 8/4 条）。

覆盖 scripts/ops.py 本次新增的全部子命令：rules/materials/intake/syschange/
sync/stuck + V1/V6/K5/L2/L6/D6/W2-W6 + weekly-quota 默认考试日期。
全部在沙箱临时库里跑（STUDY_ENV=sandbox + NEW_LEARN_DATA_DIR 临时目录），
不碰 staging/prod 真账。

说明（诚实标注，非掩盖）：
- 个别命令的成功前置需要卡先到某站，而流里没有哪一步会把卡送到那站
  （如 V3 评分、M6 处置）：本文件对这类命令只断言拒收路径
  （非零退出 + stderr 原因），成功路径的 live 证据见接线记录
  2026-12-10 一节；待流侧修好前置后再把成功断言补回来。
- rules-verify 的 handoff.acked 前置由测试直接调 ack_handoff 补，
  因除 L1 开场外暂无 ops 签收入口（L1 路径另有单测覆盖）。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.events import EventStore  # noqa: E402
from core.handoff import ack_handoff  # noqa: E402
from core.projections import rebuild_all  # noqa: E402
from scripts import ops  # noqa: E402


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = ops.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _run_json(argv: list[str]) -> tuple[int, dict, str]:
    rc, out, err = _run(argv)
    return rc, json.loads(out), err


class TestOpsNewCommands(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ops_new_cmds_"))
        self.data_dir = self.tmp / "data"
        self.stubs_dir = self.tmp / "stubs"
        self.data_dir.mkdir(parents=True)
        self.stubs_dir.mkdir(parents=True)
        self.events_db = self.data_dir / "events.db"
        self.proj_db = self.data_dir / "projections.db"
        self.store = EventStore(self.events_db)
        self._orig_env = {
            k: os.environ.get(k)
            for k in ("STUDY_ENV", "NEW_LEARN_DATA_DIR", "NEW_LEARN_STUBS_DIR",
                      "NEW_LEARN_EVENTS_DB", "NEW_LEARN_PROJ_DB",
                      "STUDY_CLOCK", "STUDY_CLOCK_FILE")
        }
        os.environ["STUDY_ENV"] = "sandbox"
        os.environ["NEW_LEARN_DATA_DIR"] = str(self.data_dir)
        os.environ["NEW_LEARN_STUBS_DIR"] = str(self.stubs_dir)
        os.environ.pop("NEW_LEARN_EVENTS_DB", None)
        os.environ.pop("NEW_LEARN_PROJ_DB", None)
        self.protocol = self.tmp / "protocol.md"
        self.protocol.write_text("# ops 测试规矩\n", encoding="utf-8")

    def tearDown(self) -> None:
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- exam-date
    def test_weekly_quota_default_exam_date_is_2026_03_27(self) -> None:
        rc, out, _ = _run_json(["weekly-quota", "--day", "2026-12-10"])
        self.assertEqual(rc, 0)
        # 2027-03-27 - 2026-12-10 = 107 天（旧默认 2027-04-18 会是 129 天）
        self.assertEqual(out["result"]["remaining_days"], 107)

    # ---------------------------------------------------------------- rules
    def test_rules_chain_approve_verify_and_reject(self) -> None:
        rc, out, _ = _run_json(["rules-propose", "--proposal-id", "p1", "--target-flow", "session",
                                "--reason", "测试提案", "--cut-old-rule", "旧口径占位",
                                "--net-rule-delta", "-1"])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["rules-review", "--proposal-id", "p1", "--conflict-check", "pass"])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["rules-compile", "--proposal-id", "p1", "--current-rule-count", "18"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["rules-decide", "--proposal-id", "p1", "--approve",
                                "--ben-note", "同意", "--target-flow", "session",
                                "--target-station", "L1"])
        self.assertEqual(rc, 0)
        handoff_id = out["handoff_id"]
        self.assertTrue(handoff_id)
        # SEED：目标流签收（除 L1 外暂无 ops 签收入口，测试直接调 helper）
        ack_handoff(self.store, handoff_id=handoff_id, to_flow="session", to_station="L1")
        first_ev = next(e for e in self.store.iter_events(include_synthetic=False, upcast=False)
                        if e.event_type == "rule.published")
        rc, out, _ = _run_json(["rules-verify", "--proposal-id", "p1", "--handoff-id", handoff_id,
                                "--first-evidence-event-id", first_ev.event_id])
        self.assertEqual(rc, 0)
        self.assertEqual(out["activated"], "p1")
        # 回归探针：<2 次不记，>=2 次记 regressed
        rc, out, _ = _run_json(["rules-regression-check", "--proposal-id", "p1",
                                "--consecutive-failures", "1"])
        self.assertEqual(rc, 0)
        self.assertFalse(out["regressed"])
        rc, out, _ = _run_json(["rules-regression-check", "--proposal-id", "p1",
                                "--consecutive-failures", "2"])
        self.assertEqual(rc, 0)
        self.assertTrue(out["regressed"])
        # 拒绝路径（R4 拒收走 END；2026-12-10 上午止血已修 store.count() bug）
        _run(["rules-propose", "--proposal-id", "p2", "--target-flow", "session",
              "--reason", "测试拒绝", "--cut-old-rule", "旧口径占位", "--net-rule-delta", "-1"])
        _run(["rules-review", "--proposal-id", "p2", "--conflict-check", "pass"])
        _run(["rules-compile", "--proposal-id", "p2", "--current-rule-count", "18"])
        rc, out, _ = _run_json(["rules-decide", "--proposal-id", "p2", "--reject",
                                "--ben-note", "不要"])
        self.assertEqual(rc, 0)
        self.assertFalse(out["approved"])
        self.assertIsNone(out["handoff_id"])
        # 失败口径：违反只降不升 → 非零退出 + stderr 原因
        rc, _, err = _run(["rules-propose", "--proposal-id", "p3", "--target-flow", "session",
                           "--reason", "x", "--net-rule-delta", "1"])
        self.assertEqual(rc, 1)
        self.assertIn("只降不升", err)

    def test_rules_verify_via_session_open_ack(self) -> None:
        """L1 开场签收路径：session-open --pending-handoff-ids 能 ack 交接单。"""
        _run(["rules-propose", "--proposal-id", "p9", "--target-flow", "session",
              "--reason", "测试", "--cut-old-rule", "旧口径", "--net-rule-delta", "-1"])
        _run(["rules-review", "--proposal-id", "p9", "--conflict-check", "pass"])
        _run(["rules-compile", "--proposal-id", "p9", "--current-rule-count", "18"])
        _, out, _ = _run_json(["rules-decide", "--proposal-id", "p9", "--approve",
                               "--ben-note", "同意", "--target-flow", "session"])
        handoff_id = out["handoff_id"]
        rc, _, _ = _run(["session-open", "--id", "sess9", "--type", "vocab",
                         "--protocol", str(self.protocol),
                         "--pending-handoff-ids", handoff_id])
        self.assertEqual(rc, 0)
        acked = [e for e in self.store.iter_events(include_synthetic=False, upcast=False)
                 if e.event_type == "handoff.acked" and e.payload.get("handoff_id") == handoff_id]
        self.assertEqual(len(acked), 1)
        first_ev = next(e for e in self.store.iter_events(include_synthetic=False, upcast=False)
                        if e.event_type == "session.opened")
        rc, _, _ = _run(["rules-verify", "--proposal-id", "p9", "--handoff-id", handoff_id,
                         "--first-evidence-event-id", first_ev.event_id])
        self.assertEqual(rc, 0)

    # ---------------------------------------------------------------- materials
    def test_materials_chain_and_dispose(self) -> None:
        f = self.tmp / "mat.txt"
        f.write_text("ops 测试材料\n", encoding="utf-8")
        rc, out, _ = _run_json(["materials-register", "--material-id", "m1", "--file", str(f),
                                "--subject", "math"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["next_station"], "M2")
        rc, out, _ = _run_json(["materials-review", "--material-id", "m1",
                                "--role", "active_binding"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["next_station"], "M3")
        rc, out, _ = _run_json(["materials-bind-triggers", "--material-id", "m1",
                                "--triggers", '{"slot": "mindmap"}'])
        self.assertEqual(rc, 0)
        self.assertEqual(out["next_station"], "M4")
        rc, out, _ = _run_json(["materials-route", "--session-id", "s1", "--slot", "mindmap"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["count"], 1)
        rc, _, _ = _run(["materials-use", "--material-id", "m1", "--session-id", "s1",
                         "--episode-id", "ep1"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["materials-audit-dormant"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["count"], 0)  # 刚注册，未满 14 天
        rc, out, _ = _run(["materials-index"])
        self.assertEqual(rc, 0)
        self.assertIn("m1", out)
        # M6 处置在 staging 走不通成功路径：m6_audit 只写 dormant_flagged
        # 不 gate 到 M6，卡停在 M4，dispose 被 gate 拒（live staging 同样复现）。
        # 这里只验接线：参数进方法、gate 拒收时非零退出 + stderr 原因。
        # 成功路径待流侧修好“M6 审计 gate 到 M6”后再补（见接线记录）。
        rc, _, err = _run(["materials-dispose", "--material-id", "m1",
                           "--choice", "rebind"])
        self.assertEqual(rc, 1)
        self.assertIn("M6", err)
        # 非法 JSON → 非零退出
        rc, _, err = _run(["materials-bind-triggers", "--material-id", "m1",
                           "--triggers", "{not json"])
        self.assertEqual(rc, 1)
        self.assertIn("JSON", err)

    # ---------------------------------------------------------------- intake
    def test_intake_chain_and_pause(self) -> None:
        rc, _, _ = _run(["intake-register", "--item-id", "n1", "--name", "测试新件",
                         "--category", "运维", "--duty-checklist", "每日跑,失败报警"])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["intake-pilot", "--item-id", "n1", "--output-summary", "产出 1 条",
                         "--evidence-ref", "evt_x"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["intake-review", "--item-id", "n1", "--measured-outputs", "1",
                                "--maintenance-cost-note", "零维护",
                                "--recommendation", "graduate"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["intake-decide", "--item-id", "n1", "--decision", "graduate",
                                "--ben-note", "同意转正"])
        self.assertEqual(rc, 0)
        self.assertTrue(out["handoff_id"])
        # 止损暂停分支（第二件，不进 N3）
        _run(["intake-register", "--item-id", "n2", "--name", "暂停件",
              "--category", "提分", "--duty-checklist", "每日跑"])
        rc, _, _ = _run(["intake-pause", "--item-id", "n2", "--reason", "数据源断了"])
        self.assertEqual(rc, 0)

    # ---------------------------------------------------------------- stuck
    def test_stuck_chain_fail_loops_back(self) -> None:
        # 全程虚拟时钟（STUDY_CLOCK=mock）：s1 复验日 2026-12-13 在未来（未到期），
        # s2 复验日=建卡日+2 天（deep-dive 要求至少 2 天后），再拨钟到复验日到期复验。
        clock_file = self.tmp / "clock.json"
        clock_file.write_text(json.dumps({"now": "2026-12-10T20:00:00+08:00"}), encoding="utf-8")
        os.environ["STUDY_CLOCK"] = "mock"
        os.environ["STUDY_CLOCK_FILE"] = str(clock_file)
        rc, out, _ = _run_json(["stuck-open", "--stuck-id", "s1", "--subject", "math",
                                "--title", "测试卡点"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["stuck-triage", "--stuck-id", "s1"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["next_station"], "S3")
        rc, out, _ = _run_json(["stuck-deep-dive", "--stuck-id", "s1", "--variant-right", "1",
                                "--variant-hint-level", "0", "--variant-verdict", "做对",
                                "--retell-note", "复述通过", "--recheck-at", "2026-12-13"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["next_station"], "S4")
        rc, out, _ = _run_json(["stuck-recheck-due", "--stuck-id", "s1"])
        self.assertEqual(rc, 0)
        self.assertFalse(out["due_now"])  # 复验日在未来
        # s1 的复验日未到，卡滞留 S4，复验调不到 S5（当前站校验后这才是正确行为）。
        # 失败回 S3 的链用第二件 s2 测：复验日=建卡日+2 天，拨钟到复验日后到期放行。
        rc, out, _ = _run_json(["stuck-open", "--stuck-id", "s2", "--subject", "math",
                                "--title", "测试卡点2"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["stuck-triage", "--stuck-id", "s2"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["stuck-deep-dive", "--stuck-id", "s2", "--variant-right", "1",
                                "--variant-hint-level", "0", "--variant-verdict", "做对",
                                "--retell-note", "复述通过", "--recheck-at", "2026-12-12"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["next_station"], "S4")
        rc, out, _ = _run_json(["stuck-recheck-due", "--stuck-id", "s2"])
        self.assertEqual(rc, 0)
        self.assertFalse(out["due_now"])  # 复验日未到
        clock_file.write_text(json.dumps({"now": "2026-12-12T20:00:00+08:00"}), encoding="utf-8")
        rc, out, _ = _run_json(["stuck-recheck-due", "--stuck-id", "s2"])
        self.assertEqual(rc, 0)
        self.assertTrue(out["due_now"])
        self.assertEqual(out["next_station"], "S5")
        rc, out, _ = _run_json(["stuck-recheck", "--stuck-id", "s2", "--rating", "2"])
        self.assertEqual(rc, 0)
        self.assertFalse(out["passed"])
        self.assertEqual(out["next_station"], "S3")
        rc, out, _ = _run_json(["stuck-show", "--stuck-id", "s1"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "rechecking")  # s1 从未复验（复验日在未来），仍在 S4 静置
        rc, out, _ = _run_json(["stuck-show", "--stuck-id", "s2"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "open")  # s2 复验失败回 S3，重新打开
        rc, out, _ = _run_json(["stuck-list"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["count"], 2)

    # ---------------------------------------------------------------- weekly W2-W6
    def test_weekly_dispatch_midweek_legcheck_review_score(self) -> None:
        slots = json.dumps([{"due_at": "2026-12-12T20:00:00+08:00", "tasks": ["套题"]}])
        rc, out, _ = _run_json(["weekly-dispatch", "--week-id", "2026-W51",
                                "--session-slots", slots,
                                "--days-since-cold-test", "5",
                                "--days-since-full-essay", "5",
                                "--mastered-kp-count", "1"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["handoff_count"], 1)
        self.assertEqual(out["monthly_forced"], [])
        rc, out, _ = _run_json(["weekly-midweek", "--week-id", "2026-W51",
                                "--weekly-stuck-added", "4", "--vocab-due-rising-weeks", "0"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["anomalies"], [])
        metrics = json.dumps([{"name": "vocab_due",
                               "source_query": "SELECT COUNT(*) FROM proj_vocab",
                               "value": 10}])
        rc, _, _ = _run(["weekly-leg-check", "--week-id", "2026-W51",
                         "--metrics", metrics, "--biweekly-due"])
        self.assertEqual(rc, 0)
        # W5 须用同一周卡（review-id == week-id），否则新卡无站记录被 gate 拒
        adj = json.dumps([{"title": "测试调整", "target": "rules.R1"}])
        rc, out, _ = _run_json(["weekly-review", "--review-id", "2026-W51",
                                "--adjustments", adj])
        self.assertEqual(rc, 0)
        self.assertEqual(len(out["handoff_ids"]), 1)
        rc, out, _ = _run_json(["weekly-exam-score", "--exam-id", "mock1",
                                "--exam-name", "一模",
                                "--scores", '{"math": 76, "computer": 57}',
                                "--weak-question-types", "二重积分"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["total_score"], 133.0)
        self.assertFalse(out["auto_quota_mutated"])

    # ---------------------------------------------------------------- sync
    def test_sync_run_with_files(self) -> None:
        todo = self.tmp / "todo.md"
        todo.write_text("# 每日待办\n\n- 单词到期：3 个\n", encoding="utf-8")
        quota = self.tmp / "quota.md"
        quota.write_text("# 每周要做\n\n- 计算机套题：60 题\n", encoding="utf-8")
        rc, out, _ = _run_json(["sync-run", "--run-id", "sync_test001",
                                "--daily-todo-file", str(todo),
                                "--weekly-quota-file", str(quota)])
        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "ok")
        self.assertTrue(out["verified"])
        stamped = [e for e in self.store.iter_events(include_synthetic=False, upcast=False)
                   if e.event_type == "sync.stamped"]
        self.assertEqual(len(stamped), 1)
        self.assertEqual(stamped[0].payload["status"], "ok")
        # 两个文件须成对给
        rc, _, err = _run(["sync-run", "--daily-todo-file", str(todo)])
        self.assertEqual(rc, 1)
        self.assertIn("成对", err)

    # ---------------------------------------------------------------- vocab V1 / grade / V6
    def test_vocab_ingest_grade_and_nail_session(self) -> None:
        """V1 入库 -> V2 装配 -> V3 评分 -> V4 回炉 / V5 补强，全程走通。

        流侧修好后：V2 装配逐词 gate 送卡进 V3（per-direction 实体），
        评分不再被站序拒收；未装配的词评分仍被拒（rating 1/2 的目标站
        不是卡当前站）。V6 成功路径见 batch3 钉子户毕业段。
        """
        rc, out, _ = _run_json(["vocab-ingest", "--word", "seedword", "--tier", "7",
                                "--meaning", "种子词"])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["vocab-ingest", "--word", "seed2", "--tier", "2", "--meaning", "第二个词"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["vocab-today", "--lock"])
        self.assertEqual(rc, 0)
        self.assertIn("seedword", out["new_words"])
        self.assertIn("seed2", out["new_words"])
        # rating 1 -> V4 回炉
        rc, out, _ = _run_json(["vocab-grade", "--word", "seedword", "--rating", "1"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["info"]["next_station"], "V4")
        rc, _, _ = _run(["vocab-relearn", "--word", "seedword", "--rating", "3"])
        self.assertEqual(rc, 0)
        # rating 2 + 钩子缺失 -> V5 补强
        rc, out, _ = _run_json(["vocab-grade", "--word", "seed2", "--rating", "2"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["info"]["next_station"], "V5")
        rc, _, _ = _run(["vocab-enrich", "--word", "seed2",
                         "--hook", "钩子", "--example", "seed2 is a test word for today."])
        self.assertEqual(rc, 0)
        # 未装配的词：评分被拒（卡无 V3 站记录）
        rc, _, _ = _run(["vocab-ingest", "--word", "seed3", "--tier", "5", "--meaning", "第三个词"])
        self.assertEqual(rc, 0)
        rc, _, err = _run(["vocab-grade", "--word", "seed3", "--rating", "1"])
        self.assertEqual(rc, 1)
        self.assertIn("V3", err)
        rc, _, err = _run(["vocab-nail-session", "--word", "nosuchword",
                           "--root-breakdown", "x", "--confusable-contrast", "y"])
        self.assertEqual(rc, 1)
        self.assertIn("未知词", err)

    def test_vocab_today_lock_is_idempotent_per_day(self) -> None:
        """同一天重复 --lock 只锁一次：不重复落锁事件、不重复送卡进 V3。

        2026-12-10 门卫拦词根因：生产从未跑 --lock，卡无站记录、评分全被
        拒。修法是背词开场必带 --lock；同一天开两场时第二场须幂等跳过。
        """
        rc, _, _ = _run(["vocab-ingest", "--word", "lockword", "--tier", "7",
                         "--meaning", "锁词"])
        self.assertEqual(rc, 0)
        day = ops.today_ymd()
        rc, out, _ = _run_json(["vocab-today", "--lock"])
        self.assertEqual(rc, 0)
        self.assertIn("lockword", out["new_words"])

        def _locks() -> int:
            return sum(
                1 for ev in self.store.iter_entity_events(
                    "vocab", f"queue:{day}", include_synthetic=False, upcast=False)
                if ev.event_type == "vocab.queue_locked"
            )

        def _v2_to_v3_stamps() -> int:
            return sum(
                1 for ev in self.store.iter_entity_events(
                    "vocab", "word:lockword:fwd", include_synthetic=False, upcast=False)
                if ev.event_type == "station.passed"
                and ev.station_from == "V2" and ev.station_to == "V3"
            )

        self.assertEqual(_locks(), 1)
        self.assertEqual(_v2_to_v3_stamps(), 1)
        # 第二次 --lock：仍成功，但不重复装配
        rc, out, err = _run_json(["vocab-today", "--lock"])
        self.assertEqual(rc, 0)
        self.assertIn("lockword", out["new_words"])
        self.assertIn("已锁", err)
        self.assertEqual(_locks(), 1)
        self.assertEqual(_v2_to_v3_stamps(), 1)
        # 锁过之后评分放行
        rc, out, _ = _run_json(["vocab-grade", "--word", "lockword", "--rating", "3"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["info"]["next_station"], "V2")

    # ---------------------------------------------------------------- kp K5 / session L2 L6
    def test_kp_chain_to_blind_judge_and_session_l2_l6(self) -> None:
        rc, _, _ = _run(["kp-create", "--subject", "math", "--title", "测试 KP",
                         "--id", "kp_t1"])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["kp-checklist", "--kp", "kp_t1", "--items", "定义,会求"])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["kp-activate", "--kp", "kp_t1"])
        self.assertEqual(rc, 0)
        for q in ("题1", "题2"):
            rc, out, _ = _run_json(["kp-attempt", "--kp", "kp_t1", "--question", q,
                                    "--answer", "对", "--result", "right",
                                    "--verdict", "独立做对"])
            self.assertEqual(rc, 0)
        self.assertTrue(out["detail"]["advanced_to_k5"])
        rc, out, _ = _run_json(["kp-blind-judge", "--kp", "kp_t1",
                                "--judge-session-id", "judge1",
                                "--judge-input-payload", '{"attempt_summary": "全对"}'])
        self.assertEqual(rc, 0)
        self.assertEqual(out["outcome"], "passed")
        self.assertTrue(out["promoted"])
        # session：开场 → 默图 → 格子 → 收尾落账 → 收尾对账 → 摘要归档
        # 注意：只有 evening 场开场进 L2（其余类型直进 L3），默图须用 evening 场。
        rc, _, _ = _run(["session-open", "--id", "sess_t1", "--type", "evening",
                         "--protocol", str(self.protocol)])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["session-mindmap", "--id", "sess_t1", "--minutes", "5"])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["session-grid", "--id", "sess_t1", "--grid", "vocab",
                         "--minutes", "10"])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["session-close-log", "--id", "sess_t1", "--subject", "english",
                         "--summary", "测试场", "--metric-name", "vocab_graded",
                         "--metric-value", "2"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["session-close-check", "--id", "sess_t1"])
        self.assertEqual(rc, 0)
        self.assertTrue(out["passed"])
        rc, out, _ = _run_json(["session-archive-summary", "--id", "sess_t1"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(out["lines"]), 5)

    # ------------------------------------------------- 2026-12-15 晚间场修复
    def test_session_close_check_rest_opens_rest_session_first(self) -> None:
        """2026-12-15 晚：--rest 的卡是现拼的、从未开场，先开休息场再跑 L5。"""
        # 先落一条事件建库（close-check 开头 rebuild_all 要求库已存在）。
        self.store.append(
            flow_id="vocab", entity_id="word:seed", card_id="card_seed", event_type="vocab.word_upserted",
            actor="script", evidence_kind="verified", payload={"word": "seed", "tier": 1, "meaning": "种子"},
        )
        day = ops.today_ymd()
        rc, out, _ = _run_json(["session-close-check", "--rest", "--day", day,
                                "--protocol", str(self.protocol)])
        self.assertEqual(rc, 0)
        self.assertTrue(out["passed"])
        self.assertEqual(out["session_id"], f"rest_{day}")
        opened = [e for e in self.store.iter_events(include_synthetic=False, upcast=False)
                  if e.event_type == "session.opened" and e.payload.get("session_id") == f"rest_{day}"]
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0].payload.get("rest_or_power_save"), "rest")
        stamps = [e for e in self.store.iter_events(include_synthetic=False, upcast=False)
                  if e.event_type == "station.passed" and e.card_id == f"card_session_rest_{day}"]
        self.assertEqual([(s.station_from, s.station_to) for s in stamps], [("L1", "L5"), ("L5", "L6")])

    def test_session_close_check_never_opened_fails_clearly(self) -> None:
        """2026-12-15 晚：场次从未开场（卡无过站记录）时报清真相，不许拿门卫报错顶。"""
        self.store.append(
            flow_id="vocab", entity_id="word:seed", card_id="card_seed", event_type="vocab.word_upserted",
            actor="script", evidence_kind="verified", payload={"word": "seed", "tier": 1, "meaning": "种子"},
        )
        rc, out, err = _run(["session-close-check", "--id", "sess_never_opened"])
        self.assertNotEqual(rc, 0)
        self.assertIn("从未开场", out + err)
        self.assertNotIn("只能从入口站", out + err)

    # ---------------------------------------------------------------- syschange X1-X6
    def test_syschange_chain(self) -> None:
        code_dir = self.tmp / "code"
        code_dir.mkdir()
        (code_dir / "a.py").write_text("x = 1\n", encoding="utf-8")
        rc, _, _ = _run(["syschange-open", "--change-id", "c1", "--title", "测试改动",
                         "--target-code-dir", str(code_dir)])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["syschange-build", "--change-id", "c1",
                         "--poka-yoke-reviews", '[{"station": "X1", "level": "control"}]'])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["syschange-verify", "--change-id", "c1",
                         "--threshold-checks",
                         '[{"name": "t1", "granularity": "subject", "historical_trigger_rate": 0.1}]'])
        self.assertEqual(rc, 0)
        rc, _, _ = _run(["syschange-reconcile", "--change-id", "c1",
                         "--reconcile-passed", "1", "--current-rule-count", "18",
                         "--code-dir", str(code_dir)])
        self.assertEqual(rc, 0)
        exp = json.loads((PACKAGE_ROOT / "config" / "expected_events.json").read_text(encoding="utf-8"))
        for item in exp["expected_events"]:
            rc, _, _ = _run(["syschange-capability", "--capability-id", item["id"],
                             "--outcome", "succeeded"])
            self.assertEqual(rc, 0)
        backup_file = self.tmp / "backup.db"
        backup_file.write_bytes(b"fake backup")
        sha = hashlib.sha256(backup_file.read_bytes()).hexdigest()
        rc, out, _ = _run_json(["syschange-launch", "--change-id", "c1",
                                "--git-sha", "testsha", "--backup-verified-sha", sha])
        self.assertEqual(rc, 0)
        published = next(e for e in self.store.iter_events(include_synthetic=False, upcast=False)
                         if e.event_type == "syschange.published")
        rc, _, _ = _run(["syschange-first-run", "--change-id", "c1",
                         "--observed-event-id", published.event_id])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["syschange-rollback", "--change-id", "c1",
                                "--rollback-git-sha", "rollbacksha", "--reason", "演练回退"])
        self.assertEqual(rc, 0)
        self.assertIn("compensation_counts", out)

    # ---------------------------------------------------------------- watch D6
    def test_watch_drill_announced(self) -> None:
        rc, out, _ = _run_json(["watch-drill", "--drill-id", "d1",
                                "--fault-kind", "vocab_graded_missing",
                                "--steady-state-hypothesis", "一小时至少 1 条 vocab.graded",
                                "--announced"])
        self.assertEqual(rc, 0)
        self.assertTrue(out["alert_received"])
        self.assertEqual(out["business_pollution"], 0)

    # ------------------------------------------------- 2026-12-15 晚间场修复
    def test_session_open_without_id_generates_dated_id(self) -> None:
        """2026-12-15 晚：session-open 不传 --id 时按 s_YYYYMMDDHHMMSSffffff_0001 现拼。"""
        rc, out, _ = _run_json(["session-open", "--type", "vocab",
                                "--protocol", str(self.protocol)])
        self.assertEqual(rc, 0)
        sid = out["opened"]
        self.assertRegex(sid, r"^s_\d{20}_0001$")
        opened = [e for e in self.store.iter_events(include_synthetic=False, upcast=False)
                  if e.event_type == "session.opened"]
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0].payload["session_id"], sid)

    def test_brief_lists_expired_owes_separately(self) -> None:
        """2026-12-15 晚：B9——过期 owe 不许从 brief 里消失，另列 owes_expired。"""
        from datetime import timedelta

        from core.clock import now_dt
        from flows.session_flow import SessionFlow
        sf = SessionFlow(self.store)
        past = now_dt() - timedelta(hours=49)
        sf.l5_record_owe(day="2026-12-13", check_name="session-close-check",
                         reason="session_not_held", note="过期测试", now=past)
        rc, _, _ = _run(["session-owe", "--check", "vocab_relearn_pending",
                         "--reason", "ben_deferred", "--day", "2026-12-15"])
        self.assertEqual(rc, 0)
        rc, out, _ = _run_json(["brief"])
        self.assertEqual(rc, 0)
        expired_keys = [o["owe_key"] for o in out["owes_expired"]]
        self.assertIn("2026-12-13:session-close-check", expired_keys)
        active_keys = [o["owe_key"] for o in out["owes_active"]]
        self.assertNotIn("2026-12-13:session-close-check", active_keys)
        self.assertIn("2026-12-15:vocab_relearn_pending", active_keys)

    # ---------------------------------------------------------------- owe-clear（2026-12-18 销账新增）
    def test_session_owe_clear_removes_from_brief_active_and_expired(self) -> None:
        """record → clear：brief 的 active 与 expired 里都不再出现该笔；
        事件日志里 recorded 与 cleared 两条都保留。"""
        from datetime import timedelta

        from core.clock import now_dt
        from flows.session_flow import SessionFlow
        sf = SessionFlow(self.store)
        past = now_dt() - timedelta(hours=49)
        sf.l5_record_owe(day="2026-12-13", check_name="session-close-check",
                         reason="session_not_held", note="过期测试", now=past)
        rc, _, _ = _run(["session-owe", "--check", "vocab_relearn_pending",
                         "--reason", "ben_deferred", "--day", "2026-12-15"])
        self.assertEqual(rc, 0)
        rc, out, err = _run_json(["session-owe-clear", "--check", "session-close-check",
                                  "--reason", "ben_decision", "--day", "2026-12-13"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(out["owe_cleared"], "session-close-check")
        rc, out, _ = _run_json(["brief"])
        self.assertEqual(rc, 0)
        all_keys = [o["owe_key"] for o in out["owes_active"] + out["owes_expired"]]
        self.assertNotIn("2026-12-13:session-close-check", all_keys)
        # 另一笔活 owe 原样不动。
        self.assertIn("2026-12-15:vocab_relearn_pending",
                      [o["owe_key"] for o in out["owes_active"]])
        types = [e.event_type for e in self.store.iter_events(include_synthetic=False, upcast=False)
                 if e.event_type.startswith("owe.")]
        self.assertEqual(types, ["owe.recorded", "owe.recorded", "owe.cleared"])

    def test_session_owe_clear_missing_owe_fails_nonzero(self) -> None:
        rc, _, err = _run(["session-owe-clear", "--check", "no_such_check",
                           "--reason", "ben_decision", "--day", "2026-12-13"])
        self.assertNotEqual(rc, 0)
        self.assertIn("不存在", err)

    def test_session_owe_clear_twice_fails_nonzero(self) -> None:
        from flows.session_flow import SessionFlow
        SessionFlow(self.store).l5_record_owe(
            day="2026-12-13", check_name="session-close-check", reason="ben_deferred")
        rc, _, err = _run(["session-owe-clear", "--check", "session-close-check",
                           "--reason", "ben_decision", "--day", "2026-12-13"])
        self.assertEqual(rc, 0, err)
        rc, _, err = _run(["session-owe-clear", "--check", "session-close-check",
                           "--reason", "ben_decision", "--day", "2026-12-13"])
        self.assertNotEqual(rc, 0)
        self.assertIn("已销账", err)

    def test_session_owe_clear_bad_reason_fails_nonzero(self) -> None:
        from flows.session_flow import SessionFlow
        SessionFlow(self.store).l5_record_owe(
            day="2026-12-13", check_name="session-close-check", reason="ben_deferred")
        rc, _, err = _run(["session-owe-clear", "--check", "session-close-check",
                           "--reason", "made_up_reason", "--day", "2026-12-13"])
        self.assertNotEqual(rc, 0)
        self.assertIn("非法原因码", err)

    def test_session_owe_clear_frees_active_cap(self) -> None:
        """销账后活 owe 上限腾出来：已清的活 owe 不再占 2 条上限。"""
        from flows.session_flow import SessionFlow
        sf = SessionFlow(self.store)
        sf.l5_record_owe(day="2026-12-15", check_name="check_a", reason="checker_bug")
        sf.l5_record_owe(day="2026-12-15", check_name="check_b", reason="checker_bug")
        rc, _, err = _run(["session-owe-clear", "--check", "check_a",
                           "--reason", "completed", "--day", "2026-12-15"])
        self.assertEqual(rc, 0, err)
        rc, _, err = _run(["session-owe", "--check", "check_c",
                           "--reason", "checker_bug", "--day", "2026-12-15"])
        self.assertEqual(rc, 0, err)


if __name__ == "__main__":
    unittest.main()
