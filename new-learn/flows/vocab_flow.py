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

    def compute_nails_stats(self, word: str, direction: str = "fwd") -> dict:
        """Compute nail trigger & graduation streak from vocab.graded events."""
        ratings: list[int] = []
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if (
                    ev.event_type == "vocab.graded"
                    and ev.payload.get("word") == word
                    and ev.payload.get("direction") == direction
                ):
                    ratings.append(int(ev.payload["review_rating"]))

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

        # V7 reverse new cards: ONLY tier==1, max 10/day, exclude words drawn as new today
        valid_rev_new: list[str] = []
        for w in dict.fromkeys(rev_new_candidates):
            if w in locked_new_set:
                continue
            st = self.get_word_state(w)
            if st is None or int(st.get("tier", 4)) != 1:
                continue
            valid_rev_new.append(w)
            if len(valid_rev_new) >= 10:
                break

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
            "due_fwd": due_fwd_words,
            "new_fwd": locked_new,
            "due_rev": due_rev_words,
            "new_rev": valid_rev_new,
            "pinned_nails": pinned_nails,
            "card_advances": advances,
        }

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
        new_card, new_due = review_card(
            st.get("fsrs_card", ""),
            rating,
            now=cur,
            pull_rating1_to_today=True,
        )
        rlog_id = self._next_rlog_id()
        self.store.append(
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
        self.store.append(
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

        # Determine next station per V3 branch rules
        nails = self.compute_nails_stats(word, "fwd")
        missing_he = (not (st.get("hook") or "").strip()) or (not (st.get("example") or "").strip())
        if nails["is_nail"] or nails["ready_to_graduate"]:
            # is_nail stays True through the whole nail episode (fail count only
            # resets on 2 consecutive rating==3); ready_to_graduate catches the
            # grade that completes the streak so V6 can confirm graduation.
            to_st = "V6"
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

        passed = self.gate.try_advance(
            flow_id="vocab",
            entity_id=f"word:{word}:fwd",
            card_id=self._card_id(word, "fwd"),
            from_station="V3",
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
        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=self._card_id(word, direction),
            event_type="vocab.relearn_completed",
            station_from="V4",
            station_to="V4",
            actor="ben",
            evidence_kind="verified",
            source_tag=source_tag,
            ts=cur.isoformat(),
            payload={"word": word, "direction": direction, "relearn_rating": int(relearn_rating), "day": cur.date().isoformat(), **({"origin": source_tag} if source_tag else {})},
        )
        missing_he = (not (st.get("hook") or "").strip()) or (not (st.get("example") or "").strip())
        nails = self.compute_nails_stats(word, direction)
        if missing_he:
            to_st = "V5"
        elif nails["is_nail"]:
            to_st = "V6"
        else:
            to_st = "V2"
        return self.gate.try_advance(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=self._card_id(word, direction),
            from_station="V4",
            to_station=to_st,
        )

    def v5_enrich_weak_word(self, *, word: str, hook: str, example: str, direction: str = "fwd") -> EventRecord:
        """V5 弱词例句钩子质检 (hard rejects hollow / Chinese / short examples)."""
        validate_enrich_quality(word, hook, example)
        st = self.get_word_state(word)
        if st is None:
            raise VocabFlowError(f"V5 拒收：未知词 {word!r}")

        self.store.append(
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

        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=self._card_id(word, direction),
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
                card_id=self._card_id(word, direction),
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
                    card_id=self._card_id(word, direction),
                    from_station="V6",
                    to_station="V3",
                )
            except GateRejectedError:
                return None, {**stats, "graduated": False, "next_station": "V6"}
            return None, {**stats, "graduated": False, "next_station": "V3"}

        self.store.append(
            flow_id="vocab",
            entity_id=f"word:{word}:{direction}",
            card_id=self._card_id(word, direction),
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
        new_rev_card, new_rev_due = review_card(
            st.get("rev_card", ""),
            rating,
            now=cur,
            pull_rating1_to_today=True,
        )
        rlog_id = self._next_rlog_id()
        self.store.append(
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
        self.store.append(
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

        nails = self.compute_nails_stats(word, "rev")
        if nails["is_nail"] or nails["ready_to_graduate"]:
            to_st = "V6"
        elif rating == 1:
            to_st = "V4"
        else:
            to_st = "V2"

        sr = {"rev_miss_twice_confirm": {"note": f"两次拼写已收齐 ({len(spelling_attempts_trace or [])} trace)"}} if rating < 3 else None
        passed = self.gate.try_advance(
            flow_id="vocab",
            entity_id=f"word:{word}:rev",
            card_id=self._card_id(word, "rev"),
            from_station="V7",
            to_station=to_st,
            provided_self_reports=sr,
        )
        return passed, {
            "word": word,
            "rev_due_after": new_rev_due,
            "next_station": to_st,
            "trace_discrepancy": trace_discrepancy,
        }
