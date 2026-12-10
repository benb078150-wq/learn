"""Flow 4: Stuck Points Flow (卡点流 S1-S6, auto_heal=false) — Blueprint v1.3.

Enforces:
- S1: Source ingestion (`status='open'`), soft-cap >12 topic-merge advisory.
- S2: Triage & aging (>7d -> must_grid1_tonight; >=10d -> mandatory split回S1 or downgraded->S6).
- S3: Deep dive + 4-exit gate: verified variant attempt (right, hint_level==0, non-empty verdict),
      valid `recheck_at` (>= today+2d), AND `[自报·口头复述/辨易混]` (`cross_checkable=False`);
      half-done sleep gate locks tomorrow's Grid 1 #1 slot.
- S4: Quiet waiting (`rechecking`) until `today >= recheck_at`; stagger alert when >=2 due same day.
- S5: Delayed variant recheck — HARD requires `>= 2` days since creation AND `rating >= 3`
      (if `kp_id` is None, requires `[自报·越门]` `override_reason`, `cross_checkable=False`);
      fail (`rating < 3`) loops back to S3!
- S6: Terminal `closed` (graduated) or `downgraded`.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from core.clock import TZ_SHANGHAI, now_dt
from core.events import EventRecord, EventStore
from core.gate import GateRejectedError, TransitionGate
from core.runtime import FLOWS_DIR

VALID_SUBJECTS = frozenset({"math", "english", "computer", "chinese"})


class StuckFlowError(RuntimeError):
    """Raised when a Stuck Points Flow gate blocks an invalid transition or missing evidence."""


def _parse_date(val: str) -> date:
    if len(val) >= 10:
        return date.fromisoformat(val[:10])
    raise ValueError(f"非法日期: {val!r}")


class StuckFlow:
    def __init__(self, store: EventStore, *, flows_dir: Path | None = None):
        self.store = store
        self.flows_dir = flows_dir or FLOWS_DIR
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, stuck_id: str) -> str:
        return f"card_stuck_{stuck_id}"

    def _card_current_station(self, entity_id: str, card_id: str) -> str | None:
        """该卡在该实体下的当前站：最近一条 station.passed 的去向；无记录返回 None。"""
        cur: str | None = None
        if not self.store.db_path.exists():
            return None
        for ev in self.store.iter_entity_events("stuck", entity_id, include_synthetic=False, upcast=False):
            if ev.event_type == "station.passed" and ev.card_id == card_id:
                cur = ev.station_to or ev.station_from
        return cur

    def get_stuck_state(self, stuck_id: str) -> dict | None:
        st: dict | None = None
        if not self.store.db_path.exists():
            return None
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            if ev.event_type == "stuck.upserted" and ev.payload.get("id") == stuck_id:
                st = dict(ev.payload)
        return st

    def list_open_stuck(self) -> list[dict]:
        latest: dict[str, dict] = {}
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if ev.event_type == "stuck.upserted":
                    latest[ev.payload["id"]] = dict(ev.payload)
        return [s for s in latest.values() if s.get("status") not in ("closed", "downgraded")]

    def s1_ingest(
        self,
        *,
        stuck_id: str,
        subject: str,
        title: str,
        kp_id: str | None = None,
        detail: str = "",
        now: datetime | None = None,
    ) -> tuple[EventRecord, dict]:
        """S1 源头入池."""
        if subject not in VALID_SUBJECTS:
            raise StuckFlowError(f"S1 拒收：非法科目 {subject!r}")
        if not (title or "").strip():
            raise StuckFlowError("S1 拒收：卡点标题 title 不能为空")
        cur = now or now_dt()
        open_before = self.list_open_stuck()
        merge_advised = len(open_before) >= 12

        self.store.append(
            flow_id="stuck",
            entity_id=stuck_id,
            card_id=self._card_id(stuck_id),
            event_type="stuck.upserted",
            station_from="S1",
            station_to="S1",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "id": stuck_id,
                "kp_id": kp_id,
                "subject": subject,
                "title": title.strip(),
                "detail": detail,
                "status": "open",
                "created_at": cur.isoformat(),
                "closed_at": None,
                "recheck_at": None,
            },
        )
        passed = self.gate.try_advance(
            flow_id="stuck", entity_id=stuck_id, card_id=self._card_id(stuck_id), from_station="S1", to_station="S2"
        )
        return passed, {"open_count_after": len(open_before) + 1, "merge_advised": merge_advised}

    def s2_triage(
        self,
        *,
        stuck_id: str,
        aging_action: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        """S2 排期与老化分诊: >7d must_grid1; >=10d REQUIRES split->S1 or downgrade->S6."""
        st = self.get_stuck_state(stuck_id)
        if st is None:
            raise StuckFlowError(f"S2 拒收：未知卡点 {stuck_id!r}")
        cur = now or now_dt()
        age_days = (cur.date() - _parse_date(st["created_at"])).days

        if age_days >= 10:
            if aging_action not in ("split", "downgrade"):
                raise StuckFlowError(
                    f"S2 满 10 天老化重诊硬门 ({stuck_id}, 已躺 {age_days} 天)：禁止粗过，必须显式 split 回 S1 或 downgrade 结案"
                )
            self.store.append(
                flow_id="stuck",
                entity_id=stuck_id,
                card_id=self._card_id(stuck_id),
                event_type="stuck.triaged",
                station_from="S2",
                station_to="S2",
                actor="script",
                evidence_kind="verified",
                payload={"id": stuck_id, "age_days": age_days, "aging_action": aging_action},
            )
            if aging_action == "split":
                self.gate.try_advance(
                    flow_id="stuck", entity_id=stuck_id, card_id=self._card_id(stuck_id), from_station="S2", to_station="S1"
                )
                return {"stuck_id": stuck_id, "age_days": age_days, "next_station": "S1"}

            updated = dict(st)
            updated["status"] = "downgraded"
            updated["closed_at"] = cur.isoformat()
            self.store.append(
                flow_id="stuck",
                entity_id=stuck_id,
                card_id=self._card_id(stuck_id),
                event_type="stuck.upserted",
                station_from="S2",
                station_to="S6",
                actor="gate",
                evidence_kind="verified",
                payload=updated,
            )
            self.store.append(
                flow_id="stuck",
                entity_id=stuck_id,
                card_id=self._card_id(stuck_id),
                event_type="stuck.downgraded",
                station_from="S2",
                station_to="S6",
                actor="gate",
                evidence_kind="verified",
                payload={"id": stuck_id, "age_days": age_days},
            )
            self.gate.try_advance(
                flow_id="stuck", entity_id=stuck_id, card_id=self._card_id(stuck_id), from_station="S2", to_station="S6"
            )
            return {"stuck_id": stuck_id, "age_days": age_days, "next_station": "S6"}

        must_grid1 = age_days > 7
        self.store.append(
            flow_id="stuck",
            entity_id=stuck_id,
            card_id=self._card_id(stuck_id),
            event_type="stuck.triaged",
            station_from="S2",
            station_to="S2",
            actor="script",
            evidence_kind="verified",
            payload={"id": stuck_id, "age_days": age_days, "must_grid1_tonight": must_grid1},
        )
        self.gate.try_advance(
            flow_id="stuck", entity_id=stuck_id, card_id=self._card_id(stuck_id), from_station="S2", to_station="S3"
        )
        return {"stuck_id": stuck_id, "age_days": age_days, "must_grid1_tonight": must_grid1, "next_station": "S3"}

    def s3_complete_deep_dive(
        self,
        *,
        stuck_id: str,
        variant_attempt_right: bool,
        variant_hint_level: int,
        variant_verdict: str,
        oral_retell_and_contrast_note: str,
        recheck_at: str,
        half_done: bool = False,
        now: datetime | None = None,
    ) -> dict:
        """S3 深拆与当晚四关验收: supports half_done sleep-gate loop or 4-exit advancement -> S4."""
        st = self.get_stuck_state(stuck_id)
        if st is None:
            raise StuckFlowError(f"S3 拒收：未知卡点 {stuck_id!r}")
        cur = now or now_dt()

        if half_done:
            self.store.append(
                flow_id="stuck",
                entity_id=stuck_id,
                card_id=self._card_id(stuck_id),
                event_type="stuck.half_done",
                station_from="S3",
                station_to="S3",
                actor="script",
                evidence_kind="verified",
                payload={"id": stuck_id, "locks_next_night_grid1_first_slot": True},
            )
            return {"stuck_id": stuck_id, "half_done": True, "locks_next_night_grid1_first_slot": True}

        if not variant_attempt_right or int(variant_hint_level) != 0 or not (variant_verdict or "").strip():
            raise StuckFlowError(f"S3 四关拦截 ({stuck_id})：变式题必须独立无提示(hint_level==0)做对且带非空 verdict")
        if not (oral_retell_and_contrast_note or "").strip():
            raise StuckFlowError(f"S3 四关拦截 ({stuck_id})：缺少口头复述与辨易混核验记录")
        rc_date = _parse_date(recheck_at)
        if (rc_date - cur.date()).days < 2:
            raise StuckFlowError(f"S3 拦截 ({stuck_id})：recheck_at={recheck_at} 必须至少在 2 天后（测延迟保持）")

        self.store.append(
            flow_id="stuck",
            entity_id=stuck_id,
            card_id=self._card_id(stuck_id),
            event_type="stuck.deep_done",
            station_from="S3",
            station_to="S3",
            actor="ben",
            evidence_kind="verified",
            payload={"id": stuck_id, "variant_verdict": variant_verdict.strip(), "recheck_at": rc_date.isoformat()},
        )
        updated = dict(st)
        updated["status"] = "rechecking"
        updated["recheck_at"] = rc_date.isoformat()
        self.store.append(
            flow_id="stuck",
            entity_id=stuck_id,
            card_id=self._card_id(stuck_id),
            event_type="stuck.upserted",
            station_from="S3",
            station_to="S4",
            actor="gate",
            evidence_kind="verified",
            payload=updated,
        )
        passed = self.gate.try_advance(
            flow_id="stuck",
            entity_id=stuck_id,
            card_id=self._card_id(stuck_id),
            from_station="S3",
            to_station="S4",
            provided_self_reports={"oral_retell_and_contrast": {"note": oral_retell_and_contrast_note.strip()}},
        )
        return {"stuck_id": stuck_id, "next_station": "S4", "recheck_at": rc_date.isoformat(), "cross_checkable": passed.payload["cross_checkable"]}

    def s4_check_recheck_due(self, *, stuck_id: str, now: datetime | None = None) -> dict:
        """S4 待复验静置: advances to S5 once today >= recheck_at; warns stagger if >=2 due same day."""
        st = self.get_stuck_state(stuck_id)
        if st is None or not st.get("recheck_at"):
            raise StuckFlowError(f"S4 拒收：{stuck_id} 无 recheck_at")
        cur = now or now_dt()
        due_date = _parse_date(st["recheck_at"])
        if cur.date() < due_date:
            return {"stuck_id": stuck_id, "due_now": False, "days_remaining": (due_date - cur.date()).days}

        same_day_due = [
            s["id"] for s in self.list_open_stuck() if s.get("status") == "rechecking" and s.get("recheck_at") == st["recheck_at"]
        ]
        stagger_needed = len(same_day_due) >= 2
        self.store.append(
            flow_id="stuck",
            entity_id=stuck_id,
            card_id=self._card_id(stuck_id),
            event_type="stuck.recheck_due",
            station_from="S4",
            station_to="S4",
            actor="clock",
            evidence_kind="verified",
            payload={"id": stuck_id, "recheck_at": st["recheck_at"], "stagger_needed": stagger_needed},
        )
        self.gate.try_advance(
            flow_id="stuck", entity_id=stuck_id, card_id=self._card_id(stuck_id), from_station="S4", to_station="S5"
        )
        return {"stuck_id": stuck_id, "due_now": True, "stagger_needed": stagger_needed, "next_station": "S5"}

    def s5_delayed_recheck(
        self,
        *,
        stuck_id: str,
        rating: int,
        no_kp_override_reason: str = "",
        now: datetime | None = None,
    ) -> dict:
        """S5 延迟变式复验: HARD requires >=2 days since creation AND rating>=3; fail loops S3."""
        st = self.get_stuck_state(stuck_id)
        if st is None:
            raise StuckFlowError(f"S5 拒收：未知卡点 {stuck_id!r}")
        if rating not in (1, 2, 3, 4):
            raise StuckFlowError(f"S5 拒收：rating={rating!r} 非法")
        cur = now or now_dt()
        days_since_created = (cur.date() - _parse_date(st["created_at"])).days

        if rating < 3:
            # Guard BEFORE any write: the fail path clears recheck_at, so a
            # gate rejection after writing would strand the point (status open,
            # recheck_at lost, card still at S4). Refuse early, write nothing.
            if self._card_current_station(stuck_id, self._card_id(stuck_id)) != "S5":
                raise StuckFlowError(
                    f"S5 拒收：卡点 {stuck_id} 当前不在 S5（复验未到期，先等 S4 到期）"
                )
            self.store.append(
                flow_id="stuck",
                entity_id=stuck_id,
                card_id=self._card_id(stuck_id),
                event_type="stuck.recheck_failed",
                station_from="S5",
                station_to="S3",
                actor="ben",
                evidence_kind="verified",
                payload={"id": stuck_id, "rating": int(rating)},
            )
            updated = dict(st)
            updated["status"] = "open"
            updated["recheck_at"] = None
            self.store.append(
                flow_id="stuck",
                entity_id=stuck_id,
                card_id=self._card_id(stuck_id),
                event_type="stuck.upserted",
                station_from="S5",
                station_to="S3",
                actor="gate",
                evidence_kind="verified",
                payload=updated,
            )
            # Fail loops back to S3 through the gate (stuck.json S5->S3 branch,
            # evidence = stuck.recheck_failed); rejection surfaces as StuckFlowError.
            try:
                self.gate.try_advance(
                    flow_id="stuck", entity_id=stuck_id, card_id=self._card_id(stuck_id), from_station="S5", to_station="S3"
                )
            except GateRejectedError as exc:
                raise StuckFlowError(f"S5 复验失败回 S3 被拒 ({stuck_id})：{exc}") from exc
            return {"stuck_id": stuck_id, "passed": False, "next_station": "S3"}

        if not st.get("kp_id") and not (no_kp_override_reason or "").strip():
            raise StuckFlowError(f"S5 越门拦截 ({stuck_id})：无 kp_id 卡点关停必须提供显式 override_reason")

        self.store.append(
            flow_id="stuck",
            entity_id=stuck_id,
            card_id=self._card_id(stuck_id),
            event_type="stuck.recheck_passed",
            station_from="S5",
            station_to="S5",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"id": stuck_id, "rating": int(rating), "days_since_created": days_since_created},
        )
        sr = {"no_kp_override_reason": {"note": no_kp_override_reason.strip()}} if (not st.get("kp_id")) else None
        # >=2d delayed recheck gate delegated solely to Gate + stuck.json S5 predicate (elapsed_days_gte >= 2)
        try:
            self.gate.try_advance(
                flow_id="stuck",
                entity_id=stuck_id,
                card_id=self._card_id(stuck_id),
                from_station="S5",
                to_station="S6",
                provided_self_reports=sr,
            )
        except GateRejectedError as exc:
            raise StuckFlowError(f"S5 延迟硬门拦截 ({stuck_id})：{exc}") from exc
        # S6 terminal closure
        updated = dict(st)
        updated["status"] = "closed"
        updated["closed_at"] = cur.isoformat()
        self.store.append(
            flow_id="stuck",
            entity_id=stuck_id,
            card_id=self._card_id(stuck_id),
            event_type="stuck.upserted",
            station_from="S6",
            station_to="S6",
            actor="gate",
            evidence_kind="verified",
            payload=updated,
        )
        self.store.append(
            flow_id="stuck",
            entity_id=stuck_id,
            card_id=self._card_id(stuck_id),
            event_type="stuck.closed",
            station_from="S6",
            station_to="S6",
            actor="gate",
            evidence_kind="verified",
            payload={"id": stuck_id, "status": "closed", "days_since_created": days_since_created},
        )
        self.gate.try_advance(
            flow_id="stuck", entity_id=stuck_id, card_id=self._card_id(stuck_id), from_station="S6", to_station="END"
        )
        return {"stuck_id": stuck_id, "passed": True, "next_station": "END", "graduated": True}
