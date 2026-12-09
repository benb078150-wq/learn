#!/usr/bin/env python3
"""Read-only legacy database auditor (Step 0 — Blueprint v1.3 Section 6.2).

Opens `learning.db` and `vocab.db` strictly READ-ONLY (`?mode=ro`) and outputs
a structured Known Gaps & Baseline Inventory without modifying any source data.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def audit_legacy(learning_db: Path, vocab_db: Path) -> dict:
    lcon = _ro(learning_db)
    vcon = _ro(vocab_db)
    try:
        kp_by_status = dict(lcon.execute("SELECT status, COUNT(*) FROM knowledge_points GROUP BY status").fetchall())
        kp_total = sum(kp_by_status.values())
        unreviewed_kp_cards = int(lcon.execute("SELECT COUNT(*) FROM reviews WHERE last_reviewed_at IS NULL OR last_reviewed_at = ''").fetchone()[0])
        attempts_total = int(lcon.execute("SELECT COUNT(*) FROM attempts").fetchone()[0])
        attempts_distinct_kps = int(lcon.execute("SELECT COUNT(DISTINCT kp_id) FROM attempts WHERE kp_id IS NOT NULL AND kp_id != ''").fetchone()[0])
        review_events_total = int(lcon.execute("SELECT COUNT(*) FROM review_events").fetchone()[0])
        stuck_by_status = dict(lcon.execute("SELECT status, COUNT(*) FROM stuck_points GROUP BY status").fetchall())
        sessions_total = int(lcon.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
        sessions_max_day = lcon.execute("SELECT MAX(substr(created_at, 1, 10)) FROM sessions").fetchone()[0]
        metrics_total = int(lcon.execute("SELECT COUNT(*) FROM metrics").fetchone()[0])
        metrics_max_day = lcon.execute("SELECT MAX(day) FROM metrics").fetchone()[0]
        grid_timings_total = int(lcon.execute("SELECT COUNT(*) FROM grid_timings").fetchone()[0])

        # Detect days with attempts but missing session or metric
        att_days = {r[0] for r in lcon.execute("SELECT DISTINCT substr(created_at, 1, 10) FROM attempts")}
        ses_days = {r[0] for r in lcon.execute("SELECT DISTINCT substr(created_at, 1, 10) FROM sessions")}
        met_days = {r[0] for r in lcon.execute("SELECT DISTINCT day FROM metrics")}
        days_att_no_ses = sorted(att_days - ses_days)
        days_att_no_met = sorted(att_days - met_days)

        words_total = int(vcon.execute("SELECT COUNT(*) FROM words").fetchone()[0])
        words_by_tier = dict(vcon.execute("SELECT tier, COUNT(*) FROM words GROUP BY tier ORDER BY tier").fetchall())
        rlog_total = int(vcon.execute("SELECT COUNT(*) FROM review_log").fetchone()[0])
        rlog_null_dur = int(vcon.execute("SELECT COUNT(*) FROM review_log WHERE review_duration IS NULL").fetchone()[0])
        rlog_rating1 = int(vcon.execute("SELECT COUNT(*) FROM review_log WHERE review_rating = 1").fetchone()[0])

        ever_r1_words = {r[0] for r in vcon.execute("SELECT DISTINCT word FROM review_log WHERE review_rating = 1")}
        weak_missing_hook = 0
        weak_missing_example = 0
        if ever_r1_words:
            placeholders = ",".join("?" for _ in ever_r1_words)
            for r in vcon.execute(f"SELECT word, hook, example FROM words WHERE word IN ({placeholders})", tuple(ever_r1_words)):
                if not (r["hook"] or "").strip():
                    weak_missing_hook += 1
                if not (r["example"] or "").strip():
                    weak_missing_example += 1

        # Verify rev_card column name
        word_cols = [r[1] for r in vcon.execute("PRAGMA table_info(words)")]
    finally:
        lcon.close()
        vcon.close()

    return {
        "learning_db": {
            "kp_total": kp_total,
            "kp_by_status": kp_by_status,
            "kp_mastered_count": kp_by_status.get("已掌握", 0),
            "unreviewed_kp_fsrs_cards": unreviewed_kp_cards,
            "attempts_total": attempts_total,
            "attempts_distinct_kps": attempts_distinct_kps,
            "review_events_total": review_events_total,
            "stuck_by_status": stuck_by_status,
            "sessions_total": sessions_total,
            "sessions_max_day": sessions_max_day,
            "metrics_total": metrics_total,
            "metrics_max_day": metrics_max_day,
            "grid_timings_total": grid_timings_total,
        },
        "vocab_db": {
            "words_total": words_total,
            "words_by_tier": words_by_tier,
            "reverse_card_column": "rev_card" if "rev_card" in word_cols else "UNKNOWN",
            "review_log_total": rlog_total,
            "review_log_null_duration": rlog_null_dur,
            "review_log_rating1_total": rlog_rating1,
            "ever_rating1_distinct_words": len(ever_r1_words),
            "weak_words_missing_hook": weak_missing_hook,
            "weak_words_missing_example": weak_missing_example,
        },
        "known_gaps_summary": {
            "kp_mastered_is_zero": kp_by_status.get("已掌握", 0) == 0,
            "days_with_attempts_missing_session": days_att_no_ses,
            "days_with_attempts_missing_metric": days_att_no_met,
            "weak_words_missing_hook": weak_missing_hook,
            "weak_words_missing_example": weak_missing_example,
            "review_duration_all_null": rlog_total > 0 and rlog_null_dur == rlog_total,
            "kp_threshold_granularity_basis": f"{attempts_total} attempts cover only {attempts_distinct_kps}/{kp_total} KPs -> KP-level thresholds forbidden",
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Step 0 legacy database auditor")
    parser.add_argument("--learning-db", type=Path, required=True)
    parser.add_argument("--vocab-db", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)

    rep = audit_legacy(args.learning_db, args.vocab_db)
    txt = json.dumps(rep, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(txt, encoding="utf-8")
    else:
        print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
