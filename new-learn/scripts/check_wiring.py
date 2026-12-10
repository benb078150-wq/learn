#!/usr/bin/env python3
"""代码 vs JSON 接线检查 (Code-vs-JSON wiring check).

用法: /home/hatch/workspace/venvs/learn-prod/bin/python scripts/check_wiring.py [--root DIR] [--json]
  无参时以本包根目录为准；FAIL 时非零退出。

分工（与 check_flow_graph.py 的区别，必须同时读）:
  - scripts/check_flow_graph.py 只验 JSON 声明自洽：站数、字段、branch、
    timeout、produces/consumes、predicate schema、expected events 声明与
    可达性。它不读任何 .py 实现文件。
  - 本脚本只验代码与 JSON 的接线：流方法是否真实存在、代码实际写出的
    事件是否与 JSON 声明一致、投影是否有处理器、ops/cron 是否接线、
    站数仍为 69。两者都 PASS 才算接线可信；check_flow_graph PASS 不能
    证明系统与流程图匹配（复扫报告 2026-12-10 第 11 条）。

检查项（每项都有明确 PASS/FAIL 与明细）:
  a. 方法存在性：每个站有一一对应的方法。
     规则（以实际读到的映射为准，JSON 里没有方法名字段）:
       站号小写 + "_" 前缀即方法名前缀，如 V1 -> v1_*、K7 -> k7_*、
       X6 -> x6_*。站 PASS 当且仅当对应流文件的 *Flow 类里至少有
       一个公有方法以该前缀开头；例外：终态站若无同名前缀方法，
       须同时满足 (i) 它的 produces_events 至少一个在本流文件里被
       store.append 写出过，且 (ii) 本流文件里有 gate 调用以它为
       to_station（如 stuck.S6：无 s6_* 方法，stuck.closed 由
       s5_delayed_recheck 写出并 gate 到 S6 再到 END）。
     局限：不做字面 branch->gate 目标 grep——门目标常是变量
     （如 to_station=to_st），字面 grep 会大量误报，故不作 FAIL 判据。
  b. 事件生产者与声明一致：JSON 里每个站的 produces_events 与
     exit_evidence.required_event_type，必须在对应流文件里被
     store.append(event_type="...") 以字面量写出过，或在共享运行时
     core/*.py 里写出过（中央生产者：station.passed 由 core/gate.py、
     handoff.* 由 core/handoff.py、watch.prompt_queued 由
     core/sweeper.py 写出）。registry 的 external_input_events 豁免
     （Ben/时钟/迁移输入，不由流代码生产）。
     方法：对 event_type="..." 字面量做正则检索（AST 之外再加一层
     保险，见 _appended_event_types）。局限：event_type 以变量传入
     的写出方式检不出；迁移脚本（scripts/migrate_*.py）的一次性写出
     不算运行时生产者。
     补充信息（只警告、不判 FAIL）：流文件里写出、但本流 JSON 未声明
     的事件类型（如演习探针写出的 vocab.graded），列出备查。
  c. 投影处理器存在：flows/*.py 与 core/*.py 里写出的每种事件类型，
     须满足其一：(i) core/projections.py 的 _apply_event 里有处理器；
     (ii) 被任一 flows JSON 的 produces/consumes/exit_evidence/
     predicate 引用（过站机消费）；(iii) 被孤儿事件 adjudication
     文件书面记为审计留痕。adjudication 默认路径为
     ~/workspace/goals/goal-8/files/孤儿事件adjudication-2026-12-10.md；
     该文件若不存在，本脚本用空清单顶着并在结果里标
     adjudication_missing=true——adjudication 文件到位后需重跑本脚本
     复核；本脚本绝不自行编造 adjudication 结论。
     处理器判定方法：AST 解析 _apply_event，收集其中所有含 "." 的
     字符串常量（比较与元组分支里的事件类型字面量）。
  d. ops 覆盖：每个流至少有 1 个 ops 子命令。判定：解析
     scripts/ops.py，按出现顺序把 add_parser("name") 与其后的
     set_defaults(fn=cmd_*) 配对，再看该 cmd_* 函数体里实例化了哪个
     *Flow 类；不实例化任何 Flow 类的命令（如 brief、outbox-drain、
     vocab-nails、kp-due）不计入任何流。列出 0 覆盖的流。
  e. cron 覆盖：config/schedules.json 里每个 active 任务的
     owner_flow，要么有对应的 ops 命令（按 d 的映射），要么有明确的
     手动标记（manual/manual_only/no_ops/manual_task 任一键为真，
     或 note 含“手动”/“manual”）。两者皆无的记为“待补标记”，本项
     FAIL；本脚本不改 schedules.json。
  f. 站数仍为 69：与 check_flow_graph 同口径（registry 各流站数之和
     == registry.expected_total_stations，默认 69），防改描述时误动结构。
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

DEFAULT_ADJUDICATION = Path.home() / "workspace" / "goals" / "goal-8" / "files" / "孤儿事件adjudication-2026-12-10.md"

EVENT_TYPE_RE = re.compile(r"""event_type\s*=\s*["']([A-Za-z0-9_.]+)["']""")
ADD_PARSER_RE = re.compile(r"""add_parser\(\s*["']([^"']+)["']""")
SET_DEFAULTS_RE = re.compile(r"""set_defaults\(\s*fn\s*=\s*(\w+)\s*\)""")
FLOW_CLASS_RE = re.compile(r"""(\w+Flow)\s*\(""")

# 中央生产者：事件类型 -> 写出它的共享运行时文件（相对包根目录）。
# 只认这几个经人工核实的中央写出点；其他事件必须由本站所属流文件写出。
CENTRAL_PRODUCERS: dict[str, str] = {
    "station.passed": "core/gate.py",
    "handoff.created": "core/handoff.py",
    "handoff.acked": "core/handoff.py",
    "handoff.fulfilled": "core/handoff.py",
    "watch.prompt_queued": "core/sweeper.py",
}


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _flow_files(root: Path) -> dict[str, Path]:
    """flow_id -> flows/<flow_id>_flow.py（按 registry 登记）。"""
    registry = _load_json(root / "config" / "flows" / "registry.json")
    out: dict[str, Path] = {}
    for entry in registry.get("flows", []):
        fid = entry["flow_id"]
        out[fid] = root / "flows" / f"{fid}_flow.py"
    return out


def _load_flows_json(root: Path) -> dict[str, dict]:
    flows: dict[str, dict] = {}
    for jf in sorted((root / "config" / "flows").glob("*.json")):
        if jf.name == "registry.json":
            continue
        data = _load_json(jf)
        flows[data["flow_id"]] = data
    return flows


def _flow_class_methods(flow_path: Path) -> list[str]:
    """*Flow 类（不含 *Error 类）的公有方法名。"""
    tree = ast.parse(flow_path.read_text(encoding="utf-8"))
    methods: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name.endswith("Flow"):
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and not item.name.startswith("_"):
                    methods.append(item.name)
    return methods


def _appended_event_types(source: str) -> set[str]:
    """字面量 event_type="..." 检索。局限：变量传入的 event_type 检不出。"""
    return set(EVENT_TYPE_RE.findall(source))


def _projection_handled_event_types(projections_path: Path) -> set[str]:
    """AST 解析 _apply_event，收集其中含 '.' 的字符串常量。"""
    tree = ast.parse(projections_path.read_text(encoding="utf-8"))
    handled: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_apply_event":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    if "." in sub.value and re.fullmatch(r"[a-z][a-z0-9_.]+", sub.value):
                        handled.add(sub.value)
    return handled


def _json_referenced_event_types(flows: dict[str, dict], root: Path) -> set[str]:
    ref: set[str] = set()

    def walk(obj) -> None:
        if isinstance(obj, dict):
            for key in ("produces_events", "consumes_events"):
                if isinstance(obj.get(key), list):
                    ref.update(str(x) for x in obj[key])
            if isinstance(obj.get("required_event_type"), str):
                ref.add(obj["required_event_type"])
            if isinstance(obj.get("event_type"), str):
                ref.add(obj["event_type"])
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    for data in flows.values():
        walk(data)
    exp_path = root / "config" / "expected_events.json"
    if exp_path.exists():
        exp = _load_json(exp_path)
        for item in exp.get("expected_events", []):
            if isinstance(item.get("event_type"), str):
                ref.add(item["event_type"])
    return ref


def _adjudication_allowlist(path: Path | None) -> tuple[set[str], bool]:
    """返回 (审计留痕事件集合, 文件是否缺失)。文件缺失时用空清单顶着。"""
    target = path or DEFAULT_ADJUDICATION
    if not target.exists():
        return set(), True
    text = target.read_text(encoding="utf-8", errors="ignore")
    return set(re.findall(r"[a-z][a-z0-9]+(?:\.[a-z0-9_]+)+", text)), False


def _ops_flow_coverage(root: Path) -> tuple[dict[str, list[str]], list[str]]:
    """返回 (flow_id -> 覆盖它的 ops 子命令名列表, 全部子命令名列表)。

    配对规则：按出现顺序把 add_parser("name") 与其后的
    set_defaults(fn=cmd_*) 一一配对；cmd_* 函数体里实例化的 *Flow
    类决定该命令属于哪个流。类名到 flow_id 按 flows/<fid>_flow.py
    里的类名反查。
    """
    ops_path = root / "scripts" / "ops.py"
    source = ops_path.read_text(encoding="utf-8")
    parsers = ADD_PARSER_RE.findall(source)
    fns = SET_DEFAULTS_RE.findall(source)
    parser_to_fn = dict(zip(parsers, fns))

    # 类名 -> flow_id
    class_to_flow: dict[str, str] = {}
    for fid, fpath in _flow_files(root).items():
        if not fpath.exists():
            continue
        tree = ast.parse(fpath.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name.endswith("Flow"):
                class_to_flow[node.name] = fid

    # cmd_* 函数体 -> 实例化的 Flow 类
    tree = ast.parse(source)
    fn_to_flows: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name.startswith("cmd_"):
            body_src = ast.get_source_segment(source, node) or ""
            classes = set(FLOW_CLASS_RE.findall(body_src))
            fn_to_flows[node.name] = {class_to_flow[c] for c in classes if c in class_to_flow}

    coverage: dict[str, list[str]] = {fid: [] for fid in _flow_files(root)}
    for parser_name, fn_name in parser_to_fn.items():
        for fid in fn_to_flows.get(fn_name, set()):
            coverage.setdefault(fid, []).append(parser_name)
    return coverage, parsers


def _check_a_methods(root: Path, flows: dict[str, dict]) -> dict:
    details: list[str] = []
    missing: list[str] = []
    checked = 0
    delegated_ok: list[str] = []
    for fid, data in sorted(flows.items()):
        fpath = root / "flows" / f"{fid}_flow.py"
        if not fpath.exists():
            for st in data.get("stations", []):
                missing.append(f"{fid}.{st['station_id']} (流文件缺失)")
            continue
        methods = _flow_class_methods(fpath)
        source = fpath.read_text(encoding="utf-8")
        produced_here = _appended_event_types(source)
        for st in data.get("stations", []):
            sid = st["station_id"]
            checked += 1
            prefix = sid.lower() + "_"
            hits = [m for m in methods if m.startswith(prefix)]
            if hits:
                continue
            # 终态站委托例外：事件由本流他法写出，且有 gate 调用指到本站。
            if st.get("is_terminal") and any(
                ev in produced_here for ev in st.get("produces_events", [])
            ) and (
                f'to_station="{sid}"' in source or f"to_station='{sid}'" in source
            ):
                delegated_ok.append(f"{fid}.{sid} (终态委托：无同名前缀方法，事件由本流他法写出并 gate 到本站)")
                continue
            missing.append(f"{fid}.{sid} (无 {prefix}* 方法)")
    passed = not missing
    details.append(f"核查站数={checked}，终态委托通过={len(delegated_ok)}")
    details.extend(f"  委托通过: {d}" for d in delegated_ok)
    details.extend(f"  缺失: {m}" for m in missing)
    return {"id": "a_methods", "name": "a. 方法存在性（站→流方法）", "passed": passed,
            "checked": checked, "missing": missing, "details": details}


def _check_b_producers(root: Path, flows: dict[str, dict]) -> dict:
    registry = _load_json(root / "config" / "flows" / "registry.json")
    external = set(registry.get("external_input_events", []))
    core_sources = {
        p.name: p.read_text(encoding="utf-8")
        for p in (root / "core").glob("*.py")
    }
    # 自报证据由 core/gate.py Pass 2 以变量 event_type 写出（provided_self_reports），
    # 字面量扫描检不出；JSON 声明 kind == "self_report" 的即认 gate 为生产者
    # （与 CENTRAL_PRODUCERS 认 station.passed 由 gate 写出同理）。
    gate_produced: set[str] = set()
    for data in flows.values():
        for st in data.get("stations", []):
            for ev in st.get("exit_evidence", []):
                if ev.get("kind") == "self_report" and isinstance(ev.get("required_event_type"), str):
                    gate_produced.add(ev["required_event_type"])
    details: list[str] = []
    missing: list[str] = []
    undeclared_writes: list[str] = []
    checked = 0
    for fid, data in sorted(flows.items()):
        fpath = root / "flows" / f"{fid}_flow.py"
        own_source = fpath.read_text(encoding="utf-8") if fpath.exists() else ""
        own_produced = _appended_event_types(own_source)
        declared_here: set[str] = set()
        for st in data.get("stations", []):
            declared_here.update(st.get("produces_events", []))
            for ev in st.get("exit_evidence", []):
                if isinstance(ev.get("required_event_type"), str):
                    declared_here.add(ev["required_event_type"])
        for ev in sorted(declared_here):
            if ev in external:
                continue
            if ev in gate_produced:
                continue
            checked += 1
            if ev in own_produced:
                continue
            central_file = CENTRAL_PRODUCERS.get(ev)
            if central_file:
                central_src = core_sources.get(Path(central_file).name, "")
                if ev in _appended_event_types(central_src):
                    continue
                missing.append(f"{fid}: {ev} (中央生产者 {central_file} 未写出)")
                continue
            # 共享运行时兜底：任一 core/*.py 以字面量写出过即算生产者。
            if any(ev in _appended_event_types(src) for src in core_sources.values()):
                continue
            missing.append(f"{fid}: {ev} (JSON 声明但无运行时生产者)")
        extra = sorted(own_produced - declared_here - {"station.passed"})
        undeclared_writes.extend(f"{fid}: {ev}" for ev in extra)
    passed = not missing
    details.append(f"核查声明事件={checked}，缺失生产者={len(missing)}")
    details.extend(f"  缺失: {m}" for m in missing)
    details.append(f"未声明写出（仅警告、不判 FAIL）={len(undeclared_writes)}")
    details.extend(f"  未声明写出: {w}" for w in undeclared_writes)
    return {"id": "b_producers", "name": "b. 事件生产者与声明一致", "passed": passed,
            "checked": checked, "missing": missing,
            "undeclared_writes": undeclared_writes, "details": details}


def _check_c_projections(root: Path, flows: dict[str, dict],
                         adjudication_path: Path | None) -> dict:
    handled = _projection_handled_event_types(root / "core" / "projections.py")
    referenced = _json_referenced_event_types(flows, root)
    allowlist, adj_missing = _adjudication_allowlist(adjudication_path)
    written: dict[str, list[str]] = {}
    for pyfile in sorted(list((root / "flows").glob("*.py")) + list((root / "core").glob("*.py"))):
        if pyfile.name == "__init__.py":
            continue
        for ev in _appended_event_types(pyfile.read_text(encoding="utf-8")):
            written.setdefault(ev, []).append(pyfile.name)
    uncovered: list[str] = []
    for ev in sorted(written):
        if ev in handled or ev in referenced or ev in allowlist:
            continue
        uncovered.append(f"{ev} (写出于 {', '.join(written[ev])})")
    passed = not uncovered
    details = [
        f"代码写出事件类型={len(written)}，投影有处理器={len(handled & set(written))}，"
        f"JSON 引用覆盖={len((referenced - handled) & set(written))}，"
        f"adjudication 留痕覆盖={len((allowlist - handled - referenced) & set(written))}，"
        f"无覆盖={len(uncovered)}",
        f"adjudication 文件缺失={adj_missing}（缺失时用空清单顶着；文件到位后需重跑复核）",
    ]
    details.extend(f"  无覆盖: {u}" for u in uncovered)
    return {"id": "c_projections", "name": "c. 投影处理器存在", "passed": passed,
            "written_count": len(written), "uncovered": uncovered,
            "adjudication_missing": adj_missing, "details": details}


def _check_d_ops(root: Path) -> tuple[dict, dict[str, list[str]]]:
    coverage, parsers = _ops_flow_coverage(root)
    zero = sorted(fid for fid, cmds in coverage.items() if not cmds)
    passed = not zero
    details = [f"ops 子命令={len(parsers)}，有覆盖的流={len(coverage) - len(zero)}/{len(coverage)}"]
    for fid in sorted(coverage):
        details.append(f"  {fid}: {', '.join(coverage[fid]) if coverage[fid] else '0 覆盖'}")
    details.extend(f"  0 覆盖流: {fid}" for fid in zero)
    return {"id": "d_ops", "name": "d. ops 覆盖（每流至少 1 个子命令）", "passed": passed,
            "zero_coverage_flows": zero, "coverage": coverage, "details": details}, coverage


def _check_e_cron(root: Path, ops_coverage: dict[str, list[str]]) -> dict:
    sched = _load_json(root / "config" / "schedules.json")
    pending: list[str] = []
    covered = 0
    manual = 0
    active_total = 0
    for item in sched.get("schedules", []):
        if item.get("status") != "active":
            continue
        active_total += 1
        owner = str(item.get("owner_flow", ""))
        is_manual = any(bool(item.get(k)) for k in ("manual", "manual_only", "no_ops", "manual_task"))
        note = str(item.get("note", ""))
        if not is_manual and ("手动" in note or "manual" in note.lower()):
            is_manual = True
        if ops_coverage.get(owner):
            covered += 1
        elif is_manual:
            manual += 1
        else:
            pending.append(f"{item.get('id')} (owner_flow={owner}，无 ops 命令、无手动标记)")
    passed = not pending
    details = [f"active 任务={active_total}，ops 覆盖={covered}，手动标记={manual}，待补标记={len(pending)}"]
    details.extend(f"  待补标记: {p}" for p in pending)
    return {"id": "e_cron", "name": "e. cron 覆盖（owner_flow 有 ops 或手动标记）", "passed": passed,
            "pending": pending, "details": details}


def _check_f_station_count(root: Path, flows: dict[str, dict]) -> dict:
    registry = _load_json(root / "config" / "flows" / "registry.json")
    expected = int(registry.get("expected_total_stations", 69))
    total = sum(len(data.get("stations", [])) for data in flows.values())
    passed = total == expected
    details = [f"总站数={total}，要求={expected}"]
    for fid in sorted(flows):
        details.append(f"  {fid}: {len(flows[fid].get('stations', []))} 站")
    return {"id": "f_station_count", "name": "f. 站数仍为 69", "passed": passed,
            "total": total, "expected": expected, "details": details}


def run_checks(root: Path | None = None,
               adjudication_path: Path | None = None) -> tuple[bool, list[dict], dict]:
    """跑全部接线检查。返回 (是否全 PASS, 各检查明细, 汇总)。"""
    r = Path(root) if root is not None else PACKAGE_ROOT
    flows = _load_flows_json(r)
    checks: list[dict] = []
    checks.append(_check_a_methods(r, flows))
    checks.append(_check_b_producers(r, flows))
    checks.append(_check_c_projections(r, flows, adjudication_path))
    d_check, ops_coverage = _check_d_ops(r)
    checks.append(d_check)
    checks.append(_check_e_cron(r, ops_coverage))
    checks.append(_check_f_station_count(r, flows))
    passed = all(c["passed"] for c in checks)
    summary = {
        "passed": passed,
        "root": str(r),
        "checks": {c["id"]: c["passed"] for c in checks},
        "fail_count": sum(1 for c in checks if not c["passed"]),
        "total_checks": len(checks),
    }
    return passed, checks, summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Code-vs-JSON wiring check (see module docstring for scope)")
    parser.add_argument("--root", type=Path, default=PACKAGE_ROOT)
    parser.add_argument("--adjudication", type=Path, default=None,
                        help="孤儿事件 adjudication 文件路径（默认用 goal-8 的文件）")
    parser.add_argument("--json", action="store_true", help="Output JSON report")
    args = parser.parse_args(argv)

    passed, checks, summary = run_checks(args.root, args.adjudication)

    if args.json:
        print(json.dumps({"summary": summary, "checks": checks}, ensure_ascii=False, indent=2))
        return 0 if passed else 1

    print("=== check_wiring.py (代码 vs JSON 接线检查；与 check_flow_graph.py 分工见脚本头) ===")
    for c in checks:
        print(f"  [{'PASS' if c['passed'] else 'FAIL'}] {c['name']}")
        for line in c["details"]:
            print(f"      {line}")
    print(f"\nRESULT: {'PASS' if passed else 'FAIL'} ({summary['total_checks'] - summary['fail_count']}/{summary['total_checks']} 项通过)")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
