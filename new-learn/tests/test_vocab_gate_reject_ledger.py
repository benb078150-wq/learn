"""⑥补测试：门卫拦截后账本状态（2026-12-14 背词流程 5 撞）。

背景：2026-12-14 晚 v3/v7 先记分、后查门，门卫一拦分已在账上，5 撞共性是
“分已写、无 station.passed、无 grade_refused”。此前 24 处
assertRaises(GateRejectedError) 没有一处断言背词流被门卫拒绝后的账本状态
（最接近的是门卫级零写入断言 test_gate_station_check.py:207,213，直接调
门卫、无前置流写入；以及单子校验的 test_grade_refused_without_today_lock，
抛的是 VocabFlowError、记分前拦截）。

2026-12-15 原子性修法（v3 §6.2 A 轮）：旧 config 下的 5 撞与合成评 2
改断言为“写分前被拒、差分恰为 0”——路由预检在任何事件落盘前拦下。
旧断言（graded +1、总数 +2）钉的是 12-14 的脏写 bug，已作废。

夹具：用 2026-12-14 活库快照（seq<=5860）重放 5 撞——对每个词取碰撞那条
vocab.graded 之前 的全部本词事件，按 seq 升序原样 append（保留原
flow_id/entity_id/card_id/event_type/station_from/station_to/actor/
evidence_kind/ts/payload，synthetic=False），另补 1 条当日 queue_locked
（V2 出站的可选证据）。必须带真实评分历史：compute_nails_stats 读该词
全部 graded 算 fail_since_graduation / consecutive_rating3，截断历史会算
错统计值（fill/meet 的 fail 会从 2 变成 1）且 V6→V2 谓词读的也是同一尾巴。

双 config 对照：同一夹具、同一调用各跑两遍——旧 config
（vocab.json.before，24 条分支）必须全被拒且报文与今晚原文逐字一致；
新 config（仓库现行 config/flows/vocab.json，28 条分支）必须全过且戳记
from→to 与形状一致。两遍的 graded/station.passed/grade_refused/总数断言
互为对照，才证明“新边只放行、不多写；旧 config 下分照落”。

计数约定（每个用例内）：调用前记 G0/S0/R0/T0（该词 fwd 的 graded 条数、
该卡 station.passed 条数、该词 fwd 的 grade_refused 条数、事件总数），
调用后记 G1/S1/R1/T1。站位一律按卡查（与 _current_station_for_card 同源）。

D 组逃生路说明：⑥原方案的否定对照（直接 v4 从 V6→V2 仍被拒）是在 ④
修法之前写的；④ 把 V6→V2 谓词改为 any(尾部≥2, not(钉子户)) 后，滞留卡
（fail<3）直接 v4 也能出 V6——那正是 ④ 有意放行的情形，不再是反例。
故 D3 改为断言该行为（直接 v4 通过、落戳 V6→V2），真钉子户的谓词墙
仍由 test_gate_station_check.py 的 test_idempotent_replay_still_validates_predicates
（末尾补 3 个 1 分，fail=3）覆盖。
"""
from __future__ import annotations

import json
import os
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
SNAPSHOT_CANDIDATES = [
    Path(os.environ["VOCAB_REPLAY_EVENTS_DB"]) if os.environ.get("VOCAB_REPLAY_EVENTS_DB") else None,
    HOME / "workspace/backups/vocab-edges-l1-2026-12-14/staging-snapshot/events.db",
    HOME / "workspace/backups/vocab-fix-2026-12-14/staging-snapshot/events.db",
]
OLD_VOCAB_JSON = HOME / "workspace/backups/vocab-edges-l1-2026-12-14/vocab.json.before"
DAY = "2026-12-14"
NOW = datetime(2026, 12, 14, 20, 0, tzinfo=TZ_SHANGHAI)

# 5 撞重放记录（活库实测，2026-12-14 20:30-20:35 核实；Q6 记录）。
# 碰撞前 graded 历史（review_rating 序列）与碰撞前实测统计值一并钉死
#（注意：⑥报告表里的 fail/consec 是碰撞评分落分后的值；夹具断言的是
# 碰撞前——exercise/immediately 尾部恰好两个 3，fail 已清零、ready=True）：
# exercise fail=0 consec=2 ready=True；immediately fail=0 consec=2 ready=True；
# base fail=2 consec=0；fill fail=1 consec=0；meet fail=1 consec=0。
COLLISIONS = {
    "exercise": {
        "seq": 5721, "rating": 1, "station": "V6", "to": "V4",
        "history": [3, 1, 3, 1, 1, 1, 1, 1, 3, 3],
        "pre_fail": 0, "pre_consec": 2, "pre_ready": True,
        "reject_msg": "非法跃迁：vocab.V6 不允许直接跳至 V4（允许目标: ['V2', 'V3', 'V5', 'V6']）",
    },
    "immediately": {
        "seq": 5741, "rating": 1, "station": "V6", "to": "V4",
        "history": [1, 1, 1, 1, 2, 1, 1, 3, 3],
        "pre_fail": 0, "pre_consec": 2, "pre_ready": True,
        "reject_msg": "非法跃迁：vocab.V6 不允许直接跳至 V4（允许目标: ['V2', 'V3', 'V5', 'V6']）",
    },
    "base": {
        "seq": 5779, "rating": 3, "station": "V2", "to": "V2",
        "history": [3, 1, 1],
        "pre_fail": 2, "pre_consec": 0, "pre_ready": False,
        "reject_msg": "非法跃迁：vocab.V2 不允许直接跳至 V2（允许目标: ['V3', 'V6', 'V7']）",
    },
    "fill": {
        "seq": 5804, "rating": 1, "station": "V2", "to": "V4",
        "history": [1],
        "pre_fail": 1, "pre_consec": 0, "pre_ready": False,
        "reject_msg": "非法跃迁：vocab.V2 不允许直接跳至 V4（允许目标: ['V3', 'V6', 'V7']）",
    },
    "meet": {
        "seq": 5818, "rating": 1, "station": "V2", "to": "V4",
        "history": [1],
        "pre_fail": 1, "pre_consec": 0, "pre_ready": False,
        "reject_msg": "非法跃迁：vocab.V2 不允许直接跳至 V4（允许目标: ['V3', 'V6', 'V7']）",
    },
}


def _find_snapshot() -> Path | None:
    for cand in SNAPSHOT_CANDIDATES:
        if cand is not None and cand.exists():
            return cand
    return None


class TestVocabGateRejectLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="vocab_gate_reject_"))
        os.environ["STUDY_ENV"] = "sandbox"
        self.ctx = get_runtime(self.tmp / "data")
        self.store = EventStore(self.ctx.events_db)
        self._saved_clock = os.environ.get("STUDY_CLOCK")
        self._saved_clock_file = os.environ.get("STUDY_CLOCK_FILE")
        self._set_mock_today(DAY)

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
        clock_file = self.tmp / "clock.json"
        clock_file.write_text(json.dumps({"now": f"{day}T20:00:00+08:00"}), encoding="utf-8")
        os.environ["STUDY_CLOCK"] = "mock"
        os.environ["STUDY_CLOCK_FILE"] = str(clock_file)

    def _flows_dir_with_vocab(self, vocab_json_src: Path) -> Path:
        tmp_flows = self.tmp / f"flows_{vocab_json_src.stem}"
        shutil.copytree(FLOWS_DIR, tmp_flows)
        shutil.copyfile(vocab_json_src, tmp_flows / "vocab.json")
        return tmp_flows

    def _old_flows_dir(self) -> Path:
        if not OLD_VOCAB_JSON.exists():
            self.skipTest(f"旧 config 缺失：{OLD_VOCAB_JSON}")
        return self._flows_dir_with_vocab(OLD_VOCAB_JSON)

    def _new_flows_dir(self) -> Path:
        # 新 config = 仓库现行 config/flows/vocab.json（L1 的 28 条边 + ④的 V6→V2 谓词）。
        return self._flows_dir_with_vocab(PACKAGE_ROOT / "config" / "flows" / "vocab.json")

    def _replay_word(self, word: str, collision_seq: int) -> None:
        """重放快照里该词碰撞前的全部本词事件 + 当日 queue_locked。"""
        snap = _find_snapshot()
        if snap is None:
            self.skipTest("5 撞重放快照缺失（vocab-edges-l1 / vocab-fix 备份目录均无 events.db）")
        con = sqlite3.connect(f"file:{snap}?mode=ro", uri=True)
        try:
            rows = con.execute(
                """
                SELECT event_id, ts, flow_id, entity_id, card_id, event_type,
                       station_from, station_to, actor, evidence_kind, source_tag,
                       is_synthetic, payload_json, schema_ver
                FROM events
                WHERE seq < ? AND (entity_id IN (?, ?, ?) OR entity_id = ?)
                ORDER BY seq
                """,
                (collision_seq, f"word:{word}", f"word:{word}:fwd", f"word:{word}:rev", f"queue:{DAY}"),
            ).fetchall()
        finally:
            con.close()
        assert rows, f"快照里无 {word} 碰撞前事件"
        for (eid, ts, flow_id, entity_id, card_id, event_type,
             station_from, station_to, actor, evidence_kind, source_tag,
             is_synthetic, payload_json, schema_ver) in rows:
            self.store.append(
                flow_id=flow_id, entity_id=entity_id, card_id=card_id,
                event_type=event_type, actor=actor, evidence_kind=evidence_kind,
                payload=json.loads(payload_json), event_id=eid, ts=ts,
                station_from=station_from, station_to=station_to,
                source_tag=source_tag or "", synthetic=bool(is_synthetic),
                schema_ver=schema_ver, allow_gate_event=True,
            )

    def _ledger(self, word: str) -> tuple[int, int, int, int]:
        """(该词 fwd graded 条数, 该卡 station.passed 条数,
        该词 fwd grade_refused 条数, 事件总数)。"""
        g = s = r = 0
        card_id = f"card_vocab_{word}_fwd"
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            p = ev.payload
            if ev.event_type == "vocab.graded" and p.get("word") == word and p.get("direction") == "fwd":
                g += 1
            if ev.event_type == "station.passed" and ev.card_id == card_id:
                s += 1
            if ev.event_type == "vocab.grade_refused" and p.get("word") == word and p.get("direction") == "fwd":
                r += 1
        return g, s, r, self.store.count_events()

    def _card_station(self, word: str) -> str | None:
        stamp = self.store.latest_card_station_passed("vocab", f"card_vocab_{word}_fwd", include_synthetic=False)
        return (stamp.station_to or stamp.station_from) if stamp is not None else None

    def _assert_collision_fixture(self, word: str) -> None:
        """先断言夹具与 Q6 记录一致，再调 v3：评分历史、钉子户统计、站位。"""
        spec = COLLISIONS[word]
        history = [
            int(ev.payload["review_rating"])
            for ev in self.store.iter_events(include_synthetic=False, upcast=False)
            if ev.event_type == "vocab.graded"
            and ev.payload.get("word") == word and ev.payload.get("direction") == "fwd"
        ]
        self.assertEqual(history, spec["history"], f"{word} 碰撞前评分历史与 Q6 记录不一致")
        vf = VocabFlow(self.store)
        stats = vf.compute_nails_stats(word, "fwd")
        self.assertEqual(stats["fail_since_graduation"], spec["pre_fail"])
        self.assertEqual(stats["consecutive_rating3"], spec["pre_consec"])
        self.assertFalse(stats["is_nail"])
        self.assertEqual(stats["ready_to_graduate"], spec["pre_ready"])
        self.assertEqual(self._card_station(word), spec["station"])

    # ---- A 组：旧 config，5 撞重放，门卫拦截后账本状态 ----

    def _run_old_config_collision(self, word: str) -> None:
        spec = COLLISIONS[word]
        self._replay_word(word, spec["seq"])
        self._assert_collision_fixture(word)
        vf = VocabFlow(self.store, flows_dir=self._old_flows_dir())
        g0, s0, r0, t0 = self._ledger(word)
        with self.assertRaises(GateRejectedError) as cm:
            vf.v3_grade_forward(word=word, rating=spec["rating"], now=NOW)
        self.assertIn(spec["reject_msg"], str(cm.exception))
        g1, s1, r1, t1 = self._ledger(word)
        # 2026-12-15 原子性 ①⑤（v3 §6.2 A 轮）：路由预检在写分前拦下，
        # 核心断言：分未写（graded +0）、无戳（station.passed +0）、
        # 无审计（grade_refused 0）、无多余写入（总数 +0）。
        # 旧断言（graded +1、总数 +2）钉的是 12-14 的脏写 bug，已随
        # 原子性修法作废，见 v3 §6.4 新旧行为对比表。
        self.assertEqual(g1, g0, f"{word}：门卫拦截后 graded 应 +0（分未写）")
        self.assertEqual(s1, s0, f"{word}：门卫拦截后 station.passed 应 +0")
        self.assertEqual(r1, 0, f"{word}：门卫拦截路径上不应有 grade_refused")
        self.assertEqual(r1, r0)
        self.assertEqual(t1, t0, f"{word}：门卫拦截后事件总数应 +0")
        self.assertEqual(self._card_station(word), spec["station"], f"{word}：拦截后卡应仍在 {spec['station']}")

    def test_old_config_exercise_grade1_rejected_before_grading(self) -> None:
        self._run_old_config_collision("exercise")

    def test_old_config_immediately_grade1_rejected_before_grading(self) -> None:
        self._run_old_config_collision("immediately")

    def test_old_config_base_grade3_rejected_before_grading(self) -> None:
        self._run_old_config_collision("base")

    def test_old_config_fill_grade1_rejected_before_grading(self) -> None:
        self._run_old_config_collision("fill")

    def test_old_config_meet_grade1_rejected_before_grading(self) -> None:
        self._run_old_config_collision("meet")

    # ---- B 组：新 config，同一夹具、同一调用，全部通过 ----

    def _run_new_config_collision(self, word: str) -> None:
        spec = COLLISIONS[word]
        self._replay_word(word, spec["seq"])
        self._assert_collision_fixture(word)
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        g0, s0, r0, t0 = self._ledger(word)
        passed, info = vf.v3_grade_forward(word=word, rating=spec["rating"], now=NOW)
        self.assertEqual(info["next_station"], spec["to"])
        g1, s1, r1, t1 = self._ledger(word)
        self.assertEqual(g1, g0 + 1)
        self.assertEqual(s1, s0 + 1, f"{word}：新 config 下应落 1 枚戳")
        self.assertEqual(r1, 0)
        self.assertEqual(t1, t0 + 3, f"{word}：新 config 下事件总数应 +3（graded + word_upserted + station.passed）")
        self.assertEqual(passed.station_from, spec["station"])
        self.assertEqual(passed.station_to, spec["to"])
        self.assertEqual(self._card_station(word), spec["to"])

    def test_new_config_exercise_grade1_passes_to_v4(self) -> None:
        self._run_new_config_collision("exercise")

    def test_new_config_immediately_grade1_passes_to_v4(self) -> None:
        self._run_new_config_collision("immediately")

    def test_new_config_base_grade3_passes_to_v2(self) -> None:
        self._run_new_config_collision("base")

    def test_new_config_fill_grade1_passes_to_v4(self) -> None:
        self._run_new_config_collision("fill")

    def test_new_config_meet_grade1_passes_to_v4(self) -> None:
        self._run_new_config_collision("meet")

    # ---- C 组：合成补形（今晚零评 2 的形状） ----

    def _build_synth_no_hook(self, flows_dir: Path) -> VocabFlow:
        # V2→V5 的形状要求卡在 V2：锁队 fan-out 后卡在 V3，先评 3 回池
        #（V3→V2 原边，新旧 config 都有），再评 2 缺钩。直接从 V3 评 2
        # 走的是 V3→V5 原边，新旧 config 都通过，测不到 V2→V5。
        vf = VocabFlow(self.store, flows_dir=flows_dir)
        vf.v1_ingest_word(word="synth5", tier=1, meaning="合成词（无钩）", now=NOW)
        vf.v2_assemble_daily_queue(
            day=DAY, daily_new_quota=20, due_fwd_words=["synth5"],
            due_rev_words=[], new_candidates=[], rev_new_candidates=[],
        )
        self.assertEqual(self._card_station("synth5"), "V3",
                         "锁队 fan-out 已把到期词 V2→V3")
        _, back = vf.v3_grade_forward(word="synth5", rating=3, now=NOW)
        self.assertEqual(back["next_station"], "V2")
        self.assertEqual(self._card_station("synth5"), "V2")
        stats = vf.compute_nails_stats("synth5", "fwd")
        self.assertEqual((stats["fail_since_graduation"], stats["consecutive_rating3"]), (0, 1))
        return vf

    def test_old_config_rating2_missing_hook_rejected_before_grading(self) -> None:
        vf = self._build_synth_no_hook(self._old_flows_dir())
        g0, s0, r0, t0 = self._ledger("synth5")
        with self.assertRaises(GateRejectedError) as cm:
            vf.v3_grade_forward(word="synth5", rating=2, now=NOW)
        self.assertIn(
            "非法跃迁：vocab.V2 不允许直接跳至 V5（允许目标: ['V3', 'V6', 'V7']）",
            str(cm.exception),
        )
        g1, s1, r1, t1 = self._ledger("synth5")
        # 2026-12-15 原子性：写分前被拒，差分恰为 0（旧断言 +2 已作废）。
        self.assertEqual((g1, s1, r1, t1), (g0, s0, 0, t0))

    def test_new_config_rating2_missing_hook_passes_to_v5(self) -> None:
        vf = self._build_synth_no_hook(self._new_flows_dir())
        g0, s0, r0, t0 = self._ledger("synth5")
        _, info = vf.v3_grade_forward(word="synth5", rating=2, now=NOW)
        self.assertEqual(info["next_station"], "V5")
        g1, s1, r1, t1 = self._ledger("synth5")
        self.assertEqual((g1, s1, r1, t1), (g0 + 1, s0 + 1, 0, t0 + 3))
        self.assertEqual(self._card_station("synth5"), "V5")

    def _build_synth_with_hook(self, flows_dir: Path) -> VocabFlow:
        # 补钩走 v5 真实入口；v5 的 try_advance 在旧 config 下 V2→V2 不存在会
        # 被拒，故夹具搭建一律用新 config，旧 config 只用于随后的 v3 调用。
        # 卡必须先到 V5 才能调 v5：v1 → 锁队（卡 V2→V3）→ v3 评 2（缺钩，V3→V5）
        # → v5 补钩（V5→V2）。
        vf = VocabFlow(self.store, flows_dir=flows_dir)
        vf.v1_ingest_word(word="synth2", tier=1, meaning="合成词（带钩）", now=NOW)
        vf.v2_assemble_daily_queue(
            day=DAY, daily_new_quota=20, due_fwd_words=["synth2"],
            due_rev_words=[], new_candidates=[], rev_new_candidates=[],
        )
        _, setup = vf.v3_grade_forward(word="synth2", rating=2, now=NOW)
        self.assertEqual(setup["next_station"], "V5")
        vf.v5_enrich_weak_word(
            word="synth2",
            hook="synth2 sounds like sin, two sins make a pair",
            example="The synth2 test word shows two clear examples in this sentence here",
        )
        self.assertEqual(self._card_station("synth2"), "V2")
        return vf

    def test_old_config_rating2_with_hook_rejected_before_grading(self) -> None:
        self._build_synth_with_hook(self._new_flows_dir())
        vf_old = VocabFlow(self.store, flows_dir=self._old_flows_dir())
        g0, s0, r0, t0 = self._ledger("synth2")
        with self.assertRaises(GateRejectedError) as cm:
            vf_old.v3_grade_forward(word="synth2", rating=2, now=NOW)
        self.assertIn(
            "非法跃迁：vocab.V2 不允许直接跳至 V2（允许目标: ['V3', 'V6', 'V7']）",
            str(cm.exception),
        )
        g1, s1, r1, t1 = self._ledger("synth2")
        # 2026-12-15 原子性：写分前被拒，差分恰为 0（旧断言 +2 已作废）。
        self.assertEqual((g1, s1, r1, t1), (g0, s0, 0, t0))

    def test_new_config_rating2_with_hook_passes_to_v2(self) -> None:
        vf = self._build_synth_with_hook(self._new_flows_dir())
        g0, s0, r0, t0 = self._ledger("synth2")
        _, info = vf.v3_grade_forward(word="synth2", rating=2, now=NOW)
        self.assertEqual(info["next_station"], "V2")
        g1, s1, r1, t1 = self._ledger("synth2")
        self.assertEqual((g1, s1, r1, t1), (g0 + 1, s0 + 1, 0, t0 + 3))
        self.assertEqual(self._card_station("synth2"), "V2")

    # ---- D 组：逃生路（④修完后重验；exercise / immediately 今晚真实数据） ----

    def test_escape_exercise_regrade1_then_relearn_to_v2(self) -> None:
        self._replay_word("exercise", COLLISIONS["exercise"]["seq"])
        self._assert_collision_fixture("exercise")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        _, info = vf.v3_grade_forward(word="exercise", rating=1, now=NOW)
        self.assertEqual(info["next_station"], "V4")
        self.assertEqual(self._card_station("exercise"), "V4")
        g0, s0, r0, t0 = self._ledger("exercise")
        ev = vf.v4_complete_relearn(word="exercise", relearn_rating=3, now=NOW)
        self.assertEqual(ev.station_from, "V4")
        self.assertEqual(ev.station_to, "V2")
        self.assertEqual(self._card_station("exercise"), "V2")
        g1, s1, r1, t1 = self._ledger("exercise")
        self.assertEqual((g1, s1, r1), (g0, s0 + 1, 0))

    def test_escape_immediately_regrade1_then_relearn_to_v2(self) -> None:
        self._replay_word("immediately", COLLISIONS["immediately"]["seq"])
        self._assert_collision_fixture("immediately")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        _, info = vf.v3_grade_forward(word="immediately", rating=1, now=NOW)
        self.assertEqual(info["next_station"], "V4")
        self.assertEqual(self._card_station("immediately"), "V4")
        ev = vf.v4_complete_relearn(word="immediately", relearn_rating=3, now=NOW)
        self.assertEqual((ev.station_from, ev.station_to), ("V4", "V2"))
        self.assertEqual(self._card_station("immediately"), "V2")

    def test_escape_direct_relearn_from_v6_now_passes_after_fix(self) -> None:
        # ④修法后：滞留卡（fail=1<3）直接 v4 也能出 V6——V6→V2 新谓词的
        # not(钉子户) 臂放行。这是修法有意的行为变化，不是回归；重评 1 的
        # 逃生路仍走得通（见上两用例），两条路并存。
        self._replay_word("exercise", COLLISIONS["exercise"]["seq"])
        self._assert_collision_fixture("exercise")
        vf = VocabFlow(self.store, flows_dir=self._new_flows_dir())
        g0, s0, r0, t0 = self._ledger("exercise")
        ev = vf.v4_complete_relearn(word="exercise", relearn_rating=3, now=NOW)
        self.assertEqual((ev.station_from, ev.station_to), ("V6", "V2"))
        self.assertEqual(self._card_station("exercise"), "V2")
        g1, s1, r1, t1 = self._ledger("exercise")
        self.assertEqual((g1, s1, r1), (g0, s0 + 1, 0))


if __name__ == "__main__":
    unittest.main()
