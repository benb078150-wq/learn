"""Small-fix regression tests (复扫报告 2026-12-10)：R4 拒绝路径 / R5 回归 gate /
D2 watch.swept 去重 / X5 真调远端检查 / X6 回滚 gate / sandbox 新 prod 目录拦截 /
component_registry 补漏。全部在 staging 沙箱临时库跑，不碰生产目录。"""
from __future__ import annotations

import inspect
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.clock import TZ_SHANGHAI
from core.events import EventStore
from core.gate import GateRejectedError
from core.handoff import ack_handoff
from core.projections import rebuild_all
from core.runtime import CONFIG_DIR, get_runtime
from core.sweeper import sweep_cards_and_handoffs
from flows.rules_flow import RulesFlow
from flows.syschange_flow import (
    SysChangeError,
    SysChangeFlow,
    check_remote_not_ahead,
)
from flows.watch_flow import WatchFlow


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


class TestSmallFixes20261210(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_smallfix_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self.rules = RulesFlow(self.store)
        self.syschange = SysChangeFlow(self.store, self.ctx)
        self.watch = WatchFlow(self.store, self.ctx)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _drive_rule_to_r4(self, pid: str):
        self.rules.r1_propose(proposal_id=pid, target_flow="session", reason="测试提案", cut_old_rule="旧规矩")
        self.rules.r2_quality_review(proposal_id=pid, syllabus_in_scope=True, conflict_check="pass", single_source_ok=True)
        self.rules.r3_compile_and_verify(proposal_id=pid, current_rule_count=18)

    def _passed_events(self, flow_id: str, entity_id: str):
        return [
            ev
            for ev in self.store.iter_events(include_synthetic=False, upcast=False)
            if ev.event_type == "station.passed" and ev.flow_id == flow_id and ev.entity_id == entity_id
        ]

    # --- 1. R4 拒绝路径：写 rule.rejected、不抛错、卡到 END -------------------------
    def test_r4_reject_path_gates_card_to_end(self) -> None:
        pid = "prop_reject_001"
        self._drive_rule_to_r4(pid)
        passed, ho = self.rules.r4_ben_decide(
            proposal_id=pid, approved=False, ben_note="Ben 否决：先不改", target_flow="session"
        )
        self.assertIsNone(ho)
        self.assertEqual(passed.event_type, "station.passed")
        self.assertEqual(passed.station_from, "R4")
        self.assertEqual(passed.station_to, "END")

        rejected = [
            ev
            for ev in self.store.iter_events(include_synthetic=False, upcast=False)
            if ev.event_type == "rule.rejected"
        ]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].entity_id, pid)

        # 卡状态真的到 END（投影回读）
        rebuild_all(self.ctx.events_db, self.ctx.projections_db)
        con = sqlite3.connect(f"file:{self.ctx.projections_db}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT current_station FROM proj_cards WHERE card_id = ?", (f"card_rule_{pid}",)
            ).fetchone()
        finally:
            con.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "END")

    def test_r4_approve_path_still_gates_to_r5(self) -> None:
        # 批准分支不受 R4 凭证改 optional 的影响：仍须 rule.published + Ben 确认
        pid = "prop_approve_001"
        self._drive_rule_to_r4(pid)
        passed, ho = self.rules.r4_ben_decide(
            proposal_id=pid, approved=True, ben_note="Ben 确认生效", target_flow="session",
            target_station="L1", section_hash="abc",
        )
        self.assertEqual(passed.station_to, "R5")
        self.assertIsNotNone(ho)

    # --- 1b. R5 回归记录 gate 到 handoff:weekly:W5 ---------------------------------
    def test_r5_regression_check_after_activation(self) -> None:
        # 激活后卡已在 END：终态重开规则（协调员第二条追加，2026-12-10 定方案 (a)）
        # 允许 R5 -> handoff:weekly:W5，回归记录 + 交接单 + gate 戳记三者齐全。
        pid = "prop_reg_001"
        self._drive_rule_to_r4(pid)
        _, ho = self.rules.r4_ben_decide(
            proposal_id=pid, approved=True, ben_note="Ben 确认生效", target_flow="session",
            target_station="L1", section_hash="abc",
        )
        hid = ho.payload["handoff_id"]
        live_ev, _ = self.store.append(
            flow_id="session", entity_id="ses_20261210", card_id="card_ses_20261210",
            event_type="session.draft_prefilled", actor="script",
            evidence_kind="verified", payload={"ok": True},
        )
        ack_handoff(self.store, handoff_id=hid, to_flow="session", to_station="L1")
        self.assertEqual(
            self.rules.r5_verify_activation(
                proposal_id=pid, handoff_id=hid, first_evidence_event_id=live_ev.event_id
            ).station_to,
            "END",
        )
        reg = self.rules.r5_record_regression_check(proposal_id=pid, consecutive_failures=2)
        self.assertEqual(reg.event_type, "rule.regressed")
        handoffs = [
            ev
            for ev in self.store.iter_events(include_synthetic=False, upcast=False)
            if ev.event_type == "handoff.created"
            and ev.payload.get("to_flow") == "weekly"
            and ev.payload.get("to_station") == "W5"
        ]
        self.assertEqual(len(handoffs), 1, "回归升级交接单必须发往 weekly.W5")
        stamps = self._passed_events("rules", pid)
        self.assertTrue(
            any(s.station_from == "R5" and s.station_to == "handoff:weekly:W5" for s in stamps),
            "终态重开规则 (a)：R5 激活到 END 后回归升级应有 R5 -> handoff:weekly:W5 戳记",
        )

    def test_r5_regression_check_before_activation_raises(self) -> None:
        # 终态重开规则 (a) 定夺后（gate 所有者，2026-12-10）：未激活的规矩没有
        # rule.activated + handoff.acked 两项硬凭证，R5 -> handoff:weekly:W5
        # 的 gate 必须拒收并出声——对从未生效的规矩记“回归”本身就是调用方错误，
        # 不许静默落账。旧名 test_..._does_not_raise 是条件式 gate 时期的待裁口径。
        pid = "prop_reg_002"
        self._drive_rule_to_r4(pid)
        self.rules.r4_ben_decide(
            proposal_id=pid, approved=True, ben_note="Ben 确认生效", target_flow="session",
            target_station="L1", section_hash="abc",
        )
        with self.assertRaises(GateRejectedError):
            self.rules.r5_record_regression_check(proposal_id=pid, consecutive_failures=2)

    # --- 2. D2 watch.swept 恰好 1 条 ------------------------------------------------
    def test_d2_writes_watch_swept_exactly_once(self) -> None:
        # 真实链路：先把 11 项无条件预期事件都喂成“刚出现过”，D1 无缺项才 gate 到 D2；
        # 再用同一 run_id 跑 D2（生产 watch-sweep 是另一 run_id，见汇报）。
        now = datetime(2026, 12, 10, 21, 30, tzinfo=TZ_SHANGHAI)
        exp_cfg = json.loads((CONFIG_DIR / "expected_events.json").read_text(encoding="utf-8"))
        for item in exp_cfg["expected_events"]:
            if item["category"] != "unconditional_periodic":
                continue
            self.store.append(
                flow_id="watch", entity_id=f"seed_{item['id']}", card_id="card_watch_seed",
                event_type=item["event_type"], actor="script",
                evidence_kind="verified", ts=now.isoformat(), payload={"seed": True},
            )
        sched_cfg = json.loads((CONFIG_DIR / "schedules.json").read_text(encoding="utf-8"))
        observed = [s["id"] for s in sched_cfg.get("schedules", []) if s.get("status") == "active"]
        run_id = "run_d2_once"
        d1 = self.watch.d1_audit_and_probe(
            run_id=run_id, observed_cron_ids=observed, first_7_days=False, now=now
        )
        self.assertEqual(d1["next_station"], "D2")
        self.watch.d2_sweep_wip_and_timeouts(run_id=run_id, now=now)
        swept = [
            ev
            for ev in self.store.iter_events(include_synthetic=False, upcast=False)
            if ev.event_type == "watch.swept"
        ]
        self.assertEqual(len(swept), 1)
        self.assertEqual(swept[0].payload.get("run_id"), run_id)

    def test_sweeper_helper_alone_writes_no_watch_swept(self) -> None:
        # 直接调 sweeper 也不应再写 watch.swept（写事件权在 flow 方法）
        self.store.append(
            flow_id="watch", entity_id="seed", card_id="card_watch_seed",
            event_type="watch.silence_state_updated", actor="clock",
            evidence_kind="verified", payload={"seed": True},
        )
        sweep_cards_and_handoffs(self.store, self.ctx.projections_db)
        swept = [
            ev
            for ev in self.store.iter_events(include_synthetic=False, upcast=False)
            if ev.event_type == "watch.swept"
        ]
        self.assertEqual(swept, [])

    # --- 3. X5 真调远端检查 + X6 回滚 gate -------------------------------------------
    def test_check_remote_not_ahead_default_branch_is_main(self) -> None:
        self.assertEqual(inspect.signature(check_remote_not_ahead).parameters["branch"].default, "main")
        self.assertEqual(
            inspect.signature(self.syschange.x5_launch_gate_and_publish).parameters["branch"].default, "main"
        )

    def _make_ahead_repo(self) -> tuple[Path, Path]:
        # 裸仓当远端（非裸仓带 checkout 的 main 会拒收 push）
        origin = self.tmp / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(origin)],
            check=True, capture_output=True, text=True,
        )
        work = self.tmp / "work"
        subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True, text=True)
        (work / "a.txt").write_text("a\n", encoding="utf-8")
        _git("add", ".", cwd=work)
        _git("commit", "-m", "init", cwd=work)
        _git("push", "-q", "origin", "main", cwd=work)
        other = self.tmp / "other"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True, capture_output=True, text=True)
        (other / "b.txt").write_text("b\n", encoding="utf-8")
        _git("add", ".", cwd=other)
        _git("commit", "-m", "ahead", cwd=other)
        _git("push", "-q", "origin", "main", cwd=other)
        _git("fetch", "-q", "origin", cwd=work)
        return origin, work

    def test_x5_real_remote_check_rejects_ahead_and_passes_when_synced(self) -> None:
        _, work = self._make_ahead_repo()
        ok, ahead, _ = check_remote_not_ahead(work, "origin", "main")
        self.assertFalse(ok)
        self.assertEqual(ahead, 1)

        # 远端领先 1 个提交：X5 真调函数拿数，必须拒推（不靠调用方喂数）
        self._drive_to_x5_ready("chg_remote_001")
        with self.assertRaises(SysChangeError) as cm:
            self.syschange.x5_launch_gate_and_publish(
                change_id="chg_remote_001", git_sha="abc123", repo_dir=work, backup_verified_sha="bkp1"
            )
        self.assertIn("领先 1 个提交", str(cm.exception))

        # 追平远端后：同一调用放行到上线闸
        _git("pull", "-q", "--ff-only", "origin", "main", cwd=work)
        ok2, ahead2, _ = check_remote_not_ahead(work, "origin", "main")
        self.assertTrue(ok2)
        self.assertEqual(ahead2, 0)
        x5_ev = self.syschange.x5_launch_gate_and_publish(
            change_id="chg_remote_001", git_sha="abc123", repo_dir=work, backup_verified_sha="bkp1"
        )
        self.assertEqual(x5_ev.station_to, "X6")

    def _drive_to_x5_ready(self, cid: str):
        # 走到 X5 门口（卡在 X5）：新 gate 下新卡只能从入口站 X1 进，
        # 直接调 x5 会被“无卡新建”拒绝，必须先走完 X1→X4。
        self.syschange.x1_open_and_extract_contracts(change_id=cid, title="测试改动", target_code_dir=PACKAGE_ROOT / "core")
        self.syschange.x2_sandbox_build_check(
            change_id=cid,
            poka_yoke_reviews=[{"station": "R3", "level": "control"}],
            upcaster_version_safe=True,
        )
        self.syschange.x3_verify_tests_replay_and_thresholds(
            change_id=cid, credential_tests_passed=True, threshold_checks=[]
        )
        self.syschange.x4_reconcile_and_hygiene(
            change_id=cid, reconcile_passed=True, current_rule_count=18, code_dir=PACKAGE_ROOT
        )
        exp_cfg = json.loads((CONFIG_DIR / "expected_events.json").read_text(encoding="utf-8"))
        for item in exp_cfg["expected_events"]:
            self.syschange.record_capability_attempt(capability_id=item["id"], outcome="succeeded")

    def _drive_syschange_to_x5(self, cid: str):
        self._drive_to_x5_ready(cid)
        x5_ev = self.syschange.x5_launch_gate_and_publish(
            change_id=cid, git_sha="abc123", backup_verified_sha="bkp_sha_01"
        )
        self.assertEqual(x5_ev.station_to, "X6")
        return x5_ev

    def test_x6_rollback_gates_back_to_x1(self) -> None:
        # 真实回滚路径：首跑核验还没发生、卡还在 X6，回滚必须 gate 回 X1。
        cid = "chg_rb_001"
        self._drive_syschange_to_x5(cid)
        rb_ev, counts = self.syschange.x6_rollback_via_compensation(
            change_id=cid, rollback_git_sha="d33fa32", reason="演练事件补偿回退",
            projections_db=self.ctx.projections_db,
        )
        self.assertEqual(rb_ev.event_type, "syschange.rolled_back")
        self.assertGreaterEqual(counts["proj_syschanges"], 1)
        stamps = self._passed_events("syschange", cid)
        self.assertTrue(
            any(s.station_from == "X6" and s.station_to == "X1" for s in stamps),
            "X6 回滚后应有一枚 station.passed X6 -> X1",
        )

    def test_x6_rollback_after_verification_still_records(self) -> None:
        # 先核验（卡到 END）再回滚：终态重开规则（协调员第二条追加，2026-12-10 定方案 (a)）
        # 允许 X6 -> X1（syschange.json 声明 reopen_from_end），回滚事件 + 投影重建 +
        # gate 戳记三者齐全。
        cid = "chg_rb_002"
        x5_ev = self._drive_syschange_to_x5(cid)
        x6_ev = self.syschange.x6_verify_first_run(change_id=cid, observed_event_id=x5_ev.event_id)
        self.assertEqual(x6_ev.station_to, "END")
        rb_ev, counts = self.syschange.x6_rollback_via_compensation(
            change_id=cid, rollback_git_sha="d33fa32", reason="核验后发现红灯再回滚",
            projections_db=self.ctx.projections_db,
        )
        self.assertEqual(rb_ev.event_type, "syschange.rolled_back")
        self.assertGreaterEqual(counts["proj_syschanges"], 1)
        stamps = self._passed_events("syschange", cid)
        self.assertTrue(
            any(s.station_from == "X6" and s.station_to == "X1" for s in stamps),
            "终态重开规则 (a)：X6 核验到 END 后回滚应有 X6 -> X1 戳记",
        )

    # --- 4. component_registry 补漏 ---------------------------------------------------
    def test_component_registry_covers_six_scripts(self) -> None:
        reg = json.loads((CONFIG_DIR / "component_registry.json").read_text(encoding="utf-8"))
        by_id = {c["id"]: c for c in reg["components"]}
        for sid in (
            "script.canary_next",
            "script.consistency_scan_next",
            "script.dashboard_export_next",
            "script.judge_gate_next",
            "script.ops",
            "script.verify_dashboard_next",
        ):
            self.assertIn(sid, by_id)
            self.assertIn(by_id[sid]["category"], reg["priority_order"])
            self.assertTrue(Path(PACKAGE_ROOT, by_id[sid]["path"].replace("new-learn/", "")).exists())
        self.assertEqual(len(reg["components"]), 55)
        self.assertEqual(len(by_id), 55, "组件 id 不得重复")

    # --- 5. sandbox 禁止指向新 prod 数据目录 -------------------------------------------
    def test_sandbox_refuses_new_prod_data_dir(self) -> None:
        prod_data = str(Path.home() / "workspace" / "learn-system-next" / "data")
        old_data = str(Path.home() / "workspace" / "learn-system" / "data")
        for target in (prod_data, old_data):
            proc = subprocess.run(
                [sys.executable, "-c", "from core.runtime import get_runtime; get_runtime(r'''%s''')" % target],
                cwd=str(PACKAGE_ROOT),
                env={**os.environ, "STUDY_ENV": "sandbox"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2, f"sandbox 指向 {target} 必须以 exit 2 拒绝，实得 {proc.returncode}: {proc.stderr}")
            self.assertIn("禁止指向活系统数据目录", proc.stderr)
        # staging 自带数据目录仍可进
        proc = subprocess.run(
            [sys.executable, "-c", "from core.runtime import get_runtime; get_runtime(r'''%s''')" % (self.tmp / "data")],
            cwd=str(PACKAGE_ROOT),
            env={**os.environ, "STUDY_ENV": "sandbox"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
