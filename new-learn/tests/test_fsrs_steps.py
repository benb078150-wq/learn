"""Steps-off configuration tests (decision 2026-12-10, Ben delegated).

The old system ran `Scheduler(learning_steps=(), relearning_steps=())` and
Ben's 2026-12-06 ruling kept it that way; the rebuild silently dropped the
explicit configuration and ran the library default (1m/10m learning,
10m relearning). These tests pin the restored configuration:

- new cards graduate straight to Review on first grading (no Learning steps);
- a Review card rated Again never enters Relearning state;
- S/D values are identical to the steps-on run -- only state/step/due change;
- R(5, 10) is unchanged (retrievability does not depend on steps).

Same-day consolidation is handled by the process (2026-12-08 same-day
relearn list), not by the scheduler. Revisit at personal fitting with
review_log data, as the Dec 6 ruling promised.
"""
import json
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from core.fsrs_adapter import (
    _make_scheduler,
    new_card_json,
    retrievability,
    review_card,
)

SH = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 10, 8, 0, tzinfo=SH)


class TestStepsOff(unittest.TestCase):
    def test_scheduler_steps_empty(self):
        sched = _make_scheduler()
        self.assertEqual(sched.learning_steps, ())
        self.assertEqual(sched.relearning_steps, ())

    def test_new_card_good_graduates_to_review(self):
        out, due_ymd = review_card(new_card_json(NOW), 3, now=NOW)
        card = json.loads(out)
        self.assertEqual(card["state"], 2)  # Review, not Learning
        self.assertIn(card["step"], (0, None))
        self.assertAlmostEqual(card["stability"], 2.3065, places=4)
        self.assertEqual(due_ymd, "2026-12-12")  # +2 days, skips tomorrow

    def test_new_card_again_hard_due_next_day(self):
        for rating, stability in ((1, 0.2120), (2, 1.2931)):
            out, due_ymd = review_card(new_card_json(NOW), rating, now=NOW)
            card = json.loads(out)
            self.assertEqual(card["state"], 2)
            self.assertAlmostEqual(card["stability"], stability, places=4)
            self.assertEqual(due_ymd, "2026-12-11")

    def test_review_again_never_enters_relearning(self):
        base = {
            "card_id": 1794959050358,
            "state": 2,
            "step": None,
            "stability": 10.0,
            "difficulty": 5.0,
            "due": (NOW - timedelta(days=10)).isoformat(),
            "last_review": (NOW - timedelta(days=10)).isoformat(),
        }
        out, due_ymd = review_card(json.dumps(base), 1, now=NOW)
        card = json.loads(out)
        self.assertEqual(card["state"], 2)  # stays Review, never Relearning
        self.assertIn(card["step"], (0, None))
        self.assertAlmostEqual(card["stability"], 1.3920, places=4)
        self.assertEqual(due_ymd, "2026-12-11")

    def test_retrievability_unchanged(self):
        card = {
            "card_id": 1,
            "stability": 10.0,
            "last_review": (NOW - timedelta(days=5)).isoformat(),
        }
        self.assertEqual(retrievability(json.dumps(card), NOW), 0.940344)


if __name__ == "__main__":
    unittest.main()
