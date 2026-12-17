"""V2 pick 凭证缺口 · 单子修法回归单测（2026-12-11）。

覆盖定稿方案（~/workspace/goals/goal-8/files/V2-pick凭证缺口-修正修法-2026-12-11.md）：
1. 谓词层：昨天的 pick 不让 V2 出站，今天的 pick 放行。
2. 流层：昨天挑过、今天不锁评 3 → 拒收 + 审计事件 + 分不落（无 graded、
   FSRS 卡不变）；锁了再评过；同一天评 1 → 回炉 → 重答评 3 能过；
   回炉无单子能过；合成探针 pick 不作数（探针本身不走 v3/v7，不受影响）。
3. 盯守条件层：今天有背词动作无当天锁队 → 条件 True；有当天锁队 → False。

时间口径：虚拟时钟（STUDY_CLOCK=mock）拨到场景日；评分动作的日期取
其 now 参数，门卫 V2 谓词的“今天”取虚拟时钟。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.clock import TZ_SHANGHAI
from core.evaluators import compute_condition_states
from core.events import EventStore
from core.gate import GateRejectedError
from core.projections import rebuild_all
from core.runtime import get_runtime
from flows.vocab_flow import VocabFlow, VocabFlowError

YESTERDAY = "2026-12-10"
TODAY = "2026-12-11"


def _dt(day: str, hour: int = 20) -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:00:00+08:00")


class TestVocabTodayManifest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_manifest_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self.vocab = VocabFlow(self.store)
        self._saved_clock = os.environ.get("STUDY_CLOCK")
        self._saved_clock_file = os.environ.get("STUDY_CLOCK_FILE")
        self._clock_file = self.tmp / "clock.json"
        self._set_mock_day(TODAY)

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

    def _set_mock_day(self, day: str) -> None:
        self._clock_file.write_text(json.dumps({"now": f"{day}T20:00:00+08:00"}), encoding="utf-8")
        os.environ["STUDY_CLOCK"] = "mock"
        os.environ["STUDY_CLOCK_FILE"] = str(self._clock_file)

    def _count(self, word: str, direction: str, event_type: str) -> int:
        return sum(
            1
            for ev in self.store.iter_entity_events(
                "vocab", f"word:{word}:{direction}", include_synthetic=False, upcast=False
            )
            if ev.event_type == event_type
        )

    def _lock(self, day: str, word: str = "of") -> dict:
        """当天锁队（真实入口）：mock 拨到当天，pick 日期即当天。"""
        self._set_mock_day(day)
        return self.vocab.v2_assemble_daily_queue(
            day=day, daily_new_quota=20, due_fwd_words=[word], due_rev_words=[],
            new_candidates=[], rev_new_candidates=[],
        )

    # ---- 1. 谓词层 ----
    def test_predicate_yesterday_pick_rejected_today_pick_passes(self) -> None:
        self.vocab.v1_ingest_word(word="of", tier=1, meaning="的", now=_dt(YESTERDAY))
        card = self.vocab._card_id("of", "fwd")
        # 锁是今天的，pick 是昨天的：V2 出站必须拒。
        self.store.append(
            flow_id="vocab", entity_id=f"queue:{TODAY}", card_id=f"card_vocab_queue_{TODAY}",
            event_type="vocab.queue_locked", actor="script", evidence_kind="verified",
            payload={"date": TODAY, "due_fwd": ["of"], "new_fwd": [], "due_rev": [], "new_rev": []},
        )
        self.store.append(
            flow_id="vocab", entity_id="word:of:fwd", card_id=card,
            event_type="vocab.today_pick_recorded", actor="script", evidence_kind="verified",
            payload={"date": YESTERDAY, "kind": "due"},
        )
        with self.assertRaises(GateRejectedError):
            self.vocab.gate.try_advance(
                flow_id="vocab", entity_id="word:of:fwd", card_id=card,
                from_station="V2", to_station="V3",
            )
        # 补一条今天的 pick：放行。
        self.store.append(
            flow_id="vocab", entity_id="word:of:fwd", card_id=card,
            event_type="vocab.today_pick_recorded", actor="script", evidence_kind="verified",
            payload={"date": TODAY, "kind": "due"},
        )
        passed = self.vocab.gate.try_advance(
            flow_id="vocab", entity_id="word:of:fwd", card_id=card,
            from_station="V2", to_station="V3",
        )
        self.assertTrue(passed)

    # ---- 2. 流层 ----
    def test_grade_refused_without_today_lock(self) -> None:
        self.vocab.v1_ingest_word(word="of", tier=1, meaning="的", now=_dt(YESTERDAY))
        self._lock(YESTERDAY)
        self.vocab.v3_grade_forward(word="of", rating=3, now=_dt(YESTERDAY))
        self.assertEqual(self._count("of", "fwd", "vocab.graded"), 1)
        st_before = self.vocab.get_word_state("of")
        # 今天没锁，直接评 3：拒收。
        self._set_mock_day(TODAY)
        with self.assertRaises(VocabFlowError) as cm:
            self.vocab.v3_grade_forward(word="of", rating=3, now=_dt(TODAY))
        self.assertIn(TODAY, str(cm.exception))
        self.assertIn("不在今天", str(cm.exception))
        # 分不落：无新 graded，FSRS 卡不变；审计事件已落。
        self.assertEqual(self._count("of", "fwd", "vocab.graded"), 1)
        self.assertEqual(self.vocab.get_word_state("of")["fsrs_card"], st_before["fsrs_card"])
        self.assertEqual(self._count("of", "fwd", "vocab.grade_refused"), 1)
        refused = [
            ev for ev in self.store.iter_entity_events(
                "vocab", "word:of:fwd", include_synthetic=False, upcast=False
            )
            if ev.event_type == "vocab.grade_refused"
        ][0]
        self.assertEqual(refused.payload["reason"], "not_on_today_manifest")
        self.assertEqual(refused.payload["latest_pick_date"], YESTERDAY)

    def test_grade_passes_after_today_lock(self) -> None:
        self.vocab.v1_ingest_word(word="of", tier=1, meaning="的", now=_dt(YESTERDAY))
        self._lock(YESTERDAY)
        self.vocab.v3_grade_forward(word="of", rating=3, now=_dt(YESTERDAY))
        # 今天锁了再评：过；连续两次评 3 仍按老口径计（不改判定）——
        # 第二次评 3 后 ready_to_graduate，直接进 V6 待确认（不是回 V2）。
        self._lock(TODAY)
        passed, info = self.vocab.v3_grade_forward(word="of", rating=3, now=_dt(TODAY))
        self.assertTrue(passed)
        self.assertEqual(info["next_station"], "V6")
        self.assertEqual(self._count("of", "fwd", "vocab.graded"), 2)

    def test_reanswer_after_relearn_same_day(self) -> None:
        self.vocab.v1_ingest_word(word="of", tier=1, meaning="的", now=_dt(TODAY))
        self._lock(TODAY)
        # 评 1 → 回炉 → 重答评 3：同一天合法重答必须能过。
        self.vocab.v3_grade_forward(word="of", rating=1, now=_dt(TODAY))
        self.vocab.v4_complete_relearn(word="of", relearn_rating=3, now=_dt(TODAY))
        passed, info = self.vocab.v3_grade_forward(word="of", rating=3, now=_dt(TODAY))
        self.assertTrue(passed)
        self.assertEqual(info["next_station"], "V2")
        self.assertEqual(self._count("of", "fwd", "vocab.graded"), 2)

    def test_relearn_without_manifest_passes(self) -> None:
        # 回炉不查单子：昨天评 1，今天没锁队，回炉照常走（凭评 1 记录）。
        # 2026-12-11 晚活库实测：soon、much 两条 12-10 的回炉在单子为空时照常走了。
        self.vocab.v1_ingest_word(word="of", tier=1, meaning="的", now=_dt(YESTERDAY))
        self._lock(YESTERDAY)
        self.vocab.v3_grade_forward(word="of", rating=1, now=_dt(YESTERDAY))
        self._set_mock_day(TODAY)
        rec = self.vocab.v4_complete_relearn(word="of", relearn_rating=3, now=_dt(TODAY))
        self.assertIsNotNone(rec)

    def test_synthetic_pick_does_not_authorize(self) -> None:
        # 合成探针 pick 不作数：只有真实锁队的 pick 才算单子成员。
        self.vocab.v1_ingest_word(word="of", tier=1, meaning="的", now=_dt(TODAY))
        self.store.append(
            flow_id="vocab", entity_id="word:of:fwd", card_id=self.vocab._card_id("of", "fwd"),
            event_type="vocab.today_pick_recorded", actor="script", evidence_kind="verified",
            payload={"date": TODAY, "kind": "due"}, synthetic=True,
        )
        with self.assertRaises(VocabFlowError):
            self.vocab.v3_grade_forward(word="of", rating=3, now=_dt(TODAY))
        self.assertEqual(self._count("of", "fwd", "vocab.graded"), 0)

    # ---- 3. 盯守条件层 ----
    def test_watch_condition_open_without_lock(self) -> None:
        # 今天有背词动作（graded），无当天锁队 → 条件 True。
        self.store.append(
            flow_id="vocab", entity_id="word:of:fwd", card_id=self.vocab._card_id("of", "fwd"),
            event_type="vocab.graded", actor="ben", evidence_kind="verified",
            ts=f"{TODAY}T20:00:00+08:00",
            payload={"id": 1, "card_id": None, "word": "of", "direction": "fwd",
                     "review_time": 1765531200, "review_rating": 3, "review_state": 2,
                     "review_duration": None, "used_clue": False,
                     "trace_discrepancy": False, "due_after": "2026-12-12"},
        )
        rebuild_all(self.ctx.events_db, self.ctx.projections_db)
        states = compute_condition_states(
            self.ctx.events_db, self.ctx.projections_db,
            now=datetime(2026, 12, 11, 22, 20, tzinfo=TZ_SHANGHAI),
        )
        self.assertTrue(states["exp_cond_vocab_queue_locked"])
        # 补一条今天的锁队 → 条件 False。
        self.store.append(
            flow_id="vocab", entity_id=f"queue:{TODAY}", card_id=f"card_vocab_queue_{TODAY}",
            event_type="vocab.queue_locked", actor="script", evidence_kind="verified",
            ts=f"{TODAY}T19:52:00+08:00",
            payload={"date": TODAY, "due_fwd": ["of"], "new_fwd": [], "due_rev": [], "new_rev": []},
        )
        states = compute_condition_states(
            self.ctx.events_db, self.ctx.projections_db,
            now=datetime(2026, 12, 11, 22, 20, tzinfo=TZ_SHANGHAI),
        )
        self.assertFalse(states["exp_cond_vocab_queue_locked"])


if __name__ == "__main__":
    unittest.main()
