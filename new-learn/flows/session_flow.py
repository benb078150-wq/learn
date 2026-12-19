"""Flow 5: Learning Session Flow (学习场次流 L1-L6, auto_heal=false) — Blueprint v1.3.

Kills Problems 3, 5, 11, 14 permanently:
- L1: Disk SHA256 verification against active rule_version (1-byte tamper -> HARD REJECT),
      pending handoff ack, mandatory opening_brief stamp (Problem 14), English double gates
      (grammar < 6/12 blocks reading; prompt analysis required before full essay), delayed
      self-eval calibration logging (recorded ONLY, NOT feeding W1 until >=200 pairs),
      rest / power_save shortcut -> L5 green.
- L2: Evening mindmap & school catalog check (type-2 gaps auto-handoff to stuck.S1).
- L3: Unit execution & in-session gates (grid_timing with legal skipped: not_due|cut|sleep_gate,
      verdict gate, cut-tail `[自报·状态砍尾]` cross_checkable=True, 23:20 sleep gate).
- L4: Prefill closing draft ONLY from digital-trace activities (`attempts`, `vocab.graded`,
      `grid_timings`, `material.used`); writes `session.logged` + `metric.logged`;
      PHYSICALLY REJECTS instant subjective self-eval fields at closing!
- L5: Pure projection closing audit blocking:
      * `activity_no_session_or_metric` (Problem 5!)
      * `opening_brief_missing` (Problem 14!)
      * `vocab_weak_unenriched` (Problem 11!)
      * `vocab_relearn_pending` (Problem 1!)
      * `recheck_overdue`, `verdict_gap`, `grid_timing_gap` (legal skipped_* does NOT consume owe)
      Cross-checks ONLY `cross_checkable=True` self-reports; supports legal `owe` escape
      (`checker_bug/source_unavailable/ben_deferred/session_not_held`, 48h TTL, max 2 non-exempt).
      2026-12-18 新增销账：`owe.cleared`（原因码 ben_decision/completed，须显式传入），
      只按 owe_key 定位，事件日志两条都保留，投影删行。
- L6: Projection-derived 5-line real-number summary + handoff to `sync.Y1`.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from core.clock import now_dt, today_ymd
from core.events import EventRecord, EventStore, build_reserved_fields
from core.gate import TransitionGate
from core.handoff import ack_handoff, create_handoff
from core.runtime import FLOWS_DIR

VALID_SESSION_TYPES = frozenset({"evening", "vocab", "exercise", "english"})
VALID_SKIP_REASONS = frozenset({"not_due", "cut", "sleep_gate"})
VALID_OWE_REASONS = frozenset({"checker_bug", "source_unavailable", "ben_deferred", "session_not_held"})
# 2026-12-18 销账（owe-clear）：销账原因码须显式传入，不许默认编造。
# ben_decision = Ben 裁定销账（如 2026-12-18 批的 4 笔过期 owe 全销账）；
# completed = 该缺项已补做完成。销账不删事件，只追加 owe.cleared。
VALID_OWE_CLEAR_REASONS = frozenset({"ben_decision", "completed"})


def _live_owes(store: EventStore) -> dict[str, dict]:
    """按 seq 升序重放 owe.recorded / owe.cleared，返回仍活着的 owe_key -> 最新 recorded payload。

    销账后重记同一 owe_key 会重新活过来（最新 recorded 胜过此前的 cleared）。
    """
    live: dict[str, dict] = {}
    if not store.db_path.exists():
        return live
    for ev in store.iter_events(include_synthetic=False, upcast=False):
        if ev.event_type == "owe.recorded":
            live[ev.payload.get("owe_key") or ""] = ev.payload
        elif ev.event_type == "owe.cleared":
            live.pop(ev.payload.get("owe_key") or "", None)
    live.pop("", None)
    return live
FORBIDDEN_CLOSING_SELF_EVAL_KEYS = frozenset({
    "instant_self_eval",
    "self_eval",
    "mastery_self_rating",
    "subjective_mastery",
})


class SessionFlowError(RuntimeError):
    """Raised when a Learning Session gate blocks opening, execution, or closing."""


def compute_file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SessionFlow:
    def __init__(self, store: EventStore, *, flows_dir: Path | None = None):
        self.store = store
        self.flows_dir = flows_dir or FLOWS_DIR
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, session_id: str) -> str:
        return f"card_session_{session_id}"

    def _next_metric_id(self) -> int:
        mx = 0
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if ev.event_type == "metric.logged":
                    mx = max(mx, int(ev.payload.get("id") or 0))
        return mx + 1

    def l1_open_session(
        self,
        *,
        session_id: str,
        session_type: str,
        protocol_file: Path,
        expected_protocol_sha256: str,
        rule_version: int = 1,
        opening_brief_generated: bool = True,
        pending_handoff_ids: list[str] | None = None,
        rest_or_power_save: str | None = None,
        english_grammar_passed: int = 12,
        english_wants_reading: bool = False,
        english_prompt_analysis_passed: bool = True,
        english_wants_full_essay: bool = False,
        delayed_calibration_pair: dict | None = None,
        now: datetime | None = None,
    ) -> dict:
        """L1 开场签收与门控: disk SHA256 gate + opening_brief stamp + English double gate + delayed calibration."""
        if session_type not in VALID_SESSION_TYPES:
            raise SessionFlowError(f"L1 拒收：非法场次类型 {session_type!r}")
        if not protocol_file.exists():
            raise SessionFlowError(f"L1 拒开场：规矩文件不存在 {protocol_file}")
        actual_sha = compute_file_sha256(protocol_file)
        if actual_sha != expected_protocol_sha256:
            raise SessionFlowError(
                f"L1 盘哈希硬门拒开场：磁盘文件已被改动（实测 {actual_sha[:12]} != 预期 {expected_protocol_sha256[:12]}）"
            )

        # English double gate
        if session_type == "english" and not rest_or_power_save:
            if english_wants_reading and int(english_grammar_passed) < 6:
                raise SessionFlowError(f"L1 英语双门拦截：语法线 {english_grammar_passed}/12 < 6/12，禁正式开阅读")
            if english_wants_full_essay and not english_prompt_analysis_passed:
                raise SessionFlowError("L1 英语双门拦截：审题单练未过，禁开整篇写作")

        if session_type == "evening" and not rest_or_power_save and not opening_brief_generated:
            raise SessionFlowError("L1 拒开场：晚间场必须生成开场简报并留戳（根治问题十四）")

        cur = now or now_dt()
        day = cur.date().isoformat()
        acked: list[str] = []
        for hid in pending_handoff_ids or []:
            ack_handoff(self.store, handoff_id=hid, to_flow="session", to_station="L1")
            acked.append(hid)

        # Delayed self-eval calibration (v1.2/v1.3: record delta ONLY, do NOT feed W1 until >=200 pairs)
        cal_recorded = False
        if delayed_calibration_pair:
            pred = float(delayed_calibration_pair["predicted_score"])
            act = float(delayed_calibration_pair["actual_score"])
            delta = round(pred - act, 4)
            self.store.append(
                flow_id="session",
                entity_id=delayed_calibration_pair.get("entity_id", session_id),
                card_id=self._card_id(session_id),
                event_type="calibration.delta_recorded",
                station_from="L1",
                station_to="L1",
                actor="ben",
                evidence_kind="verified",
                ts=cur.isoformat(),
                payload={
                    "predicted_score": pred,
                    "actual_score": act,
                    "calibration_delta": delta,
                    "fed_to_w1": False,
                },
                reserved=build_reserved_fields({"calibration_delta": delta}),
            )
            cal_recorded = True

        self.store.append(
            flow_id="session",
            entity_id=session_id,
            card_id=self._card_id(session_id),
            event_type="session.opened",
            station_from="L1",
            station_to="L1",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "session_id": session_id,
                "day": day,
                "session_type": session_type,
                "rule_version": int(rule_version),
                "reread_stamp": f"已重读 @v{rule_version}/{actual_sha[:8]}",
                "opening_brief_stamped": bool(opening_brief_generated),
                "acked_handoffs": acked,
                "rest_or_power_save": rest_or_power_save,
                "calibration_recorded": cal_recorded,
            },
        )
        if rest_or_power_save in ("rest", "power_save"):
            to_st = "L5"
        elif session_type == "evening":
            to_st = "L2"
        else:
            to_st = "L3"

        self.gate.try_advance(
            flow_id="session", entity_id=session_id, card_id=self._card_id(session_id), from_station="L1", to_station=to_st
        )
        return {
            "session_id": session_id,
            "reread_stamp": f"已重读 @v{rule_version}/{actual_sha[:8]}",
            "acked_handoffs": acked,
            "next_station": to_st,
        }

    def l2_mindmap_check(
        self,
        *,
        session_id: str,
        minutes: float,
        type2_gaps: list[dict] | None = None,
        now: datetime | None = None,
    ) -> EventRecord:
        """L2 前置默图与目录抽问: type-2 gaps automatically handoff to stuck.S1."""
        cur = now or now_dt()
        day = cur.date().isoformat()
        self.store.append(
            flow_id="session",
            entity_id=f"gt:{day}:mindmap",
            card_id=self._card_id(session_id),
            event_type="grid_timing.logged",
            station_from="L2",
            station_to="L2",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "event_id": f"gt_{uuid.uuid4().hex[:10]}",
                "day": day,
                "grid": "mindmap",
                "started_at": cur.isoformat(),
                "ended_at": cur.isoformat(),
                "minutes": float(minutes),
                "created_at": cur.isoformat(),
            },
        )
        for gap in type2_gaps or []:
            create_handoff(
                self.store,
                from_flow="session",
                from_station="L2",
                to_flow="stuck",
                to_station="S1",
                kind="one_off_task",
                payload={"subject": gap.get("subject", "math"), "title": gap["title"], "source": "mindmap_type2"},
            )
        self.store.append(
            flow_id="session",
            entity_id=session_id,
            card_id=self._card_id(session_id),
            event_type="session.mindmap_checked",
            station_from="L2",
            station_to="L2",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"session_id": session_id, "minutes": float(minutes), "type2_gap_count": len(type2_gaps or [])},
        )
        return self.gate.try_advance(
            flow_id="session", entity_id=session_id, card_id=self._card_id(session_id), from_station="L2", to_station="L3"
        )

    def l3_record_units(
        self,
        *,
        session_id: str,
        grid_entries: list[dict],
        cut_tail_note: str = "",
        now: datetime | None = None,
    ) -> EventRecord:
        """L3 单元执行与场内门控: logs grid timings & legal skipped reasons (not_due|cut|sleep_gate)."""
        cur = now or now_dt()
        day = cur.date().isoformat()
        for entry in grid_entries:
            grid = entry["grid"]
            skipped = entry.get("skipped")
            if skipped is not None and skipped not in VALID_SKIP_REASONS:
                raise SessionFlowError(f"L3 拒收：非法跳过原因 {skipped!r}，允许 {sorted(VALID_SKIP_REASONS)}")
            self.store.append(
                flow_id="session",
                entity_id=f"gt:{day}:{grid}",
                card_id=self._card_id(session_id),
                event_type="grid_timing.logged",
                station_from="L3",
                station_to="L3",
                actor="script",
                evidence_kind="verified",
                ts=cur.isoformat(),
                payload={
                    "event_id": f"gt_{uuid.uuid4().hex[:10]}",
                    "day": day,
                    "grid": grid,
                    "started_at": entry.get("started_at"),
                    "ended_at": entry.get("ended_at"),
                    "minutes": float(entry.get("minutes", 0.0)),
                    "skipped": skipped,
                    "created_at": cur.isoformat(),
                },
            )
        self.store.append(
            flow_id="session",
            entity_id=session_id,
            card_id=self._card_id(session_id),
            event_type="session.unit_executed",
            station_from="L3",
            station_to="L3",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"session_id": session_id, "grid_count": len(grid_entries)},
        )
        sr = {"cut_tail_declaration": {"note": cut_tail_note.strip()}} if cut_tail_note.strip() else None
        return self.gate.try_advance(
            flow_id="session",
            entity_id=session_id,
            card_id=self._card_id(session_id),
            from_station="L3",
            to_station="L4",
            provided_self_reports=sr,
        )

    def l4_prefill_and_log_closing(
        self,
        *,
        session_id: str,
        subject: str,
        summary: str,
        metric_name: str,
        metric_value: float,
        extra_closing_fields: dict | None = None,
        now: datetime | None = None,
    ) -> dict:
        """L4 收尾落账汇总: prefills ONLY digital-trace activities; REJECTS instant closing self-eval!"""
        # F3 (2026-12-18 收尾跳 L4 修复)：先查卡当前过站，不在 L4 不许收尾。
        # 12-16/12-17 两晚卡停 L2，旧 l4 先落了 session.logged/metric.logged/
        # session.draft_prefilled 三件 L4 事件、末尾 try_advance 才被拒——站还是 L2，
        # 账上却多了三件 L4 站事件。绝不伪造没发生过的 L2/L3 过站：缺什么就明说
        # 缺什么，先补再收尾。
        last_stamp = self.store.latest_card_station_passed("session", self._card_id(session_id))
        current = (last_stamp.station_to or last_stamp.station_from) if last_stamp is not None else None
        if current != "L4":
            if current is None:
                raise SessionFlowError(
                    f"L4 收尾拒收：场次 {session_id} 的卡无任何过站记录——先跑 ops.py session-open 开场，再收尾"
                )
            if current in ("L5", "L6"):
                raise SessionFlowError(
                    f"L4 收尾拒收：场次 {session_id} 已在 {current}（已收尾），不可重复收尾"
                )
            if current in ("L1", "L2"):
                fix = (f"先补 L2 默图：ops.py session-mindmap --id {session_id} --minutes <分钟>；"
                       f"再补 L3 记格：ops.py session-grid --id {session_id} --grid <格代号> --minutes <分钟>")
                missing = "L2 默图与 L3 记格"
            elif current == "L3":
                fix = f"先补 L3 记格：ops.py session-grid --id {session_id} --grid <格代号> --minutes <分钟>"
                missing = "L3 记格"
            else:
                fix = ("按站序补前置过站：ops.py session-mindmap --id "
                       f"{session_id} --minutes <分钟>（L2）与 ops.py session-grid（L3）")
                missing = "走到 L4 的前置过站"
            raise SessionFlowError(
                f"L4 收尾拒收：场次 {session_id} 当前卡在 {current}，缺{missing}，未到 L4。"
                f"{fix}，然后重跑 ops.py session-close-log（不许伪造未发生的过站）"
            )

        extra = extra_closing_fields or {}
        forbidden_found = sorted(set(extra.keys()) & FORBIDDEN_CLOSING_SELF_EVAL_KEYS)
        if forbidden_found:
            raise SessionFlowError(
                f"L4 收尾延迟自评硬门拦截：收尾严禁记录当场主观掌握自评（须延迟至次日 L1 校准）: {forbidden_found}"
            )

        cur = now or now_dt()
        day = cur.date().isoformat()

        # Prefill draft ONLY from digital-trace events recorded today (never fabricate offline activities)
        att_cnt = 0
        vocab_cnt = 0
        grid_cnt = 0
        mat_cnt = 0
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if ev.ts[:10] != day:
                    continue
                if ev.event_type == "attempt.logged":
                    att_cnt += 1
                elif ev.event_type == "vocab.graded":
                    vocab_cnt += 1
                elif ev.event_type == "grid_timing.logged":
                    grid_cnt += 1
                elif ev.event_type == "material.used":
                    mat_cnt += 1

        draft = {
            "day": day,
            "scope": "digital_trace_only",
            "attempts_today": att_cnt,
            "vocab_graded_today": vocab_cnt,
            "grid_timings_today": grid_cnt,
            "materials_used_today": mat_cnt,
        }
        self.store.append(
            flow_id="session",
            entity_id=session_id,
            card_id=self._card_id(session_id),
            event_type="session.logged",
            station_from="L4",
            station_to="L4",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"id": session_id, "subject": subject, "summary": summary, "created_at": cur.isoformat()},
        )
        mid = self._next_metric_id()
        self.store.append(
            flow_id="session",
            entity_id=f"metric:{mid}",
            card_id=self._card_id(session_id),
            event_type="metric.logged",
            station_from="L4",
            station_to="L4",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "id": mid,
                "name": metric_name,
                "value": float(metric_value),
                "note": summary,
                "day": day,
                "created_at": cur.isoformat(),
            },
        )
        self.store.append(
            flow_id="session",
            entity_id=session_id,
            card_id=self._card_id(session_id),
            event_type="session.draft_prefilled",
            station_from="L4",
            station_to="L4",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"session_id": session_id, "draft": draft},
        )
        self.gate.try_advance(
            flow_id="session", entity_id=session_id, card_id=self._card_id(session_id), from_station="L4", to_station="L5"
        )
        return {"session_id": session_id, "draft": draft, "next_station": "L5"}

    def l5_record_owe(
        self,
        *,
        day: str,
        check_name: str,
        reason: str,
        note: str = "",
        words: list[str] | None = None,
        now: datetime | None = None,
    ) -> EventRecord:
        """Record legal owe escape hatch (48h TTL; max 2 active non-exempt; ben_deferred exempt).

        2026-12-14 ⑦修法：新 owe 必须带词单（词+天，day 字段即天）。
        words 为裸词名列表（与 L5 算出的 pending_relearn / unenriched 同口径，
        不分方向）；旧 owe 无该字段，重放时按空单处理，不重建。
        """
        if reason not in VALID_OWE_REASONS:
            raise SessionFlowError(f"L5 owe 拒收：非法原因码 {reason!r}，允许 {sorted(VALID_OWE_REASONS)}")
        cur = now or now_dt()
        # Count active non-exempt owes（2026-12-18 销账修：已销账的不计数）。
        active_non_exempt = sum(
            1
            for p in _live_owes(self.store).values()
            if p.get("reason") != "ben_deferred" and p.get("expires_at", "") > cur.isoformat()
        )
        if reason != "ben_deferred" and active_non_exempt >= 2:
            raise SessionFlowError("L5 owe 拒收：非豁免活 owe 已达上限 2 条（ben_deferred 豁免上限）")

        expires = (cur + timedelta(hours=48)).isoformat()
        rec, _ = self.store.append(
            flow_id="session",
            entity_id=f"owe:{day}:{check_name}",
            card_id=f"card_owe_{day}_{check_name}",
            event_type="owe.recorded",
            station_from="L5",
            station_to="L5",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "owe_key": f"{day}:{check_name}",
                "day": day,
                "check_name": check_name,
                "reason": reason,
                "note": note,
                "words": list(words or []),
                "expires_at": expires,
            },
        )
        return rec

    def l5_clear_owe(
        self,
        *,
        day: str,
        check_name: str,
        reason: str,
        now: datetime | None = None,
    ) -> EventRecord:
        """销账（2026-12-18 新增，Ben 2026-12-18 18:51 批）。

        只按 owe_key（day+check）定位，不许模糊匹配批量清。owe 不存在或
        已销账时拒收（SessionFlowError，非零退出）；reason 须显式传入原因码，
        不许默认。只追加 `owe.cleared` 事件，事件日志里 recorded 与 cleared
        两条都保留可审计；投影侧由 owe.cleared 删行。
        """
        if reason not in VALID_OWE_CLEAR_REASONS:
            raise SessionFlowError(f"L5 owe 销账拒收：非法原因码 {reason!r}，允许 {sorted(VALID_OWE_CLEAR_REASONS)}")
        owe_key = f"{day}:{check_name}"
        live = _live_owes(self.store)
        if owe_key not in live:
            recorded_any = False
            if self.store.db_path.exists():
                for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                    if ev.event_type == "owe.recorded" and ev.payload.get("owe_key") == owe_key:
                        recorded_any = True
                        break
            if recorded_any:
                raise SessionFlowError(f"L5 owe 销账拒收：{owe_key} 已销账，不许重复销账")
            raise SessionFlowError(f"L5 owe 销账拒收：owe 不存在 {owe_key}")
        cur = now or now_dt()
        rec, _ = self.store.append(
            flow_id="session",
            entity_id=f"owe:{day}:{check_name}",
            card_id=f"card_owe_{day}_{check_name}",
            event_type="owe.cleared",
            station_from="L5",
            station_to="L5",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "owe_key": owe_key,
                "day": day,
                "check_name": check_name,
                "reason": reason,
            },
        )
        return rec

    def l5_closing_audit(
        self,
        *,
        session_id: str,
        day: str | None = None,
        ben_draft_signed: bool = True,
        rest_or_power_save: bool = False,
        now: datetime | None = None,
    ) -> dict:
        """L5 收尾对账放行: catches Problems 1, 5, 11, 14 with zero blind spots."""
        cur = now or now_dt()
        d = day or cur.date().isoformat()
        gaps: list[str] = []

        if rest_or_power_save:
            self.store.append(
                flow_id="session",
                entity_id=session_id,
                card_id=self._card_id(session_id),
                event_type="session.closed_audit",
                station_from="L5",
                station_to="L5",
                actor="gate",
                evidence_kind="verified",
                ts=cur.isoformat(),
                payload={"session_id": session_id, "day": d, "rest_or_power_save": True, "gaps": []},
            )
            self.gate.try_advance(
                flow_id="session", entity_id=session_id, card_id=self._card_id(session_id), from_station="L5", to_station="L6"
            )
            return {"passed": True, "gaps": [], "next_station": "L6"}

        if not ben_draft_signed:
            gaps.append("ben_draft_unsigned")

        has_activity = False
        has_session_row = False
        has_metric_row = False
        has_opening_brief = False
        has_evening_session = False
        verdict_missing = 0
        today_r1_words: set[str] = set()
        today_relearned_words: set[str] = set()
        today_weak_words: set[str] = set()
        word_he: dict[str, tuple[str, str]] = {}
        active_owes: set[str] = set()
        existing_audit: dict | None = None

        # 2026-12-18 销账修：已销账的 owe 不再覆盖缺项（重放审计时同理）。
        live_owes = _live_owes(self.store)
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                p = ev.payload
                ev_day = ev.ts[:10]
                if ev.event_type == "vocab.word_upserted":
                    word_he[p["word"]] = ((p.get("hook") or "").strip(), (p.get("example") or "").strip())
                elif ev.event_type == "vocab.enriched":
                    word_he[p["word"]] = ((p.get("hook") or "").strip(), (p.get("example") or "").strip())
                elif ev.event_type == "owe.recorded" and p.get("day") == d and p.get("expires_at", "") > cur.isoformat():
                    if (p.get("owe_key") or "") in live_owes:
                        active_owes.add(p["check_name"])

                if ev_day != d and p.get("day") != d:
                    continue
                if ev.event_type == "session.opened":
                    if p.get("session_type") == "evening":
                        has_evening_session = True
                    if p.get("opening_brief_stamped"):
                        has_opening_brief = True
                elif ev.event_type == "attempt.logged":
                    has_activity = True
                    if not (p.get("verdict") or "").strip():
                        verdict_missing += 1
                elif ev.event_type == "vocab.graded":
                    has_activity = True
                    rt = int(p.get("review_rating") or 0)
                    if rt == 1:
                        today_r1_words.add(p["word"])
                        today_weak_words.add(p["word"])
                    elif rt == 2:
                        today_weak_words.add(p["word"])
                elif ev.event_type == "vocab.relearn_completed":
                    today_relearned_words.add(p["word"])
                elif ev.event_type == "session.logged":
                    has_session_row = True
                elif ev.event_type == "metric.logged":
                    has_metric_row = True
                elif ev.event_type == "session.closed_audit":
                    # 同一场次同一天的已落账审计（最新一枚为准；扫描按 seq 升序，后见者胜）。
                    # 休息审计不入（rest_or_power_save 在 L5 入口已另行处理）。
                    if ev.entity_id == session_id and p.get("day") == d and not p.get("rest_or_power_save"):
                        existing_audit = p

        # 2026-12-17 修：收尾审计幂等——同一场次同一天已落过审计，直接回放已落账的
        # verdict，不再追加重复审计、不再重复进门卫（卡在 L2 等非 L5 站时重跑会被
        # 站序错位拒绝，见 12-16：审计已落账、门卫 L5->L6 照样拒）。
        # 回放前重核覆盖：已落账缺项须仍被活 owe 覆盖，否则按未覆盖缺项拦截（与正常路径同语义）。
        if existing_audit is not None:
            stored_gaps = list(existing_audit.get("gaps") or [])
            uncovered_now = [g for g in stored_gaps if g not in active_owes]
            if uncovered_now:
                raise SessionFlowError(
                    f"L5 收尾对账拦截 ({d})：已落账审计的缺项 {uncovered_now} 不再被 owe 覆盖"
                )
            return {"passed": True, "gaps": stored_gaps, "next_station": "L6", "replayed": True}

        # Problem 5 fix: activity today MUST have BOTH session AND metric!
        if has_activity and (not has_session_row or not has_metric_row):
            gaps.append("activity_no_session_or_metric")
        # Problem 14 fix: evening activity MUST have opening_brief stamp!
        if has_evening_session and not has_opening_brief:
            gaps.append("opening_brief_missing")
        if verdict_missing > 0:
            gaps.append("verdict_gap")
        # Problem 1 fix: today's rating==1 words MUST be relearned
        pending_relearn = sorted(today_r1_words - today_relearned_words)
        if pending_relearn:
            gaps.append("vocab_relearn_pending")
        # Problem 11 fix: today's rating 1-2 words MUST have non-empty hook & example
        unenriched = [w for w in sorted(today_weak_words) if not (word_he.get(w, ("", ""))[0] and word_he.get(w, ("", ""))[1])]
        if unenriched:
            gaps.append("vocab_weak_unenriched")

        uncovered = [g for g in gaps if g not in active_owes]
        if uncovered:
            raise SessionFlowError(
                f"L5 收尾对账拦截 ({d})：存在未覆盖缺项 {uncovered} (pending_relearn={pending_relearn}, unenriched={unenriched})"
            )

        self.store.append(
            flow_id="session",
            entity_id=session_id,
            card_id=self._card_id(session_id),
            event_type="session.closed_audit",
            station_from="L5",
            station_to="L5",
            actor="gate",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"session_id": session_id, "day": d, "gaps": gaps, "covered_by_owe": sorted(set(gaps) & active_owes)},
        )
        self.gate.try_advance(
            flow_id="session", entity_id=session_id, card_id=self._card_id(session_id), from_station="L5", to_station="L6"
        )
        return {"passed": True, "gaps": gaps, "next_station": "L6"}

    def l6_archive_summary(self, *, session_id: str, day: str | None = None, now: datetime | None = None) -> dict:
        """L6 真数摘要归档: derives 5-line summary strictly from events + triggers sync.Y1."""
        cur = now or now_dt()
        d = day or cur.date().isoformat()
        att_cnt = 0
        vocab_cnt = 0
        stuck_closed = 0
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            if ev.ts[:10] != d:
                continue
            if ev.event_type == "attempt.logged":
                att_cnt += 1
            elif ev.event_type == "vocab.graded":
                vocab_cnt += 1
            elif ev.event_type == "stuck.closed":
                stuck_closed += 1

        lines = [
            f"日期：{d}｜场次：{session_id}",
            f"当日做题落账：{att_cnt} 条",
            f"当日单词评分：{vocab_cnt} 次",
            f"当日卡点销账：{stuck_closed} 条",
            "状态：L5 收尾对账已绿灯放行，已触发流 8 同步",
        ]
        self.store.append(
            flow_id="session",
            entity_id=session_id,
            card_id=self._card_id(session_id),
            event_type="session.summary_archived",
            station_from="L6",
            station_to="L6",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"session_id": session_id, "day": d, "lines": lines},
        )
        create_handoff(
            self.store,
            from_flow="session",
            from_station="L6",
            to_flow="sync",
            to_station="Y1",
            kind="sync_request",
            payload={"session_id": session_id, "day": d},
        )
        self.gate.try_advance(
            flow_id="session", entity_id=session_id, card_id=self._card_id(session_id), from_station="L6", to_station="END"
        )
        return {"session_id": session_id, "lines": lines}
