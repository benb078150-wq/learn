"""Intake Window (新件窗口 N1-N4) — Blueprint v1.3.

Prevents zombie components from being bolted onto the main system:
- N1: Requires 4 fields (category, syllabus_relevant, duty_checklist, pilot_deadline_days);
      rejects missing fields or out-of-syllabus items; supports redirect to rules.R1 / syschange.X1.
- N2: Isolated sandbox pilot recording real outputs (`intake.pilot_output`) OR early stop-loss
      pause (`intake.pilot_paused`) when core data source is broken (zero idle crons).
- N3: Tool-measured pilot expiry review (`graduate` / `extend` / `retire`).
- N4: Ben confirmation (`[自报·Ben确认]`, cross_checkable=False): graduate -> handoff to syschange.X1
      (unlocks R3 station addition if needed), or retire -> verify 0 residual entries -> END.
"""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from core.clock import now_dt
from core.events import EventRecord, EventStore
from core.gate import TransitionGate
from core.handoff import create_handoff
from core.runtime import FLOWS_DIR

VALID_CATEGORIES = frozenset({"提分", "约束", "运维"})


class IntakeFlowError(RuntimeError):
    """Raised when an Intake Window gate rejects an incomplete or non-compliant pilot."""


class IntakeFlow:
    def __init__(self, store: EventStore, *, flows_dir: Path | None = None):
        self.store = store
        self.flows_dir = flows_dir or FLOWS_DIR
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, item_id: str) -> str:
        return f"card_intake_{item_id}"

    def n1_register(
        self,
        *,
        item_id: str,
        name: str,
        category: str,
        syllabus_relevant: bool,
        duty_checklist: list[str],
        pilot_deadline_days: int = 14,
        redirect_to: str | None = None,
    ) -> EventRecord:
        """N1 新件登记与大纲初筛: enforces all 4 fields + syllabus scope."""
        if not name.strip():
            raise IntakeFlowError("N1 拒收：缺少新件名称 name")
        if category not in VALID_CATEGORIES:
            raise IntakeFlowError(f"N1 拒收：归属 category={category!r} 非法，必须为 {sorted(VALID_CATEGORIES)}")
        if not syllabus_relevant:
            raise IntakeFlowError("N1 拒收：不符合山东专升本大纲边界（超纲不立项）")
        if not duty_checklist or not all(str(x).strip() for x in duty_checklist):
            raise IntakeFlowError("N1 拒收：缺少最小履职清单 duty_checklist（防再次长出僵尸组件）")
        if int(pilot_deadline_days) <= 0:
            raise IntakeFlowError("N1 拒收：试跑截止天数必须 > 0")

        deadline_at = (now_dt() + timedelta(days=int(pilot_deadline_days))).isoformat()
        self.store.append(
            flow_id="intake",
            entity_id=item_id,
            card_id=self._card_id(item_id),
            event_type="intake.registered",
            station_from="N1",
            station_to="N1",
            actor="ben",
            evidence_kind="verified",
            payload={
                "item_id": item_id,
                "name": name,
                "category": category,
                "syllabus_relevant": True,
                "duty_checklist": list(duty_checklist),
                "pilot_deadline_at": deadline_at,
            },
        )
        if redirect_to in ("handoff:rules:R1", "handoff:syschange:X1"):
            _, tf, ts = redirect_to.split(":")
            create_handoff(
                self.store,
                from_flow="intake",
                from_station="N1",
                to_flow=tf,
                to_station=ts,
                kind="one_off_task",
                payload={"item_id": item_id, "name": name, "reason": "经评估属既有流能力，直接转交"},
            )
            return self.gate.try_advance(
                flow_id="intake",
                entity_id=item_id,
                card_id=self._card_id(item_id),
                from_station="N1",
                to_station=redirect_to,
            )

        return self.gate.try_advance(
            flow_id="intake",
            entity_id=item_id,
            card_id=self._card_id(item_id),
            from_station="N1",
            to_station="N2",
        )

    def n2_record_pilot_output(
        self,
        *,
        item_id: str,
        output_summary: str,
        evidence_ref: str,
        advance_to_review: bool = True,
    ) -> EventRecord:
        """N2 限时沙箱/隔离试跑: record real duty-compliant pilot output."""
        if not output_summary.strip() or not evidence_ref.strip():
            raise IntakeFlowError("N2 拒收：试跑产出必须附带真实 evidence_ref 与 output_summary")
        rec, _ = self.store.append(
            flow_id="intake",
            entity_id=item_id,
            card_id=self._card_id(item_id),
            event_type="intake.pilot_output",
            station_from="N2",
            station_to="N2",
            actor="script",
            evidence_kind="verified",
            payload={"item_id": item_id, "output_summary": output_summary, "evidence_ref": evidence_ref},
        )
        if advance_to_review:
            return self.gate.try_advance(
                flow_id="intake",
                entity_id=item_id,
                card_id=self._card_id(item_id),
                from_station="N2",
                to_station="N3",
            )
        return rec

    def n2_pause_stop_loss(self, *, item_id: str, reason: str) -> EventRecord:
        """N2 止损暂停: broken core data source immediately stops pilot (never hangs idle cron).

        暂停也要过站到 N3（intake.json N2->N3 分支，证据 = intake.pilot_paused）——
        否则卡停在 N2，后续 N3 复核因站序错位永远进不去。
        """
        if not reason.strip():
            raise IntakeFlowError("N2 止损暂停必须写明原因")
        self.store.append(
            flow_id="intake",
            entity_id=item_id,
            card_id=self._card_id(item_id),
            event_type="intake.pilot_paused",
            station_from="N2",
            station_to="N3",
            actor="script",
            evidence_kind="verified",
            payload={"item_id": item_id, "reason": reason, "idle_cron_allowed": False},
        )
        return self.gate.try_advance(
            flow_id="intake",
            entity_id=item_id,
            card_id=self._card_id(item_id),
            from_station="N2",
            to_station="N3",
        )

    def n3_review(
        self,
        *,
        item_id: str,
        measured_outputs: int,
        maintenance_cost_note: str,
        recommendation: str,
    ) -> EventRecord:
        """N3 试跑期满复核: tool-measured report; extend loops to N2, else advances to N4."""
        if recommendation not in ("graduate", "extend", "retire"):
            raise IntakeFlowError(f"N3 拒收：建议 recommendation={recommendation!r} 非法")
        if recommendation == "graduate" and measured_outputs < 1:
            raise IntakeFlowError("N3 拒收：零真实产出严禁建议转正 (measured_outputs < 1)")

        self.store.append(
            flow_id="intake",
            entity_id=item_id,
            card_id=self._card_id(item_id),
            event_type="intake.reviewed",
            station_from="N3",
            station_to="N3",
            actor="script",
            evidence_kind="verified",
            payload={
                "item_id": item_id,
                "measured_outputs": int(measured_outputs),
                "maintenance_cost_note": maintenance_cost_note,
                "recommendation": recommendation,
            },
        )
        target = "N2" if recommendation == "extend" else "N4"
        return self.gate.try_advance(
            flow_id="intake",
            entity_id=item_id,
            card_id=self._card_id(item_id),
            from_station="N3",
            to_station=target,
        )

    def n4_ben_decide(
        self,
        *,
        item_id: str,
        decision: str,
        ben_note: str,
        residual_entries_cleaned: bool = False,
    ) -> tuple[EventRecord, EventRecord | None]:
        """N4 转正落流 / 冻结下架: requires Ben confirmation (`[自报·Ben确认]`, cross_checkable=False)."""
        if decision not in ("graduate", "retire"):
            raise IntakeFlowError(f"N4 拒收：裁定 decision={decision!r} 必须为 graduate 或 retire")
        if not ben_note.strip():
            raise IntakeFlowError("N4 拒收：Ben 裁定缺少确认说明 ben_note")

        if decision == "graduate":
            self.store.append(
                flow_id="intake",
                entity_id=item_id,
                card_id=self._card_id(item_id),
                event_type="intake.graduated",
                station_from="N4",
                station_to="N4",
                actor="gate",
                evidence_kind="verified",
                payload={"item_id": item_id, "decision": "graduate"},
            )
            ho = create_handoff(
                self.store,
                from_flow="intake",
                from_station="N4",
                to_flow="syschange",
                to_station="X1",
                kind="one_off_task",
                payload={"item_id": item_id, "reason": "新件试跑通过并获Ben拍板转正，进入修系统流并入主系统"},
            )
            passed = self.gate.try_advance(
                flow_id="intake",
                entity_id=item_id,
                card_id=self._card_id(item_id),
                from_station="N4",
                to_station="handoff:syschange:X1",
                provided_self_reports={"ben_final_decision": {"note": ben_note}},
            )
            return passed, ho

        # Retire branch: MUST confirm 0 residual orphan entries
        if not residual_entries_cleaned:
            raise IntakeFlowError("N4 下架拒放行：未确认物理清除入口与配置（residual_entries_cleaned 必须为 True）")
        self.store.append(
            flow_id="intake",
            entity_id=item_id,
            card_id=self._card_id(item_id),
            event_type="intake.retired",
            station_from="N4",
            station_to="N4",
            actor="gate",
            evidence_kind="verified",
            payload={"item_id": item_id, "decision": "retire", "residual_entries_cleaned": True},
        )
        passed = self.gate.try_advance(
            flow_id="intake",
            entity_id=item_id,
            card_id=self._card_id(item_id),
            from_station="N4",
            to_station="END",
            provided_self_reports={"ben_final_decision": {"note": ben_note}},
        )
        return passed, None
