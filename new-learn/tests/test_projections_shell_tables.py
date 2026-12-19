"""Projection handlers for the three former shell tables + the two zero-row tables.

Covers (write event -> rebuild_all -> assert table rows/fields):
- proj_owes            <- owe.recorded / owe.cleared（2026-12-18 销账：cleared 删行）
- proj_rest_days       <- session.opened / session.closed_audit with rest flag
- proj_checklists      <- kp.checklist_pulled / kp.checklist_deferred
- proj_calibration / proj_capability_attempts: handlers already exist; these
  tests prove the handlers work, so 0 rows in staging data means "no source
  events yet", not "missing handler".
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.events import EventStore
from core.projections import rebuild_all


def _ro(db: Path) -> sqlite3.Connection:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    return con


class TestShellProjectionTables(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_shell_proj_"))
        self.events_db = self.tmp / "events.db"
        self.proj_db = self.tmp / "projections.db"
        self.store = EventStore(self.events_db)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _append(self, event_id: str, event_type: str, payload: dict, **kw) -> None:
        self.store.append(
            event_id=event_id,
            flow_id=kw.get("flow_id", "session"),
            entity_id=kw.get("entity_id", "test_entity"),
            card_id=kw.get("card_id", "card_test"),
            event_type=event_type,
            actor=kw.get("actor", "ben"),
            evidence_kind=kw.get("evidence_kind", "verified"),
            ts=kw.get("ts", "2026-12-10T07:00:00+08:00"),
            synthetic=kw.get("synthetic", False),
            payload=payload,
        )

    def _rebuild(self) -> dict[str, int]:
        return rebuild_all(self.events_db, self.proj_db)

    # --- proj_owes <- owe.recorded ---
    def test_owe_recorded_projects_one_row_with_fields(self) -> None:
        self._append(
            "evt_owe_1",
            "owe.recorded",
            {
                "owe_key": "2026-12-09:activity_no_session_or_metric",
                "day": "2026-12-09",
                "check_name": "activity_no_session_or_metric",
                "reason": "source_unavailable",
                "note": "test note",
                # 2026-12-14 ⑦修法：新 owe 带词单。
                "words": ["exercise", "immediately"],
                "expires_at": "2026-12-11T22:03:03+08:00",
            },
            entity_id="owe:2026-12-09:activity_no_session_or_metric",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_owes"], 1)
        con = _ro(self.proj_db)
        try:
            row = con.execute("SELECT * FROM proj_owes").fetchone()
            self.assertEqual(row["owe_key"], "2026-12-09:activity_no_session_or_metric")
            self.assertEqual(row["day"], "2026-12-09")
            self.assertEqual(row["check_name"], "activity_no_session_or_metric")
            self.assertEqual(row["reason"], "source_unavailable")
            self.assertEqual(row["note"], "test note")
            self.assertEqual(row["expires_at"], "2026-12-11T22:03:03+08:00")
            self.assertEqual(row["substep"], "")  # no event field; default ''
            self.assertEqual(json.loads(row["words_json"]), ["exercise", "immediately"])
        finally:
            con.close()

    def test_owe_re_record_upserts_same_key(self) -> None:
        base = {
            "owe_key": "2026-12-09:gap_x",
            "day": "2026-12-09",
            "check_name": "gap_x",
            "reason": "ben_deferred",
            "note": "",
            "expires_at": "2026-12-11T07:00:00+08:00",
        }
        self._append("evt_owe_a", "owe.recorded", dict(base))
        self._append("evt_owe_b", "owe.recorded", dict(base, note="updated"))
        counts = self._rebuild()
        self.assertEqual(counts["proj_owes"], 1)
        con = _ro(self.proj_db)
        try:
            self.assertEqual(con.execute("SELECT note FROM proj_owes").fetchone()["note"], "updated")
            # 2026-12-14 ⑦修法：旧 owe 无词单字段，重放后 words_json 为空单，不炸。
            self.assertEqual(con.execute("SELECT words_json FROM proj_owes").fetchone()["words_json"], "[]")
        finally:
            con.close()

    def test_owe_with_words_round_trips_through_flow_and_projection(self) -> None:
        # 2026-12-14 ⑦修法（流层）：l5_record_owe(words=[...]) 落的事件 payload
        # 带词单，重放后投影 words_json 一致；day 字段即天，expires_at 仍为 +48h。
        from datetime import datetime

        from core.clock import TZ_SHANGHAI
        from flows.session_flow import SessionFlow

        sf = SessionFlow(self.store)
        rec = sf.l5_record_owe(
            day="2026-12-14", check_name="vocab_relearn_pending", reason="ben_deferred",
            note="test", words=["fill", "meet"],
            now=datetime(2026, 12, 14, 20, 0, tzinfo=TZ_SHANGHAI),
        )
        self.assertEqual(rec.payload["words"], ["fill", "meet"])
        self.assertEqual(rec.payload["day"], "2026-12-14")
        counts = self._rebuild()
        self.assertEqual(counts["proj_owes"], 1)
        con = _ro(self.proj_db)
        try:
            row = con.execute("SELECT * FROM proj_owes").fetchone()
            self.assertEqual(json.loads(row["words_json"]), ["fill", "meet"])
        finally:
            con.close()

    def test_synthetic_owe_never_lands_in_proj_owes(self) -> None:
        self._append(
            "evt_owe_syn",
            "owe.recorded",
            {
                "owe_key": "2026-12-09:gap_syn",
                "day": "2026-12-09",
                "check_name": "gap_syn",
                "reason": "ben_deferred",
                "note": "",
                "expires_at": "2026-12-11T07:00:00+08:00",
            },
            synthetic=True,
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_owes"], 0)
        self.assertEqual(counts["proj_synthetic_probes"], 1)

    # --- proj_owes <- owe.cleared（2026-12-18 销账新增）---
    def test_owe_cleared_deletes_row_but_keeps_both_events(self) -> None:
        base = {
            "owe_key": "2026-12-09:gap_clear",
            "day": "2026-12-09",
            "check_name": "gap_clear",
            "reason": "ben_deferred",
            "note": "",
            "expires_at": "2026-12-11T07:00:00+08:00",
        }
        self._append("evt_owe_c1", "owe.recorded", dict(base))
        self.assertEqual(self._rebuild()["proj_owes"], 1)
        self._append(
            "evt_owe_c2", "owe.cleared",
            {"owe_key": "2026-12-09:gap_clear", "day": "2026-12-09",
             "check_name": "gap_clear", "reason": "ben_decision"},
        )
        self.assertEqual(self._rebuild()["proj_owes"], 0)
        # 事件日志里两条都保留，可审计。
        types = [e.event_type for e in self.store.iter_events(include_synthetic=False, upcast=False)]
        self.assertEqual(types, ["owe.recorded", "owe.cleared"])

    def test_owe_re_record_after_clear_revives_row(self) -> None:
        base = {
            "owe_key": "2026-12-09:gap_re",
            "day": "2026-12-09",
            "check_name": "gap_re",
            "reason": "ben_deferred",
            "note": "",
            "expires_at": "2026-12-11T07:00:00+08:00",
        }
        self._append("evt_owe_r1", "owe.recorded", dict(base))
        self._append(
            "evt_owe_r2", "owe.cleared",
            {"owe_key": "2026-12-09:gap_re", "day": "2026-12-09",
             "check_name": "gap_re", "reason": "completed"},
        )
        self._append("evt_owe_r3", "owe.recorded", dict(base, note="re-recorded"))
        self.assertEqual(self._rebuild()["proj_owes"], 1)
        con = _ro(self.proj_db)
        try:
            self.assertEqual(con.execute("SELECT note FROM proj_owes").fetchone()["note"], "re-recorded")
        finally:
            con.close()

    def test_owe_cleared_without_record_deletes_nothing(self) -> None:
        self._append(
            "evt_owe_n1", "owe.cleared",
            {"owe_key": "2026-12-09:gap_none", "day": "2026-12-09",
             "check_name": "gap_none", "reason": "ben_decision"},
        )
        self.assertEqual(self._rebuild()["proj_owes"], 0)

    # --- proj_rest_days <- session rest signals ---
    def test_session_opened_rest_marks_rest_day(self) -> None:
        self._append(
            "evt_open_rest",
            "session.opened",
            {"session_id": "s_rest", "day": "2026-12-10", "session_type": "evening", "rest_or_power_save": "rest"},
            entity_id="s_rest",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_rest_days"], 1)
        con = _ro(self.proj_db)
        try:
            row = con.execute("SELECT * FROM proj_rest_days").fetchone()
            self.assertEqual(row["day"], "2026-12-10")
            self.assertIn("rest", row["note"])
        finally:
            con.close()

    def test_session_opened_without_rest_marks_nothing(self) -> None:
        self._append(
            "evt_open_normal",
            "session.opened",
            {"session_id": "s_normal", "day": "2026-12-10", "session_type": "evening"},
            entity_id="s_normal",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_rest_days"], 0)

    def test_session_closed_audit_rest_marks_rest_day(self) -> None:
        self._append(
            "evt_close_rest",
            "session.closed_audit",
            {"session_id": "s_rest2", "day": "2026-12-11", "rest_or_power_save": True, "gaps": []},
            entity_id="s_rest2",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_rest_days"], 1)
        con = _ro(self.proj_db)
        try:
            self.assertEqual(con.execute("SELECT day FROM proj_rest_days").fetchone()["day"], "2026-12-11")
        finally:
            con.close()

    def test_session_closed_audit_without_rest_marks_nothing(self) -> None:
        self._append(
            "evt_close_normal",
            "session.closed_audit",
            {"session_id": "s_n", "day": "2026-12-10", "gaps": []},
            entity_id="s_n",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_rest_days"], 0)

    # --- proj_checklists <- kp.checklist_pulled / kp.checklist_deferred ---
    def test_checklist_pulled_projects_row_keyed_by_kp(self) -> None:
        self._append(
            "evt_kp_up",
            "kp.upserted",
            {
                "kp_id": "kp_lim",
                "title": "极限",
                "subject": "math",
                "status": "练习中",
                "created_at": "2026-12-10T07:00:00+08:00",
                "updated_at": "2026-12-10T07:00:00+08:00",
            },
            flow_id="kp",
            entity_id="kp_lim",
        )
        self._append(
            "evt_pull",
            "kp.checklist_pulled",
            {"kp_id": "kp_lim", "items": ["0/0型", "∞/∞型"], "source": "ledger"},
            flow_id="kp",
            entity_id="kp_lim",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_checklists"], 1)
        con = _ro(self.proj_db)
        try:
            row = con.execute("SELECT * FROM proj_checklists").fetchone()
            self.assertEqual(row["filename"], "kp_lim")  # row key = kp_id (see projections.py note)
            self.assertEqual(row["subject"], "math")
            self.assertEqual(json.loads(row["kps_json"]), ["kp_lim"])
            self.assertEqual(row["total"], 2)
            self.assertEqual(row["unchecked"], 2)
            self.assertEqual(row["defer_count"], 0)
        finally:
            con.close()

    def test_checklist_deferred_updates_row(self) -> None:
        self._append(
            "evt_pull2",
            "kp.checklist_pulled",
            {"kp_id": "kp_int", "items": ["a", "b", "c"], "source": "ledger"},
            flow_id="kp",
            entity_id="kp_int",
        )
        self._append(
            "evt_defer",
            "kp.checklist_deferred",
            {
                "kp_id": "kp_int",
                "unchecked_count": 1,
                "defer_until": "2026-12-20",
                "defer_count": 1,
                "defer_choice": None,
            },
            flow_id="kp",
            entity_id="kp_int",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_checklists"], 1)
        con = _ro(self.proj_db)
        try:
            row = con.execute("SELECT * FROM proj_checklists").fetchone()
            self.assertEqual(row["total"], 3)
            self.assertEqual(row["unchecked"], 1)
            self.assertEqual(row["defer_until"], "2026-12-20")
            self.assertEqual(row["defer_count"], 1)
        finally:
            con.close()

    def test_checklist_deferred_without_pull_inserts_stub(self) -> None:
        self._append(
            "evt_defer_only",
            "kp.checklist_deferred",
            {
                "kp_id": "kp_orphan",
                "unchecked_count": 2,
                "defer_until": "2026-12-15",
                "defer_count": 1,
                "defer_choice": None,
            },
            flow_id="kp",
            entity_id="kp_orphan",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_checklists"], 1)
        con = _ro(self.proj_db)
        try:
            row = con.execute("SELECT * FROM proj_checklists").fetchone()
            self.assertEqual(row["filename"], "kp_orphan")
            self.assertEqual(row["total"], 2)
            self.assertEqual(row["unchecked"], 2)
        finally:
            con.close()

    # --- proj_calibration / proj_capability_attempts: handlers exist ---
    def test_calibration_handler_projects_when_event_exists(self) -> None:
        self._append(
            "evt_cal",
            "calibration.delta_recorded",
            {"predicted_score": 80.0, "actual_score": 76.0, "calibration_delta": 4.0},
            entity_id="kp_lim",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_calibration"], 1)

    def test_capability_attempt_handler_projects_when_event_exists(self) -> None:
        self._append(
            "evt_cap",
            "capability.attempted",
            {"capability_id": "cap_x", "outcome": "passed", "reason": ""},
            flow_id="syschange",
            entity_id="chg_1",
        )
        counts = self._rebuild()
        self.assertEqual(counts["proj_capability_attempts"], 1)


if __name__ == "__main__":
    unittest.main()
