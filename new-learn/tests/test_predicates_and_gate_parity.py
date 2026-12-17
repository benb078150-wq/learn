"""Batch 2 (Disease 1) tests: whitelist predicates, schema_ver=3 upcaster, direct Gate enforcement & parity.

Verifies:
1. All 14 whitelisted operators in `core/predicates.py` (zero eval()) + schema validation rejects unknown ops/events.
   (2026-12-14 ④修法：13→14，新增 "not" 算子。)
2. `station.passed` writes `schema_ver == 3` with populated `predicates_evaluated` trace; v1 -> v2 -> v3 chained upcast.
3. Direct `TransitionGate.try_advance()` spoofing rejection (without calling `*_flow.py`) across K4, V3/V6, S5, R2/R3, L4, M2/M3.
4. Before/after parity test: deterministic event sequences evaluated by frozen legacy Python oracle vs. new JSON-predicate Gate
   produce 100% identical pass/reject outcomes.
5. `check_flow_graph.py` static predicate check fails loudly on unknown predicate ops or missing hard-credential predicates.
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

from core.clock import TZ_SHANGHAI, today_ymd
from core.events import EventRecord, EventStore
from core.gate import GateRejectedError, TransitionGate
from core.predicates import SUPPORTED_PREDICATE_OPS, evaluate_predicate, validate_predicate_schema
from core.runtime import FLOWS_DIR, get_runtime
from core.upcasters import LATEST_SCHEMA_VER, upcast_event
from scripts.check_flow_graph import run_checks as run_flow_graph_checks


def _fake_ev(event_type: str, payload: dict, *, ts: str = "2026-12-09T20:00:00+08:00", seq: int = 1) -> EventRecord:
    return EventRecord(
        seq=seq,
        event_id=f"evt_{seq}",
        ts=ts,
        flow_id="test",
        entity_id="ent_1",
        card_id="card_1",
        event_type=event_type,
        station_from="A",
        station_to="A",
        actor="script",
        evidence_kind="verified",
        source_tag="",
        is_synthetic=False,
        payload=payload,
        schema_ver=1,
    )


class TestPredicatesAndGateParity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_pred_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self.gate = TransitionGate(self.store)
        self.day0 = datetime(2026, 12, 9, 20, 0, tzinfo=TZ_SHANGHAI)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _walk_card_to_station(self, flow_id: str, target: str, entity_id: str, card_id: str) -> None:
        """把一张卡按顺序走到 target 站（2026-12-10 当前站校验后，中间站直调 gate 须先走卡）。

        只补走卡所需的前置凭证，不碰用例自身的事件。vocab 走到 V6 时补的 3 条
        rating=1 只影响尾部计数前的旧段，V6 的 consecutive_tail_count 只看尾部，
        用例自身的 grade 仍决定结果。
        """
        def ev(et: str, payload: dict) -> None:
            self.store.append(
                flow_id=flow_id, entity_id=entity_id, card_id=card_id,
                event_type=et, actor="script", evidence_kind="verified", payload=payload,
            )

        def adv(f: str, t: str, **kw) -> None:
            self.gate.try_advance(
                flow_id=flow_id, entity_id=entity_id, card_id=card_id,
                from_station=f, to_station=t, **kw,
            )

        if flow_id == "kp":
            if target in ("K2", "K3", "K4"):
                ev("kp.upserted", {"subject": "math", "title": "walk"})
                ev("kp.review_state_upserted", {"kp_id": entity_id})
                adv("K1", "K2")
            if target in ("K3", "K4"):
                ev("kp.checklist_pulled", {"items": ["a"]})
                adv("K2", "K3")
            if target == "K4":
                ev("kp.activated_taught", {"kp_id": entity_id, "status": "已讲解"})
                adv("K3", "K4")
        elif flow_id == "vocab":
            if target in ("V2", "V3", "V6"):
                ev("vocab.word_upserted", {"tier": 1, "meaning": "x", "fsrs_card": {"s": 1.0}})
                adv("V1", "V2")
            if target in ("V3", "V6"):
                ev("vocab.queue_locked", {"date": today_ymd()})
                ev("vocab.today_pick_recorded", {"date": today_ymd(), "kind": "due"})
                adv("V2", "V3")
            if target == "V6":
                for _ in range(3):
                    ev("vocab.graded", {"direction": "fwd", "review_rating": 1})
                adv("V3", "V6")
        elif flow_id == "stuck":
            if target in ("S2", "S3", "S4", "S5"):
                ev("stuck.upserted", {"id": entity_id, "title": "t", "subject": "math",
                                       "created_at": "2026-12-09T20:00:00+08:00"})
                adv("S1", "S2")
            if target in ("S3", "S4", "S5"):
                ev("stuck.triaged", {"id": entity_id, "age_days": 1})
                adv("S2", "S3")
            if target in ("S4", "S5"):
                ev("stuck.deep_done", {"variant_verdict": "ok", "recheck_at": "2026-12-11"})
                adv("S3", "S4", provided_self_reports={"oral_retell_and_contrast": {"note": "walk"}})
            if target == "S5":
                ev("stuck.recheck_due", {"recheck_at": "2026-12-11"})
                adv("S4", "S5")
        elif flow_id == "rules":
            if target in ("R2", "R3"):
                ev("rule.proposed", {"target_flow": "vocab", "reason": "t", "session_style_only": False})
                adv("R1", "R2")
            if target == "R3":
                ev("rule.quality_reviewed", {"syllabus_in_scope": True, "conflict_check": "pass",
                                             "single_source_ok": True, "passed": True})
                adv("R2", "R3")
        elif flow_id == "materials":
            if target in ("M2", "M3"):
                ev("material.registered", {"sha256": "x" * 64, "path": "/x"})
                adv("M1", "M2")
            if target == "M3":
                ev("material.quality_verified", {"syllabus_checked": True, "complete": True, "role": "active_binding"})
                adv("M2", "M3")
        elif flow_id == "session":
            if target in ("L2", "L3", "L4"):
                ev("session.opened", {"session_type": "evening", "reread_stamp": "已重读 @v1/12345678",
                                      "opening_brief_stamped": True})
                adv("L1", "L2")
            if target in ("L3", "L4"):
                ev("session.mindmap_checked", {"session_id": entity_id})
                adv("L2", "L3")
            if target == "L4":
                ev("session.unit_executed", {"session_id": entity_id})
                adv("L3", "L4")

    def test_all_14_whitelisted_predicate_operators_and_schema_validation(self) -> None:
        # 2026-12-14 ④修法：白名单 13→14，新增 "not" 算子（V6→V2 需表达“已不是钉子户”）。
        self.assertEqual(len(SUPPORTED_PREDICATE_OPS), 14)
        self.assertIn("not", SUPPORTED_PREDICATE_OPS)

        # Schema validator rejects unknown op, unknown event, invalid cmp
        errs_bad_op = validate_predicate_schema({"op": "python_eval", "code": "1+1"}, {"vocab.graded"}, context="t")
        self.assertTrue(any("未注册算子" in e for e in errs_bad_op))
        errs_bad_ev = validate_predicate_schema({"op": "event_exists", "event_type": "ghost.event"}, {"vocab.graded"}, context="t")
        self.assertTrue(any("未知事件" in e for e in errs_bad_ev))
        errs_bad_cmp = validate_predicate_schema(
            {"op": "event_payload_match", "event_type": "vocab.graded", "field": "x", "cmp": "regex"},
            {"vocab.graded"},
            context="t",
        )
        self.assertTrue(any("非法比较符" in e for e in errs_bad_cmp))

        # Direct operator unit checks
        ev_map = {
            "attempt.logged": [
                _fake_ev("attempt.logged", {"result": "right", "hint_level": 0, "verdict": "ok"}, seq=1),
                _fake_ev("attempt.logged", {"result": "right", "hint_level": 1, "verdict": "hinted"}, seq=2),
                _fake_ev("attempt.logged", {"result": "right", "hint_level": 0, "verdict": "clean"}, seq=3),
            ],
            "vocab.graded": [
                _fake_ev("vocab.graded", {"review_rating": 1}, seq=4),
                _fake_ev("vocab.graded", {"review_rating": 1}, seq=5),
                _fake_ev("vocab.graded", {"review_rating": 3}, seq=6),
                _fake_ev("vocab.graded", {"review_rating": 3}, seq=7),
                _fake_ev("vocab.graded", {"review_rating": 1}, seq=8),
                _fake_ev("vocab.graded", {"review_rating": 3}, seq=9),
                _fake_ev("vocab.graded", {"review_rating": 3}, seq=10),
            ],
            "stuck.upserted": [_fake_ev("stuck.upserted", {"created_at": "2026-12-09T10:00:00+08:00"}, ts="2026-12-09T10:00:00+08:00", seq=11)],
            "stuck.recheck_passed": [_fake_ev("stuck.recheck_passed", {"rating": 3}, ts="2026-12-11T10:00:00+08:00", seq=12)],
            "session.draft_prefilled": [_fake_ev("session.draft_prefilled", {"session_id": "s1", "items": [1, 2]}, seq=13)],
            "blind_judge.passed": [_fake_ev("blind_judge.passed", {"rubrics": {"a": True, "b": True}}, seq=14)],
        }
        self.assertTrue(evaluate_predicate({"op": "event_exists", "event_type": "attempt.logged"}, ev_by_type=ev_map, entity_id="k1")[0])
        self.assertTrue(
            evaluate_predicate(
                {"op": "event_count_where", "event_type": "attempt.logged", "where": {"result": "right", "hint_level": 0}, "nonempty_fields": ["verdict"], "min_count": 2},
                ev_by_type=ev_map,
                entity_id="k1",
            )[0]
        )
        self.assertTrue(
            evaluate_predicate(
                {"op": "consecutive_tail_count", "event_type": "vocab.graded", "field": "review_rating", "value": 3, "min_count": 2},
                ev_by_type=ev_map,
                entity_id="w1",
            )[0]
        )
        # After [3,3] reset, only ONE rating==1 occurred, so min_count=3 MUST be False
        self.assertFalse(
            evaluate_predicate(
                {"op": "count_since_last_reset", "event_type": "vocab.graded", "field": "review_rating", "count_value": 1, "reset_value": 3, "reset_consecutive": 2, "min_count": 3},
                ev_by_type=ev_map,
                entity_id="w1",
            )[0]
        )
        self.assertTrue(
            evaluate_predicate(
                {"op": "elapsed_days_gte", "from_event_type": "stuck.upserted", "to_event_type": "stuck.recheck_passed", "min_days": 2},
                ev_by_type=ev_map,
                entity_id="stk1",
            )[0]
        )
        self.assertTrue(
            evaluate_predicate(
                {"op": "forbidden_keys_absent", "event_type": "session.draft_prefilled", "keys": ["instant_self_eval"]},
                ev_by_type=ev_map,
                entity_id="s1",
            )[0]
        )
        self.assertTrue(
            evaluate_predicate(
                {"op": "field_in_range", "event_type": "stuck.recheck_passed", "field": "rating", "min": 3, "max": 4},
                ev_by_type=ev_map,
                entity_id="stk1",
            )[0]
        )
        self.assertTrue(
            evaluate_predicate(
                {"op": "len_gte", "event_type": "session.draft_prefilled", "field": "items", "min_len": 2},
                ev_by_type=ev_map,
                entity_id="s1",
            )[0]
        )
        self.assertTrue(
            evaluate_predicate(
                {"op": "all_keys_true", "event_type": "blind_judge.passed", "field": "rubrics", "keys": ["a", "b"]},
                ev_by_type=ev_map,
                entity_id="k1",
            )[0]
        )
        self.assertTrue(
            evaluate_predicate(
                {"op": "any", "predicates": [{"op": "event_exists", "event_type": "missing"}, {"op": "event_exists", "event_type": "attempt.logged"}]},
                ev_by_type=ev_map,
                entity_id="k1",
            )[0]
        )
        self.assertTrue(
            evaluate_predicate(
                {"op": "all", "predicates": [{"op": "event_exists", "event_type": "attempt.logged"}, {"op": "no_open_linked_stuck"}]},
                ev_by_type=ev_map,
                entity_id="k1",
                all_events_loader=lambda: [],
            )[0]
        )
        # 2026-12-14 ④修法："not" 算子正反断言。同一批 vocab.graded 历史：
        # [1,1,3,3,1,3,3] 重置后只剩 1 个评 1，count_since_last_reset(>=3) 为假，
        # 故 not(...) 为真；min_count=1 时计数臂为真，故 not(...) 为假。
        self.assertTrue(
            evaluate_predicate(
                {"op": "not", "predicates": [{"op": "count_since_last_reset", "event_type": "vocab.graded", "field": "review_rating", "count_value": 1, "reset_value": 3, "reset_consecutive": 2, "min_count": 3}]},
                ev_by_type=ev_map,
                entity_id="w1",
            )[0]
        )
        self.assertFalse(
            evaluate_predicate(
                {"op": "not", "predicates": [{"op": "event_exists", "event_type": "attempt.logged"}]},
                ev_by_type=ev_map,
                entity_id="k1",
            )[0]
        )
        # "not" 的 schema 校验与 all/any 同款：空 predicates 数组应报错。
        errs_not_empty = validate_predicate_schema({"op": "not", "predicates": []}, {"vocab.graded"}, context="t")
        self.assertTrue(any("缺子项" in e for e in errs_not_empty))
        errs_not_bad_sub = validate_predicate_schema(
            {"op": "not", "predicates": [{"op": "python_eval", "code": "1"}]}, {"vocab.graded"}, context="t"
        )
        self.assertTrue(any("未注册算子" in e for e in errs_not_bad_sub))

    def test_station_passed_schema_ver_3_and_v1_v2_v3_upcaster_chain(self) -> None:
        self.assertEqual(LATEST_SCHEMA_VER["station.passed"], 3)
        ver1, up1 = upcast_event("station.passed", 1, {"stamp_id": "stp_v1", "evidence_refs": []})
        self.assertEqual(ver1, 3)
        self.assertIn("reserved", up1)
        self.assertEqual(up1["predicates_evaluated"], [])

        ver2, up2 = upcast_event("station.passed", 2, {"stamp_id": "stp_v2", "evidence_refs": [], "reserved": {}})
        self.assertEqual(ver2, 3)
        self.assertEqual(up2["predicates_evaluated"], [])

        # Live Gate transition writes schema_ver=3 with non-empty predicates_evaluated trace
        self.store.append(
            flow_id="rules",
            entity_id="prop_v3",
            card_id="card_rule_prop_v3",
            event_type="rule.proposed",
            actor="ben",
            evidence_kind="verified",
            payload={"target_flow": "vocab", "reason": "测试v3轨迹", "session_style_only": False},
        )
        passed = self.gate.try_advance(
            flow_id="rules",
            entity_id="prop_v3",
            card_id="card_rule_prop_v3",
            from_station="R1",
            to_station="R2",
        )
        self.assertEqual(passed.schema_ver, 3)
        trace = passed.payload.get("predicates_evaluated")
        self.assertIsInstance(trace, list)
        self.assertGreaterEqual(len(trace), 2)  # exit_evidence + branch
        self.assertTrue(all(item["passed"] for item in trace))

    def test_direct_gate_blocks_spoofing_without_flow_engines(self) -> None:
        """Calling TransitionGate.try_advance() directly MUST enforce all JSON predicates."""
        # 1. KP K4 -> K5: 1 attempt blocked, hinted attempt blocked, open linked stuck blocked!
        self._walk_card_to_station("kp", "K4", "kp_spoof", "c_kp")
        self.store.append(
            flow_id="kp", entity_id="kp_spoof", card_id="c_kp", event_type="attempt.logged",
            actor="ben", evidence_kind="verified",
            payload={"kp_id": "kp_spoof", "result": "right", "hint_level": 0, "verdict": "ok1"},
        )
        with self.assertRaises(GateRejectedError):
            self.gate.try_advance(flow_id="kp", entity_id="kp_spoof", card_id="c_kp", from_station="K4", to_station="K5")

        # Add a hinted right attempt (hint_level=1) -> still blocked!
        self.store.append(
            flow_id="kp", entity_id="kp_spoof", card_id="c_kp", event_type="attempt.logged",
            actor="ben", evidence_kind="verified",
            payload={"kp_id": "kp_spoof", "result": "right", "hint_level": 1, "verdict": "hinted"},
        )
        with self.assertRaises(GateRejectedError):
            self.gate.try_advance(flow_id="kp", entity_id="kp_spoof", card_id="c_kp", from_station="K4", to_station="K5")

        # Add 2nd independent right attempt BUT also an open linked stuck point -> still blocked!
        self.store.append(
            flow_id="kp", entity_id="kp_spoof", card_id="c_kp", event_type="attempt.logged",
            actor="ben", evidence_kind="verified",
            payload={"kp_id": "kp_spoof", "result": "right", "hint_level": 0, "verdict": "ok2"},
        )
        self.store.append(
            flow_id="stuck", entity_id="stk_block", card_id="c_stk", event_type="stuck.upserted",
            actor="ben", evidence_kind="verified",
            payload={"id": "stk_block", "kp_id": "kp_spoof", "subject": "math", "title": "blocker", "status": "open"},
        )
        with self.assertRaises(GateRejectedError):
            self.gate.try_advance(flow_id="kp", entity_id="kp_spoof", card_id="c_kp", from_station="K4", to_station="K5")

        # Close linked stuck -> K4 -> K5 passes!
        self.store.append(
            flow_id="stuck", entity_id="stk_block", card_id="c_stk", event_type="stuck.upserted",
            actor="gate", evidence_kind="verified",
            payload={"id": "stk_block", "kp_id": "kp_spoof", "subject": "math", "title": "blocker", "status": "closed"},
        )
        k4_pass = self.gate.try_advance(flow_id="kp", entity_id="kp_spoof", card_id="c_kp", from_station="K4", to_station="K5")
        self.assertEqual(k4_pass.station_to, "K5")

        # 2. Vocab V6 -> V2: [3, 2, 3] blocked by Gate directly; [3, 2, 3, 3] passes!
        self._walk_card_to_station("vocab", "V6", "word:nailx:fwd", "c_vx")
        self.store.append(
            flow_id="vocab", entity_id="word:nailx:fwd", card_id="c_vx", event_type="vocab.nail_session_logged",
            actor="model", evidence_kind="verified",
            payload={"word": "nailx", "root_breakdown": "root", "confusable_contrast": "contrast"},
        )
        for r in (3, 2, 3):
            self.store.append(
                flow_id="vocab", entity_id="word:nailx:fwd", card_id="c_vx", event_type="vocab.graded",
                actor="ben", evidence_kind="verified",
                payload={"word": "nailx", "direction": "fwd", "review_rating": r},
            )
        with self.assertRaises(GateRejectedError):
            self.gate.try_advance(flow_id="vocab", entity_id="word:nailx:fwd", card_id="c_vx", from_station="V6", to_station="V2")

        self.store.append(
            flow_id="vocab", entity_id="word:nailx:fwd", card_id="c_vx", event_type="vocab.graded",
            actor="ben", evidence_kind="verified",
            payload={"word": "nailx", "direction": "fwd", "review_rating": 3},
        )
        v6_pass = self.gate.try_advance(flow_id="vocab", entity_id="word:nailx:fwd", card_id="c_vx", from_station="V6", to_station="V2")
        self.assertEqual(v6_pass.station_to, "V2")

        # 3. Session L4 -> L5: leaking instant_self_eval into draft_prefilled is blocked directly by Gate!
        self._walk_card_to_station("session", "L4", "ses_leak", "c_ses")
        self.store.append(
            flow_id="session", entity_id="ses_leak", card_id="c_ses", event_type="session.draft_prefilled",
            actor="script", evidence_kind="verified",
            payload={"session_id": "ses_leak", "instant_self_eval": 5},
        )
        with self.assertRaises(GateRejectedError):
            self.gate.try_advance(flow_id="session", entity_id="ses_leak", card_id="c_ses", from_station="L4", to_station="L5")

        # 4. Rules R3 -> R4: rule_count=20 > 19 blocked directly by Gate!
        self._walk_card_to_station("rules", "R3", "p_over", "c_r")
        self.store.append(
            flow_id="rules", entity_id="p_over", card_id="c_r", event_type="rule.compiled_and_verified",
            actor="script", evidence_kind="verified",
            payload={"rule_count": 20, "section_hash": "abc123"},
        )
        with self.assertRaises(GateRejectedError):
            self.gate.try_advance(flow_id="rules", entity_id="p_over", card_id="c_r", from_station="R3", to_station="R4")

    def test_before_after_parity_same_events_identical_decisions(self) -> None:
        """Parity test: frozen legacy Python gate oracle vs. new JSON-predicate Gate across 18 cases."""
        cases: list[tuple[str, str, str, str, list[tuple[str, str, str, dict, str]], bool]] = [
            # (case_name, flow_id, from_st, to_st, [(ev_flow, ev_entity, ev_type, payload, ts)], legacy_expected_pass)
            (
                "kp_k4_1_right_reject", "kp", "K4", "K5",
                [("kp", "e1", "attempt.logged", {"kp_id": "e1", "result": "right", "hint_level": 0, "verdict": "v1"}, "2026-12-09T20:00:00+08:00")],
                False,
            ),
            (
                "kp_k4_2_right_clean_pass", "kp", "K4", "K5",
                [
                    ("kp", "e2", "attempt.logged", {"kp_id": "e2", "result": "right", "hint_level": 0, "verdict": "v1"}, "2026-12-09T20:00:00+08:00"),
                    ("kp", "e2", "attempt.logged", {"kp_id": "e2", "result": "right", "hint_level": 0, "verdict": "v2"}, "2026-12-10T20:00:00+08:00"),
                ],
                True,
            ),
            (
                "kp_k4_empty_verdict_reject", "kp", "K4", "K5",
                [
                    ("kp", "e3", "attempt.logged", {"kp_id": "e3", "result": "right", "hint_level": 0, "verdict": "v1"}, "2026-12-09T20:00:00+08:00"),
                    ("kp", "e3", "attempt.logged", {"kp_id": "e3", "result": "right", "hint_level": 0, "verdict": "   "}, "2026-12-10T20:00:00+08:00"),
                ],
                False,
            ),
            (
                "vocab_v3_nails_2_r1_reject", "vocab", "V3", "V6",
                [
                    ("vocab", "e4", "vocab.graded", {"direction": "fwd", "review_rating": 1}, "2026-12-09T20:00:00+08:00"),
                    ("vocab", "e4", "vocab.graded", {"direction": "fwd", "review_rating": 1}, "2026-12-09T20:05:00+08:00"),
                ],
                False,
            ),
            (
                "vocab_v3_nails_3_r1_pass", "vocab", "V3", "V6",
                [
                    ("vocab", "e5", "vocab.graded", {"direction": "fwd", "review_rating": 1}, "2026-12-09T20:00:00+08:00"),
                    ("vocab", "e5", "vocab.graded", {"direction": "fwd", "review_rating": 1}, "2026-12-09T20:05:00+08:00"),
                    ("vocab", "e5", "vocab.graded", {"direction": "fwd", "review_rating": 1}, "2026-12-09T20:10:00+08:00"),
                ],
                True,
            ),
            (
                # 2026-12-14 ④修法：fixture 由 [3,2,3] 改为真钉子户历史 [1,1,1,3,2,3]
                #（fail=3，尾部 1）。旧谓词（仅尾部≥2）与新谓词（any(尾部≥2,
                # not(钉子户))）在此历史下皆拒——旧 [3,2,3] 的 fail=0，新谓词
                # 的 not 臂为真会放行，那正是本次修掉的“滞留卡无路可走”。
                "vocab_v6_broken_streak_reject", "vocab", "V6", "V2",
                [
                    ("vocab", "e6", "vocab.nail_session_logged", {"root_breakdown": "r", "confusable_contrast": "c"}, "2026-12-09T20:00:00+08:00"),
                    ("vocab", "e6", "vocab.graded", {"direction": "fwd", "review_rating": 1}, "2026-12-09T19:55:00+08:00"),
                    ("vocab", "e6", "vocab.graded", {"direction": "fwd", "review_rating": 1}, "2026-12-09T19:57:00+08:00"),
                    ("vocab", "e6", "vocab.graded", {"direction": "fwd", "review_rating": 1}, "2026-12-09T19:59:00+08:00"),
                    ("vocab", "e6", "vocab.graded", {"direction": "fwd", "review_rating": 3}, "2026-12-09T20:01:00+08:00"),
                    ("vocab", "e6", "vocab.graded", {"direction": "fwd", "review_rating": 2}, "2026-12-09T20:02:00+08:00"),
                    ("vocab", "e6", "vocab.graded", {"direction": "fwd", "review_rating": 3}, "2026-12-09T20:03:00+08:00"),
                ],
                False,
            ),
            (
                "vocab_v6_double_3_pass", "vocab", "V6", "V2",
                [
                    ("vocab", "e7", "vocab.nail_session_logged", {"root_breakdown": "r", "confusable_contrast": "c"}, "2026-12-09T20:00:00+08:00"),
                    ("vocab", "e7", "vocab.graded", {"direction": "fwd", "review_rating": 3}, "2026-12-09T20:01:00+08:00"),
                    ("vocab", "e7", "vocab.graded", {"direction": "fwd", "review_rating": 3}, "2026-12-09T20:02:00+08:00"),
                ],
                True,
            ),
            (
                "stuck_s5_1d_gap_reject", "stuck", "S5", "S6",
                [
                    ("stuck", "e8", "stuck.upserted", {"id": "e8", "created_at": "2026-12-09T20:00:00+08:00"}, "2026-12-09T20:00:00+08:00"),
                    ("stuck", "e8", "stuck.recheck_passed", {"id": "e8", "rating": 3}, "2026-12-10T20:00:00+08:00"),
                ],
                False,
            ),
            (
                "stuck_s5_2d_gap_rating3_pass", "stuck", "S5", "S6",
                [
                    ("stuck", "e9", "stuck.upserted", {"id": "e9", "created_at": "2026-12-09T20:00:00+08:00"}, "2026-12-09T20:00:00+08:00"),
                    ("stuck", "e9", "stuck.recheck_passed", {"id": "e9", "rating": 3}, "2026-12-11T20:00:00+08:00"),
                ],
                True,
            ),
            (
                "stuck_s5_2d_gap_rating2_reject", "stuck", "S5", "S6",
                [
                    ("stuck", "e10", "stuck.upserted", {"id": "e10", "created_at": "2026-12-09T20:00:00+08:00"}, "2026-12-09T20:00:00+08:00"),
                    ("stuck", "e10", "stuck.recheck_passed", {"id": "e10", "rating": 2}, "2026-12-11T20:00:00+08:00"),
                ],
                False,
            ),
            (
                "rules_r2_out_of_syllabus_r3_reject", "rules", "R2", "R3",
                [("rules", "e11", "rule.quality_reviewed", {"syllabus_in_scope": False, "conflict_check": "pass", "single_source_ok": True, "passed": False}, "2026-12-09T20:00:00+08:00")],
                False,
            ),
            (
                "rules_r2_out_of_syllabus_loop_r1_pass", "rules", "R2", "R1",
                [("rules", "e12", "rule.quality_reviewed", {"syllabus_in_scope": False, "conflict_check": "pass", "single_source_ok": True, "passed": False}, "2026-12-09T20:00:00+08:00")],
                True,
            ),
            (
                "rules_r2_clean_r3_pass", "rules", "R2", "R3",
                [("rules", "e13", "rule.quality_reviewed", {"syllabus_in_scope": True, "conflict_check": "pass", "single_source_ok": True, "passed": True}, "2026-12-09T20:00:00+08:00")],
                True,
            ),
            (
                "materials_m2_incomplete_reject", "materials", "M2", "M3",
                [("materials", "e14", "material.quality_verified", {"syllabus_checked": True, "complete": False, "role": "active_binding"}, "2026-12-09T20:00:00+08:00")],
                False,
            ),
            (
                "materials_m2_archive_to_end_pass", "materials", "M2", "END",
                [("materials", "e15", "material.quality_verified", {"syllabus_checked": True, "complete": True, "role": "archive_source"}, "2026-12-09T20:00:00+08:00")],
                True,
            ),
            (
                "materials_m3_active_empty_triggers_reject", "materials", "M3", "M4",
                [
                    ("materials", "e16", "material.quality_verified", {"syllabus_checked": True, "complete": True, "role": "active_binding"}, "2026-12-09T20:00:00+08:00"),
                    ("materials", "e16", "material.triggers_bound", {"material_id": "e16", "triggers": {}}, "2026-12-09T20:01:00+08:00"),
                ],
                False,
            ),
            (
                "materials_m3_active_with_trigger_pass", "materials", "M3", "M4",
                [
                    ("materials", "e17", "material.quality_verified", {"syllabus_checked": True, "complete": True, "role": "active_binding"}, "2026-12-09T20:00:00+08:00"),
                    ("materials", "e17", "material.triggers_bound", {"material_id": "e17", "triggers": {"slot": "grid1"}}, "2026-12-09T20:01:00+08:00"),
                ],
                True,
            ),
            (
                "session_l1_evening_no_brief_reject", "session", "L1", "L2",
                [("session", "e18", "session.opened", {"session_type": "evening", "reread_stamp": "已重读 @v1/12345678", "opening_brief_stamped": False}, "2026-12-09T20:00:00+08:00")],
                False,
            ),
        ]

        for name, fid, f_st, t_st, evs, legacy_expected in cases:
            with self.subTest(case=name):
                ent_id = evs[0][1]
                # 先把卡走到 from 站，再补用例事件、再调 gate：否则新校验会以站序错位
                # 拒绝，parity 测到的就不是 predicate 而是站序。
                self._walk_card_to_station(fid, f_st, ent_id, f"card_{ent_id}")
                for ef, ee, et, pl, ts in evs:
                    self.store.append(
                        flow_id=ef, entity_id=ee, card_id=f"card_{ee}", event_type=et,
                        actor="script", evidence_kind="verified", ts=ts, payload=pl,
                    )
                try:
                    rec = self.gate.try_advance(
                        flow_id=fid, entity_id=ent_id, card_id=f"card_{ent_id}", from_station=f_st, to_station=t_st
                    )
                    actual_pass = rec.event_type == "station.passed"
                except GateRejectedError:
                    actual_pass = False
                self.assertEqual(
                    actual_pass,
                    legacy_expected,
                    f"Parity mismatch on {name}: new Gate={actual_pass} != legacy={legacy_expected}",
                )

    def test_check_flow_graph_rejects_unregistered_predicate_op_and_missing_predicate(self) -> None:
        # 1. Real flows JSON passes with 116 predicates verified
        ok, errs, summary = run_flow_graph_checks(FLOWS_DIR)
        self.assertTrue(ok, f"Real flows failed: {errs}")
        self.assertGreaterEqual(summary["predicates_checked"], 100)

        # 2. Mutate temp copy: unknown predicate op MUST fail
        mut1 = self.tmp / "flows_bad_op"
        shutil.copytree(FLOWS_DIR, mut1)
        kp_path = mut1 / "kp.json"
        kp_data = json.loads(kp_path.read_text(encoding="utf-8"))
        kp_data["stations"][0]["exit_evidence"][0]["predicate"] = {"op": "eval_arbitrary", "expr": "True"}
        kp_path.write_text(json.dumps(kp_data, ensure_ascii=False, indent=2), encoding="utf-8")
        ok1, errs1, _ = run_flow_graph_checks(mut1)
        self.assertFalse(ok1)
        self.assertTrue(any("Predicate未注册算子" in e for e in errs1))

        # 3. Mutate temp copy: deleting predicate on non-self-report exit_evidence MUST fail
        mut2 = self.tmp / "flows_missing_pred"
        shutil.copytree(FLOWS_DIR, mut2)
        v_path = mut2 / "vocab.json"
        v_data = json.loads(v_path.read_text(encoding="utf-8"))
        del v_data["stations"][0]["exit_evidence"][0]["predicate"]
        v_path.write_text(json.dumps(v_data, ensure_ascii=False, indent=2), encoding="utf-8")
        ok2, errs2, _ = run_flow_graph_checks(mut2)
        self.assertFalse(ok2)
        self.assertTrue(any("Predicate缺失" in e for e in errs2))


if __name__ == "__main__":
    unittest.main()
