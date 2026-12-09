#!/usr/bin/env python3
"""Contract Extraction static analyzer (Step 0 & syschange.X1 — Blueprint v1.3 Section 6.2 & 7.4).

Scans Python scripts via AST + regex to extract all implicit contracts:
- `subprocess` / `os.system` child-process calls
- `importlib` / `__import__` dynamic loads
- `os.environ` / `os.getenv` environment variables
- SQLite table names referenced in SQL strings
- Hardcoded filesystem paths & external data files
- Outputs the Blueprint v1.3 Step 0 destroy list (duplicate parsers, dashboard_live.json, 76 legacy gates)
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

SQL_TABLE_RE = re.compile(
    r"\b(?:FROM|INTO|UPDATE|CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?)\s+[\"`]?([a-zA-Z_][a-zA-Z0-9_]*)[\"`]?",
    re.IGNORECASE,
)
SQL_KEYWORDS = frozenset({
    "select", "where", "set", "values", "and", "or", "not", "null", "text", "integer",
    "real", "primary", "key", "sqlite_master", "index", "on", "as", "join", "left", "if",
})
PATH_HINT_RE = re.compile(r"(?:~/workspace/[^\s\"']+|data/[a-zA-Z0-9_./-]+|\b[a-zA-Z0-9_-]+\.(?:db|json|csv|md|jsonl)\b)")
ENV_RE = re.compile(r"os\.(?:environ(?:\.get)?|getenv)\s*[\[(]\s*[\"']([A-Z0-9_]+)[\"']")

LEGACY_DESTROY_LIST = [
    {"artifact": "dashboard_live.json", "reason": "每小时只写不读的冗余输出，新系统由 projections.db 实时构造"},
    {"artifact": "duplicate_markdown_parsers", "reason": "同一格式两份解析器并存，新系统彻底消灭正则抠中文，统一读事件投影"},
    {"artifact": "learn-system/scripts/regression_gates.py (76道旧回归门)", "reason": "随旧系统退役，不作验收线、不逐道映射、不复刻"},
    {"artifact": "zero_reference_orphan_files", "reason": "全系统盘点查实的零引用孤儿文件与23组散件状态文件，收敛进 events.db + config/"},
]


def scan_python_file(path: Path) -> dict:
    src = path.read_text(encoding="utf-8", errors="replace")
    subproc_calls: list[str] = []
    dynamic_imports: list[str] = []
    imports: set[str] = set()
    sql_tables: set[str] = set()
    env_vars: set[str] = set(ENV_RE.findall(src))
    file_refs: set[str] = set(PATH_HINT_RE.findall(src))

    try:
        tree = ast.parse(src, filename=str(path))
    except SyntaxError as exc:
        return {"file": path.name, "syntax_error": str(exc)}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module)
        elif isinstance(node, ast.Call):
            fn_name = ""
            if isinstance(node.func, ast.Attribute):
                val_id = node.func.value.id if isinstance(node.func.value, ast.Name) else ""
                fn_name = f"{val_id}.{node.func.attr}" if val_id else node.func.attr
            elif isinstance(node.func, ast.Name):
                fn_name = node.func.id

            if fn_name in ("subprocess.run", "subprocess.Popen", "subprocess.check_output", "subprocess.check_call", "os.system"):
                snippet = ast.unparse(node)[:140] if hasattr(ast, "unparse") else fn_name
                subproc_calls.append(f"L{getattr(node, 'lineno', 0)}: {snippet}")
            if fn_name in ("importlib.import_module", "importlib.util.spec_from_file_location", "__import__"):
                snippet = ast.unparse(node)[:140] if hasattr(ast, "unparse") else fn_name
                dynamic_imports.append(f"L{getattr(node, 'lineno', 0)}: {snippet}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if any(kw in val.upper() for kw in ("SELECT ", "INSERT ", "UPDATE ", "DELETE ", "CREATE TABLE")):
                for m in SQL_TABLE_RE.findall(val):
                    if m.lower() not in SQL_KEYWORDS:
                        sql_tables.add(m)

    return {
        "file": path.name,
        "path": str(path),
        "imports": sorted(imports),
        "subprocess_calls": subproc_calls,
        "dynamic_imports": dynamic_imports,
        "env_vars": sorted(env_vars),
        "sql_tables": sorted(sql_tables),
        "file_refs": sorted(file_refs),
    }


def extract_contracts(target_dir: Path, *, include_legacy_destroy_list: bool = True) -> dict:
    py_files = sorted(p for p in target_dir.rglob("*.py") if "__pycache__" not in p.parts)
    contracts = [scan_python_file(p) for p in py_files]
    all_subproc = sum(len(c.get("subprocess_calls", [])) for c in contracts)
    all_dyn = sum(len(c.get("dynamic_imports", [])) for c in contracts)
    all_envs = sorted({e for c in contracts for e in c.get("env_vars", [])})
    all_tables = sorted({t for c in contracts for t in c.get("sql_tables", [])})
    report = {
        "scanned_dir": str(target_dir.resolve()),
        "python_files_scanned": len(contracts),
        "total_subprocess_calls": all_subproc,
        "total_dynamic_imports": all_dyn,
        "unique_env_vars": all_envs,
        "unique_sql_tables": all_tables,
        "contracts": contracts,
    }
    if include_legacy_destroy_list:
        report["legacy_destroy_list"] = LEGACY_DESTROY_LIST
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract implicit contracts from Python scripts")
    parser.add_argument("--target-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)

    if not args.target_dir.exists():
        print(f"目标目录不存在: {args.target_dir}", file=sys.stderr)
        return 1
    report = extract_contracts(args.target_dir)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
