"""Ops session-arrange-check 接线测试（2026-12-17 第③步）。

覆盖 scripts/ops.py 新增的 session-arrange-check：晚间场开场清单覆盖门禁，
对照实测数据逐项核对 13 项（协议第二节为唯一原文），缺项非零退出并列缺项。
全部在沙箱临时库里跑（STUDY_ENV=sandbox + NEW_LEARN_DATA_DIR 临时目录
+ STUDY_CLOCK=mock 冻结时间），不碰 staging/prod 真账。

种子数据（小规模）：
- 时钟 2026-12-08：卡点 stk_over（S3 深拆，recheck_at 2026-12-10，
  时钟拨到 12-17 后即复验逾期）、卡点 stk_open（open，未深拆）；
  KP kp_c1（computer）、kp_m1（math），12-08 激活、次日到期。
- 时钟 2026-12-09 20:00：owe 2026-12-09:session-close-check（48h TTL，
  时钟拨到 12-17 后已过期）。
- 时钟 2026-12-17 19:00：session-open 开 evening 场（L1 重读戳随开场落账）。

另有 test_full_prod_shape_replica_passes：按 2026-12-17 今晚实测数据
精确复刻——4 笔过期 owe、2 条复验逾期、60 条到期 KP（computer 22 /
chinese 16 / math 15 / english 7）、分部积分卡点 open——全覆盖排场单
必须退出 0。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.clock import TZ_SHANGHAI  # noqa: E402
from core.events import EventStore  # noqa: E402
from flows.kp_flow import KPFlow  # noqa: E402
from flows.session_flow import SessionFlow  # noqa: E402
from flows.stuck_flow import StuckFlow  # noqa: E402
from scripts import ops  # noqa: E402

DAY = "2026-12-17"
SESSION_ID = "s_test_20261217_0001"


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = ops.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _run_json(argv: list[str]) -> tuple[int, dict, str]:
    rc, out, err = _run(argv)
    return rc, json.loads(out), err


def _full_arrangement(*, items: list[dict], **overrides) -> dict:
    """全覆盖排场单骨架：调用方只改要测的那一项，其余全给齐。"""
    arr = {
        "day": DAY,
        "session_id": SESSION_ID,
        "reread_line": "已重读：两条腿协议·第二节",
        "brief": {
            "stuck_pool": ["stk_over", "stk_open"],
            "recheck_overdue": ["stk_over"],
            "block_deferral": ["kp_m1 顺延到 2026-12-18"],
            "weekly_quota_progress": ["计算机 30/60"],
            "learned_chapters": ["定积分比大小"],
        },
        "yesterday_deep_review": {"none": True, "reason": "昨日深拆走英语语法线 KP，未建卡点"},
        "today_school_report": {"reported": True, "summary": "高数二轮第 19 课后半、计算机第三章"},
        "spot_quiz": {"topic": "定积分比大小", "result": "answered"},
        "weekly_monthly_landing": {
            "weekly_quota_remaining": ["计算机 30 题"],
            "cold_test": {"status": "this_week", "note": "排周四"},
            "full_essay": {"status": "later", "note": "本月未排"},
        },
        "mindmap": {"done": True, "main_chapter": "定积分比大小", "old_chapter": "不定积分换元法"},
        "estimated_minutes": 150,
        "estimate_label": "估算｜不作排课依据",
        "items": items,
    }
    arr.update(overrides)
    return arr


class TestSessionArrangeCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ops_arrange_check_"))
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
        self.arr_path = self.tmp / "arrangement.json"

    def tearDown(self) -> None:
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- helpers
    def _set_mock_today(self, day: str, hour: int = 20) -> None:
        clock_file = self.tmp / "clock.json"
        clock_file.write_text(json.dumps({"now": f"{day}T{hour:02d}:00:00+08:00"}), encoding="utf-8")
        os.environ["STUDY_CLOCK"] = "mock"
        os.environ["STUDY_CLOCK_FILE"] = str(clock_file)

    def _seed_small(self) -> None:
        """小规模种子：1 条复验逾期 + 1 条 open 卡点 + 2 条到期 KP + 1 笔过期 owe。"""
        self._set_mock_today("2026-12-08")
        stuck = StuckFlow(self.store)
        stuck.s1_ingest(stuck_id="stk_over", subject="math", title="三角代换不记得了")
        stuck.s1_ingest(stuck_id="stk_open", subject="math", title="分部积分 v 漏积")
        stuck.s2_triage(stuck_id="stk_over")
        stuck.s3_complete_deep_dive(
            stuck_id="stk_over", variant_attempt_right=True, variant_hint_level=0,
            variant_verdict="换元后回代对", oral_retell_and_contrast_note="复述：三角代换三步",
            recheck_at="2026-12-10")
        kp = KPFlow(self.store)
        kp.k1_create_kp(kp_id="kp_c1", subject="computer", title="OSI七层顺序")
        kp.k1_create_kp(kp_id="kp_m1", subject="math", title="导数与驻点")
        kp.k2_pull_block_checklist(kp_id="kp_c1", items=["七层顺序"])
        kp.k2_pull_block_checklist(kp_id="kp_m1", items=["驻点判定"])
        kp.k3_activate_taught(kp_id="kp_c1")
        kp.k3_activate_taught(kp_id="kp_m1")
        SessionFlow(self.store).l5_record_owe(
            day="2026-12-09", check_name="session-close-check", reason="checker_bug",
            now=datetime(2026, 12, 9, 20, 0, tzinfo=TZ_SHANGHAI))

    def _open_session(self, *, mindmap: bool = False) -> None:
        self._set_mock_today(DAY, hour=19)
        rc, _, err = _run(["session-open", "--id", SESSION_ID, "--type", "evening",
                           "--protocol", str(self.protocol)])
        self.assertEqual(rc, 0, err)
        if mindmap:
            rc, _, err = _run(["session-mindmap", "--id", SESSION_ID, "--minutes", "10"])
            self.assertEqual(rc, 0, err)

    def _full_items(self) -> list[dict]:
        return [
            {"kind": "owe_expired", "ref": "2026-12-09:session-close-check"},
            {"kind": "stuck_recheck", "ref": "stk_over"},
            {"kind": "kp_due", "ref": "kp_c1", "subject": "computer"},
            {"kind": "kp_due", "ref": "kp_m1", "subject": "math"},
            {"kind": "stuck_deep_dive", "ref": "stk_open"},
        ]

    def _check(self, arr: dict) -> tuple[int, dict, str]:
        self.arr_path.write_text(json.dumps(arr, ensure_ascii=False), encoding="utf-8")
        return _run_json(["session-arrange-check", "--day", DAY,
                          "--session-id", SESSION_ID, "--arrangement", str(self.arr_path)])

    # ---------------------------------------------------------------- tests
    def test_full_coverage_passes(self) -> None:
        self._seed_small()
        self._open_session(mindmap=True)
        rc, out, _ = self._check(_full_arrangement(items=self._full_items()))
        self.assertEqual(rc, 0, json.dumps(out, ensure_ascii=False))
        self.assertTrue(out["passed"])
        self.assertEqual(out["gap_count"], 0)
        self.assertEqual(out["live"]["expired_owes"], ["2026-12-09:session-close-check"])
        self.assertEqual(out["live"]["recheck_overdue"], ["stk_over"])
        self.assertEqual(out["live"]["kp_due_by_subject"], {"computer": 1, "math": 1})

    def test_leak_replica_fails_with_every_gap(self) -> None:
        """复刻漏项：无重读/brief/开场验收汇报抽问/落点、无过期 owe、无复验逾期、
        无计算机 KP、分部积分 open 卡点声称复测、无估算标签、无默图。"""
        self._seed_small()
        self._open_session(mindmap=False)
        leak = {
            "day": DAY,
            "session_id": SESSION_ID,
            "estimated_minutes": 150,
            "items": [
                {"kind": "kp_due", "ref": "kp_m1", "subject": "math"},
                {"kind": "stuck_recheck", "ref": "stk_open"},
            ],
        }
        rc, out, _ = self._check(leak)
        self.assertEqual(rc, 1)
        self.assertFalse(out["passed"])
        by_item: dict[str, list[dict]] = {}
        for g in out["gaps"]:
            by_item.setdefault(g["item"], []).append(g)
        for item in ("#2 开场重读凭证", "#3 brief 跑通", "#4 过期 owe 置顶",
                     "#5 验收昨天深拆点", "#6 Ben 报今天讲了啥", "#7 抽问 1 个点",
                     "#8 查本周本月任务落点", "#9 复验逾期先清",
                     "#10 到期 KP 按科目进清单", "#11 默图", "#12 报完整清单＋预计时长",
                     "#13 卡点“声称复测”账实判定"):
            self.assertIn(item, by_item, f"漏项单须含 {item}，实得 {sorted(by_item)}")
        # #12 必须是口径违规（标签缺失），不是漏排
        self.assertEqual(by_item["#12 报完整清单＋预计时长"][0]["category"], "label_violation")
        # #13 必须是账实不符，且点名 open 卡点只能拆透
        g13 = by_item["#13 卡点“声称复测”账实判定"][0]
        self.assertEqual(g13["category"], "mismatch")
        self.assertIn("stk_open", g13["ids"])
        self.assertIn("拆透", g13["detail"])
        # #10 须列出计算机那条 KP 的 id
        g10 = by_item["#10 到期 KP 按科目进清单"][0]
        self.assertIn("kp_c1", g10["ids"])
        # #4 须列出过期 owe 的 key
        self.assertIn("2026-12-09:session-close-check", by_item["#4 过期 owe 置顶"][0]["ids"])
        # #9 须列出逾期复验卡点
        self.assertIn("stk_over", by_item["#9 复验逾期先清"][0]["ids"])
        # #1 开单已做，不许误拦
        self.assertNotIn("#1 开单", by_item)

    def test_empty_categories_do_not_block(self) -> None:
        """空类别不误拦：无 owe、无到期 KP、无在池卡点时，全覆盖单仍过。"""
        self._open_session(mindmap=True)
        arr = _full_arrangement(items=[], brief={
            "stuck_pool": [], "recheck_overdue": [], "block_deferral": [],
            "weekly_quota_progress": [], "learned_chapters": []})
        rc, out, _ = self._check(arr)
        self.assertEqual(rc, 0, json.dumps(out, ensure_ascii=False))
        self.assertTrue(out["passed"])

    def test_expired_owe_present_but_not_on_top(self) -> None:
        self._seed_small()
        self._open_session(mindmap=True)
        items = self._full_items()
        items = [items[1], items[0]] + items[2:]  # owe 不在首位
        rc, out, _ = self._check(_full_arrangement(items=items))
        self.assertEqual(rc, 1)
        cats = [g for g in out["gaps"] if g["item"] == "#4 过期 owe 置顶"]
        self.assertEqual(len(cats), 1)
        self.assertEqual(cats[0]["category"], "not_on_top")

    def test_open_stuck_claimed_recheck_is_mismatch(self) -> None:
        self._seed_small()
        self._open_session(mindmap=True)
        items = self._full_items()
        items[-1] = {"kind": "stuck_recheck", "ref": "stk_open"}  # open 卡点改称复测
        rc, out, _ = self._check(_full_arrangement(items=items))
        self.assertEqual(rc, 1)
        g13 = [g for g in out["gaps"] if g["item"] == "#13 卡点“声称复测”账实判定"]
        self.assertEqual(len(g13), 1)
        self.assertEqual(g13[0]["category"], "mismatch")
        self.assertIn("open", g13[0]["detail"])

    def test_missing_estimate_label_is_label_violation(self) -> None:
        self._seed_small()
        self._open_session(mindmap=True)
        arr = _full_arrangement(items=self._full_items())
        del arr["estimate_label"]
        rc, out, _ = self._check(arr)
        self.assertEqual(rc, 1)
        g12 = [g for g in out["gaps"] if g["item"] == "#12 报完整清单＋预计时长"]
        self.assertEqual(len(g12), 1)
        self.assertEqual(g12[0]["category"], "label_violation")

    def test_yesterday_deep_failed_must_be_first_deep_slot(self) -> None:
        self._seed_small()
        self._open_session(mindmap=True)
        arr = _full_arrangement(
            items=self._full_items(),
            yesterday_deep_review={"stuck_id": "stk_open", "passed": False})
        # 昨深拆没过的是 stk_open，但清单第一个深做名额被 stk_over 占了
        arr["items"] = arr["items"][:-1] + [
            {"kind": "stuck_deep_dive", "ref": "stk_over"},
            {"kind": "stuck_deep_dive", "ref": "stk_open"},
        ]
        rc, out, _ = self._check(arr)
        self.assertEqual(rc, 1)
        g5 = [g for g in out["gaps"] if g["item"] == "#5 验收昨天深拆点"]
        self.assertEqual(len(g5), 1)
        self.assertIn("stk_open", g5[0]["ids"])

    def test_spot_quiz_missed_without_stuck(self) -> None:
        self._seed_small()
        self._open_session(mindmap=True)
        arr = _full_arrangement(
            items=self._full_items(),
            spot_quiz={"topic": "定积分比大小", "result": "missed"})
        rc, out, _ = self._check(arr)
        self.assertEqual(rc, 1)
        g7 = [g for g in out["gaps"] if g["item"] == "#7 抽问 1 个点"]
        self.assertEqual(len(g7), 1)

    def test_mindmap_claimed_but_no_ledger_evidence(self) -> None:
        """自报默图已做、账上无 L2 事件也无当日默图格计时 → 账实不符。"""
        self._seed_small()
        self._open_session(mindmap=False)
        rc, out, _ = self._check(_full_arrangement(items=self._full_items()))
        self.assertEqual(rc, 1)
        g11 = [g for g in out["gaps"] if g["item"] == "#11 默图"]
        self.assertEqual(len(g11), 1)
        self.assertEqual(g11[0]["category"], "mismatch")

    def test_unknown_session_fails(self) -> None:
        self._seed_small()
        rc, out, _ = self._check(_full_arrangement(items=self._full_items()))
        self.assertEqual(rc, 1)
        g1 = [g for g in out["gaps"] if g["item"] == "#1 开单"]
        self.assertEqual(len(g1), 1)
        self.assertEqual(g1[0]["category"], "missing")

    def test_bad_arrangement_file_fails(self) -> None:
        self._seed_small()
        self._open_session(mindmap=True)
        rc, _, err = _run(["session-arrange-check", "--day", DAY,
                           "--session-id", SESSION_ID,
                           "--arrangement", str(self.tmp / "不存在.json")])
        self.assertEqual(rc, 1)
        self.assertIn("排场单读不到", err)
        self.arr_path.write_text("{不是 json", encoding="utf-8")
        rc, _, err = _run(["session-arrange-check", "--day", DAY,
                           "--session-id", SESSION_ID, "--arrangement", str(self.arr_path)])
        self.assertEqual(rc, 1)
        self.assertIn("不是合法 JSON", err)

    def test_full_prod_shape_replica_passes(self) -> None:
        """今晚实测数据精确复刻：4 笔过期 owe、2 条复验逾期、60 条到期 KP
        （computer 22 / chinese 16 / math 15 / english 7）、分部积分卡点 open
        按拆透排。全覆盖排场单必须退出 0。"""
        # -- 种子：时钟拨回 12-07/12-08 做深拆与 KP 激活，12-09 起分批记 owe --
        self._set_mock_today("2026-12-07")
        stuck = StuckFlow(self.store)
        stuck.s1_ingest(stuck_id="stk_18b617faa9", subject="math", title="三角代换不记得了")
        stuck.s2_triage(stuck_id="stk_18b617faa9")
        stuck.s3_complete_deep_dive(
            stuck_id="stk_18b617faa9", variant_attempt_right=True, variant_hint_level=0,
            variant_verdict="换元后回代对", oral_retell_and_contrast_note="复述三步",
            recheck_at="2026-12-10")
        stuck.s1_ingest(stuck_id="stk_3ab1f9d179", subject="computer", title="Win10 基本操作没听")
        stuck.s2_triage(stuck_id="stk_3ab1f9d179")
        stuck.s3_complete_deep_dive(
            stuck_id="stk_3ab1f9d179", variant_attempt_right=True, variant_hint_level=0,
            variant_verdict="操作步骤对", oral_retell_and_contrast_note="复述步骤",
            recheck_at="2026-12-09")
        self._set_mock_today("2026-12-08")
        stuck.s1_ingest(stuck_id="stk_20261208192051432338_0001", subject="math",
                        title="分部积分 v 漏积（x·lnx 型）")
        kp = KPFlow(self.store)
        subjects = (["computer"] * 22 + ["chinese"] * 16 + ["math"] * 15 + ["english"] * 7)
        kp_ids: dict[str, list[str]] = {}
        for i, subject in enumerate(subjects):
            kid = f"kp_replica_{i:02d}"
            kp.k1_create_kp(kp_id=kid, subject=subject, title=f"复刻KP-{subject}-{i}")
            kp.k2_pull_block_checklist(kp_id=kid, items=["子项一"])
            kp.k3_activate_taught(kp_id=kid)
            kp_ids.setdefault(subject, []).append(kid)
        session = SessionFlow(self.store)
        for day, check in (("2026-12-09", "activity_no_session_or_metric"),
                           ("2026-12-10", "vocab_relearn_pending")):
            session.l5_record_owe(day=day, check_name=check, reason="checker_bug",
                                  now=datetime(2026, 12, 9, 20, 0, tzinfo=TZ_SHANGHAI)
                                  if day == "2026-12-09" else
                                  datetime(2026, 12, 10, 20, 0, tzinfo=TZ_SHANGHAI))
        for day in ("2026-12-12", "2026-12-13"):
            session.l5_record_owe(day=day, check_name="session-close-check", reason="checker_bug",
                                  now=datetime(2026, 12, 12, 20, 0, tzinfo=TZ_SHANGHAI)
                                  if day == "2026-12-12" else
                                  datetime(2026, 12, 13, 20, 0, tzinfo=TZ_SHANGHAI))
        self._open_session(mindmap=True)
        items: list[dict] = [
            {"kind": "owe_expired", "ref": "2026-12-09:activity_no_session_or_metric"},
            {"kind": "owe_expired", "ref": "2026-12-10:vocab_relearn_pending"},
            {"kind": "owe_expired", "ref": "2026-12-12:session-close-check"},
            {"kind": "owe_expired", "ref": "2026-12-13:session-close-check"},
            {"kind": "stuck_recheck", "ref": "stk_18b617faa9"},
            {"kind": "stuck_recheck", "ref": "stk_3ab1f9d179"},
        ]
        for subject in ("computer", "chinese", "math", "english"):
            for kid in kp_ids[subject]:
                items.append({"kind": "kp_due", "ref": kid, "subject": subject})
        items.append({"kind": "stuck_deep_dive", "ref": "stk_20261208192051432338_0001"})
        arr = _full_arrangement(items=items, brief={
            "stuck_pool": ["stk_18b617faa9", "stk_3ab1f9d179", "stk_20261208192051432338_0001"],
            "recheck_overdue": ["stk_18b617faa9", "stk_3ab1f9d179"],
            "block_deferral": ["kp_replica_00 顺延到 2026-12-18"],
            "weekly_quota_progress": ["计算机 30/60"],
            "learned_chapters": ["定积分比大小"],
        })
        rc, out, _ = self._check(arr)
        self.assertEqual(rc, 0, json.dumps(out, ensure_ascii=False))
        self.assertTrue(out["passed"])
        self.assertEqual(out["live"]["kp_due_total"], 60)
        self.assertEqual(out["live"]["kp_due_by_subject"],
                         {"computer": 22, "chinese": 16, "math": 15, "english": 7})
        self.assertEqual(len(out["live"]["expired_owes"]), 4)
        self.assertEqual(len(out["live"]["recheck_overdue"]), 2)


if __name__ == "__main__":
    unittest.main()
