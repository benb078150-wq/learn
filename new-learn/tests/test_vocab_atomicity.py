"""记分原子性 ①⑤（2026-12-15，v3 §6.3 / §5.5.3 / §5.5.4）。

覆盖：
- precheck_route 与 try_advance 的关系（同过同拒、零写事件、终检只写 1 枚戳）；
- _route_only 封口：行为、返回值、源码、precheck 透传四项断言；
- pending_rating 参数：钉子户临界序列 × 评 1/2/3/4 的去路等价（走真实
  v3/v7 全流程断言 next_station 与终检一致）；
- seq 区间守卫：max_seq() 与 _check_score_window（检查点 A/B 的判定）；
- 卡命名空间断言：14 前缀两两不互为前缀、生成器计数守卫、生成器输出抽查。

夹具：暂存库 + 直接 append 备词态（word_upserted / today_pick_recorded /
历史 graded / station.passed），不走 v2 锁队——本文件测的是记分本身，
锁队路径由 test_vocab_today_manifest.py 覆盖。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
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
from core.runtime import FLOWS_DIR, get_runtime
from flows.vocab_flow import VocabFlow

HOME = Path.home()
OLD_VOCAB_JSON = HOME / "workspace/backups/vocab-edges-l1-2026-12-14/vocab.json.before"


def _today() -> str:
    return datetime.now(TZ_SHANGHAI).date().isoformat()


def _now() -> datetime:
    return datetime.now(TZ_SHANGHAI)


class _AtomicityBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vocab_atomicity_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self.store.init_db()
        self._flows_cache: dict[str, Path] = {}
        self.day = _today()
        self.now = _now()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _flows_dir_with_vocab(self, vocab_json_src: Path) -> Path:
        key = vocab_json_src.stem
        if key in self._flows_cache:
            return self._flows_cache[key]
        tmp_flows = self.tmp / f"flows_{key}"
        shutil.copytree(FLOWS_DIR, tmp_flows)
        shutil.copyfile(vocab_json_src, tmp_flows / "vocab.json")
        self._flows_cache[key] = tmp_flows
        return tmp_flows

    def _old_flows_dir(self) -> Path:
        if not OLD_VOCAB_JSON.exists():
            self.skipTest(f"旧 config 缺失：{OLD_VOCAB_JSON}")
        return self._flows_dir_with_vocab(OLD_VOCAB_JSON)

    def _new_flows_dir(self) -> Path:
        return self._flows_dir_with_vocab(PACKAGE_ROOT / "config" / "flows" / "vocab.json")

    def _append(self, **kw) -> object:
        return self.store.append(**kw)[0]

    def _seed_word(self, word: str, *, tier: int = 1, hook: str = "", example: str = "",
                   direction: str = "fwd") -> None:
        """词态 + 当日单子。hook/example 为空即 missing_he 为真。"""
        self._append(
            flow_id="vocab", entity_id=f"word:{word}",
            card_id=f"card_vocab_{word}_fwd",
            event_type="vocab.word_upserted", actor="script",
            evidence_kind="verified",
            payload={"word": word, "tier": tier, "fsrs_card": "", "rev_card": "",
                     "introduced": 1, "due": self.day,
                     "hook": hook, "example": example},
        )
        self._append(
            flow_id="vocab", entity_id=f"word:{word}:{direction}",
            card_id=f"card_vocab_{word}_{direction}",
            event_type="vocab.today_pick_recorded", actor="script",
            evidence_kind="verified",
            payload={"word": word, "direction": direction, "date": self.day},
        )

    def _seed_history(self, word: str, ratings: list[int], *, direction: str = "fwd") -> None:
        for i, rt in enumerate(ratings, start=1):
            self._append(
                flow_id="vocab", entity_id=f"word:{word}:{direction}",
                card_id=f"card_vocab_{word}_{direction}",
                event_type="vocab.graded", actor="ben",
                evidence_kind="verified",
                payload={"id": i, "word": word, "direction": direction,
                         "review_time": 1700000000 + i, "review_rating": rt,
                         "review_state": 2 if rt >= 2 else 3},
            )

    def _place_card(self, word: str, from_station: str, to_station: str, *,
                    direction: str = "fwd") -> None:
        self._append(
            flow_id="vocab", entity_id=f"word:{word}:{direction}",
            card_id=f"card_vocab_{word}_{direction}",
            event_type="station.passed", actor="gate",
            evidence_kind="verified", allow_gate_event=True,
            payload={"stamp_id": f"stp_seed_{word}_{direction}"},
            station_from=from_station, station_to=to_station,
        )

    def _counts(self) -> tuple[int, int, int]:
        """(vocab.graded, vocab.word_upserted, station.passed) 全库计数。"""
        g = u = s = 0
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            if ev.event_type == "vocab.graded":
                g += 1
            elif ev.event_type == "vocab.word_upserted":
                u += 1
            elif ev.event_type == "station.passed":
                s += 1
        return g, u, s


# ---- precheck_route 与 try_advance 的关系（v3 §6.3） ----

class TestPrecheckRoute(_AtomicityBase):
    def test_legal_transfer_route_passes_then_stamp_writes_exactly_one(self) -> None:
        self._seed_word("routeword", hook="h", example="routeword is here in a sentence")
        # 终检要验 fwd_grade_logged 凭证：先备一条评 3（V3→V2 分支谓词 rating∈[2,4] 也过）。
        self._seed_history("routeword", [3])
        self._place_card("routeword", "V2", "V3")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        n0 = self.store.count_events()
        res = vf.gate.precheck_route(
            flow_id="vocab", entity_id="word:routeword:fwd",
            card_id="card_vocab_routeword_fwd", from_station="V3", to_station="V2",
        )
        self.assertTrue(res["allowed"])
        self.assertEqual(self.store.count_events(), n0, "precheck_route 必须零写事件")
        passed = vf.gate.try_advance(
            flow_id="vocab", entity_id="word:routeword:fwd",
            card_id="card_vocab_routeword_fwd", from_station="V3", to_station="V2",
        )
        self.assertEqual(self.store.count_events(), n0 + 1, "try_advance 只写 1 枚戳")
        self.assertEqual((passed.station_from, passed.station_to), ("V3", "V2"))

    def test_missing_edge_both_reject_with_zero_writes(self) -> None:
        self._seed_word("routeword", hook="h", example="routeword is here in a sentence")
        self._place_card("routeword", "V3", "V2")
        vf = VocabFlow(self.store, flows_dir=self._old_flows_dir())
        n0 = self.store.count_events()
        with self.assertRaises(GateRejectedError):
            vf.gate.precheck_route(
                flow_id="vocab", entity_id="word:routeword:fwd",
                card_id="card_vocab_routeword_fwd", from_station="V2", to_station="V2",
            )
        self.assertEqual(self.store.count_events(), n0)
        with self.assertRaises(GateRejectedError):
            vf.gate.try_advance(
                flow_id="vocab", entity_id="word:routeword:fwd",
                card_id="card_vocab_routeword_fwd", from_station="V2", to_station="V2",
            )
        self.assertEqual(self.store.count_events(), n0)

    def test_wrong_station_both_reject(self) -> None:
        self._seed_word("routeword", hook="h", example="routeword is here in a sentence")
        self._place_card("routeword", "V2", "V3")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        n0 = self.store.count_events()
        with self.assertRaises(GateRejectedError):
            vf.gate.precheck_route(
                flow_id="vocab", entity_id="word:routeword:fwd",
                card_id="card_vocab_routeword_fwd", from_station="V5", to_station="V2",
            )
        with self.assertRaises(GateRejectedError):
            vf.gate.try_advance(
                flow_id="vocab", entity_id="word:routeword:fwd",
                card_id="card_vocab_routeword_fwd", from_station="V5", to_station="V2",
            )
        self.assertEqual(self.store.count_events(), n0)


# ---- _route_only 封口（v3 §6.3，Claude 第 4 条 + 透传断言） ----

class TestRouteOnlySeal(_AtomicityBase):
    def _gate_with_card_at_v3(self) -> VocabFlow:
        self._seed_word("sealword", hook="h", example="sealword is here in a sentence")
        self._place_card("sealword", "V2", "V3")
        return VocabFlow(self.store, flows_dir=self._new_flows_dir())

    def test_behavior_route_only_passes_but_try_advance_rejects(self) -> None:
        # “只开跳过才过”的转移：V3→V4 分支存在、账上无任何 vocab.graded
        #（凭证缺失）。precheck_route 必须过，try_advance 必须以缺凭证被拒。
        vf = self._gate_with_card_at_v3()
        res = vf.gate.precheck_route(
            flow_id="vocab", entity_id="word:sealword:fwd",
            card_id="card_vocab_sealword_fwd", from_station="V3", to_station="V4",
        )
        self.assertTrue(res["allowed"])
        with self.assertRaises(GateRejectedError) as cm:
            vf.gate.try_advance(
                flow_id="vocab", entity_id="word:sealword:fwd",
                card_id="card_vocab_sealword_fwd", from_station="V3", to_station="V4",
            )
        self.assertIn("fwd_grade_logged", str(cm.exception))

    def test_return_value_marks_route_only_and_omits_evidence(self) -> None:
        vf = self._gate_with_card_at_v3()
        res = vf.gate.precheck_route(
            flow_id="vocab", entity_id="word:sealword:fwd",
            card_id="card_vocab_sealword_fwd", from_station="V3", to_station="V4",
        )
        self.assertIs(res.get("route_only"), True)
        self.assertNotIn("evidence_refs", res)
        self.assertNotIn("predicates_evaluated", res)

    def test_source_only_precheck_route_passes_route_only(self) -> None:
        src = (PACKAGE_ROOT / "core" / "gate.py").read_text(encoding="utf-8")
        self.assertEqual(src.count("_route_only=True"), 1,
                         "_route_only=True 全仓只许在 precheck_route 内出现一次")
        route_start = src.index("    def precheck_route(")
        advance_start = src.index("    def try_advance(")
        self.assertIn("_route_only=True", src[route_start:advance_start])
        precheck_start = src.index("    def precheck(")
        precheck_body = src[precheck_start:route_start]
        self.assertNotIn("_route_only", precheck_body, "precheck 体内不得出现 _route_only")
        advance_body = src[advance_start:]
        self.assertNotIn("_route_only", advance_body, "try_advance 体内不得出现 _route_only")

    def test_passthrough_precheck_never_skips_credentials(self) -> None:
        src = (PACKAGE_ROOT / "core" / "gate.py").read_text(encoding="utf-8")
        route_start = src.index("    def precheck_route(")
        precheck_body = src[src.index("    def precheck("):route_start]
        self.assertNotIn("_route_only", precheck_body)
        self.assertNotIn("**kwargs", precheck_body,
                         "precheck 不得以 **kwargs 透传给 _validate_transition")
        # 行为断言：账上无任何 vocab.graded 时，precheck(V3→V4) 必须以缺凭证被拒。
        vf = self._gate_with_card_at_v3()
        with self.assertRaises(GateRejectedError) as cm:
            vf.gate.precheck(
                flow_id="vocab", entity_id="word:sealword:fwd",
                card_id="card_vocab_sealword_fwd", from_station="V3", to_station="V4",
            )
        self.assertIn("fwd_grade_logged", str(cm.exception))


# ---- pending_rating 等价（v3 §6.3）：临界序列 × 评 1/2/3/4，走真实 v3/v7 ----

class TestPendingRatingEquivalence(_AtomicityBase):
    # (history, rating, missing_he, 预期去向)；预期来自 v3 §4.4 的路由规则。
    FWD_CASES = [
        ([1, 1], 1, True, "V6"),    # 旧账 2 个 1 + 本次 1 → fail=3 触发钉子户
        ([3], 3, True, "V6"),       # 尾部 1 个 3 + 本次 3 → 连胜 2 毕业
        ([1], 1, True, "V4"),       # fail=2，未触发钉子户
        ([], 2, True, "V5"),        # 评 2 缺钩 → 补例句
        ([], 2, False, "V2"),       # 评 2 有钩 → 回池
        ([], 3, False, "V2"),       # 评 3 首评 → 回池
        ([3, 3], 3, False, "V6"),   # 连胜 3 → 毕业（卡在 V3，非 V6）
        ([1, 1, 1], 1, True, "V6"),  # 已是钉子户，再评 1 仍去 V6
        ([3, 3], 1, True, "V4"),    # 双 3 后评 1：连胜断、fail=1 → 回炉
        ([2], 4, False, "V2"),      # 评 4 → 回池
    ]

    def test_fwd_routes_match_gate(self) -> None:
        for i, (history, rating, missing_he, expected) in enumerate(self.FWD_CASES):
            with self.subTest(case=i, history=history, rating=rating, expected=expected):
                word = f"eqfwd{i}"
                hook = "" if missing_he else "hook here"
                example = "" if missing_he else "eqfwd sentence with the word inside it"
                self._seed_word(word, hook=hook, example=example)
                self._seed_history(word, history)
                self._place_card(word, "V2", "V3")
                vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
                g0, u0, s0 = self._counts()
                passed, info = vf.v3_grade_forward(word=word, rating=rating, now=self.now)
                self.assertEqual(info["next_station"], expected)
                self.assertEqual((passed.station_from, passed.station_to), ("V3", expected))
                g1, u1, s1 = self._counts()
                self.assertEqual((g1 - g0, u1 - u0, s1 - s0), (1, 1, 1),
                                 "合法评分每撞恰好 +3（graded + word_upserted + station.passed）")

    def test_rev_routes_match_gate(self) -> None:
        # rev：历史 [1,1] + 评 1（两次拼写已收齐）→ V6；历史 [3] + 评 3 → V6。
        for i, (history, rating, expected) in enumerate([([1, 1], 1, "V6"), ([3], 3, "V6"), ([], 3, "V2")]):
            with self.subTest(case=i, history=history, rating=rating, expected=expected):
                word = f"eqrev{i}"
                self._seed_word(word, hook="h", example="eqrev sentence here", direction="rev")
                self._seed_history(word, history, direction="rev")
                self._place_card(word, "V2", "V7", direction="rev")
                vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
                passed, info = vf.v7_grade_reverse(
                    word=word, rating=rating, twice_spelling_confirmed=True,
                    spelling_attempts_trace=["a", "b"], now=self.now)
                self.assertEqual(info["next_station"], expected)
                self.assertEqual((passed.station_from, passed.station_to), ("V7", expected))

    def test_compute_nails_stats_no_arg_unchanged(self) -> None:
        # 不传 pending_rating 时行为与今天一致（回归）。
        self._seed_word("regword", hook="h", example="regword sentence here")
        self._seed_history("regword", [1, 1, 3])
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        stats = vf.compute_nails_stats("regword", "fwd")
        self.assertEqual((stats["fail_since_graduation"], stats["consecutive_rating3"]), (2, 1))
        self.assertFalse(stats["is_nail"])
        self.assertFalse(stats["ready_to_graduate"])

    def test_compute_nails_stats_pending_rating_appends_last(self) -> None:
        self._seed_word("pendword", hook="h", example="pendword sentence here")
        self._seed_history("pendword", [1, 1])
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        # 旧账 [1,1]：fail=2；待写 1 → fail=3 触发钉子户；待写 3 → fail=2 不触发。
        self.assertTrue(vf.compute_nails_stats("pendword", "fwd", pending_rating=1)["is_nail"])
        self.assertFalse(vf.compute_nails_stats("pendword", "fwd", pending_rating=3)["is_nail"])
        self.assertTrue(vf.compute_nails_stats("pendword", "fwd", pending_rating=3)["ready_to_graduate"] is False)
        # 尾部 [3] + 待写 3 → ready；待写 1 → 不 ready。
        self._seed_word("pendword2", hook="h", example="pendword2 sentence here")
        self._seed_history("pendword2", [3])
        self.assertTrue(vf.compute_nails_stats("pendword2", "fwd", pending_rating=3)["ready_to_graduate"])
        self.assertFalse(vf.compute_nails_stats("pendword2", "fwd", pending_rating=1)["ready_to_graduate"])


# ---- seq 区间守卫（v3 §5.5.3） ----

class TestSeqGuard(_AtomicityBase):
    def test_max_seq_empty_is_zero_then_tracks_appends(self) -> None:
        self.assertEqual(self.store.max_seq(), 0)
        self._seed_word("seqword", hook="h", example="seqword sentence here")
        n = self.store.count_events()
        self.assertEqual(self.store.max_seq(), n)
        self.assertEqual(self.store.max_seq(), self.store.count_events())

    def test_check_window_passes_when_quiet(self) -> None:
        self._seed_word("guardword", hook="h", example="guardword sentence here")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        seq_lo = self.store.max_seq()
        vf._check_score_window(seq_lo=seq_lo, card_id="card_vocab_guardword_fwd", own_ids=[])

    def test_check_window_rejects_external_graded_on_same_card(self) -> None:
        self._seed_word("guardword", hook="h", example="guardword sentence here")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        seq_lo = self.store.max_seq()
        ext = self._append(
            flow_id="vocab", entity_id="word:guardword:fwd",
            card_id="card_vocab_guardword_fwd",
            event_type="vocab.graded", actor="ben",
            evidence_kind="verified",
            payload={"word": "guardword", "direction": "fwd", "review_rating": 1},
        )
        with self.assertRaises(GateRejectedError) as cm:
            vf._check_score_window(seq_lo=seq_lo, card_id="card_vocab_guardword_fwd", own_ids=[])
        msg = str(cm.exception)
        self.assertIn(f"seq_lo={seq_lo}", msg)
        self.assertIn(f"seq_hi={self.store.max_seq()}", msg)
        self.assertIn(ext.event_id, msg)

    def test_check_window_rejects_external_station_passed_on_same_card(self) -> None:
        self._seed_word("guardword", hook="h", example="guardword sentence here")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        seq_lo = self.store.max_seq()
        ext = self._append(
            flow_id="vocab", entity_id="word:guardword:fwd",
            card_id="card_vocab_guardword_fwd",
            event_type="station.passed", actor="gate",
            evidence_kind="verified", allow_gate_event=True,
            payload={"stamp_id": "stp_external"},
            station_from="V3", station_to="V2",
        )
        with self.assertRaises(GateRejectedError):
            vf._check_score_window(seq_lo=seq_lo, card_id="card_vocab_guardword_fwd", own_ids=[])

    def test_check_window_ignores_other_cards_upserted_and_synthetic(self) -> None:
        self._seed_word("guardword", hook="h", example="guardword sentence here")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        seq_lo = self.store.max_seq()
        # 别的卡的 graded 不进判定。
        self._append(
            flow_id="vocab", entity_id="word:other:fwd",
            card_id="card_vocab_other_fwd",
            event_type="vocab.graded", actor="ben",
            evidence_kind="verified",
            payload={"word": "other", "direction": "fwd", "review_rating": 1},
        )
        # 同卡的 word_upserted 不进判定（不改站读数与钉子户序列）。
        self._append(
            flow_id="vocab", entity_id="word:guardword",
            card_id="card_vocab_guardword_fwd",
            event_type="vocab.word_upserted", actor="script",
            evidence_kind="verified",
            payload={"word": "guardword"},
        )
        # 合成 graded 不可见（is_synthetic 过滤与两边读数一致）。
        self._append(
            flow_id="vocab", entity_id="word:guardword:fwd",
            card_id="card_vocab_guardword_fwd",
            event_type="vocab.graded", actor="ben",
            evidence_kind="verified", synthetic=True,
            payload={"word": "guardword", "direction": "fwd", "review_rating": 1},
        )
        vf._check_score_window(seq_lo=seq_lo, card_id="card_vocab_guardword_fwd", own_ids=[])

    def test_check_window_own_ids_excluded(self) -> None:
        self._seed_word("guardword", hook="h", example="guardword sentence here")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        seq_lo = self.store.max_seq()
        own1 = self._append(
            flow_id="vocab", entity_id="word:guardword:fwd",
            card_id="card_vocab_guardword_fwd",
            event_type="vocab.graded", actor="ben",
            evidence_kind="verified",
            payload={"word": "guardword", "direction": "fwd", "review_rating": 3},
        )
        own2 = self._append(
            flow_id="vocab", entity_id="word:guardword",
            card_id="card_vocab_guardword_fwd",
            event_type="vocab.word_upserted", actor="script",
            evidence_kind="verified",
            payload={"word": "guardword"},
        )
        # 自己的两笔不触发；再来一笔同卡外部 graded 即触发。
        vf._check_score_window(
            seq_lo=seq_lo, card_id="card_vocab_guardword_fwd",
            own_ids=[own1.event_id, own2.event_id])
        self._append(
            flow_id="vocab", entity_id="word:guardword:fwd",
            card_id="card_vocab_guardword_fwd",
            event_type="vocab.graded", actor="ben",
            evidence_kind="verified",
            payload={"word": "guardword", "direction": "fwd", "review_rating": 1},
        )
        with self.assertRaises(GateRejectedError):
            vf._check_score_window(
                seq_lo=seq_lo, card_id="card_vocab_guardword_fwd",
                own_ids=[own1.event_id, own2.event_id])


# ---- 卡命名空间断言（v3 §5.5.4） ----

CARD_PREFIXES = [
    "card_vocab_", "card_watch_", "card_sync_", "card_session_",
    "card_kp_", "card_mat_", "card_rule_", "card_stuck_",
    "card_backup_", "card_intake_", "card_weekly_", "card_syschange_",
    "card_handoff_", "card_d1_daily_probe",
]


class TestCardNamespaces(unittest.TestCase):
    def test_prefixes_pairwise_non_prefix(self) -> None:
        self.assertEqual(len(CARD_PREFIXES), 14)
        for i, a in enumerate(CARD_PREFIXES):
            for b in CARD_PREFIXES[i + 1:]:
                self.assertFalse(a.startswith(b) or b.startswith(a),
                                 f"前缀互为前缀：{a!r} 与 {b!r}")

    def test_generator_count_guard(self) -> None:
        # 全仓 _card_id 生成器今天 12 个；行内构造点今天 3 处。
        count = 0
        for path in (PACKAGE_ROOT / "flows").glob("*.py"):
            count += path.read_text(encoding="utf-8").count("def _card_id")
        self.assertEqual(count, 12, "新增 _card_id 生成器必须先登记前缀再提交")
        self.assertIn("card_handoff_", (PACKAGE_ROOT / "core" / "handoff.py").read_text(encoding="utf-8"))
        self.assertIn('"card_d1_daily_probe"', (PACKAGE_ROOT / "flows" / "watch_flow.py").read_text(encoding="utf-8"))
        self.assertIn("card_watch_prompt_", (PACKAGE_ROOT / "core" / "sweeper.py").read_text(encoding="utf-8"))

    def test_generator_outputs_distinct_and_vocab_isolated(self) -> None:
        import importlib

        outputs: dict[str, str] = {}
        for mod_name in ["vocab_flow", "watch_flow", "sync_flow", "session_flow",
                         "kp_flow", "materials_flow", "rules_flow", "stuck_flow",
                         "backup_flow", "intake_flow", "weekly_flow", "syschange_flow"]:
            mod = importlib.import_module(f"flows.{mod_name}")
            cls = next(
                obj for name, obj in vars(mod).items()
                if isinstance(obj, type) and "_card_id" in obj.__dict__
            )
            if mod_name == "vocab_flow":
                out = cls._card_id(None, "exercise", "fwd")
            elif mod_name == "watch_flow":
                out = cls._card_id(None, "canary_2026-12-14")
            else:
                out = cls._card_id(None, "9f7b85a7-e4d2-4590-8fc1-1ec7d26b8ab8")
            outputs[mod_name] = out
        # 3 处行内构造（按代码原样拼）。
        outputs["handoff"] = "card_handoff_9f7b85a7-e4d2-4590-8fc1-1ec7d26b8ab8"
        outputs["d1_probe"] = "card_d1_daily_probe"
        outputs["sweeper_prompt"] = "card_watch_prompt_9f7b85a7-e4d2-4590-8fc1-1ec7d26b8ab8"
        self.assertEqual(len(outputs), 15)
        vals = list(outputs.values())
        self.assertEqual(len(set(vals)), 15, f"15 个卡 id 须两两不等：{outputs}")
        # 对抗输入：除 vocab 自身外，任何生成器的输出都不以 card_vocab_ 开头。
        watch_mod = importlib.import_module("flows.watch_flow")
        watch_cls = next(o for n, o in vars(watch_mod).items()
                         if isinstance(o, type) and "_card_id" in o.__dict__)
        self.assertFalse(watch_cls._card_id(None, "prompt_x").startswith("card_vocab_"))
        self.assertFalse("card_handoff_vocab_foo".startswith("card_vocab_"))
        vocab_mod = importlib.import_module("flows.vocab_flow")
        vocab_cls = next(o for n, o in vars(vocab_mod).items()
                         if isinstance(o, type) and "_card_id" in o.__dict__)
        self.assertEqual(vocab_cls._card_id(None, "watch_1", "fwd"), "card_vocab_watch_1_fwd")


if __name__ == "__main__":
    unittest.main()


# ---- C 轮负向控制（v3 §6.2）：确定性拒收发生在任何事件落盘前 ----

class TestCNegativeControls(_AtomicityBase):
    def test_c1_stranded_fwd_card_at_v7_missing_branch(self) -> None:
        # 正向卡滞留在 V7（旧 V3→V7 路线遗留的 stranded 形）：评 2 缺钩
        # 应去 V5，但 V7→V5 边不存在 → 路由预检在写分前拦下，差分恰为 0。
        self._seed_word("c1word", hook="", example="")
        self._place_card("c1word", "V2", "V7")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        g0, u0, s0 = self._counts()
        with self.assertRaises(GateRejectedError) as cm:
            vf.v3_grade_forward(word="c1word", rating=2, now=self.now)
        self.assertIn("非法跃迁：vocab.V7 不允许直接跳至 V5", str(cm.exception))
        self.assertEqual(self._counts(), (g0, u0, s0))

    def test_c2_branch_removed_from_config(self) -> None:
        # staging config 临时删掉 V3→V4 边：评 1 应去 V4，路由预检拦下，差分 0。
        tmp_flows = self.tmp / "flows_no_v3v4"
        shutil.copytree(FLOWS_DIR, tmp_flows)
        vocab_path = tmp_flows / "vocab.json"
        cfg = json.loads(vocab_path.read_text(encoding="utf-8"))
        for st in cfg["stations"]:
            if st["station_id"] == "V3":
                st["branches"] = [b for b in st["branches"] if b["to"] != "V4"]
        vocab_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        self._seed_word("c2word", hook="h", example="c2word sentence here")
        self._place_card("c2word", "V2", "V3")
        vf = VocabFlow(self.store, flows_dir=tmp_flows)
        g0, u0, s0 = self._counts()
        with self.assertRaises(GateRejectedError) as cm:
            vf.v3_grade_forward(word="c2word", rating=1, now=self.now)
        self.assertIn("非法跃迁：vocab.V3 不允许直接跳至 V4", str(cm.exception))
        self.assertEqual(self._counts(), (g0, u0, s0))

    def test_c3_no_station_record_rejected_before_writing(self) -> None:
        # 词在单子上、但卡无任何过站记录：_current_station_for_card 在
        # 路由预检之前就以 VocabFlowError 拒收，差分恰为 0。
        self._seed_word("c3word", hook="h", example="c3word sentence here")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        g0, u0, s0 = self._counts()
        with self.assertRaises(Exception) as cm:
            vf.v3_grade_forward(word="c3word", rating=3, now=self.now)
        self.assertIn("卡无过站记录", str(cm.exception))
        self.assertEqual(self._counts(), (g0, u0, s0))
