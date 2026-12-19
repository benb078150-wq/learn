"""收尾跳 L4 修复测试（2026-12-18 二件 F2/F3 + 三件 backup-record-push）。

根因：2026-12-16/12-17 两晚收尾卡停 L2——L2 默图从未跑命令落账，
l4 末尾 try_advance 被拒后函数 abort，rebuild 与 manifest 全丢。
- F3：l4 先查卡当前过站，不在 L4 即拒收并指明缺 L2 默图和/或 L3 记格，
  绝不伪造过站；拒收前不写任何 L4 事件。
- F2：cmd_session_close_log 即使 l4 被拒，也要跑 rebuild_all 与
  v2_close_manifest，被拒的错误原样上抛（退出 1），不许吞成 0。
- 三件：ops backup-record-push 为一次真实远程推送落 backup.remote_pushed，
  event_id 固定、重跑幂等；backup_run.py 钩子成功记账、失败只 WARNING。

全部在沙箱临时库里跑（STUDY_ENV=sandbox + NEW_LEARN_DATA_DIR 临时目录），
不碰 staging/prod 真账。
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.clock import now_dt  # noqa: E402
from core.events import EventStore  # noqa: E402
from core.gate import GateRejectedError  # noqa: E402
from core.projections import rebuild_all  # noqa: E402
from flows.session_flow import SessionFlow, SessionFlowError  # noqa: E402
from scripts import ops  # noqa: E402

SESSION_ID = "s_test_l4fix_0001"
CLOSE_ARGS = ["session-close-log", "--id", SESSION_ID, "--subject", "测试收尾",
              "--summary", "L4 修复测试", "--metric-name", "test_done", "--metric-value", "1"]


def _run(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = ops.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _load_backup_run():
    path = Path.home() / "workspace" / "muse-backup" / "backup_run.py"
    spec = importlib.util.spec_from_file_location("backup_run_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestL4CloseFix(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ops_l4_fix_"))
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
        self.sf = SessionFlow(self.store)

    def tearDown(self) -> None:
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # -- 驱动辅助：经 ops 走真实站序 -------------------------------------
    def _open(self) -> None:
        rc, _, err = _run(["session-open", "--id", SESSION_ID, "--type", "evening",
                           "--protocol", str(self.protocol)])
        self.assertEqual(rc, 0, err)

    def _mindmap(self) -> None:
        rc, _, err = _run(["session-mindmap", "--id", SESSION_ID, "--minutes", "10"])
        self.assertEqual(rc, 0, err)

    def _grid(self) -> None:
        rc, _, err = _run(["session-grid", "--id", SESSION_ID, "--grid", "grid1", "--minutes", "20"])
        self.assertEqual(rc, 0, err)

    def _l4_event_types(self) -> set[str]:
        return {ev.event_type for ev in self.store.iter_events(include_synthetic=False)
                if ev.entity_id == SESSION_ID}

    # -- F3：卡在 L2 时拒收，指明缺 L2 默图与 L3 记格，且不写 L4 事件 ----
    def test_f3_rejects_at_l2_names_missing_mindmap_and_grid(self) -> None:
        self._open()  # 卡在 L2（只开场，未默图）
        with self.assertRaises(SessionFlowError) as cm:
            self.sf.l4_prefill_and_log_closing(session_id=SESSION_ID, subject="x", summary="y",
                                               metric_name="m", metric_value=1.0)
        msg = str(cm.exception)
        self.assertIn("L4 收尾拒收", msg)
        self.assertIn("L2", msg)
        self.assertIn("L2 默图", msg)
        self.assertIn("L3 记格", msg)
        self.assertIn("session-mindmap", msg)
        self.assertNotIn("session.logged", self._l4_event_types())
        self.assertNotIn("metric.logged", self._l4_event_types())
        self.assertNotIn("session.draft_prefilled", self._l4_event_types())

    # -- F3：卡在 L3 时拒收，只缺 L3 记格 ---------------------------------
    def test_f3_rejects_at_l3_names_missing_grid_only(self) -> None:
        self._open()
        self._mindmap()  # 卡在 L3（默图已落，未记格）
        with self.assertRaises(SessionFlowError) as cm:
            self.sf.l4_prefill_and_log_closing(session_id=SESSION_ID, subject="x", summary="y",
                                               metric_name="m", metric_value=1.0)
        msg = str(cm.exception)
        self.assertIn("L4 收尾拒收", msg)
        self.assertIn("L3", msg)
        self.assertIn("L3 记格", msg)
        self.assertNotIn("L2 默图", msg)

    # -- F3：卡无任何过站记录时拒收 ---------------------------------------
    def test_f3_rejects_with_no_station_record(self) -> None:
        with self.assertRaises(SessionFlowError) as cm:
            self.sf.l4_prefill_and_log_closing(session_id="s_never_opened", subject="x",
                                               summary="y", metric_name="m", metric_value=1.0)
        self.assertIn("无任何过站记录", str(cm.exception))

    # -- F3：正向路径——L2→L3→L4 后收尾成功 -------------------------------
    def test_f3_happy_path_after_mindmap_and_grid(self) -> None:
        self._open()
        self._mindmap()
        self._grid()
        res = self.sf.l4_prefill_and_log_closing(session_id=SESSION_ID, subject="x", summary="y",
                                                 metric_name="m", metric_value=1.0)
        self.assertEqual(res["next_station"], "L5")
        self.assertIn("session.logged", self._l4_event_types())

    # -- F3：已收尾的卡不可重复收尾 ---------------------------------------
    def test_f3_rejects_already_closed_card(self) -> None:
        self._open()
        self._mindmap()
        self._grid()
        self.sf.l4_prefill_and_log_closing(session_id=SESSION_ID, subject="x", summary="y",
                                           metric_name="m", metric_value=1.0)
        with self.assertRaises(SessionFlowError) as cm:
            self.sf.l4_prefill_and_log_closing(session_id=SESSION_ID, subject="x", summary="y",
                                               metric_name="m", metric_value=1.0)
        self.assertIn("已在 L5", str(cm.exception))

    # -- F2：ops 收尾卡在 L2——退出 1 且报错指明缺项，但 manifest 与 rebuild 仍跑
    def test_f2_close_log_at_l2_fails_loud_but_still_rebuilds_and_manifests(self) -> None:
        self._open()  # 卡在 L2
        rc, _, err = _run(CLOSE_ARGS)
        self.assertEqual(rc, 1)
        self.assertIn("L4 收尾拒收", err)
        self.assertIn("L2 默图", err)
        # manifest 跑了：vocab.manifest_closed 事件在账
        types = {ev.event_type for ev in self.store.iter_events(include_synthetic=False)}
        self.assertIn("vocab.manifest_closed", types)
        # rebuild 跑了：投影库已建且与活账一致（无脏投影、无崩）
        self.assertTrue(self.proj_db.exists())
        rebuild_all(self.events_db, self.proj_db)

    # -- F2：模拟旧故障——三件 L4 事件已落、末尾 try_advance 被拒时，
    #    close-log 仍要跑 rebuild（投影里出现该场次行）与 manifest，且退出 1
    def test_f2_late_advance_rejection_still_rebuilds_and_manifests(self) -> None:
        self._open()
        self._mindmap()
        self._grid()  # 卡在 L4

        def _fake_l4(self_flow, **kwargs):
            cur = now_dt()
            self_flow.store.append(
                flow_id="session", entity_id=SESSION_ID, card_id=self_flow._card_id(SESSION_ID),
                event_type="session.logged", station_from="L4", station_to="L4",
                actor="script", evidence_kind="verified", ts=cur.isoformat(),
                payload={"id": SESSION_ID, "subject": kwargs.get("subject", ""),
                         "summary": kwargs.get("summary", ""), "created_at": cur.isoformat()})
            self_flow.store.append(
                flow_id="session", entity_id=f"metric:{self_flow._next_metric_id()}",
                card_id=self_flow._card_id(SESSION_ID), event_type="metric.logged",
                station_from="L4", station_to="L4", actor="script", evidence_kind="verified",
                ts=cur.isoformat(),
                payload={"id": self_flow._next_metric_id(), "name": kwargs.get("metric_name", "m"),
                         "value": float(kwargs.get("metric_value", 1.0)),
                         "note": kwargs.get("summary", ""), "day": cur.date().isoformat(),
                         "created_at": cur.isoformat()})
            self_flow.store.append(
                flow_id="session", entity_id=SESSION_ID, card_id=self_flow._card_id(SESSION_ID),
                event_type="session.draft_prefilled", station_from="L4", station_to="L4",
                actor="script", evidence_kind="verified", ts=cur.isoformat(),
                payload={"session_id": SESSION_ID, "draft": {"day": cur.date().isoformat()}})
            raise GateRejectedError("模拟旧故障：站序错位，L4->L5 被拒")

        with mock.patch.object(SessionFlow, "l4_prefill_and_log_closing", _fake_l4):
            rc, _, err = _run(CLOSE_ARGS)
        self.assertEqual(rc, 1)
        self.assertIn("模拟旧故障", err)
        types = {ev.event_type for ev in self.store.iter_events(include_synthetic=False)}
        self.assertIn("vocab.manifest_closed", types)
        # rebuild 跑了：投影里已有该场次行（session.logged 投影所致）
        import sqlite3
        con = sqlite3.connect(self.proj_db)
        try:
            row = con.execute("SELECT id FROM proj_sessions WHERE id=?", (SESSION_ID,)).fetchone()
        finally:
            con.close()
        self.assertIsNotNone(row)

    # -- F2 正向：站序齐全时 close-log 退出 0 ----------------------------
    def test_f2_close_log_happy_path_exits_zero(self) -> None:
        self._open()
        self._mindmap()
        self._grid()
        rc, out, err = _run(CLOSE_ARGS)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["closed_log"], SESSION_ID)


class TestBackupRecordPush(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ops_backup_push_"))
        self.data_dir = self.tmp / "data"
        self.stubs_dir = self.tmp / "stubs"
        self.data_dir.mkdir(parents=True)
        self.stubs_dir.mkdir(parents=True)
        self.store = EventStore(self.data_dir / "events.db")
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

    def tearDown(self) -> None:
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _push_args(self, bid="backup-2026-12-18"):
        return ["backup-record-push", "--backup-id", bid, "--release", bid,
                "--release-url", f"https://github.com/benb078150-wq/muse-backup/releases/tag/{bid}",
                "--sha256", "a" * 64, "--size", "123456", "--parts", "2",
                "--ts", "2026-12-18T21:23:01+08:00"]

    def test_records_push_with_fixed_event_id_and_payload(self) -> None:
        rc, out, err = _run(self._push_args())
        self.assertEqual(rc, 0, err)
        body = json.loads(out)
        self.assertTrue(body["inserted"])
        self.assertEqual(body["event_id"], "evt_backup_backup-2026-12-18_remote_pushed")
        evs = [e for e in self.store.iter_events(include_synthetic=False)
               if e.event_type == "backup.remote_pushed"]
        self.assertEqual(len(evs), 1)
        ev = evs[0]
        self.assertEqual(ev.flow_id, "backup")
        self.assertEqual(ev.entity_id, "backup-2026-12-18")
        self.assertEqual(ev.card_id, "card_backup_backup-2026-12-18")
        self.assertEqual((ev.station_from, ev.station_to), ("B4", "B4"))
        self.assertEqual(ev.actor, "script")
        self.assertEqual(ev.evidence_kind, "verified")
        p = ev.payload
        self.assertEqual(p["backup_id"], "backup-2026-12-18")
        self.assertIs(p["backfilled"], False)
        self.assertEqual(p["source"], "backup_run.py")
        self.assertEqual(p["remotes"]["github"], "benb078150-wq/muse-backup")
        self.assertEqual(p["remotes"]["release"], "backup-2026-12-18")
        self.assertEqual(p["remotes"]["sha256"], "a" * 64)
        self.assertEqual(p["remotes"]["size_bytes"], 123456)
        self.assertEqual(p["remotes"]["parts"], 2)

    def test_rerun_is_idempotent(self) -> None:
        rc, out1, err = _run(self._push_args())
        self.assertEqual(rc, 0, err)
        rc, out2, err = _run(self._push_args())
        self.assertEqual(rc, 0, err)
        self.assertFalse(json.loads(out2)["inserted"])
        evs = [e for e in self.store.iter_events(include_synthetic=False)
               if e.event_type == "backup.remote_pushed"]
        self.assertEqual(len(evs), 1)

    def test_invalid_size_rejected(self) -> None:
        args = self._push_args()
        args[args.index("--size") + 1] = "0"
        rc, _, err = _run(args)
        self.assertEqual(rc, 1)
        self.assertIn("--size", err)

    # -- backup_run.py 钩子：成功调 ops 记账（STUDY_ENV=prod），失败只 WARNING
    def test_backup_run_hook_records_push_and_warns_on_failure(self) -> None:
        backup_run_path = Path.home() / "workspace" / "muse-backup" / "backup_run.py"
        if not backup_run_path.exists():
            self.skipTest(f"仓外脚本缺失：{backup_run_path}")
        mod = _load_backup_run()
        release = {"html_url": "https://github.com/benb078150-wq/muse-backup/releases/tag/backup-2026-12-18"}
        fake_ok = mock.Mock(returncode=0, stdout='{"recorded": "backup-2026-12-18"}', stderr="")
        with mock.patch.object(mod.subprocess, "run", return_value=fake_ok) as run_mock:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                mod.record_remote_push("2026-12-18", release, "b" * 64, 999, 3)
            self.assertEqual(err.getvalue(), "")
        cmd, kwargs = run_mock.call_args.args[0], run_mock.call_args.kwargs
        self.assertIn("backup-record-push", cmd)
        self.assertIn("backup-2026-12-18", cmd)
        self.assertEqual(kwargs["env"]["STUDY_ENV"], "prod")
        self.assertIn("--sha256", cmd)
        self.assertIn("b" * 64, cmd)

        fake_fail = mock.Mock(returncode=1, stdout="", stderr="boom")
        with mock.patch.object(mod.subprocess, "run", return_value=fake_fail):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                mod.record_remote_push("2026-12-18", release, "b" * 64, 999, 3)  # 不抛
            self.assertIn("WARNING", err.getvalue())
            self.assertIn("backup-record-push", err.getvalue())


class TestEveningSessionSkillCarriesFix(unittest.TestCase):
    """F1 回归 guard：晚间场技能默图/收尾两节必须留有新指令原文。"""

    def test_skill_text_has_mindmap_command_and_close_precheck(self) -> None:
        skill = Path.home() / "workspace" / "custom-skills" / "evening-session" / "SKILL.md"
        if not skill.exists():
            self.skipTest(f"仓外技能文件缺失：{skill}")
        text = skill.read_text(encoding="utf-8")
        self.assertIn("session-mindmap --id", text)
        self.assertIn("session.mindmap_checked", text)
        self.assertIn("卡在 L2", text)


if __name__ == "__main__":
    unittest.main()
