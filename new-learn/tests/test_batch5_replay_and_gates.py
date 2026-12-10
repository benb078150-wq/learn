"""Batch 5 tests: virtual-clock replay, 8 chaos faults, 8 mandatory gates & E2E live-data rehearsal."""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from scripts.e2e_live_rehearsal import run_rehearsal
from scripts.simulate_replay import run_simulation
from scripts.verify_mandatory_gates import run_all_mandatory_gates


class TestBatch5ReplayAndGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_b5_"))
        os.environ["STUDY_ENV"] = "sandbox"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_virtual_clock_simulation_and_8_chaos_faults(self) -> None:
        res = run_simulation(work_dir=self.tmp / "sim", seed=20261209)
        self.assertTrue(res["passed"], f"Simulation failed: {res}")
        self.assertTrue(res["power_save_reached"])
        self.assertTrue(res["degrade_3d_no_ben_triggered"])
        self.assertEqual(len(res["fault_injections"]), 8)
        self.assertTrue(all(res["fault_injections"].values()))
        self.assertTrue(res["kp_level_threshold_rejected"])
        self.assertEqual(res["synthetic_isolation_violations"], [])

    def test_all_9_mandatory_launch_gates(self) -> None:
        # 脚本已是 9 门（Gate 9 接线检查后加），旧名“8 门”与断言 8 均已过期。
        res = run_all_mandatory_gates()
        self.assertEqual(res["mandatory_gates_count"], 9)
        self.assertTrue(res["all_passed"], f"Mandatory gates failed: {res}")

    def test_e2e_live_rehearsal_legacy_vs_new_parity(self) -> None:
        l_db = self.tmp / "learning.db"
        v_db = self.tmp / "vocab.db"
        ef_csv = self.tmp / "exam_freq_original.csv"
        ef_csv.write_text("word,years_covered,total_count,years\nuntil,6,18,2021;2022;2023;2024;2025;2026\nculture,2,4,2023;2025\n", encoding="utf-8")

        lc = sqlite3.connect(l_db)
        lc.executescript(
            """
            CREATE TABLE knowledge_points (kp_id TEXT PRIMARY KEY, title TEXT, subject TEXT, description TEXT, status TEXT, evidence TEXT, created_at TEXT, updated_at TEXT);
            CREATE TABLE reviews (kp_id TEXT PRIMARY KEY, next_due_at TEXT, streak_ok INTEGER, streak_fail INTEGER, last_result TEXT, last_reviewed_at TEXT, fsrs_card TEXT);
            CREATE TABLE review_events (id INTEGER PRIMARY KEY, kp_id TEXT, rating INTEGER, result TEXT, hint_level INTEGER, created_at TEXT);
            CREATE TABLE attempts (event_id TEXT PRIMARY KEY, kp_id TEXT, question TEXT, answer TEXT, result TEXT, hint_level INTEGER, created_at TEXT, method TEXT, method_ok INTEGER, verdict TEXT);
            CREATE TABLE mistakes (event_id TEXT PRIMARY KEY, kp_id TEXT, category TEXT, cause TEXT, correction TEXT, created_at TEXT);
            CREATE TABLE stuck_points (id TEXT PRIMARY KEY, kp_id TEXT, subject TEXT, title TEXT, detail TEXT, status TEXT, created_at TEXT, closed_at TEXT, recheck_at TEXT);
            CREATE TABLE sessions (id TEXT PRIMARY KEY, subject TEXT, summary TEXT, created_at TEXT);
            CREATE TABLE metrics (id INTEGER PRIMARY KEY, name TEXT, value REAL, note TEXT, day TEXT, created_at TEXT);
            CREATE TABLE archive_log (id INTEGER PRIMARY KEY, kp_id TEXT, prev_status TEXT, action TEXT, created_at TEXT);
            CREATE TABLE grid_timings (event_id TEXT PRIMARY KEY, day TEXT, grid TEXT, started_at TEXT, ended_at TEXT, minutes REAL, created_at TEXT);
            INSERT INTO knowledge_points VALUES ('kp_1', '极限求法', 'math', '', '练习中', '', '2026-12-01', '2026-12-08');
            INSERT INTO reviews VALUES ('kp_1', '2026-12-09', 1, 0, 'right', '2026-12-08', '{"stability": 2.0, "last_review": "2026-12-08T20:00:00+08:00"}');
            INSERT INTO stuck_points VALUES ('stk_1', 'kp_1', 'math', '洛必达前提', '', 'rechecking', '2026-12-07', NULL, '2026-12-09');
            """
        )
        lc.commit()
        lc.close()

        vc = sqlite3.connect(v_db)
        vc.executescript(
            """
            CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, fsrs_card TEXT, introduced INTEGER, due TEXT, example TEXT, hook TEXT, rev_card TEXT, rev_introduced INTEGER, rev_due TEXT, tier INTEGER);
            CREATE TABLE review_log (id INTEGER PRIMARY KEY, card_id INTEGER, word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, review_duration INTEGER);
            CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT);
            INSERT INTO words VALUES ('until', '/ənˈtɪl/', '直到', '{}', 1, '2026-12-09', '', '', '{}', 0, NULL, 1);
            INSERT INTO words VALUES ('culture', '/ˈkʌltʃə/', '文化', '{}', 1, '2026-12-09', '', '', '{}', 0, NULL, 2);
            INSERT INTO words VALUES ('deal', '/diːl/', '处理', '{}', 1, '2026-12-09', '', '', '{}', 0, NULL, 1);
            INSERT INTO review_log VALUES (1, 1, 'until', 'fwd', 1765000000000, 1, 1, NULL);
            INSERT INTO review_log VALUES (2, 1, 'until', 'fwd', 1765000100000, 1, 1, NULL);
            INSERT INTO review_log VALUES (3, 1, 'until', 'fwd', 1765000200000, 1, 1, NULL);
            -- Mid-session same-day rating=1 on 2026-12-09 20:06 +08:00 (1796817960000 ms) pending relearn & enrich
            INSERT INTO review_log VALUES (4, 3, 'deal', 'fwd', 1796817960000, 1, 1, NULL);
            """
        )
        vc.commit()
        vc.close()

        out_dir = self.tmp / "rehearsal_out"
        rep = run_rehearsal(
            learning_db=l_db,
            vocab_db=v_db,
            out_dir=out_dir,
            exam_freq_csv=ef_csv,
            day="2026-12-09",
        )
        self.assertTrue(rep["passed"], f"Rehearsal failed: {rep}")
        self.assertIn("deal", rep["e2e_session"]["sandbox_relearned_words"])
        self.assertIn("deal", rep["e2e_session"]["sandbox_enriched_words"])
        self.assertTrue(all(rep["same_day_parity"].values()))
        self.assertTrue((out_dir / "rehearsal_report.md").exists())
        self.assertTrue((out_dir / "rehearsal_report.json").exists())


if __name__ == "__main__":
    unittest.main()
