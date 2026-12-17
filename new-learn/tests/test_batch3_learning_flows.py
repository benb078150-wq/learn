"""Batch 3 comprehensive credential tests for all 5 internal learning flows (Step 3, 32 stations).

Tests positive & negative gates for:
- Flow 2 Vocab (V1-V7): tier 1..7 preserved raw, ONLY tier==1 enters V7, brake valve (<=140/141-180/>180),
  rating==1 pulls due to today, V4 relearn, V5 hollow/Chinese/short example rejection,
  V6 nails (>=3 rating==1 enter, consecutive 2x rating==3 exit, rating 2 breaks streak!), V7 twice confirm.
- Flow 3 KP (K1-K7): character gate, empty checklist rejected, Ben override [自报·越门],
  3rd defer requires clear/split/drop, attempt on 未学习 rejected, empty verdict rejected,
  KP FSRS 14-day cap, K5 blind judge strips/rejects instant self-eval, unjudged never promotes,
  K6 rating==1 demotes to K4, K7 archive blocks all writes & unarchive restores prev_status.
- Flow 4 Stuck (S1-S6): >7d must_grid1, >=10d requires split/downgrade, S3 4-exit + half_done loop,
  S5 <2d close rejected, no-kp override required, fail loops S3, pass closes & graduates.
- Flow 5 Session (L1-L6): 1-byte protocol tamper rejected, missing opening_brief rejected (Problem 14),
  English grammar<6 & prompt-analysis gates, L4 prefill digital-trace only + REJECTS closing self-eval,
  L5 blocks activity without session/metric (Problem 5), unenriched weak word (Problem 11),
  pending relearn (Problem 1), owe cap=2 (ben_deferred exempt), rest shortcut -> L5 green.
- Flow 6 Weekly (W1-W6): quota back-calc with uncertainty intervals + C6 14-day forecast,
  calibration_delta stays disabled (<200 pairs), W2 <=3 sessions + monthly two-item hard handoffs +
  forced K5 blind-judge when mastered==0 (Problem 6), W4 rejects unbacked metric, W5 <=5 real handoffs,
  W6 score display-only (auto_quota_mutated == False).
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

from core.clock import TZ_SHANGHAI
from core.events import EventStore
from core.fsrs_adapter import new_card_json
from core.gate import GateRejectedError
from core.projections import rebuild_all, verify_synthetic_isolation
from core.runtime import get_runtime
from flows.kp_flow import KPFlow, KPFlowError
from flows.session_flow import SessionFlow, SessionFlowError, compute_file_sha256
from flows.stuck_flow import StuckFlow, StuckFlowError
from flows.vocab_flow import VocabFlow, VocabFlowError, brake_valve_cap
from flows.weekly_flow import WeeklyFlow, WeeklyFlowError


class TestBatch3LearningFlows(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_b3_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self.vocab = VocabFlow(self.store)
        self.kp = KPFlow(self.store)
        self.stuck = StuckFlow(self.store)
        self.session = SessionFlow(self.store)
        self.weekly = WeeklyFlow(self.store)
        self.day0 = datetime(2026, 12, 9, 20, 0, tzinfo=TZ_SHANGHAI)
        self._saved_clock = os.environ.get("STUDY_CLOCK")
        self._saved_clock_file = os.environ.get("STUDY_CLOCK_FILE")

    def tearDown(self) -> None:
        if self._saved_clock is None:
            os.environ.pop("STUDY_CLOCK", None)
        else:
            os.environ["STUDY_CLOCK"] = self._saved_clock
        if self._saved_clock_file is None:
            os.environ.pop("STUDY_CLOCK_FILE", None)
        else:
            os.environ["STUDY_CLOCK_FILE"] = self._saved_clock_file
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _set_mock_today(self, day: str) -> None:
        """2026-12-11 单子修法：V2 谓词按真实今天验 pick 日期；多日场景测试须
        把虚拟时钟拨到当前场景日，否则锁队 fan-out 的 V2→V3/V7/V6 会被拒。
        只在本文件背词测试的 assemble 处调用，tearDown 恢复环境变量。"""
        clock_file = self.tmp / "clock.json"
        clock_file.write_text(json.dumps({"now": f"{day}T20:00:00+08:00"}), encoding="utf-8")
        os.environ["STUDY_CLOCK"] = "mock"
        os.environ["STUDY_CLOCK_FILE"] = str(clock_file)

    def _card_station(self, flow: str, entity: str, card: str) -> str | None:
        cur = None
        for ev in self.store.iter_entity_events(flow, entity, include_synthetic=False, upcast=False):
            if ev.event_type == "station.passed" and ev.card_id == card:
                cur = ev.station_to or ev.station_from
        return cur

    def test_vocab_flow_tiers_1_to_7_relearn_quality_nails_and_reverse_gate(self) -> None:
        # V1: tiers 1..7 all accepted as raw data; tier 0 or 8 rejected
        self.vocab.v1_ingest_word(word="until", tier=1, meaning="直到", now=self.day0)
        self.vocab.v1_ingest_word(word="culture", tier=2, meaning="文化", now=self.day0)
        self.vocab.v1_ingest_word(word="obscure", tier=7, meaning="模糊的", now=self.day0)
        with self.assertRaises(VocabFlowError):
            self.vocab.v1_ingest_word(word="badtier", tier=8, meaning="坏层", now=self.day0)

        # V2 brake valve & tier==1 rev_new gate
        self.assertEqual(brake_valve_cap(140, 20), 20)
        self.assertEqual(brake_valve_cap(141, 20), 8)
        self.assertEqual(brake_valve_cap(181, 20), 0)
        self._set_mock_today("2026-12-09")
        q = self.vocab.v2_assemble_daily_queue(
            day="2026-12-09",
            daily_new_quota=20,
            due_fwd_words=["until"],
            due_rev_words=[],
            new_candidates=["culture"],
            rev_new_candidates=["until", "culture", "obscure"],  # culture(tier2) & obscure(tier7) MUST be excluded!
        )
        self.assertEqual(q["new_rev"], ["until"])
        # V2 fan-out gates each word's card out of V2 (per-direction entities)
        self.assertEqual(
            {(a["word"], a["direction"], a["to"]) for a in q["card_advances"]},
            {("until", "fwd", "V3"), ("culture", "fwd", "V3"), ("until", "rev", "V7")},
        )

        # V3 clue cap <=2
        with self.assertRaises(VocabFlowError):
            self.vocab.v3_grade_forward(word="until", rating=3, used_clue=True, now=self.day0)

        # V3 rating==1 pulls due back to TODAY (2026-12-09) & routes to V4
        _, res1 = self.vocab.v3_grade_forward(word="until", rating=1, now=self.day0)
        self.assertEqual(res1["due_after"], "2026-12-09")
        self.assertEqual(res1["next_station"], "V4")

        # V4 relearn routes to V5 because hook/example missing
        ev_v4 = self.vocab.v4_complete_relearn(word="until", relearn_rating=3, now=self.day0)
        self.assertEqual(ev_v4.station_to, "V5")

        # V5 quality gate rejects hollow, Chinese, short, missing-target examples
        for bad_hook, bad_ex in (
            ("", "Wait until the exam finishes completely."),
            ("钩子", "This until is good."),
            ("钩子", "Wait until tomorrow 中文."),
            ("钩子", "Wait until now."),
            ("钩子", "She walked to school every single morning."),
        ):
            with self.assertRaises(VocabFlowError):
                self.vocab.v5_enrich_weak_word(word="until", hook=bad_hook, example=bad_ex)

        # V5 valid enrich succeeds
        ev_v5 = self.vocab.v5_enrich_weak_word(
            word="until",
            hook="un(不)+til(到) -> 直到那个时刻才停",
            example="We must keep practicing daily until the final exam arrives.",
        )
        self.assertEqual(ev_v5.station_to, "V2")

        # Trigger V6 nails (2 more rating==1 -> total 3 rating==1)
        # Production rhythm: each grading day starts with a V2 assembly, and a
        # nail is worked (V6) before its grade so the card is back at V3.
        def assemble(day: str, nails: list | None = None) -> dict:
            self._set_mock_today(day)
            return self.vocab.v2_assemble_daily_queue(
                day=day, daily_new_quota=20, due_fwd_words=["until"], due_rev_words=[],
                new_candidates=[], rev_new_candidates=[], nails_words=nails or [],
            )

        def nail_session() -> tuple:
            return self.vocab.v6_nail_session_and_check_graduation(
                word="until", root_breakdown="un+til", confusable_contrast="until vs till"
            )

        assemble("2026-12-10")
        self.vocab.v3_grade_forward(word="until", rating=1, now=self.day0 + timedelta(days=1))
        ev_v4d1 = self.vocab.v4_complete_relearn(word="until", relearn_rating=3, now=self.day0 + timedelta(days=1))
        self.assertEqual(ev_v4d1.station_to, "V2")
        assemble("2026-12-11")
        _, res3 = self.vocab.v3_grade_forward(word="until", rating=1, now=self.day0 + timedelta(days=2))
        self.assertTrue(res3["is_nail"])
        self.assertEqual(res3["next_station"], "V6")

        # V6 not yet graduated (no 3-streak): card returns V6->V3 for re-grading
        ev_ng0, st_ng0 = nail_session()
        self.assertIsNone(ev_ng0)
        self.assertFalse(st_ng0["graduated"])
        self.assertEqual(st_ng0["next_station"], "V3")

        # V6 exit requires consecutive 2x rating==3; rating 2 breaks streak!
        assemble("2026-12-12", nails=["until"])
        ev_ng1, st_ng1 = nail_session()
        self.assertIsNone(ev_ng1)
        self.assertEqual(st_ng1["next_station"], "V3")
        self.vocab.v3_grade_forward(word="until", rating=3, now=self.day0 + timedelta(days=3))
        assemble("2026-12-13", nails=["until"])
        ev_ng2, st_ng2 = nail_session()
        self.assertIsNone(ev_ng2)
        self.assertEqual(st_ng2["next_station"], "V3")
        self.vocab.v3_grade_forward(word="until", rating=2, now=self.day0 + timedelta(days=4))  # breaks streak!
        ev_not_grad, st_not = self.vocab.v6_nail_session_and_check_graduation(
            word="until", root_breakdown="un+til", confusable_contrast="until vs till"
        )
        self.assertIsNone(ev_not_grad)
        self.assertFalse(st_not["graduated"])
        self.assertEqual(st_not["next_station"], "V3")

        # Two consecutive rating==3 graduates from V6 -> V2!
        assemble("2026-12-14", nails=["until"])
        ev_ng3, st_ng3 = nail_session()
        self.assertIsNone(ev_ng3)
        self.assertEqual(st_ng3["next_station"], "V3")
        self.vocab.v3_grade_forward(word="until", rating=3, now=self.day0 + timedelta(days=5))
        assemble("2026-12-15", nails=["until"])
        ev_ng4, st_ng4 = nail_session()
        self.assertIsNone(ev_ng4)
        self.assertEqual(st_ng4["next_station"], "V3")
        self.vocab.v3_grade_forward(word="until", rating=3, now=self.day0 + timedelta(days=6))
        ev_grad, st_grad = self.vocab.v6_nail_session_and_check_graduation(
            word="until", root_breakdown="un+til", confusable_contrast="until vs till"
        )
        self.assertEqual(ev_grad.station_to, "V2")
        self.assertTrue(st_grad["graduated"])

        # V7 reverse spelling: tier 2 & tier 7 PHYSICALLY BLOCKED; tier 1 miss requires twice_spelling_confirmed
        with self.assertRaises(VocabFlowError):
            self.vocab.v7_grade_reverse(word="culture", rating=3, now=self.day0)
        with self.assertRaises(VocabFlowError):
            self.vocab.v7_grade_reverse(word="obscure", rating=3, now=self.day0)
        with self.assertRaises(VocabFlowError):
            self.vocab.v7_grade_reverse(word="until", rating=1, twice_spelling_confirmed=False, now=self.day0)
        ev_v7, res_v7 = self.vocab.v7_grade_reverse(
            word="until", rating=1, twice_spelling_confirmed=True, spelling_attempts_trace=["until", "until"], now=self.day0
        )
        self.assertEqual(ev_v7.evidence_kind, "self_report")
        self.assertEqual(res_v7["rev_due_after"], "2026-12-09")  # pulled back to today!

    def test_vocab_brake_valve_caps_reverse_new_cards(self) -> None:
        # 2026-12-14 ⑨修法：反向新卡 = min(10, 阀给定额)。到期队列直通，不受阀管。
        # 负载用同一到期词重复计数来模拟（阀只读 len(due_fwd)+len(due_rev)），
        # 避免为测一档阀而入库 200 个词；反向候选是 10 个真实 tier-1 词。
        words = [f"rev{i}" for i in range(10)]
        for w in words:
            self.vocab.v1_ingest_word(word=w, tier=1, meaning=f"{w}的含义", now=self.day0)
        self.vocab.v1_ingest_word(word="dueword", tier=2, meaning="到期词", now=self.day0)

        # 负载 150（141-180 档，阀给 8）：反向新卡最多 8 个。
        self._set_mock_today("2026-12-09")
        q = self.vocab.v2_assemble_daily_queue(
            day="2026-12-09", daily_new_quota=20,
            due_fwd_words=["dueword"] * 150, due_rev_words=[],
            new_candidates=[], rev_new_candidates=words,
        )
        self.assertEqual(q["due_load"], 150)
        self.assertEqual(q["effective_new_cap"], 8)
        self.assertEqual(q["effective_rev_new_cap"], 8)
        self.assertEqual(q["new_rev"], words[:8])

        # 负载 200（>180 档，阀给 0）：反向新卡 0 个。
        self._set_mock_today("2026-12-10")
        q2 = self.vocab.v2_assemble_daily_queue(
            day="2026-12-10", daily_new_quota=20,
            due_fwd_words=["dueword"] * 200, due_rev_words=[],
            new_candidates=[], rev_new_candidates=words,
        )
        self.assertEqual(q2["due_load"], 200)
        self.assertEqual(q2["effective_new_cap"], 0)
        self.assertEqual(q2["effective_rev_new_cap"], 0)
        self.assertEqual(q2["new_rev"], [])

        # 负载小（<=140 档，阀给满 20）：反向新卡仍为硬帽 10 个。
        self._set_mock_today("2026-12-11")
        q3 = self.vocab.v2_assemble_daily_queue(
            day="2026-12-11", daily_new_quota=20,
            due_fwd_words=["dueword"], due_rev_words=[],
            new_candidates=[], rev_new_candidates=words,
        )
        self.assertEqual(q3["effective_new_cap"], 20)
        self.assertEqual(q3["effective_rev_new_cap"], 10)
        self.assertEqual(q3["new_rev"], words)

    def test_vocab_stranded_cards_act_from_current_station(self) -> None:
        # 2026-12-11 修：评分/回炉/补例句不再硬编码 from_station。真实场次是
        # “钉子户置顶后直接评分”，不先跑 V6 专项——卡停在 V6（锁队列置顶、
        # 评分路由送进）或 V4（待回炉）时，硬编码 V3/V7/V4/V5 会被门卫以
        # “站序错位”拒绝（分和事件照落、戳失败；活库实测 42 张卡滞留 V6、
        # 14 张卡滞留 V4，V6 出站记录 0 条）。修后动作从卡的当前站出发。
        def station_of(card_id: str) -> str | None:
            st = self.store.latest_card_station_passed("vocab", card_id, include_synthetic=False)
            return (st.station_to or st.station_from) if st is not None else None

        def assemble(day: str, due_fwd=None, due_rev=None, nails=None) -> dict:
            self._set_mock_today(day)
            return self.vocab.v2_assemble_daily_queue(
                day=day, daily_new_quota=20,
                due_fwd_words=due_fwd or [], due_rev_words=due_rev or [],
                new_candidates=[], rev_new_candidates=[], nails_words=nails or [],
            )

        # 先把 until 养成钉子户：3 次评 1（中间回炉+补例句走正常站）
        self.vocab.v1_ingest_word(word="until", tier=1, meaning="直到", now=self.day0)
        assemble("2026-12-09", due_fwd=["until"])
        self.vocab.v3_grade_forward(word="until", rating=1, now=self.day0)
        self.vocab.v4_complete_relearn(word="until", relearn_rating=3, now=self.day0)
        self.vocab.v5_enrich_weak_word(
            word="until", hook="un(不)+til(到) -> 直到那个时刻才停",
            example="We must keep practicing daily until the final exam arrives.",
        )
        assemble("2026-12-10", due_fwd=["until"])
        self.vocab.v3_grade_forward(word="until", rating=1, now=self.day0 + timedelta(days=1))
        self.vocab.v4_complete_relearn(word="until", relearn_rating=3, now=self.day0 + timedelta(days=1))
        assemble("2026-12-11", due_fwd=["until"])
        self.vocab.v3_grade_forward(word="until", rating=1, now=self.day0 + timedelta(days=2))
        self.assertEqual(station_of("card_vocab_until_fwd"), "V6")

        # 锁队列置顶后直接评分（不跑 V6 专项）：钉子户优先路由，评 3 与评 1
        # 都留 V6（评 1 不去 V4——去 V4 的是未成钉子户的词，见 culture 段）
        assemble("2026-12-12", due_fwd=["until"], nails=["until"])
        self.assertEqual(station_of("card_vocab_until_fwd"), "V6")
        _, res = self.vocab.v3_grade_forward(word="until", rating=3, now=self.day0 + timedelta(days=3))
        self.assertEqual(res["next_station"], "V6")
        self.assertEqual(station_of("card_vocab_until_fwd"), "V6")
        _, res = self.vocab.v3_grade_forward(word="until", rating=1, now=self.day0 + timedelta(days=3))
        self.assertEqual(res["next_station"], "V6")
        self.assertEqual(station_of("card_vocab_until_fwd"), "V6")

        # 回炉直接从 V6 出发（soon 当晚的情形：回炉时卡仍在 V6），两次都落 V6
        ev = self.vocab.v4_complete_relearn(word="until", relearn_rating=3, now=self.day0 + timedelta(days=3))
        self.assertEqual(ev.station_to, "V6")
        ev = self.vocab.v4_complete_relearn(word="until", relearn_rating=3, now=self.day0 + timedelta(days=3))
        self.assertEqual(ev.station_to, "V6")
        self.assertEqual(station_of("card_vocab_until_fwd"), "V6")

        # 缺钩子的钉子户 culture：V4 卡连评 1 走 V4->V4 自环，第三次成
        # 钉子户进 V6；回炉时缺钩子分流去 V5，补完例句后钉子户回 V6
        self.vocab.v1_ingest_word(word="culture", tier=2, meaning="文化", now=self.day0)
        assemble("2026-12-10", due_fwd=["culture"])
        self.vocab.v3_grade_forward(word="culture", rating=1, now=self.day0 + timedelta(days=1))
        self.assertEqual(station_of("card_vocab_culture_fwd"), "V4")
        self.vocab.v3_grade_forward(word="culture", rating=1, now=self.day0 + timedelta(days=1))
        self.assertEqual(station_of("card_vocab_culture_fwd"), "V4")
        self.vocab.v3_grade_forward(word="culture", rating=1, now=self.day0 + timedelta(days=1))
        self.assertEqual(station_of("card_vocab_culture_fwd"), "V6")
        ev = self.vocab.v4_complete_relearn(word="culture", relearn_rating=3, now=self.day0 + timedelta(days=1))
        self.assertEqual(ev.station_to, "V5")
        self.assertEqual(station_of("card_vocab_culture_fwd"), "V5")
        ev = self.vocab.v5_enrich_weak_word(
            word="culture", hook="cult(耕)+ure -> 文化是耕出来的",
            example="Every culture keeps its own stories and old songs alive.",
        )
        self.assertEqual(ev.station_to, "V6")
        self.assertEqual(station_of("card_vocab_culture_fwd"), "V6")

        # 补例句：卡在 V4 时直接 enrich（2026-12-10 的 11 次失败同款）
        self.vocab.v1_ingest_word(word="absent", tier=3, meaning="缺席的", now=self.day0)
        assemble("2026-12-11", due_fwd=["absent"])
        self.vocab.v3_grade_forward(word="absent", rating=1, now=self.day0 + timedelta(days=2))
        self.assertEqual(station_of("card_vocab_absent_fwd"), "V4")
        ev = self.vocab.v5_enrich_weak_word(
            word="absent", hook="ab(离开)+sent(在场) -> 不在场",
            example="Three students were absent from class yesterday morning.",
        )
        self.assertEqual(ev.station_to, "V2")

        # V5 卡再评 1 去 V4（补例句被跳过、次日重评的路径）
        self.vocab.v1_ingest_word(word="bare", tier=3, meaning="光秃的", now=self.day0)
        assemble("2026-12-12", due_fwd=["bare"])
        self.vocab.v3_grade_forward(word="bare", rating=1, now=self.day0 + timedelta(days=3))
        self.vocab.v4_complete_relearn(word="bare", relearn_rating=3, now=self.day0 + timedelta(days=3))
        self.assertEqual(station_of("card_vocab_bare_fwd"), "V5")
        self.vocab.v3_grade_forward(word="bare", rating=1, now=self.day0 + timedelta(days=3))
        self.assertEqual(station_of("card_vocab_bare_fwd"), "V4")

        # 反向卡同样：3 次评 1 成钉子户进 V6 后，直接评反向 3 分留 V6
        for i, day in enumerate(("2026-12-13", "2026-12-14", "2026-12-15")):
            assemble(day, due_rev=["until"])
            self.vocab.v7_grade_reverse(
                word="until", rating=1, twice_spelling_confirmed=True,
                spelling_attempts_trace=["until", "until"], now=self.day0 + timedelta(days=4 + i),
            )
            if i < 2:
                self.vocab.v4_complete_relearn(
                    word="until", direction="rev", relearn_rating=3, now=self.day0 + timedelta(days=4 + i)
                )
        self.assertEqual(station_of("card_vocab_until_rev"), "V6")
        assemble("2026-12-16", due_rev=["until"], nails=["until"])
        _, res = self.vocab.v7_grade_reverse(word="until", rating=3, now=self.day0 + timedelta(days=7))
        self.assertEqual(res["next_station"], "V6")
        self.assertEqual(station_of("card_vocab_until_rev"), "V6")

        # 防护仍在：没锁队列的 V2 卡直接评分仍被拒绝（2026-12-11 单子修法后，
        # 单子校验比门卫更早拦住：VocabFlowError，不落分。2026-12-14 补 V2->V2
        # 边后门卫不再是第二道防线——单子校验是唯一防线；V2->V2 谓词为空，
        # 因回炉/补例句从 V2 出发时最新评分可能是旧的 1 分，不能按评分卡）。
        self.vocab.v1_ingest_word(word="obscure", tier=7, meaning="模糊的", now=self.day0)
        self.assertEqual(station_of("card_vocab_obscure_fwd"), "V2")
        with self.assertRaises(VocabFlowError) as cm:
            self.vocab.v3_grade_forward(word="obscure", rating=3, now=self.day0)
        self.assertIn("不在今天", str(cm.exception))
        self.assertEqual(
            sum(1 for ev in self.store.iter_entity_events("vocab", "word:obscure:fwd", include_synthetic=False, upcast=False)
                if ev.event_type == "vocab.graded"),
            0,
        )

        # 防护仍在：迁移来的卡无任何过站记录，先锁队列（不是静默放过）
        ghost_card = new_card_json(self.day0)
        self.store.append(
            flow_id="vocab", entity_id="word:ghost", card_id="card_vocab_ghost_fwd",
            event_type="vocab.word_upserted", station_from="V1", station_to="V1",
            actor="script", evidence_kind="verified",
            payload={"word": "ghost", "phonetic": "", "meaning": "幽灵",
                     "fsrs_card": ghost_card, "introduced": 0, "due": None,
                     "example": "", "hook": "", "rev_card": ghost_card,
                     "rev_introduced": 0, "rev_due": None, "tier": 1, "rev_eligible": True},
        )
        with self.assertRaises(VocabFlowError):
            self.vocab.v3_grade_forward(word="ghost", rating=3, now=self.day0)

    def test_kp_flow_checklist_defer3_blind_judge_and_archive_freeze(self) -> None:
        # K1 title gate & syllabus gate
        with self.assertRaises(KPFlowError):
            self.kp.k1_create_kp(kp_id="kp_bad1", subject="math", title="极限|导数", now=self.day0)
        with self.assertRaises(KPFlowError):
            self.kp.k1_create_kp(kp_id="kp_bad2", subject="math", title="超纲拓扑", in_shandong_syllabus=False, now=self.day0)

        self.kp.k1_create_kp(kp_id="kp_lim", subject="math", title="洛必达法则", now=self.day0)

        # K4 attempt on 未学习 MUST be blocked
        with self.assertRaises(KPFlowError):
            self.kp.k4_log_attempt(kp_id="kp_lim", question="q", answer="a", result="right", hint_level=0, verdict="ok", now=self.day0)

        # K2 empty checklist blocked; valid checklist passes
        with self.assertRaises(KPFlowError):
            self.kp.k2_pull_block_checklist(kp_id="kp_lim", items=[], source="ledger")
        self.assertEqual(
            self.kp.k2_pull_block_checklist(kp_id="kp_lim", items=["0/0型", "∞/∞型"], source="ledger").station_to, "K3"
        )

        # K3 3rd deferral without choice MUST be blocked; split loops K2
        with self.assertRaises(KPFlowError):
            self.kp.k3_activate_taught(
                kp_id="kp_lim", unchecked_count=1, defer_until="2026-12-12", defer_count=2, defer_choice=None, now=self.day0
            )
        self.assertEqual(
            self.kp.k3_activate_taught(kp_id="kp_lim", unchecked_count=0, now=self.day0).station_to, "K4"
        )

        # K4 empty verdict blocked; 2 independent right attempts advance to K5 & respect 14d FSRS cap
        with self.assertRaises(KPFlowError):
            self.kp.k4_log_attempt(kp_id="kp_lim", question="q1", answer="a1", result="right", hint_level=0, verdict="", now=self.day0)
        r1 = self.kp.k4_log_attempt(kp_id="kp_lim", question="q1", answer="a1", result="right", hint_level=0, verdict="独立解出", now=self.day0)
        self.assertFalse(r1["advanced_to_k5"])
        r2 = self.kp.k4_log_attempt(kp_id="kp_lim", question="q2", answer="a2", result="right", hint_level=0, verdict="变式独立解出", now=self.day0 + timedelta(days=1))
        self.assertTrue(r2["advanced_to_k5"])

        # K5 blind judge MUST reject instant self-eval leakage; unjudged MUST NOT promote!
        with self.assertRaises(KPFlowError):
            self.kp.k5_blind_judge(
                kp_id="kp_lim",
                judge_session_id="jg_1",
                judge_input_payload={"question": "q", "answer": "a", "instant_self_eval": 5},
                rubrics={"unprompted_recall": True, "explain_conditions": True, "independent_apply": True, "distinguish_confusables": True},
            )
        unj = self.kp.k5_blind_judge(
            kp_id="kp_lim", judge_session_id="", judge_input_payload={"question": "q", "answer": "a"}, rubrics=None, unavailable=True
        )
        self.assertFalse(unj["promoted"])

        # Positive K5 -> K6 已掌握!
        ok_j = self.kp.k5_blind_judge(
            kp_id="kp_lim",
            judge_session_id="jg_clean_01",
            judge_input_payload={"question": "q", "answer": "a"},
            rubrics={"unprompted_recall": True, "explain_conditions": True, "independent_apply": True, "distinguish_confusables": True},
            now=self.day0 + timedelta(days=2),
        )
        self.assertTrue(ok_j["promoted"])
        self.assertEqual(self.kp.get_kp_state("kp_lim")["status"], "已掌握")

        # K6 rating==1 demotes to 需复习 -> K4
        dem = self.kp.k6_delayed_review(kp_id="kp_lim", rating=1, now=self.day0 + timedelta(days=5))
        self.assertTrue(dem["demoted"])
        self.assertEqual(self.kp.get_kp_state("kp_lim")["status"], "需复习")

        # K7 archive blocks all writes; unarchive restores prev_status ('需复习')
        self.kp.k7_archive(kp_id="kp_lim", reason="测试归档", now=self.day0 + timedelta(days=6))
        with self.assertRaises(KPFlowError):
            self.kp.k4_log_attempt(kp_id="kp_lim", question="q3", answer="a3", result="right", hint_level=0, verdict="ok")
        with self.assertRaises(KPFlowError):
            self.kp.k1_rename_kp(kp_id="kp_lim", new_title="改名")
        self.kp.k7_unarchive(kp_id="kp_lim", now=self.day0 + timedelta(days=7))
        self.assertEqual(self.kp.get_kp_state("kp_lim")["status"], "需复习")

    def test_kp_blind_judge_fail_loops_back_to_k4(self) -> None:
        # Drive a second KP to K5, then fail one rubric: K5->K4 through the gate
        self.kp.k1_create_kp(kp_id="kp_fail", subject="math", title="换元积分法", now=self.day0)
        self.kp.k2_pull_block_checklist(kp_id="kp_fail", items=["三角代换", "根式代换"], source="ledger")
        self.kp.k3_activate_taught(kp_id="kp_fail", unchecked_count=0, now=self.day0)
        self.kp.k4_log_attempt(kp_id="kp_fail", question="q1", answer="a1", result="right", hint_level=0, verdict="独立解出", now=self.day0)
        r2 = self.kp.k4_log_attempt(kp_id="kp_fail", question="q2", answer="a2", result="right", hint_level=0, verdict="变式独立解出", now=self.day0 + timedelta(days=1))
        self.assertTrue(r2["advanced_to_k5"])
        fail = self.kp.k5_blind_judge(
            kp_id="kp_fail",
            judge_session_id="jg_fail_01",
            judge_input_payload={"question": "q", "answer": "a"},
            rubrics={"unprompted_recall": True, "explain_conditions": False, "independent_apply": True, "distinguish_confusables": True},
            now=self.day0 + timedelta(days=2),
        )
        self.assertEqual(fail["outcome"], "failed")
        self.assertFalse(fail["promoted"])
        self.assertEqual(fail["failed_rubrics"], ["explain_conditions"])
        self.assertEqual(self._card_station("kp", "kp_fail", "card_kp_kp_fail"), "K4")
        # Back in practice: one more independent right attempt re-enters K5
        r3 = self.kp.k4_log_attempt(kp_id="kp_fail", question="q3", answer="a3", result="right", hint_level=0, verdict="再次独立解出", now=self.day0 + timedelta(days=3))
        self.assertTrue(r3["advanced_to_k5"])

    def test_stuck_flow_aging_10d_half_done_and_2d_delay_recheck(self) -> None:
        self.stuck.s1_ingest(stuck_id="stk_01", subject="math", title="分部积分相消", kp_id="kp_int", now=self.day0)
        # S2 >=10d requires split or downgrade
        with self.assertRaises(StuckFlowError):
            self.stuck.s2_triage(stuck_id="stk_01", now=self.day0 + timedelta(days=10))
        tr = self.stuck.s2_triage(stuck_id="stk_01", now=self.day0 + timedelta(days=8))
        self.assertTrue(tr["must_grid1_tonight"])

        # S3 half_done sleep gate locks next night Grid 1 #1
        hd = self.stuck.s3_complete_deep_dive(
            stuck_id="stk_01", variant_attempt_right=False, variant_hint_level=1, variant_verdict="",
            oral_retell_and_contrast_note="", recheck_at="", half_done=True, now=self.day0
        )
        self.assertTrue(hd["locks_next_night_grid1_first_slot"])

        # S3 valid 4 exits -> S4 (recheck_at 2 days later)
        s3_res = self.stuck.s3_complete_deep_dive(
            stuck_id="stk_01",
            variant_attempt_right=True,
            variant_hint_level=0,
            variant_verdict="变式独立解出",
            oral_retell_and_contrast_note="合书复述清且区分换元法",
            recheck_at="2026-12-11",
            now=self.day0,
        )
        self.assertEqual(s3_res["next_station"], "S4")
        self.assertFalse(s3_res["cross_checkable"])  # 口头复述天生无第二来源

        # S5 <2d close MUST be blocked
        with self.assertRaises(StuckFlowError):
            self.stuck.s5_delayed_recheck(stuck_id="stk_01", rating=3, now=self.day0 + timedelta(days=1))

        # S4 due at day+2 -> S5 pass -> S6 END
        self.assertTrue(self.stuck.s4_check_recheck_due(stuck_id="stk_01", now=self.day0 + timedelta(days=2))["due_now"])
        s5_ok = self.stuck.s5_delayed_recheck(stuck_id="stk_01", rating=3, now=self.day0 + timedelta(days=2))
        self.assertTrue(s5_ok["graduated"])

    def test_stuck_recheck_fail_loops_back_to_s3(self) -> None:
        # Drive a second stuck point to S5, then fail the delayed recheck:
        # S5->S3 through the gate, and deep-dive works again from S3.
        self.stuck.s1_ingest(stuck_id="stk_02", subject="math", title="洛必达误用", kp_id="kp_lim", now=self.day0)
        self.stuck.s2_triage(stuck_id="stk_02", now=self.day0 + timedelta(days=1))
        self.stuck.s3_complete_deep_dive(
            stuck_id="stk_02", variant_attempt_right=True, variant_hint_level=0, variant_verdict="变式独立解出",
            oral_retell_and_contrast_note="合书复述清且区分洛必达与等价无穷小", recheck_at="2026-12-11", now=self.day0,
        )
        self.assertTrue(self.stuck.s4_check_recheck_due(stuck_id="stk_02", now=self.day0 + timedelta(days=2))["due_now"])
        fail = self.stuck.s5_delayed_recheck(stuck_id="stk_02", rating=2, now=self.day0 + timedelta(days=2))
        self.assertFalse(fail["passed"])
        self.assertEqual(fail["next_station"], "S3")
        self.assertEqual(self._card_station("stuck", "stk_02", "card_stuck_stk_02"), "S3")
        self.assertEqual(self.stuck.get_stuck_state("stk_02")["status"], "open")
        redo = self.stuck.s3_complete_deep_dive(
            stuck_id="stk_02", variant_attempt_right=True, variant_hint_level=0, variant_verdict="二次变式独立解出",
            oral_retell_and_contrast_note="复述清且区分", recheck_at="2026-12-14", now=self.day0 + timedelta(days=2),
        )
        self.assertEqual(redo["next_station"], "S4")

    def test_session_flow_kills_problems_3_5_11_14_and_closing_self_eval(self) -> None:
        proto = self.tmp / "protocol.md"
        proto.write_text("两条腿协议 v1", encoding="utf-8")
        good_sha = compute_file_sha256(proto)

        # L1 1-byte tamper rejected!
        proto.write_text("两条腿协议 v1!", encoding="utf-8")
        with self.assertRaises(SessionFlowError):
            self.session.l1_open_session(
                session_id="ses_bad", session_type="evening", protocol_file=proto, expected_protocol_sha256=good_sha
            )
        proto.write_text("两条腿协议 v1", encoding="utf-8")

        # L1 English double gate
        with self.assertRaises(SessionFlowError):
            self.session.l1_open_session(
                session_id="ses_eng1", session_type="english", protocol_file=proto, expected_protocol_sha256=good_sha,
                english_grammar_passed=5, english_wants_reading=True,
            )
        with self.assertRaises(SessionFlowError):
            self.session.l1_open_session(
                session_id="ses_eng2", session_type="english", protocol_file=proto, expected_protocol_sha256=good_sha,
                english_grammar_passed=10, english_prompt_analysis_passed=False, english_wants_full_essay=True,
            )

        # L1 missing opening_brief on evening rejected (Problem 14)
        with self.assertRaises(SessionFlowError):
            self.session.l1_open_session(
                session_id="ses_nobrief", session_type="evening", protocol_file=proto, expected_protocol_sha256=good_sha,
                opening_brief_generated=False,
            )

        # Positive evening session L1 (with delayed calibration recorded, NOT fed to W1) -> L2 -> L3
        l1 = self.session.l1_open_session(
            session_id="ses_01",
            session_type="evening",
            protocol_file=proto,
            expected_protocol_sha256=good_sha,
            delayed_calibration_pair={"entity_id": "kp_lim", "predicted_score": 0.9, "actual_score": 0.6},
            now=self.day0,
        )
        self.assertEqual(l1["next_station"], "L2")
        self.session.l2_mindmap_check(session_id="ses_01", minutes=12.0, type2_gaps=[{"subject": "math", "title": "介值变式"}], now=self.day0)
        self.session.l3_record_units(
            session_id="ses_01",
            grid_entries=[{"grid": "grid1", "minutes": 30.0}, {"grid": "grid5", "minutes": 0.0, "skipped": "sleep_gate"}],
            now=self.day0,
        )

        # Problem 5 + 1 + 11 check: log a rating==1 vocab word with no relearn & no enrich, and NO session/metric yet
        self.vocab.v1_ingest_word(word="warm", tier=1, meaning="温暖的", now=self.day0)
        self._set_mock_today("2026-12-09")
        self.vocab.v2_assemble_daily_queue(
            day="2026-12-09", daily_new_quota=20, due_fwd_words=["warm"], due_rev_words=[],
            new_candidates=[], rev_new_candidates=[],
        )
        self.vocab.v3_grade_forward(word="warm", rating=1, now=self.day0)
        with self.assertRaises(SessionFlowError) as cm:
            self.session.l5_closing_audit(session_id="ses_01", day="2026-12-09", now=self.day0)
        err_msg = str(cm.exception)
        self.assertIn("activity_no_session_or_metric", err_msg)
        self.assertIn("vocab_relearn_pending", err_msg)
        self.assertIn("vocab_weak_unenriched", err_msg)

        # L4 rejects instant closing self-eval!
        with self.assertRaises(SessionFlowError):
            self.session.l4_prefill_and_log_closing(
                session_id="ses_01", subject="evening", summary="ok", metric_name="evening_done", metric_value=1.0,
                extra_closing_fields={"instant_self_eval": 4}, now=self.day0
            )

        # Resolve relearn + enrich + L4 closing -> L5 passes -> L6 summary!
        self.vocab.v4_complete_relearn(word="warm", relearn_rating=3, now=self.day0)
        self.vocab.v5_enrich_weak_word(
            word="warm", hook="w+arm 抱臂取暖", example="The warm sunshine made the winter afternoon very comfortable."
        )
        l4 = self.session.l4_prefill_and_log_closing(
            session_id="ses_01", subject="evening", summary="完成晚间场", metric_name="evening_done", metric_value=1.0, now=self.day0
        )
        self.assertEqual(l4["draft"]["scope"], "digital_trace_only")
        self.assertEqual(l4["draft"]["vocab_graded_today"], 1)

        l5 = self.session.l5_closing_audit(session_id="ses_01", day="2026-12-09", now=self.day0)
        self.assertTrue(l5["passed"])
        l6 = self.session.l6_archive_summary(session_id="ses_01", day="2026-12-09", now=self.day0)
        self.assertEqual(len(l6["lines"]), 5)

        # Owe cap check: max 2 active non-exempt, ben_deferred exempt
        self.session.l5_record_owe(day="2026-12-09", check_name="c1", reason="checker_bug", now=self.day0)
        self.session.l5_record_owe(day="2026-12-09", check_name="c2", reason="source_unavailable", now=self.day0)
        with self.assertRaises(SessionFlowError):
            self.session.l5_record_owe(day="2026-12-09", check_name="c3", reason="checker_bug", now=self.day0)
        # ben_deferred is exempt from cap!
        self.session.l5_record_owe(day="2026-12-09", check_name="c4", reason="ben_deferred", now=self.day0)

    def test_weekly_flow_quota_c6_problem6_blind_force_and_score_display_only(self) -> None:
        # W1 back-calculation + C6 14d forecast + calibration disabled (<200 pairs)
        w1 = self.weekly.w1_recompute_quota(
            day="2026-12-09",
            exam_date="2027-03-27",
            subject_states=[
                {"subject": "math", "exam_weight": 100, "mastery_prob": 0.4, "sample_count": 30},
                {"subject": "english", "exam_weight": 100, "mastery_prob": 0.65, "sample_count": 120},
            ],
            due_dates_14d=["2026-12-09", "2026-12-10", "2026-12-10"],
            now=self.day0,
        )
        self.assertEqual(w1["ranked_suggestions"][0]["subject"], "math")
        self.assertEqual(len(w1["ranked_suggestions"][0]["uncertainty_interval"]), 2)
        self.assertEqual(w1["forecast_14d"]["2026-12-10"], 2)
        self.assertFalse(w1["calibration_feed_enabled"])

        # W2 rejects >3 evening slots; forces monthly two items & K5 blind judge when mastered==0!
        with self.assertRaises(WeeklyFlowError):
            self.weekly.w2_dispatch_weekly_tasks(
                week_id="2026-W50",
                session_slots=[{"tasks": ["a"]}] * 4,
                days_since_cold_test=None,
                days_since_full_essay=None,
                mastered_kp_count=0,
            )
        w2 = self.weekly.w2_dispatch_weekly_tasks(
            week_id="2026-W50",
            session_slots=[{"tasks": ["英"]}, {"tasks": ["数"]}, {"tasks": ["计"]}],
            days_since_cold_test=None,
            days_since_full_essay=35,
            mastered_kp_count=0,
            oldest_practicing_kp_7d="kp_old_01",
            now=self.day0,
        )
        self.assertEqual(set(w2["monthly_forced"]), {"word_cold_test", "full_essay_timed"})
        self.assertEqual(w2["forced_blind_kp"], "kp_old_01")

        # W3 & W4 (unbacked metric rejected)
        w3 = self.weekly.w3_midweek_track(week_id="2026-W50", weekly_stuck_added=2, vocab_due_rising_weeks=2, now=self.day0)
        self.assertEqual(set(w3["anomalies"]), {"weekly_stuck_under_3", "vocab_due_backlog_rising_2w"})
        with self.assertRaises(WeeklyFlowError):
            self.weekly.w4_leg_check(week_id="2026-W50", metrics_with_sources=[{"name": "fake", "value": 99, "source_query": ""}])
        self.weekly.w4_leg_check(
            week_id="2026-W50",
            metrics_with_sources=[{"name": "graduated_kp", "value": 1, "source_query": "SELECT COUNT(*) FROM proj_kps WHERE status='已掌握'"}],
            biweekly_due=True,
            now=self.day0,
        )

        # W5 <=5 items, no lip-service (must target rules.R1 or session.L1)
        with self.assertRaises(WeeklyFlowError):
            self.weekly.w5_biweekly_review(review_id="rev_1218", adjustments=[{"title": "口头排下周", "target": "mouth_only"}])
        w5 = self.weekly.w5_biweekly_review(
            review_id="rev_1218",
            adjustments=[{"title": "补月度冷测", "target": "session.L1"}],
            now=self.day0,
        )
        self.assertEqual(len(w5["handoff_ids"]), 1)

        # W6 score recorded & displayed ONLY (never auto-mutates quota)
        w6 = self.weekly.w6_record_exam_score(
            exam_id="mock_1",
            exam_name="一模",
            scores_by_subject={"math": 75, "english": 72, "computer": 80, "chinese": 78},
            weak_question_types=["高数证明", "英语阅读细节"],
            now=self.day0,
        )
        self.assertEqual(w6["total_score"], 305.0)
        self.assertFalse(w6["auto_quota_mutated"])

        # Final projection rebuild & synthetic isolation check
        rebuild_all(self.ctx.events_db, self.ctx.projections_db)
        self.assertEqual(verify_synthetic_isolation(self.ctx.events_db, self.ctx.projections_db), [])


if __name__ == "__main__":
    unittest.main()
