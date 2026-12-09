"""Cross-flow handoff ticket primitives (v1.3 Section 3.4).

Lifecycle: open (handoff.created) -> acked (handoff.acked) -> fulfilled | expired.
Decouples main chat and study session (and any two flows) through events.db.
"""
from __future__ import annotations

import uuid

from .events import EventRecord, EventStore


VALID_HANDOFF_KINDS = frozenset({
    "rule_change",
    "one_off_task",
    "material_route",
    "escalation",
    "sync_request",
    "system_prompt",
})


def create_handoff(
    store: EventStore,
    *,
    from_flow: str,
    from_station: str,
    to_flow: str,
    to_station: str,
    kind: str,
    payload: dict,
    due_at: str | None = None,
    fulfill_probe: str = "",
    handoff_id: str | None = None,
    actor: str = "script",
    synthetic: bool = False,
) -> EventRecord:
    if kind not in VALID_HANDOFF_KINDS:
        raise ValueError(f"非法交接单类型 kind: {kind!r}")
    hid = handoff_id or f"ho_{uuid.uuid4().hex[:12]}"
    rec, _ = store.append(
        flow_id=from_flow,
        entity_id=hid,
        card_id=f"card_handoff_{hid}",
        event_type="handoff.created",
        station_from=from_station,
        station_to=to_station,
        actor=actor,
        evidence_kind="system",
        source_tag=f"{from_flow}:{from_station}->{to_flow}:{to_station}",
        synthetic=synthetic,
        payload={
            "handoff_id": hid,
            "from_flow": from_flow,
            "from_station": from_station,
            "to_flow": to_flow,
            "to_station": to_station,
            "kind": kind,
            "due_at": due_at,
            "fulfill_probe": fulfill_probe,
            "body": payload,
        },
    )
    return rec


def ack_handoff(
    store: EventStore,
    *,
    handoff_id: str,
    to_flow: str,
    to_station: str,
    actor: str = "script",
    synthetic: bool = False,
) -> EventRecord:
    rec, _ = store.append(
        flow_id=to_flow,
        entity_id=handoff_id,
        card_id=f"card_handoff_{handoff_id}",
        event_type="handoff.acked",
        station_from=to_station,
        station_to=to_station,
        actor=actor,
        evidence_kind="verified",
        source_tag=f"{to_flow}:{to_station}",
        synthetic=synthetic,
        payload={"handoff_id": handoff_id, "acked_by_flow": to_flow, "acked_by_station": to_station},
    )
    return rec


def fulfill_handoff(
    store: EventStore,
    *,
    handoff_id: str,
    flow_id: str,
    evidence: dict,
    actor: str = "gate",
    synthetic: bool = False,
) -> EventRecord:
    rec, _ = store.append(
        flow_id=flow_id,
        entity_id=handoff_id,
        card_id=f"card_handoff_{handoff_id}",
        event_type="handoff.fulfilled",
        actor=actor,
        evidence_kind="verified",
        synthetic=synthetic,
        payload={"handoff_id": handoff_id, "evidence": evidence},
    )
    return rec
