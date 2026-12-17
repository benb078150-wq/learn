"""Gate 当前站校验与 precheck 单测（复扫报告第 6 条前半）。

覆盖：
1. 无卡从非入口站进入被拒；无卡从入口站进入放行（单入口与多入口）。
2. 乱序调用被拒（卡在 R2，调用想从 R4 出发）。
3. 重复推进同一转移是幂等 no-op（卡已在 R2，再从 R1 -> R2 返回已有戳记、零新写）；
   重复到不同去向仍被拒。政策见协调员第三条追加（2026-12-10）。
4. END 后再推进被拒（终态），但两条例外放行：去 handoff:* 伪站、去 JSON 声明的
   reopen_from_end 重开站；重开仍验凭证。
5. precheck 不写事件（过站与自报证据均不写），且与 try_advance 同一输入同过同拒；
   同一转移重入时 precheck 标 idempotent_replay。
6. 伪站去向（handoff:*）不受影响：只校验 from。
7. 幂等重入仍验凭证与 predicate（尾巴断了就拒）；自环（V5->V5）每次都落戳，不走重入。
8. 当前站按卡推导（vocab 一卡跨 entity 也能看到 V2）。
9. weekly-quota 同日第二跑：W1->W2 重跑是幂等 no-op。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.clock import today_ymd
from core.events import EventStore
from core.gate import GateRejectedError, TransitionGate
from core.runtime import get_runtime


def _rule_proposed_payload(**over):
    p = {"target_flow": "vocab", "reason": "test", "session_style_only": False}
    p.update(over)
    return p


class TestGateCurrentStationCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_gate_station_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self.gate = TransitionGate(self.store)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _nev(self) -> int:
        return self.store.count_events() if self.store.db_path.exists() else 0

    def _walk_rules_to(self, entity_id: str, card_id: str, target: str) -> None:
        """把 rules 卡按顺序走到 target（R2/R3/R4），供乱序/重复/END 用例使用。"""
        if target in ("R2", "R3", "R4"):
            self.store.append(
                flow_id="rules", entity_id=entity_id, card_id=card_id,
                event_type="rule.proposed", actor="ben", evidence_kind="verified",
                payload=_rule_proposed_payload(),
            )
            self.gate.try_advance(
                flow_id="rules", entity_id=entity_id, card_id=card_id,
                from_station="R1", to_station="R2",
            )
        if target in ("R3", "R4"):
            self.store.append(
                flow_id="rules", entity_id=entity_id, card_id=card_id,
                event_type="rule.quality_reviewed", actor="script", evidence_kind="verified",
                payload={"syllabus_in_scope": True, "conflict_check": "pass",
                         "single_source_ok": True, "passed": True},
            )
            self.gate.try_advance(
                flow_id="rules", entity_id=entity_id, card_id=card_id,
                from_station="R2", to_station="R3",
            )
        if target == "R4":
            self.store.append(
                flow_id="rules", entity_id=entity_id, card_id=card_id,
                event_type="rule.compiled_and_verified", actor="script", evidence_kind="verified",
                payload={"rule_count": 5, "section_hash": "abc123"},
            )
            self.gate.try_advance(
                flow_id="rules", entity_id=entity_id, card_id=card_id,
                from_station="R3", to_station="R4",
            )

    def test_no_card_from_non_entry_station_rejected(self) -> None:
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.try_advance(
                flow_id="kp", entity_id="k_no_card", card_id="c_no_card",
                from_station="K4", to_station="K5",
            )
        self.assertIn("K4", str(cm.exception))
        self.assertIn("K1", str(cm.exception))

    def test_no_card_from_entry_station_allowed(self) -> None:
        self.store.append(
            flow_id="rules", entity_id="r_entry", card_id="c_entry",
            event_type="rule.proposed", actor="ben", evidence_kind="verified",
            payload=_rule_proposed_payload(),
        )
        rec = self.gate.try_advance(
            flow_id="rules", entity_id="r_entry", card_id="c_entry",
            from_station="R1", to_station="R2",
        )
        self.assertEqual(rec.station_to, "R2")

    def test_no_card_from_declared_multi_entry_station_allowed(self) -> None:
        # watch D4 在 entry_stations 内：新卡可直接从 D4 进入（生产 D4 每日独立开卡）。
        self.store.append(
            flow_id="watch", entity_id="sil_entry", card_id="card_watch_sil_entry",
            event_type="watch.silence_state_updated", actor="clock", evidence_kind="verified",
            payload={"run_id": "sil_entry", "prev_state": "normal",
                     "next_state": "normal", "silent_hours": 1.0},
        )
        rec = self.gate.try_advance(
            flow_id="watch", entity_id="sil_entry", card_id="card_watch_sil_entry",
            from_station="D4", to_station="D5",
        )
        self.assertEqual(rec.station_to, "D5")

    def test_out_of_order_advance_rejected(self) -> None:
        self._walk_rules_to("r_ooo", "c_ooo", "R2")
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.try_advance(
                flow_id="rules", entity_id="r_ooo", card_id="c_ooo",
                from_station="R4", to_station="R5",
            )
        self.assertIn("当前在 R2", str(cm.exception))
        self.assertIn("想从 R4 出发", str(cm.exception))

    def test_repeat_same_transition_is_idempotent_noop(self) -> None:
        # 政策（协调员第三条追加，2026-12-10）：同一转移重复调用是幂等 no-op——
        # 返回已有戳记、不写新事件；重复到不同去向仍被拒。
        self._walk_rules_to("r_rep", "c_rep", "R2")
        n1 = self._nev()
        orig_stamp = self.store.latest_card_station_passed("rules", "c_rep")
        self.assertIsNotNone(orig_stamp)
        rec = self.gate.try_advance(
            flow_id="rules", entity_id="r_rep", card_id="c_rep",
            from_station="R1", to_station="R2",
        )
        self.assertEqual(self._nev(), n1, "幂等重入必须零新写")
        # 返回的应是首跑那条戳记（同一 event_id）。
        self.assertEqual(rec.event_id, orig_stamp.event_id)
        self.assertEqual(rec.station_to, "R2")
        pc = self.gate.precheck(
            flow_id="rules", entity_id="r_rep", card_id="c_rep",
            from_station="R1", to_station="R2",
        )
        self.assertTrue(pc["allowed"])
        self.assertTrue(pc["idempotent_replay"])
        self.assertEqual(pc["existing_stamp_id"], rec.event_id)
        # 重复到不同去向仍被拒：卡在 R2，想从 R4 出发。
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.try_advance(
                flow_id="rules", entity_id="r_rep", card_id="c_rep",
                from_station="R4", to_station="R5",
            )
        self.assertIn("当前在 R2", str(cm.exception))

    def test_advance_after_end_rejected(self) -> None:
        self.store.append(
            flow_id="materials", entity_id="m_end", card_id="c_end",
            event_type="material.registered", actor="script", evidence_kind="verified",
            payload={"sha256": "x" * 64, "path": "/x"},
        )
        self.gate.try_advance(
            flow_id="materials", entity_id="m_end", card_id="c_end",
            from_station="M1", to_station="M2",
        )
        self.store.append(
            flow_id="materials", entity_id="m_end", card_id="c_end",
            event_type="material.quality_verified", actor="script", evidence_kind="verified",
            payload={"syllabus_checked": True, "complete": True, "role": "archive_source"},
        )
        self.gate.try_advance(
            flow_id="materials", entity_id="m_end", card_id="c_end",
            from_station="M2", to_station="END",
        )
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.try_advance(
                flow_id="materials", entity_id="m_end", card_id="c_end",
                from_station="M2", to_station="M3",
            )
        self.assertIn("已在 END", str(cm.exception))

    def test_pseudo_station_as_to_station_unaffected(self) -> None:
        # to_station 为伪站只校验 from：新卡从入口 W2 出发去 handoff:kp:K5 放行。
        self.store.append(
            flow_id="weekly", entity_id="w_hf", card_id="c_hf",
            event_type="weekly.tasks_dispatched", actor="clock", evidence_kind="verified",
            payload={"week_id": "w_hf", "session_slot_count": 1, "handoff_ids": ["h1"]},
        )
        rec = self.gate.try_advance(
            flow_id="weekly", entity_id="w_hf", card_id="c_hf",
            from_station="W2", to_station="handoff:kp:K5",
        )
        self.assertEqual(rec.station_to, "handoff:kp:K5")

    def test_precheck_writes_nothing_and_matches_try_advance(self) -> None:
        # 同一输入：precheck 与 try_advance 同拒（无卡非入口），且 precheck 不写事件。
        n0 = self._nev()
        with self.assertRaises(GateRejectedError):
            self.gate.precheck(
                flow_id="kp", entity_id="k_pc", card_id="c_pc",
                from_station="K4", to_station="K5",
            )
        self.assertEqual(self._nev(), n0)
        with self.assertRaises(GateRejectedError):
            self.gate.try_advance(
                flow_id="kp", entity_id="k_pc", card_id="c_pc",
                from_station="K4", to_station="K5",
            )
        self.assertEqual(self._nev(), n0)

        # 同一输入：precheck 与 try_advance 同过；precheck 不写过站与自报事件。
        self._walk_rules_to("r_pc", "c_pc", "R4")
        self.store.append(
            flow_id="rules", entity_id="r_pc", card_id="c_pc",
            event_type="rule.published", actor="script", evidence_kind="verified",
            payload={"rule_version": 2},
        )
        n1 = self._nev()
        pc = self.gate.precheck(
            flow_id="rules", entity_id="r_pc", card_id="c_pc",
            from_station="R4", to_station="R5",
            provided_self_reports={"ben_confirm_approval": {"note": "Ben approved diff"}},
        )
        self.assertTrue(pc["allowed"])
        self.assertEqual(pc["current_station"], "R4")
        self.assertEqual(pc["pending_self_reports"], ["ben_confirm_approval"])
        self.assertEqual(self._nev(), n1, "precheck 必须不写任何事件")
        rec = self.gate.try_advance(
            flow_id="rules", entity_id="r_pc", card_id="c_pc",
            from_station="R4", to_station="R5",
            provided_self_reports={"ben_confirm_approval": {"note": "Ben approved diff"}},
        )
        self.assertEqual(rec.station_to, "R5")
        self.assertEqual(self._nev(), n1 + 2, "try_advance 只写自报证据 + station.passed 各 1 条")

        # 卡已到 R5：同一推进 R4->R5 的 precheck 现在以幂等重入通过（不写事件），
        # 而不是被拒——政策见协调员第三条追加（2026-12-10）。
        n2 = self._nev()
        pc2 = self.gate.precheck(
            flow_id="rules", entity_id="r_pc", card_id="c_pc",
            from_station="R4", to_station="R5",
            provided_self_reports={"ben_confirm_approval": {"note": "Ben approved diff"}},
        )
        self.assertTrue(pc2["allowed"])
        self.assertTrue(pc2["idempotent_replay"])
        self.assertEqual(pc2["existing_stamp_id"], rec.event_id)
        self.assertEqual(self._nev(), n2, "幂等重入的 precheck 必须不写事件")
        # 但换一个去向仍被拒：卡在 R5，想从 R4 去 END。
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.precheck(
                flow_id="rules", entity_id="r_pc", card_id="c_pc",
                from_station="R4", to_station="END",
            )
        self.assertIn("当前在 R5", str(cm.exception))

    def _walk_rules_to_end(self, entity_id: str, card_id: str) -> None:
        """把 rules 卡按顺序走到 END（R5 激活后终态），供终态重开用例使用。"""
        self._walk_rules_to(entity_id, card_id, "R4")
        self.store.append(
            flow_id="rules", entity_id=entity_id, card_id=card_id,
            event_type="rule.published", actor="script", evidence_kind="verified",
            payload={"rule_version": 2},
        )
        self.gate.try_advance(
            flow_id="rules", entity_id=entity_id, card_id=card_id,
            from_station="R4", to_station="R5",
            provided_self_reports={"ben_confirm_approval": {"note": "Ben approved diff"}},
        )
        self.store.append(
            flow_id="rules", entity_id=entity_id, card_id=card_id,
            event_type="handoff.acked", actor="script", evidence_kind="verified",
            payload={"handoff_id": "h_r5"},
        )
        self.store.append(
            flow_id="rules", entity_id=entity_id, card_id=card_id,
            event_type="rule.activated", actor="script", evidence_kind="verified",
            payload={"first_evidence_event_id": "evt_first"},
        )
        self.gate.try_advance(
            flow_id="rules", entity_id=entity_id, card_id=card_id,
            from_station="R5", to_station="END",
        )

    def _walk_syschange_to_x6(self, entity_id: str, card_id: str) -> None:
        """把 syschange 卡按顺序走到 X6（终态站），供 X6 重开用例使用。"""
        steps = [
            ("X1", "X2", "syschange.contract_extracted", {"title": "change-1"}),
            ("X2", "X3", "syschange.sandbox_built",
             {"upcaster_version_safe": True, "total_stations": 69}),
            ("X3", "X4", "syschange.tests_passed",
             {"credential_tests_passed": True, "upcaster_replay_ok": True,
              "auto_heal_boundary_ok": True, "kp_level_thresholds": 0}),
            ("X4", "X5", "syschange.reconciled",
             {"reconcile_passed": True, "rule_count": 5, "hygiene_violations": 0}),
            ("X5", "X6", "syschange.published",
             {"git_sha": "abc", "backup_verified_sha": "def", "capabilities_verified": 1}),
        ]
        for frm, to, et, payload in steps:
            self.store.append(
                flow_id="syschange", entity_id=entity_id, card_id=card_id,
                event_type=et, actor="script", evidence_kind="verified", payload=payload,
            )
            self.gate.try_advance(
                flow_id="syschange", entity_id=entity_id, card_id=card_id,
                from_station=frm, to_station=to,
            )

    def test_terminal_reopen_to_handoff_allowed(self) -> None:
        # R5 激活到 END 后，去 handoff:weekly:W5（跨流路由）放行。
        self._walk_rules_to_end("r_end_hf", "c_end_hf")
        rec = self.gate.try_advance(
            flow_id="rules", entity_id="r_end_hf", card_id="c_end_hf",
            from_station="R5", to_station="handoff:weekly:W5",
        )
        self.assertEqual(rec.station_to, "handoff:weekly:W5")
        # 伪站卡再推进被拒：卡在伪站，不是入口、不是当前站。
        with self.assertRaises(GateRejectedError):
            self.gate.try_advance(
                flow_id="rules", entity_id="r_end_hf", card_id="c_end_hf",
                from_station="R5", to_station="END",
            )

    def test_terminal_reopen_to_declared_station_allowed(self) -> None:
        # X6 首跑到 END 后，写回滚凭证再 X6->X1（JSON 声明 reopen_from_end）放行。
        self._walk_syschange_to_x6("x_end", "c_x_end")
        self.store.append(
            flow_id="syschange", entity_id="x_end", card_id="c_x_end",
            event_type="syschange.first_run_verified", actor="script",
            evidence_kind="verified", payload={"observed_event_id": "evt_first_run"},
        )
        self.gate.try_advance(
            flow_id="syschange", entity_id="x_end", card_id="c_x_end",
            from_station="X6", to_station="END",
        )
        self.store.append(
            flow_id="syschange", entity_id="x_end", card_id="c_x_end",
            event_type="syschange.rolled_back", actor="script",
            evidence_kind="verified", payload={"rollback_git_sha": "deadbeef"},
        )
        rec = self.gate.try_advance(
            flow_id="syschange", entity_id="x_end", card_id="c_x_end",
            from_station="X6", to_station="X1",
        )
        self.assertEqual(rec.station_to, "X1")

    def test_terminal_reopen_still_checks_evidence(self) -> None:
        # 重开仍验凭证：卡经 R4 否决分支到 END（从未到过 R5），R5->handoff 时
        # R5 的双硬凭证（handoff.acked + rule.activated）缺失，应被拒。
        self._walk_rules_to("r_end3", "c_end3", "R4")
        self.store.append(
            flow_id="rules", entity_id="r_end3", card_id="c_end3",
            event_type="rule.rejected", actor="script", evidence_kind="verified",
            payload={"proposal_id": "p1"},
        )
        self.gate.try_advance(
            flow_id="rules", entity_id="r_end3", card_id="c_end3",
            from_station="R4", to_station="END",
        )
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.try_advance(
                flow_id="rules", entity_id="r_end3", card_id="c_end3",
                from_station="R5", to_station="handoff:weekly:W5",
            )
        self.assertIn("缺失凭证", str(cm.exception))

    def test_terminal_reopen_to_ordinary_station_rejected(self) -> None:
        # R5 到 END 后，去普通站 R2 被拒（R2 本就不是 R5 的声明分支，先撞分支声明）。
        self._walk_rules_to_end("r_end_ord", "c_end_ord")
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.try_advance(
                flow_id="rules", entity_id="r_end_ord", card_id="c_end_ord",
                from_station="R5", to_station="R2",
            )
        self.assertIn("不允许直接跳至", str(cm.exception))
        # “已在 END”文案用 materials 测：M2 声明分支含 M3 与 END，卡到 END 后 M2->M3 被拒。
        self.store.append(
            flow_id="materials", entity_id="m_end2", card_id="c_end2",
            event_type="material.registered", actor="script", evidence_kind="verified",
            payload={"sha256": "x" * 64, "path": "/x"},
        )
        self.gate.try_advance(
            flow_id="materials", entity_id="m_end2", card_id="c_end2",
            from_station="M1", to_station="M2",
        )
        self.store.append(
            flow_id="materials", entity_id="m_end2", card_id="c_end2",
            event_type="material.quality_verified", actor="script", evidence_kind="verified",
            payload={"syllabus_checked": True, "complete": True, "role": "archive_source"},
        )
        self.gate.try_advance(
            flow_id="materials", entity_id="m_end2", card_id="c_end2",
            from_station="M2", to_station="END",
        )
        with self.assertRaises(GateRejectedError) as cm2:
            self.gate.try_advance(
                flow_id="materials", entity_id="m_end2", card_id="c_end2",
                from_station="M2", to_station="M3",
            )
        self.assertIn("已在 END", str(cm2.exception))
        # R5->END 本身是已完成转移，重跑为幂等 no-op。
        n1 = self._nev()
        rec = self.gate.try_advance(
            flow_id="rules", entity_id="r_end_ord", card_id="c_end_ord",
            from_station="R5", to_station="END",
        )
        self.assertEqual(rec.station_to, "END")
        self.assertEqual(self._nev(), n1, "END 重跑是幂等重入，零新写")

    def test_weekly_quota_rerun_is_idempotent(self) -> None:
        # 协调员第三条追加实测：weekly-quota --day 同日第二跑，W1->W2 重跑 no-op。
        self.store.append(
            flow_id="weekly", entity_id="2026-12-11", card_id="card_weekly_2026-12-11",
            event_type="weekly.quota_recomputed", actor="script", evidence_kind="verified",
            payload={"day": "2026-12-11", "remaining_days": 106},
        )
        r1 = self.gate.try_advance(
            flow_id="weekly", entity_id="2026-12-11", card_id="card_weekly_2026-12-11",
            from_station="W1", to_station="W2",
        )
        self.assertEqual(r1.station_to, "W2")
        n1 = self._nev()
        r2 = self.gate.try_advance(
            flow_id="weekly", entity_id="2026-12-11", card_id="card_weekly_2026-12-11",
            from_station="W1", to_station="W2",
        )
        self.assertEqual(r2.event_id, r1.event_id)
        self.assertEqual(self._nev(), n1)

    def test_idempotent_replay_still_validates_predicates(self) -> None:
        # V6->V2 完成后尾巴断了（再评 3 分评 1），重入仍被 predicate 拒绝，不是站序问题。
        # 2026-12-14 ④修法：末尾补的 1 分由 1 个改为 3 个（fail=3，V6→V2 新谓词
        # 的 not 臂为假、尾部 0，仍按谓词拒绝）。只补 1 个时 fail=1，not 臂为真，
        # 重入会通过并返回旧戳——那正是修法要放行的滞留卡情形，不是本用例要测的。
        ent, cid = "word:nailx:fwd", "c_vx"
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id=cid,
            event_type="vocab.nail_session_logged", actor="script", evidence_kind="verified",
            payload={"root_breakdown": "r", "confusable_contrast": "c"},
        )
        for _ in range(2):
            self.store.append(
                flow_id="vocab", entity_id=ent, card_id=cid,
                event_type="vocab.graded", actor="script", evidence_kind="verified",
                payload={"direction": "fwd", "review_rating": 3},
            )
        self.store.append(
            flow_id="vocab", entity_id="word:nailx", card_id=cid,
            event_type="vocab.word_upserted", actor="script", evidence_kind="verified",
            payload={"tier": 1, "meaning": "x", "fsrs_card": {"s": 1.0}},
        )
        self.gate.try_advance(
            flow_id="vocab", entity_id="word:nailx", card_id=cid,
            from_station="V1", to_station="V2",
        )
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id=cid,
            event_type="vocab.queue_locked", actor="script", evidence_kind="verified",
            payload={"date": today_ymd()},
        )
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id=cid,
            event_type="vocab.today_pick_recorded", actor="script", evidence_kind="verified",
            payload={"date": today_ymd(), "kind": "due"},
        )
        self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id=cid,
            from_station="V2", to_station="V3",
        )
        for _ in range(3):
            self.store.append(
                flow_id="vocab", entity_id=ent, card_id=cid,
                event_type="vocab.graded", actor="script", evidence_kind="verified",
                payload={"direction": "fwd", "review_rating": 1},
            )
        self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id=cid,
            from_station="V3", to_station="V6",
        )
        for _ in range(2):
            self.store.append(
                flow_id="vocab", entity_id=ent, card_id=cid,
                event_type="vocab.graded", actor="script", evidence_kind="verified",
                payload={"direction": "fwd", "review_rating": 3},
            )
        self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id=cid,
            from_station="V6", to_station="V2",
        )
        for _ in range(3):
            self.store.append(
                flow_id="vocab", entity_id=ent, card_id=cid,
                event_type="vocab.graded", actor="script", evidence_kind="verified",
                payload={"direction": "fwd", "review_rating": 1},
            )
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.try_advance(
                flow_id="vocab", entity_id=ent, card_id=cid,
                from_station="V6", to_station="V2",
            )
        self.assertIn("Predicate未通过", str(cm.exception))

    def test_idempotent_replay_does_not_write_self_reports(self) -> None:
        # 重入调用即使带了自报证据，也不写任何事件。
        self._walk_rules_to("r_rp_sr", "c_rp_sr", "R4")
        self.store.append(
            flow_id="rules", entity_id="r_rp_sr", card_id="c_rp_sr",
            event_type="rule.published", actor="script", evidence_kind="verified",
            payload={"rule_version": 2},
        )
        rec = self.gate.try_advance(
            flow_id="rules", entity_id="r_rp_sr", card_id="c_rp_sr",
            from_station="R4", to_station="R5",
            provided_self_reports={"ben_confirm_approval": {"note": "first"}},
        )
        n1 = self._nev()
        rec2 = self.gate.try_advance(
            flow_id="rules", entity_id="r_rp_sr", card_id="c_rp_sr",
            from_station="R4", to_station="R5",
            provided_self_reports={"ben_confirm_approval": {"note": "second"}},
        )
        self.assertEqual(rec2.event_id, rec.event_id)
        self.assertEqual(self._nev(), n1, "重入不许写自报事件")

    def test_self_loop_still_stamps_each_iteration(self) -> None:
        # 自环 V5->V5 每次调用都是一次真实转移，必须落戳，不走幂等重入。
        ent, cid = "word:y:fwd", "c_y"
        self.store.append(
            flow_id="vocab", entity_id="word:y", card_id=cid,
            event_type="vocab.word_upserted", actor="script", evidence_kind="verified",
            payload={"tier": 2, "meaning": "x", "fsrs_card": {"s": 1.0}},
        )
        self.gate.try_advance(
            flow_id="vocab", entity_id="word:y", card_id=cid,
            from_station="V1", to_station="V2",
        )
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id=cid,
            event_type="vocab.queue_locked", actor="script", evidence_kind="verified",
            payload={"date": today_ymd()},
        )
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id=cid,
            event_type="vocab.today_pick_recorded", actor="script", evidence_kind="verified",
            payload={"date": today_ymd(), "kind": "due"},
        )
        self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id=cid,
            from_station="V2", to_station="V3",
        )
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id=cid,
            event_type="vocab.graded", actor="script", evidence_kind="verified",
            payload={"direction": "fwd", "review_rating": 2},
        )
        self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id=cid,
            from_station="V3", to_station="V5",
        )
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id=cid,
            event_type="vocab.enriched", actor="script", evidence_kind="verified",
            payload={"hook": "h", "example": "An example sentence here."},
        )
        s1 = self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id=cid,
            from_station="V5", to_station="V5",
        )
        s2 = self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id=cid,
            from_station="V5", to_station="V5",
        )
        self.assertNotEqual(s1.event_id, s2.event_id)

    def test_idempotent_replay_requires_exact_prior_transition(self) -> None:
        # 严格边界：重入只认“最新戳记恰好是本次转移”。卡在 V2 但经 V1->V2
        # 过来，调 V5->V2 不是重入，是站序错位，必须被拒（不能静默放过）。
        self.store.append(
            flow_id="vocab", entity_id="word:z2", card_id="c_z2",
            event_type="vocab.word_upserted", actor="script", evidence_kind="verified",
            payload={"tier": 1, "meaning": "x", "fsrs_card": {"s": 1.0}},
        )
        self.gate.try_advance(
            flow_id="vocab", entity_id="word:z2", card_id="c_z2",
            from_station="V1", to_station="V2",
        )
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.try_advance(
                flow_id="vocab", entity_id="word:z2:fwd", card_id="c_z2",
                from_station="V5", to_station="V2",
            )
        self.assertIn("当前在 V2", str(cm.exception))
        # 而经 V3->V2 到 V2 后，重跑 V3->V2 才是真重入（no-op，返回原戳）。
        ent = "word:z2:fwd"
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id="c_z2",
            event_type="vocab.queue_locked", actor="script", evidence_kind="verified",
            payload={"date": today_ymd()},
        )
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id="c_z2",
            event_type="vocab.today_pick_recorded", actor="script", evidence_kind="verified",
            payload={"date": today_ymd(), "kind": "due"},
        )
        self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id="c_z2",
            from_station="V2", to_station="V3",
        )
        self.store.append(
            flow_id="vocab", entity_id=ent, card_id="c_z2",
            event_type="vocab.graded", actor="script", evidence_kind="verified",
            payload={"direction": "fwd", "review_rating": 3},
        )
        first = self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id="c_z2",
            from_station="V3", to_station="V2",
        )
        n1 = self._nev()
        again = self.gate.try_advance(
            flow_id="vocab", entity_id=ent, card_id="c_z2",
            from_station="V3", to_station="V2",
        )
        self.assertEqual(again.event_id, first.event_id)
        self.assertEqual(self._nev(), n1)

    def test_vocab_card_station_derived_by_card_not_entity(self) -> None:
        # 一卡跨 entity：V1 戳在 word:{w} 上，V3 调用在 word:{w}:fwd 上；
        # 按卡推导应看到卡在 V2，报错为站序错位而非“无卡”。
        self.store.append(
            flow_id="vocab", entity_id="word:z", card_id="c_z",
            event_type="vocab.word_upserted", actor="script", evidence_kind="verified",
            payload={"tier": 1, "meaning": "x", "fsrs_card": {"s": 1.0}},
        )
        self.gate.try_advance(
            flow_id="vocab", entity_id="word:z", card_id="c_z",
            from_station="V1", to_station="V2",
        )
        with self.assertRaises(GateRejectedError) as cm:
            self.gate.try_advance(
                flow_id="vocab", entity_id="word:z:fwd", card_id="c_z",
                from_station="V3", to_station="V4",
            )
        self.assertIn("当前在 V2", str(cm.exception))
        self.assertNotIn("不存在", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
