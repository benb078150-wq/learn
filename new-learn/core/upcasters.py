"""Event schema versioning and chained upcasters (v1.3 Section 4.1 & Item 7).

Rule:
- Event table structure is append-only and NEVER mutated in place.
- Schema changes MUST increment schema_ver and register a deterministic
  upcaster (v1 -> v2 -> ...).
- Projectors and replay runners always pass raw events through upcast_event().
"""
from __future__ import annotations

from copy import deepcopy
from typing import Callable

UpcasterFn = Callable[[dict], dict]

# Registry: (event_type, from_ver) -> (to_ver, fn)
_UPCASTERS: dict[tuple[str, int], tuple[int, UpcasterFn]] = {}

# Current latest schema_ver per event_type (defaults to 1 when unlisted)
LATEST_SCHEMA_VER: dict[str, int] = {
    "station.passed": 3,
}


def register_upcaster(event_type: str, from_ver: int, to_ver: int) -> Callable[[UpcasterFn], UpcasterFn]:
    if to_ver <= from_ver:
        raise ValueError(f"upcaster 目标版本必须大于源版本: {from_ver} -> {to_ver}")

    def _decorator(fn: UpcasterFn) -> UpcasterFn:
        _UPCASTERS[(event_type, from_ver)] = (to_ver, fn)
        cur = LATEST_SCHEMA_VER.get(event_type, 1)
        if to_ver > cur:
            LATEST_SCHEMA_VER[event_type] = to_ver
        return fn

    return _decorator


@register_upcaster("station.passed", 1, 2)
def _upcast_station_passed_v1_to_v2(payload: dict) -> dict:
    """v1 -> v2: ensure reserved v1.2/v1.3 fields exist on historical station.passed events."""
    out = deepcopy(payload)
    reserved = out.setdefault("reserved", {})
    reserved.setdefault("burn_rate_meta", None)
    reserved.setdefault("audit_sampled", None)
    reserved.setdefault("audit_passed", None)
    reserved.setdefault("calibration_delta", None)
    reserved.setdefault("score_adjustment_ref", None)
    out.setdefault("poka_yoke_level", "control")
    out.setdefault("cross_checkable", False)
    return out


@register_upcaster("station.passed", 2, 3)
def _upcast_station_passed_v2_to_v3(payload: dict) -> dict:
    """v2 -> v3: add predicates_evaluated trace list for declarative Gate evaluation (Disease 1)."""
    out = deepcopy(payload)
    out.setdefault("predicates_evaluated", [])
    return out


def latest_ver(event_type: str) -> int:
    return LATEST_SCHEMA_VER.get(event_type, 1)


def upcast_event(event_type: str, schema_ver: int, payload: dict) -> tuple[int, dict]:
    """Deterministically upgrade payload from historical schema_ver to latest_ver."""
    ver = int(schema_ver)
    data = deepcopy(payload)
    target = latest_ver(event_type)
    visited: set[int] = set()
    while ver < target:
        if ver in visited:
            raise RuntimeError(f"upcaster 循环依赖: {event_type} v{ver}")
        visited.add(ver)
        entry = _UPCASTERS.get((event_type, ver))
        if entry is None:
            raise KeyError(
                f"缺少事件 upcaster: event_type={event_type!r}, from_ver={ver}, target={target}"
            )
        next_ver, fn = entry
        data = fn(data)
        ver = next_ver
    return ver, data
