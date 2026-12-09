#!/usr/bin/env python3
"""Static flow-graph verifier (Mandatory Gate #1 — Blueprint v1.3 Section 7.1).

Verifies all 6 static invariants across the 11 flows + Intake Window:
1. Station count budget == 69 (11 main flows = 65 + intake = 4) and per-flow counts match registry.
2. Complete 5-cell station spec + valid `poka_yoke_level` + hard `auto_heal` policy enforcement.
3. No dead-end stations (non-terminal stations must have >=1 valid outgoing branch and valid targets).
4. Every timeout disposition has an explicit valid endpoint (`terminal_target`).
5. Every exit credential (`exit_evidence[].required_event_type`) has a declared producer event.
6. Every expected event in `expected_events.json` has a valid producer, a valid consumer, and an
   explicit `trigger_condition` (`unconditional_periodic` vs `conditional_triggered`).
7. Zero orphan stations (every single station across all 12 flows is reachable from flow entry
   stations or cross-flow handoff targets).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import deque
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.flows import FlowPolicyError, assert_auto_heal_policy, load_all_flows, load_registry
from core.predicates import validate_predicate_schema
from core.runtime import CONFIG_DIR, FLOWS_DIR

REQUIRED_STATION_KEYS = (
    "station_id",
    "name",
    "auto_heal",
    "poka_yoke_level",
    "is_terminal",
    "entry_condition",
    "actions",
    "produces_events",
    "consumes_events",
    "exit_evidence",
    "timeout",
    "branches",
    "slo_reserved",
)


def _is_valid_target(target: str, current_flow_id: str, station_index: dict[str, set[str]]) -> bool:
    if target == "END":
        return True
    if target.startswith("handoff:"):
        parts = target.split(":")
        if len(parts) != 3:
            return False
        _, target_flow, target_station = parts
        return target_flow in station_index and target_station in station_index[target_flow]
    return target in station_index.get(current_flow_id, set())


def run_checks(
    flows_dir: Path | None = None,
    expected_events_path: Path | None = None,
) -> tuple[bool, list[str], dict]:
    fdir = flows_dir or FLOWS_DIR
    exp_path = expected_events_path or (CONFIG_DIR / "expected_events.json")

    errors: list[str] = []
    registry = load_registry(fdir)
    flows = load_all_flows(fdir)

    expected_total = int(registry.get("expected_total_stations", 69))
    external_inputs = set(registry.get("external_input_events", []))

    # Build global station index & check per-flow counts
    station_index: dict[str, set[str]] = {}
    station_map: dict[tuple[str, str], dict] = {}
    per_flow_counts: dict[str, int] = {}

    for entry in registry["flows"]:
        fid = entry["flow_id"]
        flow = flows[fid]
        stations = flow.get("stations", [])
        per_flow_counts[fid] = len(stations)
        if len(stations) != int(entry["expected_stations"]):
            errors.append(
                f"[站数不符] 流 {fid} 实际站数={len(stations)}，注册表要求={entry['expected_stations']}"
            )
        seen_ids: set[str] = set()
        for st in stations:
            sid = st.get("station_id", "")
            if not sid:
                errors.append(f"[结构缺失] 流 {fid} 存在缺少 station_id 的站点")
                continue
            if sid in seen_ids:
                errors.append(f"[重复站号] 流 {fid} 存在重复站点 {sid}")
            seen_ids.add(sid)
            station_map[(fid, sid)] = st
        station_index[fid] = seen_ids

    total_stations = sum(per_flow_counts.values())
    if total_stations != expected_total:
        errors.append(f"[站数红线] 总站数={total_stations}，要求严格等于 {expected_total}")

    # Collect global event producers and consumers
    all_produced: dict[str, set[tuple[str, str]]] = {}
    all_consumed: dict[str, set[tuple[str, str]]] = {}
    cross_flow_entries: dict[str, set[str]] = {fid: set() for fid in flows}
    self_report_count = 0

    # Check 2, 3, 4: schema, auto_heal, dead-ends, timeout endpoints
    for fid, flow in flows.items():
        for st in flow.get("stations", []):
            sid = st["station_id"]
            label = f"{fid}.{sid}"

            for k in REQUIRED_STATION_KEYS:
                if k not in st:
                    errors.append(f"[五格/字段缺失] {label} 缺少字段 {k}")

            if st.get("poka_yoke_level") not in ("control", "alert"):
                errors.append(f"[防错分级非法] {label} poka_yoke_level={st.get('poka_yoke_level')!r}")

            try:
                assert_auto_heal_policy(fid, st)
            except FlowPolicyError as exc:
                errors.append(f"[自愈红线] {exc}")

            for ev in st.get("produces_events", []):
                all_produced.setdefault(ev, set()).add((fid, sid))
            for ev in st.get("consumes_events", []):
                all_consumed.setdefault(ev, set()).add((fid, sid))

            # Dead-end check: non-terminal must have >=1 outgoing branch; all targets must resolve
            branches = st.get("branches", [])
            is_terminal = bool(st.get("is_terminal", False))
            if not is_terminal and not branches:
                errors.append(f"[死胡同站] {label} 为非终态站但无任何出边 branches")
            if is_terminal and not branches:
                errors.append(f"[终态缺出口] {label} 缺少显式 END/分支声明")
            non_self_out = False
            for br in branches:
                tgt = br.get("to", "")
                if not tgt or not _is_valid_target(tgt, fid, station_index):
                    errors.append(f"[非法分支目标] {label} 分支目标无效: {tgt!r}")
                else:
                    if tgt != sid:
                        non_self_out = True
                    if tgt.startswith("handoff:"):
                        _, tf, ts = tgt.split(":")
                        cross_flow_entries[tf].add(ts)
            if not is_terminal and not non_self_out:
                errors.append(f"[死循环死胡同] {label} 所有出边均指向自身，无法离开该站")

            # Timeout endpoint check
            timeout = st.get("timeout") or {}
            sla_h = timeout.get("sla_hours")
            t_action = (timeout.get("action") or "").strip()
            t_target = (timeout.get("terminal_target") or "").strip()
            if not t_action:
                errors.append(f"[超时缺失处置] {label} 缺少 timeout.action")
            if sla_h is None:
                if t_target != "none":
                    errors.append(f"[超时终点不符] {label} 无超时(sla_hours=null)但 terminal_target={t_target!r} != 'none'")
            else:
                if not t_target or t_target == "none" or not _is_valid_target(t_target, fid, station_index):
                    errors.append(f"[超时无终点] {label} timeout.terminal_target={t_target!r} 无效")
                elif t_target.startswith("handoff:"):
                    _, tf, ts = t_target.split(":")
                    cross_flow_entries[tf].add(ts)

            # Exit evidence structure
            for req in st.get("exit_evidence", []):
                if req.get("kind") == "self_report":
                    self_report_count += 1
                    if "cross_checkable" not in req:
                        errors.append(f"[自报缺边界] {label}.{req.get('key')} 缺少 cross_checkable 声明")

    # Check 5 & Check 8: Every exit credential has a declared producer, AND declarative predicates are schema-valid
    credentials_checked = 0
    predicates_checked = 0
    known_events = set(all_produced.keys()) | external_inputs
    for (fid, sid), st in station_map.items():
        for req in st.get("exit_evidence", []):
            credentials_checked += 1
            ev_type = req.get("required_event_type", "")
            if not ev_type:
                errors.append(f"[凭证无事件] {fid}.{sid}.{req.get('key')} 缺少 required_event_type")
                continue
            if ev_type not in all_produced and ev_type not in external_inputs:
                errors.append(
                    f"[凭证无生产者] {fid}.{sid}.{req.get('key')} 需要事件 {ev_type!r}，但全图无任何站点生产该事件"
                )
            pred = req.get("predicate")
            if req.get("kind") != "self_report" and pred is None:
                errors.append(
                    f"[Predicate缺失] {fid}.{sid}.{req.get('key')} 为硬凭证但缺少声明式 predicate"
                )
            elif pred is not None:
                predicates_checked += 1
                errors.extend(
                    validate_predicate_schema(
                        pred,
                        known_events,
                        context=f"{fid}.{sid}.exit_evidence.{req.get('key')}",
                    )
                )
        for br in st.get("branches", []):
            b_pred = br.get("predicate")
            if b_pred is not None:
                predicates_checked += 1
                errors.extend(
                    validate_predicate_schema(
                        b_pred,
                        known_events,
                        context=f"{fid}.{sid}.branch->{br.get('to')}",
                    )
                )

    # Check 6: Every expected event has a producer, consumer, and trigger_condition
    exp_data = json.loads(exp_path.read_text(encoding="utf-8"))
    exp_list = exp_data.get("expected_events", [])
    if not exp_list:
        errors.append("[预期事件为空] expected_events.json 不能为空")
    for item in exp_list:
        eid = item.get("id", "?")
        ev_type = item.get("event_type", "")
        pf, ps = item.get("producer_flow", ""), item.get("producer_station", "")
        cf, cs = item.get("consumer_flow", ""), item.get("consumer_station", "")
        cat = item.get("category", "")
        trig = (item.get("trigger_condition") or "").strip()

        if cat not in ("unconditional_periodic", "conditional_triggered"):
            errors.append(f"[预期事件分类非法] {eid} category={cat!r}")
        if not trig:
            errors.append(f"[预期事件缺触发条件] {eid} 缺少 trigger_condition")
        if (pf, ps) not in station_map:
            errors.append(f"[预期事件生产者不存在] {eid} producer={pf}.{ps}")
        elif ev_type not in station_map[(pf, ps)].get("produces_events", []):
            errors.append(f"[预期事件未声明生产] {eid} {pf}.{ps} 未在 produces_events 中声明 {ev_type!r}")
        if (cf, cs) not in station_map:
            errors.append(f"[预期事件消费者不存在] {eid} consumer={cf}.{cs}")
        elif ev_type not in station_map[(cf, cs)].get("consumes_events", []):
            errors.append(f"[预期事件无消费者] {eid} {cf}.{cs} 未在 consumes_events 中声明消费 {ev_type!r}")

    # Check 7: Zero orphan stations (reachability from entry_stations + cross-flow handoffs)
    reachable_total = 0
    orphan_stations: list[str] = []
    for fid, flow in flows.items():
        entries = list(flow.get("entry_stations", []))
        if not entries:
            errors.append(f"[缺少入口站] 流 {fid} 未声明 entry_stations")
        for es in entries:
            if es not in station_index[fid]:
                errors.append(f"[入口站无效] 流 {fid} entry_station={es!r} 不存在")
        seeds = set(entries) | cross_flow_entries[fid]
        visited: set[str] = set()
        q = deque(seeds)
        while q:
            cur = q.popleft()
            if cur in visited or cur not in station_index[fid]:
                continue
            visited.add(cur)
            st = station_map[(fid, cur)]
            for br in st.get("branches", []):
                tgt = br.get("to", "")
                if tgt in station_index[fid] and tgt not in visited:
                    q.append(tgt)
            t_tgt = (st.get("timeout") or {}).get("terminal_target", "")
            if t_tgt in station_index[fid] and t_tgt not in visited:
                q.append(t_tgt)
        reachable_total += len(visited)
        for sid in sorted(station_index[fid] - visited):
            orphan_stations.append(f"{fid}.{sid}")
            errors.append(f"[孤儿站] {fid}.{sid} 无法从入口站或跨流交接到达")

    # Also verify non-terminal stations can reach an exit (END / terminal station / cross-flow handoff / valid cycle with exit)
    for fid, flow in flows.items():
        # Reverse graph inside flow: nodes that can exit directly
        can_exit: set[str] = set()
        rev_adj: dict[str, set[str]] = {sid: set() for sid in station_index[fid]}
        for st in flow.get("stations", []):
            sid = st["station_id"]
            if st.get("is_terminal"):
                can_exit.add(sid)
            for br in st.get("branches", []):
                tgt = br.get("to", "")
                if tgt == "END" or tgt.startswith("handoff:"):
                    can_exit.add(sid)
                elif tgt in station_index[fid]:
                    rev_adj[tgt].add(sid)
            t_tgt = (st.get("timeout") or {}).get("terminal_target", "")
            if t_tgt == "END" or t_tgt.startswith("handoff:"):
                can_exit.add(sid)
            elif t_tgt in station_index[fid]:
                rev_adj[t_tgt].add(sid)
        q = deque(can_exit)
        while q:
            cur = q.popleft()
            for prev in rev_adj[cur]:
                if prev not in can_exit:
                    can_exit.add(prev)
                    q.append(prev)
        trapped = sorted(station_index[fid] - can_exit)
        for sid in trapped:
            errors.append(f"[封闭死区] {fid}.{sid} 无法到达任何终态、END 或跨流交接出口")

    summary = {
        "passed": len(errors) == 0,
        "total_flows": len(flows),
        "total_stations": total_stations,
        "expected_total_stations": expected_total,
        "per_flow_counts": per_flow_counts,
        "credentials_checked": credentials_checked,
        "self_report_items": self_report_count,
        "predicates_checked": predicates_checked,
        "expected_events_checked": len(exp_list),
        "reachable_stations": reachable_total,
        "orphan_stations": orphan_stations,
        "error_count": len(errors),
    }
    return len(errors) == 0, errors, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Static flow graph checker (v1.3 Mandatory Gate #1)")
    parser.add_argument("--flows-dir", type=Path, default=FLOWS_DIR)
    parser.add_argument("--expected-events", type=Path, default=CONFIG_DIR / "expected_events.json")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args(argv)

    passed, errors, summary = run_checks(args.flows_dir, args.expected_events)

    if args.json:
        print(json.dumps({"summary": summary, "errors": errors}, ensure_ascii=False, indent=2))
        return 0 if passed else 1

    print("=== check_flow_graph.py (Blueprint v1.3 必过档第 1 项：站图静态检查) ===")
    print(f"流总数: {summary['total_flows']} (11 条主工作流 + 1 个新件窗口)")
    print(f"总站数: {summary['total_stations']} / 预算上限 {summary['expected_total_stations']}")
    counts_str = ", ".join(f"{k}={v}" for k, v in summary["per_flow_counts"].items())
    print(f"各流站数: {counts_str}")
    print(f"核验放行凭证数: {summary['credentials_checked']} (其中显式自报项: {summary['self_report_items']})")
    print(f"核验声明式 Predicate 数: {summary['predicates_checked']}")
    print(f"核验预期事件数: {summary['expected_events_checked']}")
    print(f"可达站数: {summary['reachable_stations']}/{summary['total_stations']} (孤儿站: {len(summary['orphan_stations'])})")
    print("检查项明细:")
    checks = [
        ("站数预算 == 69 且各流站数匹配", summary["total_stations"] == summary["expected_total_stations"] and not any("[站数" in e for e in errors)),
        ("无死胡同/封闭死区站", not any(("[死胡同" in e or "[死循环" in e or "[封闭死区" in e) for e in errors)),
        ("所有超时处置均有明确终点", not any("[超时" in e for e in errors)),
        ("所有放行凭证均有生产者", not any("[凭证" in e for e in errors)),
        ("所有声明式 Predicate 白名单与事件引用合法", not any("[Predicate" in e for e in errors)),
        ("所有预期事件均有生产者、消费者与触发条件", not any("[预期事件" in e for e in errors)),
        ("零孤儿站 (69/69 全可达)", len(summary["orphan_stations"]) == 0),
        ("自愈红线 (仅允许 Y1/Y2/Y3/B3/B4/D5)", not any("[自愈红线" in e for e in errors)),
    ]
    for name, ok in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}")

    if errors:
        print(f"\n失败明细 ({len(errors)} 条):")
        for err in errors:
            print(f"  - {err}")
        print("\nRESULT: FAIL")
        return 1

    print("\nRESULT: PASS (exit 0)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
