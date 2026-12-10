"""Flow 6: Weekly Plan Flow (周计划流 W1-W6, auto_heal=false) — Blueprint v1.3.

Enforces:
- W1: Daily quota back-calculation (`remaining_days * exam_weight * (1 - mastery_prob)`) outputting
      ranked suggestions WITH uncertainty bounds `[low, high]` + 14-day due forecast (lands C6);
      reserves `calibration_delta` (enabled ONLY once >=200 pairs) & `score_event_refs`;
      implements vocab thermometer rule (<75% -> -2 / >90% -> +2 / cut & >80% -> restore).
- W2: Distributes weekly quota evenly across <=3 evening sessions (rejects overload), enforces
      hard handoff if monthly cold-test or full-essay >28d (or 0), and forces oldest `练习中>=7d`
      KP into `kp.K5` blind judge when `已掌握 == 0` (kills Problem 6!).
- W3: Midweek tracking & WIP anomaly flag (`weekly_stuck < 3` or 2x rising vocab backlog).
- W4: Weekly leg check requiring every metric to bind a real query/source (rejects unbacked metrics).
- W5: Biweekly review (`<=5` items); every approved item MUST emit a real handoff to `rules.R1`
      or `session.L1` (no lip-service!).
- W6: Mock/school exam score recording & display ONLY (v1.2/v1.3: NO automatic quota mutation;
      adjustments go through W5 manual Ben decision; reserves `score_adjustment_ref`).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from core.clock import now_dt
from core.events import EventRecord, EventStore, build_reserved_fields
from core.gate import TransitionGate
from core.handoff import create_handoff
from core.runtime import FLOWS_DIR


class WeeklyFlowError(RuntimeError):
    """Raised when a Weekly Plan Flow gate blocks an invalid plan, overload, or unbacked metric."""


def evaluate_thermometer(
    *,
    accuracy_7d: float,
    sample_count: int,
    days_since_last_adjust: int,
    is_currently_cut: bool = False,
) -> dict:
    """v1.3 W1 thermometer: sample>=100 & days>=7 -> <75%(-2), >90%(+2), cut&>80%(restore)."""
    if sample_count < 100 or days_since_last_adjust < 7:
        return {"triggered": False, "delta": 0, "action": "hold"}
    if accuracy_7d < 0.75:
        return {"triggered": True, "delta": -2, "action": "cut_2"}
    if is_currently_cut and accuracy_7d > 0.80:
        return {"triggered": True, "delta": 2, "action": "restore_cut"}
    if accuracy_7d > 0.90:
        return {"triggered": True, "delta": 2, "action": "raise_2"}
    return {"triggered": False, "delta": 0, "action": "hold"}


class WeeklyFlow:
    def __init__(self, store: EventStore, *, flows_dir: Path | None = None):
        self.store = store
        self.flows_dir = flows_dir or FLOWS_DIR
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, period_id: str) -> str:
        return f"card_weekly_{period_id}"

    def _count_calibration_pairs(self) -> int:
        if not self.store.db_path.exists():
            return 0
        return sum(1 for ev in self.store.iter_events(include_synthetic=False, upcast=False) if ev.event_type == "calibration.delta_recorded")

    def w1_recompute_quota(
        self,
        *,
        day: str,
        exam_date: str,
        subject_states: list[dict],
        due_dates_14d: list[str] | None = None,
        thermometer_stats: dict | None = None,
        now: datetime | None = None,
    ) -> dict:
        """W1 配额倒推重算: ranked suggestion with uncertainty interval + 14-day forecast (C6)."""
        cur = now or now_dt()
        rem_days = max(1, (date.fromisoformat(exam_date) - date.fromisoformat(day)).days)

        cal_pairs = self._count_calibration_pairs()
        cal_enabled = cal_pairs >= 200  # v1.2/v1.3: disabled until >=200 pairs!

        scored: list[dict] = []
        for s in subject_states:
            subj = s["subject"]
            weight = float(s["exam_weight"])
            mastery = max(0.0, min(1.0, float(s["mastery_prob"])))
            sample_n = max(1, int(s.get("sample_count", 10)))
            # Uncertainty half-width shrinks with sqrt(sample_n), bounded [0.05, 0.25]
            half_w = max(0.05, min(0.25, 0.5 / (sample_n ** 0.5)))
            priority_mid = round(weight * (1.0 - mastery) * (100.0 / rem_days), 3)
            priority_low = round(weight * max(0.0, 1.0 - min(1.0, mastery + half_w)) * (100.0 / rem_days), 3)
            priority_high = round(weight * min(1.0, 1.0 - max(0.0, mastery - half_w)) * (100.0 / rem_days), 3)
            scored.append(
                {
                    "subject": subj,
                    "exam_weight": weight,
                    "mastery_prob": mastery,
                    "priority_score": priority_mid,
                    "uncertainty_interval": [priority_low, priority_high],
                }
            )
        scored.sort(key=lambda x: x["priority_score"], reverse=True)

        # C6 14-day due forecast
        base = date.fromisoformat(day)
        forecast_14d = {(base + timedelta(days=i)).isoformat(): 0 for i in range(14)}
        for dd in due_dates_14d or []:
            if dd[:10] in forecast_14d:
                forecast_14d[dd[:10]] += 1

        thermo = (
            evaluate_thermometer(**thermometer_stats)
            if thermometer_stats
            else {"triggered": False, "delta": 0, "action": "hold"}
        )

        self.store.append(
            flow_id="weekly",
            entity_id=f"quota:{day}",
            card_id=self._card_id(day),
            event_type="weekly.quota_recomputed",
            station_from="W1",
            station_to="W1",
            actor="clock",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "day": day,
                "remaining_days": rem_days,
                "ranked_suggestions": scored,
                "forecast_14d": forecast_14d,
                "thermometer": thermo,
                "calibration_pairs_count": cal_pairs,
                "calibration_feed_enabled": cal_enabled,
                "score_event_refs": [],
            },
            reserved=build_reserved_fields({"calibration_delta": None, "score_adjustment_ref": None}),
        )
        to_st = "handoff:rules:R1" if thermo["triggered"] else "W2"
        self.gate.try_advance(
            flow_id="weekly", entity_id=f"quota:{day}", card_id=self._card_id(day), from_station="W1", to_station=to_st
        )
        return {
            "day": day,
            "remaining_days": rem_days,
            "ranked_suggestions": scored,
            "forecast_14d": forecast_14d,
            "thermometer": thermo,
            "calibration_feed_enabled": cal_enabled,
        }

    def w2_dispatch_weekly_tasks(
        self,
        *,
        week_id: str,
        session_slots: list[dict],
        days_since_cold_test: int | None,
        days_since_full_essay: int | None,
        mastered_kp_count: int,
        oldest_practicing_kp_7d: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        """W2 周定额与月度两件派单: <=3 sessions, monthly two-item hard handoffs, forced blind-judge for mastered==0."""
        if not session_slots or len(session_slots) > 3:
            raise WeeklyFlowError(f"W2 拒收：每周晚间摊派场次必须在 1..3 场（收到 {len(session_slots)} 场）")

        cur = now or now_dt()
        dispatched_handoffs: list[str] = []
        for idx, slot in enumerate(session_slots, 1):
            ho = create_handoff(
                self.store,
                from_flow="weekly",
                from_station="W2",
                to_flow="session",
                to_station="L1",
                kind="one_off_task",
                due_at=slot.get("due_at"),
                fulfill_probe=f"weekly_slot:{week_id}:{idx}",
                payload={"week_id": week_id, "slot": idx, "tasks": slot.get("tasks", [])},
            )
            dispatched_handoffs.append(ho.payload["handoff_id"])

        monthly_forced: list[str] = []
        if days_since_cold_test is None or days_since_cold_test > 28:
            ho = create_handoff(
                self.store,
                from_flow="weekly",
                from_station="W2",
                to_flow="session",
                to_station="L1",
                kind="one_off_task",
                fulfill_probe="metric:word_cold_test",
                payload={"week_id": week_id, "mandatory_monthly_item": "word_cold_test"},
            )
            monthly_forced.append("word_cold_test")
            dispatched_handoffs.append(ho.payload["handoff_id"])

        if days_since_full_essay is None or days_since_full_essay > 28:
            ho = create_handoff(
                self.store,
                from_flow="weekly",
                from_station="W2",
                to_flow="session",
                to_station="L1",
                kind="one_off_task",
                fulfill_probe="metric:full_essay_timed",
                payload={
                    "week_id": week_id,
                    "mandatory_monthly_item": "full_essay_timed",
                    "linked_material": "作文素材-批判性思维与创新思维.pdf",
                },
            )
            monthly_forced.append("full_essay_timed")
            dispatched_handoffs.append(ho.payload["handoff_id"])

        # Problem 6 fix: mastered_kp_count == 0 & oldest practicing >=7d -> force blind judge K5!
        forced_blind_kp = None
        if mastered_kp_count == 0 and oldest_practicing_kp_7d:
            ho = create_handoff(
                self.store,
                from_flow="weekly",
                from_station="W2",
                to_flow="kp",
                to_station="K5",
                kind="one_off_task",
                fulfill_probe=f"kp.mastered:{oldest_practicing_kp_7d}",
                payload={"kp_id": oldest_practicing_kp_7d, "reason": "已掌握为0，强制派发最老练习中KP进K5盲判"},
            )
            forced_blind_kp = oldest_practicing_kp_7d
            dispatched_handoffs.append(ho.payload["handoff_id"])

        self.store.append(
            flow_id="weekly",
            entity_id=week_id,
            card_id=self._card_id(week_id),
            event_type="weekly.tasks_dispatched",
            station_from="W2",
            station_to="W2",
            actor="clock",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "week_id": week_id,
                "session_slot_count": len(session_slots),
                "monthly_forced": monthly_forced,
                "forced_blind_kp": forced_blind_kp,
                "handoff_ids": dispatched_handoffs,
            },
        )
        to_st = "W3"
        # NOTE: forced blind-judge is emitted as a handoff (create_handoff above),
        # not a card move: the weekly card must continue W2->W3 or the week's
        # W3/W4 chain strands (the card sat at handoff:kp:K5 and W3 refused it
        # as a station mismatch). The JSON handoff:kp:K5 branch is therefore
        # declared but not exercised by code.
        self.gate.try_advance(
            flow_id="weekly", entity_id=week_id, card_id=self._card_id(week_id), from_station="W2", to_station=to_st
        )
        return {
            "week_id": week_id,
            "monthly_forced": monthly_forced,
            "forced_blind_kp": forced_blind_kp,
            "handoff_count": len(dispatched_handoffs),
        }

    def w3_midweek_track(
        self,
        *,
        week_id: str,
        weekly_stuck_added: int,
        vocab_due_rising_weeks: int,
        now: datetime | None = None,
    ) -> dict:
        """W3 周中跟踪与站流量预警."""
        cur = now or now_dt()
        anomalies: list[str] = []
        if weekly_stuck_added < 3:
            anomalies.append("weekly_stuck_under_3")
        if vocab_due_rising_weeks >= 2:
            anomalies.append("vocab_due_backlog_rising_2w")

        self.store.append(
            flow_id="weekly",
            entity_id=week_id,
            card_id=self._card_id(week_id),
            event_type="weekly.midweek_tracked",
            station_from="W3",
            station_to="W3",
            actor="clock",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"week_id": week_id, "anomalies": anomalies},
        )
        self.gate.try_advance(
            flow_id="weekly", entity_id=week_id, card_id=self._card_id(week_id), from_station="W3", to_station="W4"
        )
        return {"week_id": week_id, "anomalies": anomalies}

    def w4_leg_check(
        self,
        *,
        week_id: str,
        metrics_with_sources: list[dict],
        biweekly_due: bool = False,
        now: datetime | None = None,
    ) -> EventRecord:
        """W4 每周验腿: every metric MUST declare a real query/source binding (reject unbacked)."""
        if not metrics_with_sources:
            raise WeeklyFlowError("W4 拒收：每周验腿指标不能为空")
        for m in metrics_with_sources:
            if not (m.get("source_query") or "").strip():
                raise WeeklyFlowError(f"W4 拒显：指标 {m.get('name')!r} 缺少真实事件查询来源 source_query")

        cur = now or now_dt()
        self.store.append(
            flow_id="weekly",
            entity_id=week_id,
            card_id=self._card_id(week_id),
            event_type="weekly.leg_checked",
            station_from="W4",
            station_to="W4",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"week_id": week_id, "metrics": metrics_with_sources},
        )
        to_st = "W5" if biweekly_due else "W2"
        return self.gate.try_advance(
            flow_id="weekly", entity_id=week_id, card_id=self._card_id(week_id), from_station="W4", to_station=to_st
        )

    def w5_biweekly_review(
        self,
        *,
        review_id: str,
        adjustments: list[dict],
        now: datetime | None = None,
    ) -> dict:
        """W5 半月复盘与调整单: <=5 items, EVERY approved item converts into a real handoff (R1 or L1)."""
        if len(adjustments) > 5:
            raise WeeklyFlowError(f"W5 拒收：半月调整单不得超过 5 条（收到 {len(adjustments)} 条）")
        cur = now or now_dt()
        handoff_ids: list[str] = []
        for adj in adjustments:
            target = adj.get("target")
            if target not in ("rules.R1", "session.L1"):
                raise WeeklyFlowError(f"W5 拒收：调整项 {adj.get('title')!r} 必须落交接单到 rules.R1 或 session.L1（禁嘴上排进下周）")
            tf, ts = target.split(".")
            ho = create_handoff(
                self.store,
                from_flow="weekly",
                from_station="W5",
                to_flow=tf,
                to_station=ts,
                kind="rule_change" if tf == "rules" else "one_off_task",
                due_at=adj.get("due_at"),
                payload={"review_id": review_id, "title": adj["title"]},
            )
            handoff_ids.append(ho.payload["handoff_id"])

        self.store.append(
            flow_id="weekly",
            entity_id=review_id,
            card_id=self._card_id(review_id),
            event_type="weekly.review_recorded",
            station_from="W5",
            station_to="W5",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"review_id": review_id, "adjustment_count": len(adjustments), "handoff_ids": handoff_ids},
        )
        self.gate.try_advance(
            flow_id="weekly", entity_id=review_id, card_id=self._card_id(review_id), from_station="W5", to_station="END"
        )
        return {"review_id": review_id, "handoff_ids": handoff_ids}

    def w6_record_exam_score(
        self,
        *,
        exam_id: str,
        exam_name: str,
        scores_by_subject: dict[str, float],
        weak_question_types: list[str],
        stage_transition: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        """W6 模考体检与阶段切换: records & displays score ONLY (NO auto quota rewrite; manual in W5)."""
        if not scores_by_subject:
            raise WeeklyFlowError("W6 拒收：各科成绩 scores_by_subject 不能为空")
        cur = now or now_dt()
        total = round(sum(float(v) for v in scores_by_subject.values()), 2)
        self.store.append(
            flow_id="weekly",
            entity_id=exam_id,
            card_id=self._card_id(exam_id),
            event_type="weekly.score_recorded",
            station_from="W6",
            station_to="W6",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "exam_id": exam_id,
                "exam_name": exam_name,
                "scores_by_subject": scores_by_subject,
                "total_score": total,
                "weak_question_types": weak_question_types,
                "display_only_manual_adjust_in_w5": True,
                "auto_quota_mutated": False,
            },
            reserved=build_reserved_fields({"score_adjustment_ref": None}),
        )
        if stage_transition:
            self.store.append(
                flow_id="weekly",
                entity_id=exam_id,
                card_id=self._card_id(exam_id),
                event_type="weekly.stage_switched",
                station_from="W6",
                station_to="W6",
                actor="ben",
                evidence_kind="verified",
                ts=cur.isoformat(),
                payload={"exam_id": exam_id, "stage": stage_transition},
            )
        self.gate.try_advance(
            flow_id="weekly", entity_id=exam_id, card_id=self._card_id(exam_id), from_station="W6", to_station="END"
        )
        return {"exam_id": exam_id, "total_score": total, "auto_quota_mutated": False}
