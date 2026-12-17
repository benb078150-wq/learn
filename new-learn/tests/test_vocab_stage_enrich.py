"""⑧ V5 pending 落库：随编随记 + 模拟中途断场（2026-12-14 修法）。

修法：会话内每编好一词的钩子/例句，立即调 v5_stage_hook_example 只写一条
vocab.enriched 进事件账（payload 与 v5 的 enriched 逐字相同），不写
word_upserted、不调门卫、不调 rebuild_all；收尾时已 stage 的词走
v5_close_staged 补 word_upserted + 过站，未 stage 的词走现有
v5_enrich_weak_word（一字不动）。L5 不用改——它读 word_he 的 enriched
那一路已经在了。

断场模拟：建场 → 3 词评 2（缺钩，全部进当日弱词集）→ 其中 2 词 stage、
1 词对照不写 → 丢弃全部 flow 对象、用同一库文件重建 EventStore 与 flow
（模拟进程被杀后重开，不调 v5、不跑 L5、不做任何收尾）→ 重开后 L5 的
unenriched 必须恰好等于对照词；收尾后 L5 放行、已 stage 词的卡在 V2、
每词 enriched 计数 == 1。反向对照：跳过 stage 直接断场重开，unenriched
必须为 3 个词——证明模拟本身能复现原问题。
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
from core.events import EventStore
from core.runtime import get_runtime
from flows.session_flow import SessionFlow, SessionFlowError, compute_file_sha256
from flows.vocab_flow import VocabFlow, VocabFlowError

DAY = "2026-12-14"
NOW = datetime(2026, 12, 14, 20, 0, tzinfo=TZ_SHANGHAI)
WORDS = ("apple", "brave", "clear")
HOOKS = {
    "apple": "apple a day keeps the doctor away",
    "brave": "brave starts with br like break the fear",
    "clear": "clear sky means no clouds at all",
}
EXAMPLES = {
    "apple": "She eats a fresh apple every morning before school starts",
    "brave": "The brave firefighter ran into the burning house to save the cat",
    "clear": "The clear water in the lake shows every stone on the bottom",
}


class TestVocabStageEnrich(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vocab_stage_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self.vocab = VocabFlow(self.store)
        self.session = SessionFlow(self.store)
        self._saved_clock = os.environ.get("STUDY_CLOCK")
        self._saved_clock_file = os.environ.get("STUDY_CLOCK_FILE")
        clock_file = self.tmp / "clock.json"
        clock_file.write_text(json.dumps({"now": f"{DAY}T20:00:00+08:00"}), encoding="utf-8")
        os.environ["STUDY_CLOCK"] = "mock"
        os.environ["STUDY_CLOCK_FILE"] = str(clock_file)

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

    def _open_session(self, session_id: str = "ses_08") -> None:
        proto = self.tmp / "protocol.md"
        proto.write_text("两条腿协议 v1", encoding="utf-8")
        good_sha = compute_file_sha256(proto)
        self.session.l1_open_session(
            session_id=session_id, session_type="evening", protocol_file=proto,
            expected_protocol_sha256=good_sha, now=NOW,
        )
        self.session.l2_mindmap_check(session_id=session_id, minutes=12.0, type2_gaps=[], now=NOW)
        self.session.l3_record_units(
            session_id=session_id,
            grid_entries=[{"grid": "grid1", "minutes": 30.0}],
            now=NOW,
        )

    def _grade_three_weak(self) -> None:
        for w in WORDS:
            self.vocab.v1_ingest_word(word=w, tier=1, meaning=f"{w}的含义", now=NOW)
        self.vocab.v2_assemble_daily_queue(
            day=DAY, daily_new_quota=20, due_fwd_words=list(WORDS),
            due_rev_words=[], new_candidates=[], rev_new_candidates=[],
        )
        for w in WORDS:
            _, info = self.vocab.v3_grade_forward(word=w, rating=2, now=NOW)
            self.assertEqual(info["next_station"], "V5", f"{w} 评 2 缺钩应去 V5")

    def _card_station(self, word: str) -> str | None:
        stamp = self.store.latest_card_station_passed("vocab", f"card_vocab_{word}_fwd", include_synthetic=False)
        return (stamp.station_to or stamp.station_from) if stamp is not None else None

    def _enriched_count(self, word: str) -> int:
        return sum(
            1 for ev in self.store.iter_events(include_synthetic=False, upcast=False)
            if ev.event_type == "vocab.enriched" and ev.payload.get("word") == word
        )

    def _reopen_after_interrupt(self) -> None:
        """模拟中途断场：丢弃全部内存对象，用同一库文件重建（新进程等价物）。"""
        del self.vocab
        del self.session
        del self.store
        self.store = EventStore(self.ctx.events_db)
        self.vocab = VocabFlow(self.store)
        self.session = SessionFlow(self.store)

    def _close_l4_then_l5(self, session_id: str = "ses_08"):
        self.session.l4_prefill_and_log_closing(
            session_id=session_id, subject="evening", summary="完成晚间场",
            metric_name="evening_done", metric_value=1.0, now=NOW,
        )
        return self.session.l5_closing_audit(session_id=session_id, day=DAY, now=NOW)

    def test_stage_survives_interrupt_and_closes(self) -> None:
        self._open_session()
        self._grade_three_weak()
        # 随编随记其中 2 词，clear 故意不写、作对照。
        for w in ("apple", "brave"):
            rec = self.vocab.v5_stage_hook_example(word=w, hook=HOOKS[w], example=EXAMPLES[w])
            self.assertEqual(rec.payload["word"], w)
            st = self.vocab.get_word_state(w)
            self.assertEqual(st["hook"], HOOKS[w])
            self.assertEqual(st["example"], EXAMPLES[w])
            self.assertEqual(self._card_station(w), "V5", "stage 不动站位，卡应仍在 V5")
            self.assertEqual(self._enriched_count(w), 1)
        self.assertEqual(self._enriched_count("clear"), 0)

        # ---- 断场：直接结束进程，不调 v5、不跑 L5、不做任何收尾 ----
        self._reopen_after_interrupt()

        # 重开后、收尾前：L5 的 unenriched 必须恰好等于对照词 clear。
        with self.assertRaises(SessionFlowError) as cm:
            self._close_l4_then_l5()
        err = str(cm.exception)
        self.assertIn("vocab_weak_unenriched", err)
        self.assertIn("unenriched=['clear']", err)
        self.assertIn("pending_relearn=[]", err)

        # ---- 收尾：clear 走现有 v5，已 stage 的 2 词走补齐路 ----
        self.vocab.v5_enrich_weak_word(word="clear", hook=HOOKS["clear"], example=EXAMPLES["clear"])
        for w in ("apple", "brave"):
            self.vocab.v5_close_staged(word=w)
        for w in WORDS:
            self.assertEqual(self._enriched_count(w), 1, f"{w} 的 enriched 不得重复写")
            self.assertEqual(self._card_station(w), "V2", f"{w} 收尾后卡应在 V2")
        l5 = self.session.l5_closing_audit(session_id="ses_08", day=DAY, now=NOW)
        self.assertTrue(l5["passed"])
        self.assertNotIn("vocab_weak_unenriched", l5["gaps"])

    def test_no_stage_interrupt_loses_all_three(self) -> None:
        """反向对照：跳过 stage 直接断场重开，unenriched 必须为 3 个词——
        证明模拟本身能复现原问题（不是测试本身放过了谁）。"""
        self._open_session()
        self._grade_three_weak()
        self._reopen_after_interrupt()
        with self.assertRaises(SessionFlowError) as cm:
            self._close_l4_then_l5()
        self.assertIn("unenriched=['apple', 'brave', 'clear']", str(cm.exception))

    def test_close_staged_skips_word_graded_after_staging(self) -> None:
        """2026-12-15 晚：词已 stage、随后评分离开 V5，收尾 close 不许再拒。

        复现 12-15 晚 13 词：下午 stage（只写 enriched），晚上评分（卡随评分
        到 V6/V2/V4，hook/example 已由评分的 word_upserted 刷进词记录），
        收尾调 close 应返回 skipped、不写事件、不挪站、不报错。
        """
        self._open_session()
        for w in WORDS:
            self.vocab.v1_ingest_word(word=w, tier=1, meaning=f"{w}的含义", now=NOW)
        self.vocab.v2_assemble_daily_queue(
            day=DAY, daily_new_quota=20, due_fwd_words=list(WORDS),
            due_rev_words=[], new_candidates=[], rev_new_candidates=[],
        )
        rec = self.vocab.v5_stage_hook_example(word="apple", hook=HOOKS["apple"], example=EXAMPLES["apple"])
        self.assertEqual(rec.payload["word"], "apple")
        _, info = self.vocab.v3_grade_forward(word="apple", rating=3, now=NOW)
        self.assertNotEqual(self._card_station("apple"), "V5", "评分后卡应已离开 V5")
        st = self.vocab.get_word_state("apple")
        self.assertEqual(st["hook"], HOOKS["apple"])
        self.assertEqual(st["example"], EXAMPLES["apple"])
        res = self.vocab.v5_close_staged(word="apple")
        self.assertIsInstance(res, dict)
        self.assertEqual(res["skipped"], "apple")
        self.assertEqual(self._enriched_count("apple"), 1, "skipped 不得补写 enriched")

    def test_stage_quality_and_close_guards(self) -> None:
        self._open_session()
        self._grade_three_weak()
        # 空壳例句当场拒收，不落事件。
        with self.assertRaises(VocabFlowError):
            self.vocab.v5_stage_hook_example(word="apple", hook="h", example="This apple is good.")
        self.assertEqual(self._enriched_count("apple"), 0)
        # 未入库的词拒收。
        with self.assertRaises(VocabFlowError):
            self.vocab.v5_stage_hook_example(word="ghost", hook="h", example=EXAMPLES["apple"])
        # 未 stage 的词收尾补齐拒收（走 vocab-enrich，不走这里）。
        with self.assertRaises(VocabFlowError):
            self.vocab.v5_close_staged(word="clear")
        # 卡不在 V5 时拒收：先把 apple 走完 v5 正常路到 V2，再调 close 应拒。
        self.vocab.v5_enrich_weak_word(word="apple", hook=HOOKS["apple"], example=EXAMPLES["apple"])
        self.assertEqual(self._card_station("apple"), "V2")
        with self.assertRaises(VocabFlowError):
            self.vocab.v5_close_staged(word="apple")


if __name__ == "__main__":
    unittest.main()
