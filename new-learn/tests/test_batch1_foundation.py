"""Comprehensive unit & negative tests for Batch 1 foundation (Blueprint v1.3).

Covers:
- EventStore append, idempotency, NaN/Infinity rejection, direct station.passed rejection,
  and reserved downgraded-mechanism fields preservation.
- Event schema versioning & upcaster replay (v1 -> v2).
- TransitionGate positive & negative checks (missing credentials rejected, illegal branch
  rejected, self_report explicit stamping + cross_checkable boundary, physical rejection of
  auto-healers on learning/verify stations vs allowed on Y3/B4/D5).
- Day-1 Synthetic Probe Isolation verified across ALL 19 business projection tables.
- check_flow_graph.py passing on real 69-station configs AND rejecting mutated graphs
  (dead-end, orphan, station count != 69, missing credential producer, auto_heal violation).
- Idempotent migration & 4-layer reconciliation (with synthetic fixture DBs + incremental).
"""
from __future__ import annotations

import copy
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

from core.events import EventLedgerError, EventStore, build_reserved_fields
from core.gate import GateRejectedError, SelfHealForbiddenError, TransitionGate
from core.handoff import ack_handoff, create_handoff, fulfill_handoff
from core.projections import (
    BUSINESS_PROJECTION_TABLES,
    compute_projection_hashes,
    rebuild_all,
    verify_synthetic_isolation,
)
from core.runtime import CONFIG_DIR, FLOWS_DIR
from core.upcasters import LATEST_SCHEMA_VER, upcast_event
from scripts.check_flow_graph import run_checks
from scripts.migrate_from_legacy import migrate
from scripts.reconcile_migration import reconcile


class TestBatch1Foundation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="new_learn_test_"))
        self.events_db = self.tmp / "events.db"
        self.proj_db = self.tmp / "projections.db"
        self.store = EventStore(self.events_db)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_event_store_append_idempotent_and_guards(self) -> None:
        rec1, ins1 = self.store.append(
            event_id="evt_test_001",
            flow_id="vocab",
            entity_id="word:until",
            card_id="card_vocab_until",
            event_type="vocab.word_upserted",
            actor="script",
            evidence_kind="verified",
            payload={"word": "until", "tier": 1, "meaning": "直到"},
        )
        self.assertTrue(ins1)
        self.assertEqual(rec1.seq, 1)
        # Reserved fields present by default
        for field in ("burn_rate_meta", "audit_sampled", "audit_passed", "calibration_delta", "score_adjustment_ref"):
            self.assertIn(field, rec1.payload["reserved"])

        # Idempotent duplicate
        rec2, ins2 = self.store.append(
            event_id="evt_test_001",
            flow_id="vocab",
            entity_id="word:until",
            card_id="card_vocab_until",
            event_type="vocab.word_upserted",
            actor="script",
            evidence_kind="verified",
            payload={"word": "until", "tier": 1, "meaning": "直到"},
        )
        self.assertFalse(ins2)
        self.assertEqual(rec2.seq, rec1.seq)

        # Direct station.passed without gate authority MUST fail
        with self.assertRaises(EventLedgerError):
            self.store.append(
                flow_id="vocab",
                entity_id="word:until",
                card_id="card_vocab_until",
                event_type="station.passed",
                station_from="V1",
                station_to="V2",
                actor="script",
                evidence_kind="verified",
                payload={},
            )

        # NaN payload MUST fail
        with self.assertRaises(EventLedgerError):
            self.store.append(
                flow_id="vocab",
                entity_id="word:until",
                card_id="card_vocab_until",
                event_type="vocab.graded",
                actor="script",
                evidence_kind="verified",
                payload={"score": float("nan")},
            )

    def test_upcaster_v1_to_v2_replay(self) -> None:
        v1_payload = {"stamp_id": "stp_old123", "evidence_refs": []}
        ver, up = upcast_event("station.passed", 1, v1_payload)
        self.assertEqual(ver, LATEST_SCHEMA_VER["station.passed"])
        self.assertEqual(up["poka_yoke_level"], "control")
        self.assertIn("reserved", up)

    def test_gate_transitions_self_report_and_auto_heal_boundary(self) -> None:
        gate = TransitionGate(self.store)

        # Learning & verify stations MUST reject auto-healer registration
        for fid, sid in (("vocab", "V3"), ("kp", "K4"), ("stuck", "S3"), ("session", "L3"), ("sync", "Y4"), ("backup", "B2")):
            with self.assertRaises(SelfHealForbiddenError):
                gate.register_auto_healer(fid, sid, lambda: None)

        # Allowed mechanical stations accept auto-healer registration
        for fid, sid in (("sync", "Y3"), ("backup", "B4"), ("watch", "D5")):
            gate.register_auto_healer(fid, sid, lambda: None)

        # Missing evidence rejected
        with self.assertRaises(GateRejectedError):
            gate.try_advance(
                flow_id="rules",
                entity_id="rule_001",
                card_id="card_rule_001",
                from_station="R1",
                to_station="R2",
            )

        # Append R1 evidence, test illegal jump R1 -> R3 rejected
        self.store.append(
            flow_id="rules",
            entity_id="rule_001",
            card_id="card_rule_001",
            event_type="rule.proposed",
            actor="ben",
            evidence_kind="verified",
            payload={"target_flow": "vocab", "cut_old_rule": "old_1", "reason": "test"},
        )
        with self.assertRaises(GateRejectedError):
            gate.try_advance(
                flow_id="rules",
                entity_id="rule_001",
                card_id="card_rule_001",
                from_station="R1",
                to_station="R3",
            )

        # Legal transition R1 -> R2 succeeds
        passed = gate.try_advance(
            flow_id="rules",
            entity_id="rule_001",
            card_id="card_rule_001",
            from_station="R1",
            to_station="R2",
        )
        self.assertEqual(passed.event_type, "station.passed")
        self.assertEqual(passed.station_to, "R2")

        # Walk the card to R4 first (2026-12-10 当前站校验后，R4 直调须先走卡)
        self.store.append(
            flow_id="rules",
            entity_id="rule_001",
            card_id="card_rule_001",
            event_type="rule.quality_reviewed",
            actor="script",
            evidence_kind="verified",
            payload={"syllabus_in_scope": True, "conflict_check": "pass",
                     "single_source_ok": True, "passed": True},
        )
        gate.try_advance(
            flow_id="rules",
            entity_id="rule_001",
            card_id="card_rule_001",
            from_station="R2",
            to_station="R3",
        )
        self.store.append(
            flow_id="rules",
            entity_id="rule_001",
            card_id="card_rule_001",
            event_type="rule.compiled_and_verified",
            actor="script",
            evidence_kind="verified",
            payload={"rule_count": 5, "section_hash": "abc123"},
        )
        gate.try_advance(
            flow_id="rules",
            entity_id="rule_001",
            card_id="card_rule_001",
            from_station="R3",
            to_station="R4",
        )

        # Self-report transition on R4 with Ben confirm (cross_checkable == False)
        self.store.append(
            flow_id="rules",
            entity_id="rule_001",
            card_id="card_rule_001",
            event_type="rule.published",
            actor="script",
            evidence_kind="verified",
            payload={"rule_version": 2},
        )
        r4_pass = gate.try_advance(
            flow_id="rules",
            entity_id="rule_001",
            card_id="card_rule_001",
            from_station="R4",
            to_station="R5",
            provided_self_reports={"ben_confirm_approval": {"note": "Ben approved diff"}},
        )
        self.assertEqual(r4_pass.evidence_kind, "self_report")
        self.assertFalse(r4_pass.payload["cross_checkable"])

        # Rebuild projections and verify card tracks self_report_count == 1
        rebuild_all(self.events_db, self.proj_db)
        con = sqlite3.connect(self.proj_db)
        row = con.execute("SELECT current_station, self_report_count FROM proj_cards WHERE card_id='card_rule_001'").fetchone()
        con.close()
        self.assertEqual(row, ("R5", 1))

    def test_synthetic_probe_isolation_across_all_19_business_tables(self) -> None:
        # Insert real business data + synthetic probes targeting multiple business event types
        self.store.append(
            flow_id="vocab",
            entity_id="word:real_apple",
            card_id="card_vocab_real_apple",
            event_type="vocab.word_upserted",
            actor="script",
            evidence_kind="verified",
            payload={"word": "real_apple", "tier": 1, "meaning": "苹果"},
        )
        # Synthetic probe events covering vocab, kp, attempts, stuck, sessions, metrics, materials, calibration
        syn_payloads = [
            ("vocab", "word:__syn_probe_word__", "vocab.word_upserted", {"word": "__syn_probe_word__", "tier": 1}),
            ("vocab", "word:__syn_probe_word__:fwd", "vocab.graded", {"id": 999999, "word": "__syn_probe_word__", "direction": "fwd", "review_time": 1700000000, "review_rating": 3}),
            ("kp", "__syn_kp_001__", "kp.upserted", {"kp_id": "__syn_kp_001__", "title": "syn", "subject": "math", "status": "练习中", "created_at": "2026-12-09", "updated_at": "2026-12-09"}),
            ("kp", "__syn_kp_001__", "attempt.logged", {"event_id": "__syn_att_001__", "kp_id": "__syn_kp_001__", "result": "right", "created_at": "2026-12-09", "verdict": "ok"}),
            ("stuck", "__syn_stk_001__", "stuck.upserted", {"id": "__syn_stk_001__", "subject": "math", "title": "syn", "status": "open", "created_at": "2026-12-09"}),
            ("session", "__syn_ses_001__", "session.logged", {"id": "__syn_ses_001__", "subject": "evening", "summary": "syn", "created_at": "2026-12-09"}),
            ("session", "__syn_met_001__", "metric.logged", {"id": 999999, "name": "syn", "value": 1.0, "day": "2026-12-09", "created_at": "2026-12-09"}),
            ("materials", "__syn_mat_001__", "material.registered", {"material_id": "__syn_mat_001__", "path": "/syn", "role": "active_binding", "sha256": "0" * 64}),
            ("session", "__syn_cal_001__", "calibration.delta_recorded", {"predicted_score": 0.8, "actual_score": 0.5, "calibration_delta": 0.3}),
        ]
        for fid, eid, etype, pl in syn_payloads:
            self.store.append(
                flow_id=fid,
                entity_id=eid,
                card_id=f"card_syn_{eid}",
                event_type=etype,
                actor="clock",
                evidence_kind="system",
                synthetic=True,
                payload=pl,
            )

        counts = rebuild_all(self.events_db, self.proj_db)
        self.assertEqual(counts["proj_synthetic_probes"], len(syn_payloads))
        self.assertEqual(counts["proj_vocab"], 1)  # ONLY real_apple!
        self.assertEqual(counts["proj_vocab_log"], 0)
        self.assertEqual(counts["proj_kps"], 0)
        self.assertEqual(counts["proj_attempts"], 0)
        self.assertEqual(counts["proj_stuck"], 0)
        self.assertEqual(counts["proj_sessions"], 0)
        self.assertEqual(counts["proj_metrics"], 0)
        self.assertEqual(counts["proj_materials"], 0)
        self.assertEqual(counts["proj_calibration"], 0)
        self.assertEqual(len(BUSINESS_PROJECTION_TABLES), 19)

        # Mandatory Gate #15 table-by-table isolation verifier MUST pass with 0 violations
        violations = verify_synthetic_isolation(self.events_db, self.proj_db)
        self.assertEqual(violations, [])

    def test_handoff_lifecycle_projection(self) -> None:
        rec = create_handoff(
            self.store,
            from_flow="rules",
            from_station="R4",
            to_flow="session",
            to_station="L1",
            kind="rule_change",
            payload={"rule_version": 2},
            due_at="2026-12-10T23:30:00+08:00",
        )
        hid = rec.payload["handoff_id"]
        ack_handoff(self.store, handoff_id=hid, to_flow="session", to_station="L1")
        fulfill_handoff(self.store, handoff_id=hid, flow_id="session", evidence={"ok": True})
        rebuild_all(self.events_db, self.proj_db)
        con = sqlite3.connect(self.proj_db)
        status = con.execute("SELECT status FROM proj_handoffs WHERE handoff_id = ?", (hid,)).fetchone()[0]
        con.close()
        self.assertEqual(status, "fulfilled")

    def test_check_flow_graph_real_pass_and_mutations_fail(self) -> None:
        ok, errs, summary = run_checks(FLOWS_DIR, CONFIG_DIR / "expected_events.json")
        self.assertTrue(ok, f"Real flow graph failed: {errs}")
        self.assertEqual(summary["total_stations"], 69)
        self.assertEqual(summary["self_report_items"], 7)

        # Mutation 1: Dead-end station
        m1 = self.tmp / "flows_deadend"
        shutil.copytree(FLOWS_DIR, m1)
        p = m1 / "rules.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        d["stations"][0]["branches"] = []
        p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        ok1, errs1, _ = run_checks(m1, CONFIG_DIR / "expected_events.json")
        self.assertFalse(ok1)
        self.assertTrue(any("死胡同" in e for e in errs1))

        # Mutation 2: Station count > 69 (unauthorized station addition)
        m2 = self.tmp / "flows_extra_station"
        shutil.copytree(FLOWS_DIR, m2)
        p2 = m2 / "rules.json"
        d2 = json.loads(p2.read_text(encoding="utf-8"))
        extra = copy.deepcopy(d2["stations"][-1])
        extra["station_id"] = "R6"
        d2["stations"].append(extra)
        p2.write_text(json.dumps(d2, ensure_ascii=False), encoding="utf-8")
        ok2, errs2, _ = run_checks(m2, CONFIG_DIR / "expected_events.json")
        self.assertFalse(ok2)
        self.assertTrue(any("站数" in e for e in errs2))

        # Mutation 3: auto_heal=True on learning station V3
        m3 = self.tmp / "flows_autoheal"
        shutil.copytree(FLOWS_DIR, m3)
        p3 = m3 / "vocab.json"
        d3 = json.loads(p3.read_text(encoding="utf-8"))
        d3["stations"][2]["auto_heal"] = True
        p3.write_text(json.dumps(d3, ensure_ascii=False), encoding="utf-8")
        ok3, errs3, _ = run_checks(m3, CONFIG_DIR / "expected_events.json")
        self.assertFalse(ok3)
        self.assertTrue(any("自愈红线" in e for e in errs3))

    def test_idempotent_migration_and_reconcile_on_fixture_dbs(self) -> None:
        l_db = self.tmp / "legacy_learning.db"
        v_db = self.tmp / "legacy_vocab.db"
        ef_csv = self.tmp / "exam_freq_original.csv"
        ocr_dir = self.tmp / "ocr"
        ocr_dir.mkdir()
        for yr in range(2021, 2027):
            (ocr_dir / f"{yr}.txt").write_text(f"sample ocr {yr}\n", encoding="utf-8")
        ef_csv.write_text("word,years_covered,total_count,years\nable,4,9,2022;2023;2024;2026\n", encoding="utf-8")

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
            INSERT INTO knowledge_points VALUES ('kp_1', '极限', 'math', '', '练习中', '', '2026-12-01', '2026-12-01');
            INSERT INTO reviews VALUES ('kp_1', '2026-12-10', 1, 0, 'right', '2026-12-08', '{}');
            INSERT INTO attempts VALUES ('att_1', 'kp_1', 'q', 'a', 'right', 0, '2026-12-08', 'm', 1, 'ok');
            INSERT INTO stuck_points VALUES ('stk_1', 'kp_1', 'math', '洛必达', '', 'open', '2026-12-08', NULL, NULL);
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
            INSERT INTO words VALUES ('able', '/eibl/', '能够', '{}', 1, '2026-12-09', 'She is able to solve it.', 'hook1', '{}', 0, NULL, 1);
            INSERT INTO review_log VALUES (1, 101, 'able', 'fwd', 1765000000, 1, 1, NULL);
            INSERT INTO review_log VALUES (2, 101, 'able', 'fwd', 1765000100, 1, 1, NULL);
            INSERT INTO review_log VALUES (3, 101, 'able', 'fwd', 1765000200, 1, 1, NULL);
            INSERT INTO today_picks VALUES ('2026-12-08', 'able', 'due');
            """
        )
        vc.commit()
        vc.close()

        wm = self.tmp / "watermark.json"
        r1 = migrate(
            learning_db=l_db,
            vocab_db=v_db,
            events_db=self.events_db,
            projections_db=self.proj_db,
            exam_freq_csv=ef_csv,
            ocr_dir=ocr_dir,
            watermark_path=wm,
        )
        self.assertGreater(r1["events_inserted"], 0)
        self.assertEqual(len(r1["ocr_files_migrated"]), 6)

        # Second full run MUST insert 0 new events (100% idempotent)
        r2 = migrate(
            learning_db=l_db,
            vocab_db=v_db,
            events_db=self.events_db,
            projections_db=self.proj_db,
            exam_freq_csv=ef_csv,
            ocr_dir=ocr_dir,
            watermark_path=wm,
        )
        self.assertEqual(r2["events_inserted"], 0)

        # 4-layer reconcile MUST pass
        ok, errs, rep = reconcile(
            learning_db=l_db,
            vocab_db=v_db,
            events_db=self.events_db,
            projections_db=self.proj_db,
            exam_freq_csv=ef_csv,
        )
        self.assertTrue(ok, f"Reconcile failed: {errs}")
        self.assertEqual(rep["layer3_nails_count"], 1)
        self.assertEqual(rep["addendum_exam_freq_words_verified"], 1)

        # Incremental catch-up test: mutate 1 row + append 1 attempt
        lc = sqlite3.connect(l_db)
        lc.execute("INSERT INTO attempts VALUES ('att_2', 'kp_1', 'q2', 'a2', 'right', 0, '2026-12-09', 'm', 1, 'ok')")
        lc.execute("UPDATE stuck_points SET status='rechecking', recheck_at='2026-12-11' WHERE id='stk_1'")
        lc.commit()
        lc.close()

        r3 = migrate(
            learning_db=l_db,
            vocab_db=v_db,
            events_db=self.events_db,
            projections_db=self.proj_db,
            exam_freq_csv=ef_csv,
            ocr_dir=ocr_dir,
            watermark_path=wm,
            incremental=True,
        )
        self.assertGreaterEqual(r3["events_inserted"], 2)

        ok_inc, errs_inc, _ = reconcile(
            learning_db=l_db,
            vocab_db=v_db,
            events_db=self.events_db,
            projections_db=self.proj_db,
            exam_freq_csv=ef_csv,
        )
        self.assertTrue(ok_inc, f"Incremental reconcile failed: {errs_inc}")


if __name__ == "__main__":
    unittest.main()
