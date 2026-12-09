"""Sole transition-stamping authority (Gate) for all 11 flows + Intake Window.

Enforces v1.3 Sections 2, 3.3, and Revision Items 3, 6, 7:
- ONLY Gate.try_advance() can emit `station.passed` events.
- Scripts and models submit raw evidence events; they cannot directly move cards.
- Self-reported credentials are only allowed when explicitly declared in the
  station table, tagged `evidence_kind="self_report"`, stamped with reserved
  `audit_sampled`/`audit_passed` fields (auditing disabled per v1.2/v1.3), and
  carry explicit `cross_checkable` boundary metadata (口头复述/Ben确认/越门=False).
- Attempting to attach an auto-healer to a learning/verify station raises immediately.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Callable

from .events import EventRecord, EventStore, build_reserved_fields
from .flows import assert_auto_heal_policy, get_station, load_all_flows
from .predicates import evaluate_predicate


class GateRejectedError(RuntimeError):
    """Raised when transition evidence is missing, invalid, or forbidden."""


class SelfHealForbiddenError(RuntimeError):
    """Raised when code attempts to register a self-healer on an auto_heal=false station."""


class TransitionGate:
    def __init__(self, store: EventStore, flows_dir: Path | None = None):
        self.store = store
        self.flows = load_all_flows(flows_dir)
        self._healers: dict[tuple[str, str], Callable] = {}

    def register_auto_healer(self, flow_id: str, station_id: str, fn: Callable) -> None:
        """Physically forbid registering self-healers on any auto_heal=false station."""
        if flow_id not in self.flows:
            raise GateRejectedError(f"未知流: {flow_id}")
        st = get_station(self.flows[flow_id], station_id)
        assert_auto_heal_policy(flow_id, st)
        if not st.get("auto_heal", False):
            raise SelfHealForbiddenError(
                f"物理拦截：{flow_id}.{station_id} 声明 auto_heal=false（学习/核对站只许停下报警，禁止挂载自愈器）"
            )
        self._healers[(flow_id, station_id)] = fn

    def _collect_entity_event_types(self, flow_id: str, entity_id: str, *, include_synthetic: bool) -> dict[str, list[EventRecord]]:
        by_type: dict[str, list[EventRecord]] = {}
        if not self.store.db_path.exists():
            return by_type
        for ev in self.store.iter_entity_events(
            flow_id,
            entity_id,
            include_synthetic=include_synthetic,
            upcast=True,
        ):
            by_type.setdefault(ev.event_type, []).append(ev)
        return by_type

    def try_advance(
        self,
        *,
        flow_id: str,
        entity_id: str,
        card_id: str,
        from_station: str,
        to_station: str,
        provided_self_reports: dict[str, dict] | None = None,
        synthetic: bool = False,
        source_tag: str = "gate",
    ) -> EventRecord:
        """Verify all exit_evidence & declarative JSON predicates and stamp `station.passed` (schema_ver=3)."""
        if flow_id not in self.flows:
            raise GateRejectedError(f"未知流: {flow_id}")
        flow = self.flows[flow_id]
        st = get_station(flow, from_station)
        assert_auto_heal_policy(flow_id, st)

        # Verify target is a declared branch target of from_station
        matching_branches = [b for b in st.get("branches", []) if b["to"] == to_station]
        if not matching_branches:
            valid_targets = sorted({b["to"] for b in st.get("branches", [])})
            raise GateRejectedError(
                f"非法跃迁：{flow_id}.{from_station} 不允许直接跳至 {to_station}（允许目标: {valid_targets}）"
            )

        ev_by_type = self._collect_entity_event_types(flow_id, entity_id, include_synthetic=synthetic)
        provided_self_reports = provided_self_reports or {}

        # Lazy cross-entity event loader (only invoked when a predicate needs it, e.g. no_open_linked_stuck)
        _all_events_cache: list[EventRecord] | None = None

        def _load_all_events() -> list[EventRecord]:
            nonlocal _all_events_cache
            if _all_events_cache is None:
                _all_events_cache = self.store.iter_events(include_synthetic=synthetic, upcast=False)
            return _all_events_cache

        missing: list[str] = []
        failed_predicates: list[str] = []
        predicates_evaluated: list[dict] = []
        pending_self_reports: list[tuple[dict, dict]] = []
        evidence_refs: list[dict] = []
        used_self_report = False
        any_cross_checkable = False

        # Pass 1: validate evidence presence and evaluate exit_evidence predicates BEFORE any writes
        for req in st.get("exit_evidence", []):
            key = req["key"]
            kind = req["kind"]
            req_type = req["required_event_type"]
            cross_checkable = bool(req.get("cross_checkable", False))
            is_optional = bool(req.get("optional", False))
            pred = req.get("predicate")

            if is_optional and req_type not in ev_by_type and key not in provided_self_reports:
                continue

            if kind == "self_report":
                hits = ev_by_type.get(req_type, [])
                if hits:
                    latest = hits[-1]
                    if pred is not None:
                        ok, detail = evaluate_predicate(
                            pred,
                            ev_by_type=ev_by_type,
                            entity_id=entity_id,
                            all_events_loader=_load_all_events,
                        )
                        predicates_evaluated.append({
                            "scope": "exit_evidence",
                            "key": key,
                            "op": pred["op"],
                            "passed": ok,
                            "detail": detail,
                        })
                        if not ok:
                            failed_predicates.append(f"{key} ({detail})")
                            continue
                    evidence_refs.append({
                        "key": key,
                        "kind": "self_report",
                        "event_id": latest.event_id,
                        "cross_checkable": cross_checkable,
                    })
                    used_self_report = True
                    any_cross_checkable = any_cross_checkable or cross_checkable
                elif key in provided_self_reports:
                    sr = provided_self_reports[key]
                    if not isinstance(sr, dict) or not str(sr.get("note", "")).strip():
                        missing.append(f"{key} (自报缺少 note)")
                        continue
                    pending_self_reports.append((req, sr))
                    used_self_report = True
                    any_cross_checkable = any_cross_checkable or cross_checkable
                else:
                    missing.append(f"{key} (缺少自报凭证 {req_type})")
            else:
                hits = ev_by_type.get(req_type, [])
                if not hits:
                    missing.append(f"{key} (缺少硬凭证事件 {req_type})")
                    continue
                if pred is not None:
                    ok, detail = evaluate_predicate(
                        pred,
                        ev_by_type=ev_by_type,
                        entity_id=entity_id,
                        all_events_loader=_load_all_events,
                    )
                    predicates_evaluated.append({
                        "scope": "exit_evidence",
                        "key": key,
                        "op": pred["op"],
                        "passed": ok,
                        "detail": detail,
                    })
                    if not ok:
                        failed_predicates.append(f"{key} ({detail})")
                        continue
                latest = hits[-1]
                evidence_refs.append({
                    "key": key,
                    "kind": kind,
                    "event_id": latest.event_id,
                    "cross_checkable": False,
                })

        # Evaluate target branch predicate(s) declared in flows/*.json
        branch_preds = [b.get("predicate") for b in matching_branches if b.get("predicate") is not None]
        if branch_preds:
            branch_ok = False
            branch_attempts: list[dict] = []
            for b_pred in branch_preds:
                ok, detail = evaluate_predicate(
                    b_pred,
                    ev_by_type=ev_by_type,
                    entity_id=entity_id,
                    all_events_loader=_load_all_events,
                )
                branch_attempts.append({
                    "scope": "branch",
                    "key": f"{from_station}->{to_station}",
                    "op": b_pred["op"],
                    "passed": ok,
                    "detail": detail,
                })
                if ok:
                    branch_ok = True
                    break
            predicates_evaluated.extend(branch_attempts)
            if not branch_ok:
                last_detail = "; ".join(a["detail"] for a in branch_attempts)
                failed_predicates.append(f"分支 {from_station}->{to_station} ({last_detail})")

        if missing or failed_predicates:
            parts: list[str] = []
            if missing:
                parts.append(f"缺失凭证: {'; '.join(missing)}")
            if failed_predicates:
                parts.append(f"Predicate未通过: {'; '.join(failed_predicates)}")
            raise GateRejectedError(
                f"过站被拒 ({flow_id}.{from_station} -> {to_station})，{' | '.join(parts)}"
            )

        # Pass 2: persist newly supplied self-report evidence events only after all checks passed
        for req, sr in pending_self_reports:
            key = req["key"]
            req_type = req["required_event_type"]
            cross_checkable = bool(req.get("cross_checkable", False))
            sr_rec, _ = self.store.append(
                flow_id=flow_id,
                entity_id=entity_id,
                card_id=card_id,
                event_type=req_type,
                station_from=from_station,
                station_to=from_station,
                actor="ben",
                evidence_kind="self_report",
                source_tag=source_tag,
                synthetic=synthetic,
                payload={
                    "self_report_key": key,
                    "note": sr["note"],
                    "cross_checkable": cross_checkable,
                },
                reserved=build_reserved_fields({"audit_sampled": None, "audit_passed": None}),
            )
            if req.get("predicate") is not None:
                predicates_evaluated.append({
                    "scope": "exit_evidence",
                    "key": key,
                    "op": req["predicate"]["op"],
                    "passed": True,
                    "detail": f"provided_self_report.{key} note nonempty",
                })
            evidence_refs.append({
                "key": key,
                "kind": "self_report",
                "event_id": sr_rec.event_id,
                "cross_checkable": cross_checkable,
            })

        stamp_id = f"stp_{uuid.uuid4().hex[:12]}"
        overall_kind = "self_report" if used_self_report else "verified"
        rec, _ = self.store.append(
            flow_id=flow_id,
            entity_id=entity_id,
            card_id=card_id,
            event_type="station.passed",
            station_from=from_station,
            station_to=to_station,
            actor="gate",
            evidence_kind=overall_kind,
            source_tag=source_tag,
            synthetic=synthetic,
            payload={
                "stamp_id": stamp_id,
                "poka_yoke_level": st.get("poka_yoke_level", "control"),
                "evidence_refs": evidence_refs,
                "cross_checkable": any_cross_checkable,
                "predicates_evaluated": predicates_evaluated,
            },
            reserved=build_reserved_fields(),
            allow_gate_event=True,
        )
        return rec
