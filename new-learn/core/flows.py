"""Flow definition loader and hard auto_heal policy enforcement (v1.3)."""
from __future__ import annotations

import json
from pathlib import Path

from .runtime import FLOWS_DIR

# Flows where auto_heal is PHYSICALLY FORBIDDEN across ALL stations (v1.3 Section 1.2 & 8.3)
NO_AUTO_HEAL_FLOWS = frozenset({
    "rules",
    "vocab",
    "kp",
    "stuck",
    "session",
    "weekly",
    "materials",
    "syschange",
    "intake",
})

# Specific mechanical verification stations where auto_heal is ALSO forbidden
NO_AUTO_HEAL_STATIONS = frozenset({"Y4", "B2"})

# The ONLY stations permitted to have auto_heal=True (pure mechanical retry/export)
ALLOWED_AUTO_HEAL_STATIONS = frozenset({"Y1", "Y2", "Y3", "B3", "B4", "D5"})


class FlowPolicyError(RuntimeError):
    """Raised when a flow definition violates hard architecture policies."""


def load_registry(flows_dir: Path | None = None) -> dict:
    fdir = flows_dir or FLOWS_DIR
    reg_path = fdir / "registry.json"
    return json.loads(reg_path.read_text(encoding="utf-8"))


def load_all_flows(flows_dir: Path | None = None) -> dict[str, dict]:
    fdir = flows_dir or FLOWS_DIR
    reg = load_registry(fdir)
    flows: dict[str, dict] = {}
    for entry in reg["flows"]:
        fid = entry["flow_id"]
        fpath = fdir / entry["file"]
        data = json.loads(fpath.read_text(encoding="utf-8"))
        if data.get("flow_id") != fid:
            raise FlowPolicyError(f"站点表 flow_id 不匹配: {fpath} ({data.get('flow_id')} != {fid})")
        flows[fid] = data
    return flows


def get_station(flow: dict, station_id: str) -> dict:
    for st in flow.get("stations", []):
        if st["station_id"] == station_id:
            return st
    raise KeyError(f"流 {flow.get('flow_id')} 中不存在站点 {station_id}")


def assert_auto_heal_policy(flow_id: str, station: dict) -> None:
    """Enforce v1.3 hard rule: learning chains & verify stations NEVER auto-heal."""
    sid = station["station_id"]
    auto_heal = station.get("auto_heal")
    if not isinstance(auto_heal, bool):
        raise FlowPolicyError(f"{flow_id}.{sid} 缺少布尔字段 auto_heal")
    if auto_heal:
        if flow_id in NO_AUTO_HEAL_FLOWS or sid in NO_AUTO_HEAL_STATIONS:
            raise FlowPolicyError(
                f"违反自愈红线：{flow_id}.{sid} 属于学习/核对/治理站，严禁设置 auto_heal=true"
            )
        if sid not in ALLOWED_AUTO_HEAL_STATIONS:
            raise FlowPolicyError(
                f"违反自愈红线：{flow_id}.{sid} 不在允许的机械自愈站白名单 {sorted(ALLOWED_AUTO_HEAL_STATIONS)} 内"
            )
