"""Flow 2: Vocab Flow (词流 V1-V7, auto_heal=false) — Blueprint v1.3 + 2026-12-09 tier ruling.

Rulings enforced (BUILD_LOG 2026-12-09):
- V1: `tier in {1..7}` preserved as raw data (NEVER recomputed from exam_freq_original.csv);
      only `tier == 1` has `rev_eligible = True`.
- V2: Reads dynamic daily quota (never hardcoded), enforces brake valve (<=140 full /
      141-180 cap 8 / >180 cap 0), rev_new <= 10 & tier==1 only & excludes today's new fwd words.
- V3: Forward grading (1-4), weak-word clue cap <=2, rating==1 pulls due back to today,
      objective-trace cross-check (discrepancy only), routes to V4 / V5 / V6 / V7 / V2.
- V4: Same-day relearn (1 round per day for today's last-rating==1 words).
- V5: Hard quality gate rejecting empty hook, <5-word example, missing target word, Chinese chars
      in example, or hollow templates ("This X is good", etc.).
- V6: Nails breakdown; entry at >=3 rating==1 since latest consecutive double rating==3;
      exit ONLY at consecutive 2x unhinted rating==3 (rating 1 or 2 resets streak to 0).
- V7: Reverse spelling strictly limited to `tier == 1`; miss requires `[自报·两次收齐]`
      (`cross_checkable=True`, NO 10% random audit, reserved fields kept).
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path

from core.clock import now_dt, today_ymd
from core.events import EventRecord, EventStore, build_reserved_fields
from core.fsrs_adapter import new_card_json, review_card, validate_card_json
from core.gate import GateRejectedError, TransitionGate
from core.runtime import FLOWS_DIR

VALID_TIERS = frozenset({1, 2, 3, 4, 5, 6, 7})
CHINESE_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
HOLLOW_EXAMPLE_PATTERNS = (
    re.compile(r"^this\s+\S+\s+is\s+(?:good|bad|nice|great|ok|important|useful)\.?$", re.IGNORECASE),
    re.compile(r"^i\s+(?:like|love|know|see|have|use)\s+(?:this\s+|the\s+|a\s+)?\S+\.?$", re.IGNORECASE),
    re.compile(r"^it\s+is\s+(?:a\s+|an\s+|very\s+)?\S+\.?$", re.IGNORECASE),
    re.compile(r"^that\s+\S+\s+is\s+(?:good|nice|bad)\.?$", re.IGNORECASE),
)


class VocabFlowError(RuntimeError):
    """Raised when any Vocab Flow gate rejects an invalid action or credential."""


def brake_valve_cap(due_load: int, requested_new_quota: int) -> int:
    """v1.3 V2 brake valve: <=140 full, 141-180 max 8, >180 zero."""
    if due_load > 180:
        return 0
    if due_load >= 141:
        return min(int(requested_new_quota), 8)
    return int(requested_new_quota)


def validate_enrich_quality(word: str, hook: str, example: str) -> None:
    """v1.3 V5 hard quality gate for weak-word hook & example."""
    w = word.strip()
    h = (hook or "").strip()
    ex = (example or "").strip()
    if not h:
        raise VocabFlowError(f"V5 拒收 ({w})：记忆钩子 hook 不能为空")
    if CHINESE_CHAR_RE.search(ex):
        raise VocabFlowError(f"V5 拒收 ({w})：例句严禁包含中文译文（防抢先给译文）")
    tokens = re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", ex)
    if len(tokens) < 5:
        raise VocabFlowError(f"V5 拒收 ({w})：例句词数不足 5 词（当前 {len(tokens)} 词）")
    # Check target word or stem appears in example
    stem = w.lower().rstrip("e") if len(w) > 4 else w.lower()
    if w.lower() not in ex.lower() and stem not in ex.lower():
        raise VocabFlowError(f"V5 拒收 ({w})：例句未包含目标词或其词形")
    for pat in HOLLOW_EXAMPLE_PATTERNS:
        if pat.match(ex):
            raise VocabFlowError(f"V5 拒收 ({w})：命中空壳敷衍模板 ({ex!r})")


class VocabFlow:
    def __init__(self, store: EventStore, *, flows_dir: Path | None = None):
        self.store = store
        self.flows_dir = flows_dir or FLOWS_DIR
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, word: str, direction: str = "fwd") -> str:
        return f"card_vocab_{word}_{direction}"

    def _current_station_for_card(self, card_id: str) -> str:
        """卡的当前站：与门卫同源（按 card_id 查最新 station.passed，不过 entity 口径）。

        2026-12-11 修：评分/回炉/补例句动作不再硬编码 from_station——卡可能
        停在 V6（钉子户置顶、评分路由送进）或 V4（待回炉），硬编码 V3/V7/V4/V5
        会被门卫以“站序错位”拒绝（分和事件照落、戳失败）。无记录的卡先锁队列
        （门卫原口径：新卡只许从入口站 V1/V2 进，V3/V7/V4/V5 均会被拒）。
        """
        stamp = self.store.latest_card_station_passed("vocab", card_id, include_synthetic=False)
        if stamp is None:
            raise VocabFlowError("卡无过站记录，先跑 vocab-today --lock 锁队列再评分")
        return stamp.station_to or stamp.station_from

    def _check_score_window(
        self,
        *,
        seq_lo: int,
        card_id: str,
        own_ids: list[str],
    ) -> None:
        """seq 区间守卫（2026-12-15 原子性 ①⑤，v3 §5.5.3）：检查
        seq_lo 之后、当前 max_seq 之前，同一张卡上有没有外部写入。

        只认同一 card_id 上 event_type ∈ {station.passed, vocab.graded}
        的事件（只有这两类能改变终检结论：station.passed 改站读数，
        vocab.graded 改钉子户序列；word_upserted 不进判定，路由用的
        missing_he 取自写分前的词态）。own_ids 是本次评分自己的事件，
        不计入。发现外部写入即抛 GateRejectedError，信息带齐四项：
        seq_lo、seq_hi、外部事件 event_id 清单、本次评分自己的 event_id。
        纯读、零写账；检查点 B 发现插队时分已写，守卫拦的是戳、不是分。
        """
        seq_hi = self.store.max_seq()
        own = set(own_ids)
        external: list[str] = []
        for ev in self.store.iter_events(since_seq=seq_lo, include_synthetic=False, upcast=False):
            if ev.seq > seq_hi:
                continue
            if ev.event_id in own:
                continue
            if ev.card_id != card_id:
                continue
            if ev.event_type not in ("station.passed", "vocab.graded"):
                continue
            external.append(ev.event_id)
        if external:
            raise GateRejectedError(
                f"评分窗口内发现外部写入：seq_lo={seq_lo} seq_hi={seq_hi} "
                f"外部事件={external} 本次评分事件={list(own_ids)}"
            )

    def _require_on_today_manifest(self, word: str, direction: str, *, station: str, day: str) -> None:
        """2026-12-11 单子修法：评分落分前校验该词在今天的单子上。

        单子 = 当天锁队输出（vocab.today_pick_recorded，日期 == 今天），
        与门卫 V2 谓词同源（事件，不读投影——投影由同一批事件派生）。
        校验是单子成员关系、不是一天一次：合法重答（同一词同一天多评）
        照常过；探针不走 v3/v7（watch_flow 直接落事件），不受影响。
        不在 → 先落一条 vocab.grade_refused 审计事件，再大声拒收；分不落。
        回炉（V4）不走这条校验，凭评 1 记录（见 v4_complete_relearn）。
        """
        entity_id = f"word:{word}:{direction}"
        latest_date = None
        for ev in self.store.iter_entity_events("vocab", entity_id, include_synthetic=False, upcast=False):
            if ev.event_type == "vocab.today_pick_recorded":
                latest_date = ev.payload.get("date")
        if latest_date == day:
            return
        self.store.append(
            flow_id="vocab",
            entity_id=entity_id,
            card_id=self._card_id(word, direction),
            event_type="vocab.grade_refused",
            station_from=station,
            station_to=station,
            actor="ben",
            evidence_kind="verified",
            payload={
                "word": word,
                "direction": direction,
                "date": day,
                "latest_pick_date": latest_date,
                "reason": "not_on_today_manifest",
            },
        )
        raise VocabFlowError(
            f"{station} 拒收 ({word})：不在今天 {day} 的单子上"
            f"（最新 pick 日期 {latest_date!r}），先跑 vocab-today --lock 锁队再评分"
        )

    def _has_today_pick(self, word: str, direction: str, *, day: str) -> bool:
        """纯读：该词是否在 day 的单子上（与 _require_on_today_manifest、
        门卫 V2 凭证 word_picked_for_today 同源：最新一枚
        vocab.today_pick_recorded 的 date == day；门卫谓词同样取
        hits[-1] 比对今天）。零写账，供 v4/v5 在 V2 时写前预检——
        无 pick 即拒收，不落孤儿事件；有 pick 的 V2（当日重答回池）放行。"""
        latest_date = None
        for ev in self.store.iter_entity_events("vocab", f"word:{word}:{direction}", include_synthetic=False, upcast=False):
            if ev.event_type == "vocab.today_pick_recorded":
                latest_date = ev.payload.get("date")
        return latest_date == day

    def _card_current_station(self, entity_id: str, card_id: str) -> str | None:
        """该卡在该实体下的当前站：最近一条 station.passed 的去向；无记录返回 None。

        只读推导（读本实体事件账）。注意：gate 是按 card_id 跨实体查最新戳记
        （`store.latest_card_station_passed`），本 helper 只看本实体——V2 装配
        只关心本方向实体自己的站，所以用实体口径；已在工作站的卡不硬拉，
        只送停在 V2 或刚入 V2 的卡。
        """
        cur: str | None = None
        if not self.store.db_path.exists():
            return None
        for ev in self.store.iter_entity_events("vocab", entity_id, include_synthetic=False, upcast=False):
            if ev.event_type == "station.passed" and ev.card_id == card_id:
                cur = ev.station_to or ev.station_from
        return cur

    def _next_rlog_id(self) -> int:
        max_id = 0
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if ev.event_type == "vocab.graded":
                    max_id = max(max_id, int(ev.payload.get("id") or 0))
        return max_id + 1

    def get_word_state(self, word: str) -> dict | None:
        """Reconstruct latest state of `word` directly from events.db (non-synthetic)."""
        state: dict | None = None
        if not self.store.db_path.exists():
            return None
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            p = ev.payload
            if ev.event_type == "vocab.word_upserted" and p.get("word") == word:
                state = dict(p)
            elif ev.event_type == "vocab.enriched" and p.get("word") == word and state is not None:
                state["hook"] = p["hook"]
                state["example"] = p["example"]
        return state

    def compute_nails_stats(self, word: str, direction: str = "fwd", pending_rating: int | None = None) -> dict:
        """Compute nail trigger & graduation streak from vocab.graded events.

        指针：与门卫侧分支谓词（config/flows/vocab.json V3→V6 / V7→V6
        的 count_since_last_reset + consecutive_tail_count）是同一有限
        状态机的两份实现；改任一侧阈值须同步改另一侧并跑等价单测
        （2026-12-15 原子性 ①⑤，v3 §4.4；规则原文见 vocab.json，
        此处只写指针、不复述）。

        pending_rating：待写评分（尚未落盘）。传入时把它追加到已落盘
        序列末尾再判定——与写分后门卫读到的“旧账 + 本次分”是同一张表
        （seq 严格递增，新分一定是末尾一笔，v3 §4.4(a)）。不传时行为
        与今天完全一致。纯函数、零写账。
        """
        ratings: list[int] = []
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if (
                    ev.event_type == "vocab.graded"
                    and ev.payload.get("word") == word
                    and ev.payload.get("direction") == direction
                ):
                    ratings.append(int(ev.payload["review_rating"]))
        if pending_rating is not None:
            ratings.append(int(pending_rating))

        consec_3 = 0
        fail_since_grad = 0
        for rt in ratings:
            if rt == 3:
                consec_3 += 1
                if consec_3 >= 2:
                    fail_since_grad = 0
            else:
                consec_3 = 0
                if rt == 1:
                    fail_since_grad += 1

        return {
            "word": word,
            "direction": direction,
            "fail_since_graduation": fail_since_grad,
            "consecutive_rating3": consec_3,
            "is_nail": fail_since_grad >= 3,
            "ready_to_graduate": consec_3 >= 2,
        }

    def v1_ingest_word(
        self,
        *,
        word: str,
        tier: int,
        meaning: str,
        phonetic: str = "",
        fsrs_card: str | None = None,
        rev_card: str | None = None,
        exam_years_covered: int | None = None,
        exam_total_count: int | None = None,
        exam_years_list: str = "",
        now: datetime | None = None,
    ) -> EventRecord:
        """V1 词表入库与分层: preserves tier 1..7 as raw data, rev_eligible strictly tier==1."""
        w = word.strip()
        if not w:
            raise VocabFlowError("V1 拒收：word 不能为空")
        if int(tier) not in VALID_TIERS:
            raise VocabFlowError(f"V1 拒收 ({w})：tier={tier!r} 非法，按现行口径必须为 1..7 原值保真")
        if not (meaning or "").strip():
            raise VocabFlowError(f"V1 拒收 ({w})：释义 meaning 不能为空")

        fwd_json = fsrs_card if (fsrs_card and fsrs_card.strip()) else new_card_json(now)
        rev_json = rev_card if (rev_card and rev_card.strip()) else new_card_json(now)
        validate_card_json(fwd_json)
        validate_card_json(rev_json)

        rev_eligible = int(tier) == 1
        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{w}",
            card_id=self._card_id(w, "fwd"),
            event_type="vocab.word_upserted",
            station_from="V1",
            station_to="V1",
            actor="script",
            evidence_kind="verified",
            payload={
                "word": w,
                "phonetic": phonetic,
                "meaning": meaning.strip(),
                "fsrs_card": fwd_json,
                "introduced": 0,
                "due": None,
                "example": "",
                "hook": "",
                "rev_card": rev_json,
                "rev_introduced": 0,
                "rev_due": None,
                "tier": int(tier),
                "rev_eligible": rev_eligible,
                "exam_years_covered": exam_years_covered,
                "exam_total_count": exam_total_count,
                "exam_years_list": exam_years_list,
            },
        )
        return self.gate.try_advance(
            flow_id="vocab",
            entity_id=f"word:{w}",
            card_id=self._card_id(w, "fwd"),
            from_station="V1",
            to_station="V2",
        )

    def v2_assemble_daily_queue(
        self,
        *,
        day: str | None = None,
        daily_new_quota: int,
        due_fwd_words: list[str],
        due_rev_words: list[str],
        new_candidates: list[str],
        rev_new_candidates: list[str],
        nails_words: list[str] | None = None,
    ) -> dict:
        """V2 每日队列装配: applies brake valve, rev_new<=10 & tier==1 only, excludes today's new."""
        d = day or today_ymd()
        due_load = len(due_fwd_words) + len(due_rev_words)
        allowed_new = brake_valve_cap(due_load, daily_new_quota)
        locked_new = list(dict.fromkeys(new_candidates))[:allowed_new]
        locked_new_set = set(locked_new)

        # 2026-12-14 ⑨修法：刹车阀的负载帽同时管反向新卡。
        # 反向新卡 = min(10, 阀给的定额)：阀给 0 则反向 0，给满则反向 10，
        # 中档（141-180，阀给 8）则反向 8。到期队列（正向/反向）直通，不受阀管。
        rev_new_cap = min(10, allowed_new)
        # V7 reverse new cards: ONLY tier==1, max rev_new_cap/day, exclude words drawn as new today
        valid_rev_new: list[str] = []
        for w in dict.fromkeys(rev_new_candidates):
            # 先判后 append：rev_new_cap 为 0（负载 >180）时一个都不许进。
            if len(valid_rev_new) >= rev_new_cap:
                break
            if w in locked_new_set:
                continue
            st = self.get_word_state(w)
            if st is None or int(st.get("tier", 4)) != 1:
                continue
            valid_rev_new.append(w)

        pinned_nails = list(dict.fromkeys(nails_words or []))
        picked: set[tuple[str, str]] = set()
        for kind, wlist in (
            ("due", due_fwd_words),
            ("new", locked_new),
            ("rev_due", due_rev_words),
            ("rev_new", valid_rev_new),
        ):
            for w in wlist:
                direction = "rev" if kind.startswith("rev") else "fwd"
                self.store.append(
                    flow_id="vocab",
                    entity_id=f"word:{w}:{direction}",
                    card_id=self._card_id(w, direction),
                    event_type="vocab.today_pick_recorded",
                    station_from="V2",
                    station_to="V2",
                    actor="script",
                    evidence_kind="verified",
                    payload={"date": d, "word": w, "kind": kind},
                )
                picked.add((w, direction))

        # Pinned nails with no pick in that direction still get a nail pick:
        # they are worked today (session runs V6 first) and the pick is the
        # V2 exit evidence for their V2->V6 advance.
        for w in pinned_nails:
            for direction in ("fwd", "rev"):
                if (w, direction) in picked:
                    continue
                if not self.compute_nails_stats(w, direction)["is_nail"]:
                    continue
                self.store.append(
                    flow_id="vocab",
                    entity_id=f"word:{w}:{direction}",
                    card_id=self._card_id(w, direction),
                    event_type="vocab.today_pick_recorded",
                    station_from="V2",
                    station_to="V2",
                    actor="script",
                    evidence_kind="verified",
                    payload={"date": d, "word": w, "kind": "nail"},
                )
                picked.add((w, direction))

        self.store.append(
            flow_id="vocab",
            entity_id=f"queue:{d}",
            card_id=f"card_vocab_queue_{d}",
            event_type="vocab.queue_locked",
            station_from="V2",
            station_to="V2",
            actor="script",
            evidence_kind="verified",
            payload={
                "date": d,
                "due_load": due_load,
                "requested_new_quota": int(daily_new_quota),
                "effective_new_cap": allowed_new,
                "effective_rev_new_cap": rev_new_cap,
                "due_fwd": due_fwd_words,
                "new_fwd": locked_new,
                "due_rev": due_rev_words,
                "new_rev": valid_rev_new,
                "pinned_nails": pinned_nails,
            },
        )

        # V2 is a per-word fan-out (vocab.json branches V6/V7/V3): advance each
        # word's card out of V2 so V3/V6/V7 can stamp from their own stations.
        # Cards already at a work station are left alone (guarded by current
        # station); fresh per-direction entities start at V2 (entry station).
        advances: list[dict] = []

        def _advance(entity_id: str, card_id: str, from_station: str, to_station: str, word: str, direction: str) -> None:
            cur = self._card_current_station(entity_id, card_id)
            if from_station == "V2":
                if cur is not None and cur != "V2":
                    return
            elif cur != from_station:
                return
            self.gate.try_advance(
                flow_id="vocab", entity_id=entity_id, card_id=card_id,
                from_station=from_station, to_station=to_station,
            )
            advances.append({"word": word, "direction": direction, "from": from_station, "to": to_station})

        for w in list(dict.fromkeys(due_fwd_words)) + locked_new:
            _advance(f"word:{w}:fwd", self._card_id(w, "fwd"), "V2", "V3", w, "fwd")
        for w in list(dict.fromkeys(due_rev_words)) + valid_rev_new:
            _advance(f"word:{w}:rev", self._card_id(w, "rev"), "V2", "V7", w, "rev")
        for w in pinned_nails:
            for direction in ("fwd", "rev"):
                if not self.compute_nails_stats(w, direction)["is_nail"]:
                    continue
                ent = f"word:{w}:{direction}"
                cid = self._card_id(w, direction)
                cur = self._card_current_station(ent, cid)
                if cur is None or cur == "V2":
                    _advance(ent, cid, "V2", "V6", w, direction)
                elif direction == "fwd" and cur == "V3":
                    _advance(ent, cid, "V3", "V6", w, direction)
                elif direction == "rev" and cur == "V7":
                    _advance(ent, cid, "V7", "V6", w, direction)

        return {
            "date": d,
            "due_load": due_load,
            "effective_new_cap": allowed_new,
            "effective_rev_new_cap": rev_new_cap,
            "due_fwd": due_fwd_words,
            "new_fwd": locked_new,
            "due_rev": due_rev_words,
            "new_rev": valid_rev_new,
            "pinned_nails": pinned_nails,
            "card_advances": advances,
        }

    def v2_close_manifest(self, *, day: str | None = None) -> dict:
        """2026-12-11 单子修法：收场去掉单子（清理）。

        追加-only 账本里“去掉”只能是一条退役记录，不能删事件：
        落一条 vocab.manifest_closed（日期=当天），表示当天单子已退役。
        真正的过期是日期本身（评分校验与 V2 谓词只认 date == 今天），
        本记录只作审计；评分校验不查它——否则一次误收场会让当天余下
        的评分无路可走（同日重锁幂等跳过，没法重开单子）。
        当天重复调用直接跳过（幂等）。
        """
        d = day or today_ymd()
        for ev in self.store.iter_entity_events("vocab", f"queue:{d}", include_synthetic=False, upcast=False):
            if ev.event_type == "vocab.manifest_closed":
                return {"date": d, "already_closed": True}
        self.store.append(
            flow_id="vocab",
            entity_id=f"queue:{d}",
            card_id=f"card_vocab_queue_{d}",
            event_type="vocab.manifest_closed",
            station_from="V2",
            station_to="V2",
            actor="script",
            evidence_kind="verified",
            payload={"date": d},
        )
        return {"date": d, "already_closed": False}

    def v3_grade_forward(
        self,
        *,
        word: str,
        rating: int,
        used_clue: bool = False,
        answer_latency_ms: int | None = None,
        now: datetime | None = None,
    ) -> tuple[EventRecord, dict]:
        """V3 正向裸答与评分: enforces clue cap <=2, rating==1 pulls due to today, routes branch."""
        if rating not in (1, 2, 3, 4):
            raise VocabFlowError(f"V3 拒收 ({word})：rating={rating!r} 必须在 1..4")
        if used_clue and rating > 2:
            raise VocabFlowError(f"V3 拒收 ({word})：带句线索答对封顶 2 分，禁止评 {rating} 分")

        st = self.get_word_state(word)
        if st is None:
            raise VocabFlowError(f"V3 拒收：词 {word!r} 尚未入库 (V1)")

        # Cross-check against objective trace (only flag genuine discrepancy)
        trace_discrepancy = False
        if answer_latency_ms is not None and answer_latency_ms > 20000 and rating == 4:
            trace_discrepancy = True

        cur = now or now_dt()
        self._require_on_today_manifest(word, "fwd", station="V3", day=cur.date().isoformat())

        # 2026-12-15 原子性 ①⑤（v3 §5.2）：去路先算、路由先验——写分前
        # 只验“分支存在 + 当前站”，确定性拒收在任何事件落盘前报出。
        seq_lo = self.store.max_seq()
        # Determine next station per V3 branch rules (pending_rating 把待写分
        # 计入钉子户判定，与写分后门卫读到的序列是同一张表，v3 §4.4)
        nails = self.compute_nails_stats(word, "fwd", pending_rating=rating)
        missing_he = (not (st.get("hook") or "").strip()) or (not (st.get("example") or "").strip())
        cur_station = self._current_station_for_card(self._card_id(word, "fwd"))
        if nails["is_nail"] or (nails["ready_to_graduate"] and cur_station != "V6"):
            # is_nail stays True through the whole nail episode (fail count only
            # resets on 2 consecutive rating==3); ready_to_graduate catches the
            # grade that completes the streak so V6 can confirm graduation.
            to_st = "V6"
        elif nails["ready_to_graduate"]:
            # 2026-12-14 ④修法：卡已在 V6 且刚连对两次 3，直接毕业去 V2，
            # 不再回 V6 自环（否则站位滞后一拍，清零后仍挂 V6）。
            # ready 只在本次评 3 时为真（评 1/2/4 都会断连胜），故与下
            # 面的评 1→V4 / 评 2 缺钩→V5 分支互斥，顺序无冲突。
            to_st = "V2"
        elif rating == 1:
            to_st = "V4"
        elif rating == 2 and missing_he:
            to_st = "V5"
        else:
            # Rev-eligible tier-1 words return to the pool (V2): reverse admission
            # is V2 queue routing (rev_new -> V7 on the REV card). The old V3->V7
            # routing stranded the FWD card at the rev station, where no later
            # fwd grade could ever stamp from again.
            to_st = "V2"
        self.gate.precheck_route(
            flow_id="vocab",
            entity_id=f"word:{word}:fwd",
            card_id=self._card_id(word, "fwd"),
            from_station=cur_station,
            to_station=to_st,
        )
        # 检查点 A（v3 §5.5.3）：写分前，区间内出现外部写入就拒，分还没写。
        self._check_score_window(seq_lo=seq_lo, card_id=self._card_id(word, "fwd"), own_ids=[])

        new_card, new_due = review_card(
            st.get("fsrs_card", ""),
            rating,
            now=cur,
            pull_rating1_to_today=True,
        )
        rlog_id = self._next_rlog_id()
        rec_graded, _ = self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:fwd",
            card_id=self._card_id(word, "fwd"),
            event_type="vocab.graded",
            station_from="V3",
            station_to="V3",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "id": rlog_id,
                "card_id": None,
                "word": word,
                "direction": "fwd",
                "review_time": int(cur.timestamp()),
                "review_rating": int(rating),
                "review_state": 2 if rating >= 2 else 3,
                "review_duration": answer_latency_ms,
                "used_clue": bool(used_clue),
                "trace_discrepancy": trace_discrepancy,
                "due_after": new_due,
            },
        )
        # Update word FSRS state
        updated = dict(st)
        updated["fsrs_card"] = new_card
        updated["introduced"] = 1
        updated["due"] = new_due
        rec_upserted, _ = self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}",
            card_id=self._card_id(word, "fwd"),
            event_type="vocab.word_upserted",
            station_from="V3",
            station_to="V3",
            actor="script",
            evidence_kind="verified",
            payload=updated,
        )
        # 检查点 B（v3 §5.5.3）：写分后、终检前，区间内除本次两笔外出现
        # 同卡 station.passed / vocab.graded 就拒，拦的是戳、不是分。
        self._check_score_window(
            seq_lo=seq_lo,
            card_id=self._card_id(word, "fwd"),
            own_ids=[rec_graded.event_id, rec_upserted.event_id],
        )

        passed = self.gate.try_advance(
            flow_id="vocab",
            entity_id=f"word:{word}:fwd",
            card_id=self._card_id(word, "fwd"),
            from_station=cur_station,
            to_station=to_st,
        )
        return passed, {
            "word": word,
            "due_after": new_due,
            "next_station": to_st,
            "needs_enrich": rating in (1, 2) and missing_he,
            "is_nail": nails["is_nail"],
            "trace_discrepancy": trace_discrepancy,
        }

    def v4_complete_relearn(
        self,
        *,
        word: str,
        direction: str = "fwd",
        relearn_rating: int,
        now: datetime | None = None,
        source_tag: str = "",
    ) -> EventRecord:
        """V4 当天回炉 (1 round only before session close).

        裁定（Ben 2026-12-10）：回炉评分只记事件、不进调度器；回炉答对
        明天仍到期再考（卡的 S/D/到期日不动）。
        """
        if relearn_rating not in (1, 2, 3, 4):
            raise VocabFlowError(f"V4 拒收：relearn_rating={relearn_rating!r} 非法")
        st = self.get_word_state(word)
        if st is None:
            raise VocabFlowError(f"V4 拒收：未知词 {word!r}")

        cur = now or now_dt()
        card_id = self._card_id(word, direction)
        missing_he = (not (st.get("hook") or "").strip()) or (not (st.get("example") or "").strip())
        nails = self.compute_nails_stats(word, direction)
        if missing_he:
            to_st = "V5"
        elif nails["is_nail"]:
            to_st = "V6"
        else:
            to_st = "V2"
        cur_station = self._current_station_for_card(card_id)
        if cur_station not in ("V2", "V4", "V6"):
            raise VocabFlowError(
                f"V4 拒收 ({word})：卡在 {cur_station}，不在 V2/V4/V6，未写入回炉事件"
            )
        if cur_station == "V2" and not self._has_today_pick(word, direction, day=cur.date().isoformat()):
            # 2026-12-19 返工：V2 出站硬凭证 word_picked_for_today 缺失时
            # 写前拒收，不落孤儿 vocab.relearn_completed；有当日 pick 的
            # V2（当日重答回池）放行。纯读预检，零写账。
            raise VocabFlowError(
                f"V4 拒收 ({word})：卡在 V2 且当日无 pick，未写入回炉事件"
            )
        # 写账前先验路由与当前站，避免门卫拒收时留下孤儿 vocab.relearn_completed
        self.gate.precheck_route(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=card_id,
            from_station=cur_station,
            to_station=to_st,
        )
        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=card_id,
            event_type="vocab.relearn_completed",
            station_from="V4",
            station_to="V4",
            actor="ben",
            evidence_kind="verified",
            source_tag=source_tag,
            ts=cur.isoformat(),
            payload={"word": word, "direction": direction, "relearn_rating": int(relearn_rating), "day": cur.date().isoformat(), **({"origin": source_tag} if source_tag else {})},
        )
        return self.gate.try_advance(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=card_id,
            from_station=cur_station,
            to_station=to_st,
        )

    def v5_enrich_weak_word(self, *, word: str, hook: str, example: str, direction: str = "fwd") -> EventRecord:
        """V5 弱词例句钩子质检 (hard rejects hollow / Chinese / short examples)."""
        validate_enrich_quality(word, hook, example)
        st = self.get_word_state(word)
        if st is None:
            raise VocabFlowError(f"V5 拒收：未知词 {word!r}")

        card_id = self._card_id(word, direction)
        nails = self.compute_nails_stats(word, direction)
        to_st = "V6" if nails["is_nail"] else "V2"
        cur_station = self._current_station_for_card(card_id)
        if cur_station not in ("V2", "V4", "V5", "V6"):
            raise VocabFlowError(
                f"V5 拒收 ({word})：卡在 {cur_station}，不在 V2/V4/V5/V6，未写入例句/钩子事件"
            )
        if cur_station == "V2" and not self._has_today_pick(word, direction, day=now_dt().date().isoformat()):
            # 2026-12-19 返工：V2 出站硬凭证 word_picked_for_today 缺失时
            # 写前拒收，不落孤儿 vocab.enriched / word_upserted；有当日
            # pick 的 V2（当日重答回池）放行。纯读预检，零写账。
            raise VocabFlowError(
                f"V5 拒收 ({word})：卡在 V2 且当日无 pick，未写入例句/钩子事件"
            )
        # 写账前先验路由与当前站，避免门卫拒收时留下孤儿 vocab.enriched / word_upserted
        self.gate.precheck_route(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=card_id,
            from_station=cur_station,
            to_station=to_st,
        )
        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=card_id,
            event_type="vocab.enriched",
            station_from="V5",
            station_to="V5",
            actor="model",
            evidence_kind="verified",
            payload={"word": word, "hook": hook.strip(), "example": example.strip()},
        )
        updated = dict(st)
        updated["hook"] = hook.strip()
        updated["example"] = example.strip()
        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}",
            card_id=self._card_id(word, "fwd"),
            event_type="vocab.word_upserted",
            station_from="V5",
            station_to="V5",
            actor="script",
            evidence_kind="verified",
            payload=updated,
        )
        return self.gate.try_advance(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=card_id,
            from_station=cur_station,
            to_station=to_st,
        )

    def v5_stage_hook_example(self, *, word: str, hook: str, example: str, direction: str = "fwd") -> EventRecord:
        """V5 随编随记（2026-12-14 ⑧修法）：钩子/例句编好当场只写一条 vocab.enriched
        进事件账，会话中途断了也不丢；收尾再补齐其余动作（见 v5_close_staged）。

        与 v5_enrich_weak_word 的区别：只写 enriched，不写 word_upserted（投影
        不消费 enriched，重建是纯成本，故不调 rebuild_all），不调门卫（卡站位
        不动，仍留在 V4/V5）。质检与 v5 同口径，当场验、不合格当场重编。
        payload 与 v5 的 enriched 逐字相同，事件类型与字段一字不动。
        """
        validate_enrich_quality(word, hook, example)
        st = self.get_word_state(word)
        if st is None:
            raise VocabFlowError(f"V5 拒收：未知词 {word!r}")
        rec, _ = self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=self._card_id(word, direction),
            event_type="vocab.enriched",
            station_from="V5",
            station_to="V5",
            actor="model",
            evidence_kind="verified",
            payload={"word": word, "hook": hook.strip(), "example": example.strip()},
        )
        return rec

    def v5_close_staged(self, *, word: str, direction: str = "fwd") -> EventRecord | dict:
        """收尾补齐已随编随记的词（2026-12-14 ⑧修法）：只对已 stage 且卡仍在 V5
        的词补它欠下的两步——写一条 word_upserted 把 hook/example 刷进投影，
        再 gate.try_advance 从 V5 到 V6（钉子户）或 V2。

        未随编随记的词不走这里，走现有 v5_enrich_weak_word（一字不动）。
        卡不在 V5 时拒收：V4 的卡等回炉自己走（缺钩已补，v4 会改去 V2），
        不许收尾越过回炉直接挪站。

        2026-12-15 晚补：卡已随评分离开 V5（V6/V2/V4）且 hook/example 已由
        评分时的 word_upserted 刷进词记录时，收尾无事可做——返回 skipped
        不写事件、不挪站、不报错（此前直接拒收，12-15 晚 13 个词全报
        “卡在 V6 不在 V5”，hooks 明明已落账）。判定须三条全满足：①该方向
        entity 上有一次随编随记（vocab.enriched）；②其后有一次评分
        （vocab.graded）；③当前词记录里的 hook/example 与 stage 的那份逐字相同。
        只满足 ①③ 而无 ② 的（如走完 v5 正常路到 V2 的词）仍拒收——它没走过
        stage+评分这条路，close 不是它的入口。
        """
        st = self.get_word_state(word)
        if st is None:
            raise VocabFlowError(f"V5 拒收：未知词 {word!r}")
        if not (st.get("hook") or "").strip() or not (st.get("example") or "").strip():
            raise VocabFlowError(f"V5 拒收 ({word})：未随编随记 hook/example，先走 vocab-enrich")
        cur = self._current_station_for_card(self._card_id(word, direction))
        if cur != "V5":
            staged = None
            graded_after = False
            for ev in self.store.iter_entity_events(
                "vocab", f"word:{word}:{direction}", include_synthetic=False, upcast=False
            ):
                if ev.event_type == "vocab.enriched":
                    staged = ev
                    graded_after = False
                elif ev.event_type == "vocab.graded" and staged is not None:
                    graded_after = True
            if (
                staged is not None
                and graded_after
                and (st.get("hook") or "").strip() == (staged.payload.get("hook") or "").strip()
                and (st.get("example") or "").strip() == (staged.payload.get("example") or "").strip()
            ):
                return {
                    "skipped": word,
                    "station": cur,
                    "reason": "hook/example 已随评分落账，卡已离开 V5，收尾不挪站",
                }
            raise VocabFlowError(f"V5 拒收 ({word})：卡在 {cur} 不在 V5，收尾不挪站")
        updated = dict(st)
        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}",
            card_id=self._card_id(word, "fwd"),
            event_type="vocab.word_upserted",
            station_from="V5",
            station_to="V5",
            actor="script",
            evidence_kind="verified",
            payload=updated,
        )
        nails = self.compute_nails_stats(word, direction)
        to_st = "V6" if nails["is_nail"] else "V2"
        return self.gate.try_advance(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=self._card_id(word, direction),
            from_station="V5",
            to_station=to_st,
        )

    def v6_nail_session_and_check_graduation(
        self,
        *,
        word: str,
        direction: str = "fwd",
        root_breakdown: str,
        confusable_contrast: str,
    ) -> tuple[EventRecord | None, dict]:
        """V6 钉子户专项拆解: graduates to V2 ONLY on consecutive 2x unhinted rating==3."""
        st = self.get_word_state(word)
        if st is None:
            raise VocabFlowError(f"V6 拒收：未知词 {word!r}")
        if not (st.get("hook") or "").strip() or not (st.get("example") or "").strip():
            raise VocabFlowError(f"V6 拒收 ({word})：缺少非空 hook/example，请先过 V5")
        if not root_breakdown.strip() or not confusable_contrast.strip():
            raise VocabFlowError(f"V6 拒收 ({word})：专项拆解必须含词根拆解与易混词对照")

        card_id = self._card_id(word, direction)
        cur_station = self._current_station_for_card(card_id)
        if cur_station != "V6":
            raise VocabFlowError(
                f"V6 拒收 ({word})：卡在 {cur_station}，不在 V6，未写入钉子户专项事件"
            )
        # 写账前先验路由，避免门卫拒收时留下孤儿 vocab.nail_session_logged
        self.gate.precheck_route(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=card_id,
            from_station=cur_station,
            to_station="V2",
        )
        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=card_id,
            event_type="vocab.nail_session_logged",
            station_from="V6",
            station_to="V6",
            actor="model",
            evidence_kind="verified",
            payload={
                "word": word,
                "direction": direction,
                "root_breakdown": root_breakdown.strip(),
                "confusable_contrast": confusable_contrast.strip(),
            },
        )
        stats = self.compute_nails_stats(word, direction)
        # Graduation decision delegated directly to Gate + vocab.json V6 predicate (consecutive_tail_count >= 2)
        try:
            ev = self.gate.try_advance(
                flow_id="vocab",
                entity_id=f"word:{word}:{direction}",
                card_id=card_id,
                from_station="V6",
                to_station="V2",
            )
        except GateRejectedError:
            # Not graduated: return the card to the grading pool (V6->V3) so the
            # word can be re-graded and keep building its streak. Without this
            # return the card strands at V6 and no later V3 grade can stamp.
            # (Gate rejection here is the expected not-yet-graduated outcome.)
            try:
                self.gate.try_advance(
                    flow_id="vocab",
                    entity_id=f"word:{word}:{direction}",
                    card_id=card_id,
                    from_station="V6",
                    to_station="V3",
                )
            except GateRejectedError:
                return None, {**stats, "graduated": False, "next_station": "V6"}
            return None, {**stats, "graduated": False, "next_station": "V3"}

        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=card_id,
            event_type="vocab.nail_graduated",
            station_from="V6",
            station_to="V2",
            actor="gate",
            evidence_kind="verified",
            payload={"word": word, "direction": direction, "consecutive_rating3": stats["consecutive_rating3"]},
        )
        return ev, {**stats, "graduated": True}

    def v7_grade_reverse(
        self,
        *,
        word: str,
        rating: int,
        twice_spelling_confirmed: bool = False,
        spelling_attempts_trace: list[str] | None = None,
        now: datetime | None = None,
    ) -> tuple[EventRecord, dict]:
        """V7 反向拼写闭环 (中->英): STRICTLY tier==1 only; miss requires [自报·两次收齐]."""
        if rating not in (1, 2, 3, 4):
            raise VocabFlowError(f"V7 拒收 ({word})：rating={rating!r} 必须在 1..4")
        st = self.get_word_state(word)
        if st is None:
            raise VocabFlowError(f"V7 拒收：词 {word!r} 尚未入库")
        if int(st["tier"]) != 1:
            raise VocabFlowError(
                f"V7 物理拦截 ({word})：tier={st['tier']} != 1（按现行口径仅 tier==1 允许开启反向拼写卡）"
            )
        if rating < 3 and not twice_spelling_confirmed:
            raise VocabFlowError(f"V7 拦截 ({word})：拼错必须收齐「看着写一次 + 闭卷默写一次」两次确认才放行")

        # Cross-check self_report against objective spelling interaction trace (discrepancy only)
        trace_discrepancy = False
        if rating < 3 and spelling_attempts_trace is not None and len(spelling_attempts_trace) < 2:
            trace_discrepancy = True

        cur = now or now_dt()
        self._require_on_today_manifest(word, "rev", station="V7", day=cur.date().isoformat())

        # 2026-12-15 原子性 ①⑤（v3 §5.2）：与 v3 同款——去路先算、路由先验。
        seq_lo = self.store.max_seq()
        nails = self.compute_nails_stats(word, "rev", pending_rating=rating)
        cur_station = self._current_station_for_card(self._card_id(word, "rev"))
        if nails["is_nail"] or (nails["ready_to_graduate"] and cur_station != "V6"):
            to_st = "V6"
        elif nails["ready_to_graduate"]:
            # 2026-12-14 ④修法：与 v3 同款——卡已在 V6 且刚连对两次 3，
            # 直接毕业去 V2，不再回 V6 自环。
            to_st = "V2"
        elif rating == 1:
            to_st = "V4"
        else:
            to_st = "V2"
        self.gate.precheck_route(
            flow_id="vocab",
            entity_id=f"word:{word}:rev",
            card_id=self._card_id(word, "rev"),
            from_station=cur_station,
            to_station=to_st,
        )
        # 检查点 A（v3 §5.5.3）：写分前，区间内出现外部写入就拒，分还没写。
        self._check_score_window(seq_lo=seq_lo, card_id=self._card_id(word, "rev"), own_ids=[])

        new_rev_card, new_rev_due = review_card(
            st.get("rev_card", ""),
            rating,
            now=cur,
            pull_rating1_to_today=True,
        )
        rlog_id = self._next_rlog_id()
        rec_graded, _ = self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:rev",
            card_id=self._card_id(word, "rev"),
            event_type="vocab.graded",
            station_from="V7",
            station_to="V7",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "id": rlog_id,
                "card_id": None,
                "word": word,
                "direction": "rev",
                "review_time": int(cur.timestamp()),
                "review_rating": int(rating),
                "review_state": 2 if rating >= 2 else 3,
                "review_duration": None,
                "trace_discrepancy": trace_discrepancy,
                "rev_due_after": new_rev_due,
            },
            reserved=build_reserved_fields({"audit_sampled": None, "audit_passed": None}),
        )
        updated = dict(st)
        updated["rev_card"] = new_rev_card
        updated["rev_introduced"] = 1
        updated["rev_due"] = new_rev_due
        rec_upserted, _ = self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}",
            card_id=self._card_id(word, "fwd"),
            event_type="vocab.word_upserted",
            station_from="V7",
            station_to="V7",
            actor="script",
            evidence_kind="verified",
            payload=updated,
        )
        # 检查点 B（v3 §5.5.3）：窗口卡是 rev 卡（upserted 虽落在 fwd 卡
        # 名下，仍列入 own_ids；守卫只认 rev 卡上的 station.passed /
        # vocab.graded，fwd 卡的 upserted 本来就不进判定）。
        self._check_score_window(
            seq_lo=seq_lo,
            card_id=self._card_id(word, "rev"),
            own_ids=[rec_graded.event_id, rec_upserted.event_id],
        )

        sr = {"rev_miss_twice_confirm": {"note": f"两次拼写已收齐 ({len(spelling_attempts_trace or [])} trace)"}} if rating < 3 else None
        passed = self.gate.try_advance(
            flow_id="vocab",
            entity_id=f"word:{word}:rev",
            card_id=self._card_id(word, "rev"),
            from_station=cur_station,
            to_station=to_st,
            provided_self_reports=sr,
        )
        return passed, {
            "word": word,
            "rev_due_after": new_rev_due,
            "next_station": to_st,
            "trace_discrepancy": trace_discrepancy,
        }
