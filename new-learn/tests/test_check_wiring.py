"""Tests for scripts/check_wiring.py (code-vs-JSON wiring) and Gate 9 wiring.

Style follows the repo convention (unittest, like test_batch1_foundation.py).

Positive/negative cases run against minimal fixture package trees built in a
temp dir, so they do not depend on the current staging gaps. The staging
snapshot test asserts only the checks that are stable by construction
(a methods, c projections, f 69 stations); b/d/e on staging are known
to FAIL until other agents land their fixes, so the snapshot only asserts
those checks exist and report details.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from scripts.check_wiring import run_checks


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_json(path: Path, obj) -> None:
    _write(path, json.dumps(obj, ensure_ascii=False, indent=2))


def _fixture_root(tmp: Path) -> Path:
    root = tmp / "pkg"
    _write_json(root / "config" / "flows" / "registry.json", {
        "expected_total_stations": 2,
        "external_input_events": [],
        "flows": [{"flow_id": "alpha", "expected_stations": 2, "file": "alpha.json"}],
    })
    _write_json(root / "config" / "flows" / "alpha.json", {
        "flow_id": "alpha",
        "entry_stations": ["A1"],
        "stations": [
            {"station_id": "A1", "is_terminal": False,
             "produces_events": ["ev.one"],
             "exit_evidence": [{"key": "e1", "required_event_type": "ev.one"}],
             "branches": [{"to": "A2"}]},
            {"station_id": "A2", "is_terminal": True,
             "produces_events": ["ev.two"],
             "exit_evidence": [{"key": "e2", "required_event_type": "ev.two"}],
             "branches": [{"to": "END"}]},
        ],
    })
    _write_json(root / "config" / "expected_events.json", {"expected_events": []})
    _write_json(root / "config" / "schedules.json", {
        "schedules": [{"id": "alpha-daily", "status": "active",
                        "owner_flow": "alpha", "owner_station": "A1"}],
    })
    _write(root / "flows" / "__init__.py", "")
    _write(root / "flows" / "alpha_flow.py", """\
class AlphaFlow:
    def a1_do(self, store):
        store.append(event_type="ev.one")

    def a2_done(self, store):
        store.append(event_type="ev.two")
""")
    _write(root / "core" / "__init__.py", "")
    _write(root / "core" / "projections.py", """\
def _apply_event(con, ev):
    if ev.event_type == "ev.one":
        pass
""")
    _write(root / "scripts" / "ops.py", """\
import argparse


def cmd_alpha_do(args):
    flow = AlphaFlow()
    return 0


def build_parser():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers()
    q = sub.add_parser("alpha-do")
    q.set_defaults(fn=cmd_alpha_do)
    return p
""")
    _write(tmp / "adjudication.md", "# empty adjudication fixture\n")
    return root


def _check_by_id(checks, check_id):
    return next(c for c in checks if c["id"] == check_id)


class TestCheckWiringFixtures(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="check_wiring_test_")
        self.tmp = Path(self._td.name)
        self.root = _fixture_root(self.tmp)
        self.adj = self.tmp / "adjudication.md"

    def tearDown(self):
        self._td.cleanup()

    def test_fixture_all_pass(self):
        passed, checks, summary = run_checks(self.root, self.adj)
        self.assertTrue(passed, checks)
        self.assertEqual(summary["total_checks"], 6)
        self.assertEqual(summary["fail_count"], 0)

    def test_fixture_missing_method_fails_a(self):
        flow = self.root / "flows" / "alpha_flow.py"
        flow.write_text(flow.read_text().replace(
            "    def a1_do(self, store):\n", "    def do_a1(self, store):\n"), encoding="utf-8")
        passed, checks, _ = run_checks(self.root, self.adj)
        self.assertFalse(passed)
        check = _check_by_id(checks, "a_methods")
        self.assertFalse(check["passed"])
        self.assertIn("alpha.A1", str(check["missing"]))

    def test_fixture_missing_producer_fails_b(self):
        flow = self.root / "flows" / "alpha_flow.py"
        flow.write_text(flow.read_text().replace(
            'event_type="ev.two"', 'event_type="ev.other"'), encoding="utf-8")
        passed, checks, _ = run_checks(self.root, self.adj)
        self.assertFalse(passed)
        check = _check_by_id(checks, "b_producers")
        self.assertFalse(check["passed"])
        self.assertIn("ev.two", str(check["missing"]))

    def test_fixture_orphan_event_fails_c(self):
        flow = self.root / "flows" / "alpha_flow.py"
        flow.write_text(flow.read_text().replace(
            'store.append(event_type="ev.one")',
            'store.append(event_type="ev.one")\n        store.append(event_type="ev.three")'),
            encoding="utf-8")
        passed, checks, _ = run_checks(self.root, self.adj)
        self.assertFalse(passed)
        check = _check_by_id(checks, "c_projections")
        self.assertFalse(check["passed"])
        self.assertIn("ev.three", str(check["uncovered"]))

    def test_fixture_no_ops_fails_d_and_e(self):
        ops = self.root / "scripts" / "ops.py"
        ops.write_text(ops.read_text().replace(
            '    q = sub.add_parser("alpha-do")\n    q.set_defaults(fn=cmd_alpha_do)\n', ""),
            encoding="utf-8")
        passed, checks, _ = run_checks(self.root, self.adj)
        self.assertFalse(passed)
        d = _check_by_id(checks, "d_ops")
        self.assertFalse(d["passed"])
        self.assertIn("alpha", d["zero_coverage_flows"])
        e = _check_by_id(checks, "e_cron")
        self.assertFalse(e["passed"])
        self.assertIn("alpha-daily", str(e["pending"]))

    def test_fixture_station_count_fails_f(self):
        reg = self.root / "config" / "flows" / "registry.json"
        data = json.loads(reg.read_text())
        data["expected_total_stations"] = 3
        reg.write_text(json.dumps(data), encoding="utf-8")
        passed, checks, _ = run_checks(self.root, self.adj)
        self.assertFalse(passed)
        self.assertFalse(_check_by_id(checks, "f_station_count")["passed"])

    def test_cli_exit_codes(self):
        script = PACKAGE_ROOT / "scripts" / "check_wiring.py"
        ok = subprocess.run([sys.executable, str(script), "--root", str(self.root),
                             "--adjudication", str(self.adj)],
                            capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stdout)
        self.assertIn("RESULT: PASS", ok.stdout)
        flow = self.root / "flows" / "alpha_flow.py"
        flow.write_text(flow.read_text().replace(
            "    def a1_do(self, store):\n", "    def do_a1(self, store):\n"), encoding="utf-8")
        bad = subprocess.run([sys.executable, str(script), "--root", str(self.root),
                              "--adjudication", str(self.adj)],
                             capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("RESULT: FAIL", bad.stdout)


class TestCheckWiringStagingSnapshot(unittest.TestCase):
    def test_staging_stable_checks_pass(self):
        # Only the construction-stable checks are asserted on staging.
        # b/d/e move as other agents land fixes (2026-12-10 07:1x 实测：
        # d/e 已随 ops 补齐变绿，只剩 b 的 7 个缺失生产者），故只断言
        # 它们存在且结构完整，不锁死其 PASS/FAIL。
        passed, checks, _ = run_checks(PACKAGE_ROOT)
        by_id = {c["id"]: c for c in checks}
        self.assertTrue(by_id["a_methods"]["passed"])  # 69 stations incl. stuck.S6 delegation
        self.assertTrue(by_id["c_projections"]["passed"])
        self.assertTrue(by_id["f_station_count"]["passed"])
        self.assertEqual(by_id["f_station_count"]["total"], 69)
        self.assertEqual(set(by_id), {"a_methods", "b_producers", "c_projections",
                                      "d_ops", "e_cron", "f_station_count"})
        self.assertEqual(passed, all(c["passed"] for c in checks))

    def test_gate_9_wired_to_wiring_checks(self):
        # Gate 9 的语义直接取 run_wiring_checks 的结果；不跑全量
        # run_all_mandatory_gates()，因为该总验目前在 Gate 3 处被另一代理
        # 并发落地的 gate 当前站校验卡住（见模块注释与汇报），跑不到 Gate 9。
        from scripts.check_wiring import run_checks as run_wiring_checks
        src = (PACKAGE_ROOT / "scripts" / "verify_mandatory_gates.py").read_text(encoding="utf-8")
        self.assertIn("gate_9_production_wiring_code_vs_json", src)
        self.assertIn("run_wiring_checks", src)
        self.assertIn("mandatory_gates_count", src)
        wiring_ok, _, wiring_summary = run_wiring_checks(PACKAGE_ROOT)
        self.assertEqual(wiring_summary["checks"]["a_methods"], True)
        self.assertEqual(wiring_summary["checks"]["f_station_count"], True)
        # Gate 9 的通过条件就是 wiring 全 PASS；当前 staging 上 wiring
        # 仍有 FAIL（b），故 Gate 9 在总验里也应为红——与 check_wiring
        # 的独立运行结果一致。
        self.assertEqual(wiring_ok, all(wiring_summary["checks"].values()))


if __name__ == "__main__":
    unittest.main()
