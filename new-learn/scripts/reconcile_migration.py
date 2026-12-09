#!/usr/bin/env python3
"""Four-layer migration data reconciliation & synthetic isolation verifier (Blueprint v1.3 Section 4.4 & Addendum).

Passes exit 0 ONLY when ALL 4 reconciliation layers + Addendum checks + projection self-consistency
pass with ZERO discrepancies:
  Layer 1: Exact row counts across all learning.db & vocab.db tables + KP status & word tier distributions.
  Layer 2: Per-row SHA256 key-field matching for every word (incl. rev_card & exam_freq), every KP,
           and every open stuck point.
  Layer 3: Derived set identity (open stuck points, archived KPs, current nails set from review_log).
  Layer 4: Full projection drop/rebuild hash identity + per-table synthetic isolation check.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.projections import compute_projection_hashes, rebuild_all, verify_synthetic_isolation
from core.runtime import get_runtime


def _ro_connect(db_path: Path) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def _digest(vals: tuple) -> str:
    raw = json.dumps(list(vals), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _compute_nails(rows: list[sqlite3.Row]) -> set[tuple[str, str]]:
    """Compute nails set per Blueprint v1.3 V6 rule:
    For each (word, direction), since the latest consecutive double rating==3 graduation point,
    count rating==1 occurrences; >=3 triggers nails.
    """
    by_key: dict[tuple[str, str], list[int]] = {}
    for r in rows:
        key = (r["word"], r["direction"])
        by_key.setdefault(key, []).append(int(r["review_rating"]))
    nails: set[tuple[str, str]] = set()
    for key, ratings in by_key.items():
        consec_3 = 0
        fail_since_grad = 0
        for rt in ratings:
            if rt == 3:
                consec_3 += 1
                if consec_3 >= 2:
                    fail_since_grad = 0
            else:
                consec_3 = 0
                if rt == 1:
                    fail_since_grad += 1
        if fail_since_grad >= 3:
            nails.add(key)
    return nails


def reconcile(
    *,
    learning_db: Path,
    vocab_db: Path,
    events_db: Path,
    projections_db: Path,
    exam_freq_csv: Path | None = None,
) -> tuple[bool, list[str], dict]:
    errors: list[str] = []
    lcon = _ro_connect(learning_db)
    vcon = _ro_connect(vocab_db)
    pcon = _ro_connect(projections_db)

    try:
        # === Layer 1: Exact row counts & distributions ===
        table_pairs = [
            (lcon, "knowledge_points", "proj_kps"),
            (lcon, "reviews", "proj_reviews"),
            (lcon, "review_events", "proj_review_events"),
            (lcon, "attempts", "proj_attempts"),
            (lcon, "mistakes", "proj_mistakes"),
            (lcon, "stuck_points", "proj_stuck"),
            (lcon, "sessions", "proj_sessions"),
            (lcon, "metrics", "proj_metrics"),
            (lcon, "archive_log", "proj_archive_log"),
            (lcon, "grid_timings", "proj_grid_timings"),
            (vcon, "words", "proj_vocab"),
            (vcon, "review_log", "proj_vocab_log"),
            (vcon, "today_picks", "proj_today_picks"),
        ]
        counts_report: dict[str, dict[str, int]] = {}
        for src_con, src_tbl, dst_tbl in table_pairs:
            c_src = int(src_con.execute(f'SELECT COUNT(*) FROM "{src_tbl}"').fetchone()[0])
            c_dst = int(pcon.execute(f'SELECT COUNT(*) FROM "{dst_tbl}"').fetchone()[0])
            counts_report[dst_tbl] = {"legacy": c_src, "projected": c_dst}
            if c_src != c_dst:
                errors.append(f"[第1关条数不符] {src_tbl}={c_src} != {dst_tbl}={c_dst}")

        l_kp_dist = dict(lcon.execute("SELECT status, COUNT(*) FROM knowledge_points GROUP BY status").fetchall())
        p_kp_dist = dict(pcon.execute("SELECT status, COUNT(*) FROM proj_kps GROUP BY status").fetchall())
        if l_kp_dist != p_kp_dist:
            errors.append(f"[第1关KP分布不符] legacy={l_kp_dist} != projected={p_kp_dist}")

        v_tier_dist = dict(vcon.execute("SELECT tier, COUNT(*) FROM words GROUP BY tier").fetchall())
        p_tier_dist = dict(pcon.execute("SELECT tier, COUNT(*) FROM proj_vocab GROUP BY tier").fetchall())
        if v_tier_dist != p_tier_dist:
            errors.append(f"[第1关词层分布不符] legacy={v_tier_dist} != projected={p_tier_dist}")

        # === Layer 2: Key-field per-row SHA256 ===
        # Words (including rev_card)
        legacy_word_hashes = {}
        for r in vcon.execute("SELECT * FROM words"):
            legacy_word_hashes[r["word"]] = _digest((
                r["word"], r["tier"], r["introduced"], r["due"], r["fsrs_card"] or "",
                r["rev_introduced"], r["rev_due"], r["rev_card"] or "", r["hook"] or "", r["example"] or "",
            ))
        proj_word_hashes = {}
        for r in pcon.execute("SELECT * FROM proj_vocab"):
            proj_word_hashes[r["word"]] = _digest((
                r["word"], r["tier"], r["introduced"], r["due"], r["fsrs_card"] or "",
                r["rev_introduced"], r["rev_due"], r["rev_card"] or "", r["hook"] or "", r["example"] or "",
            ))
        if legacy_word_hashes != proj_word_hashes:
            diff_keys = sorted(set(legacy_word_hashes) ^ set(proj_word_hashes))
            val_diffs = [k for k in legacy_word_hashes if proj_word_hashes.get(k) != legacy_word_hashes[k]]
            errors.append(f"[第2关词哈希不符] 键差={len(diff_keys)}, 值差={len(val_diffs)} (样例: {val_diffs[:5]})")

        # Addendum exam_freq_original.csv check
        exam_freq_checked = 0
        if exam_freq_csv and exam_freq_csv.exists():
            proj_ef = {
                r["word"]: (r["exam_years_covered"], r["exam_total_count"], r["exam_years_list"])
                for r in pcon.execute("SELECT word, exam_years_covered, exam_total_count, exam_years_list FROM proj_vocab")
            }
            with open(exam_freq_csv, "r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    w = (row.get("word") or "").strip()
                    if not w or w not in proj_ef:
                        continue
                    exam_freq_checked += 1
                    exp_tuple = (
                        int(row["years_covered"]),
                        int(row["total_count"]),
                        (row.get("years") or "").strip(),
                    )
                    if proj_ef[w] != exp_tuple:
                        errors.append(f"[补遗词频不符] {w}: csv={exp_tuple} != proj={proj_ef[w]}")
                        break

        # KPs (join knowledge_points + reviews)
        legacy_kp_hashes = {}
        for r in lcon.execute(
            """
            SELECT k.kp_id, k.title, k.subject, k.status, k.evidence, rev.next_due_at, rev.fsrs_card
            FROM knowledge_points k LEFT JOIN reviews rev ON k.kp_id = rev.kp_id
            """
        ):
            legacy_kp_hashes[r["kp_id"]] = _digest((
                r["kp_id"], r["title"], r["subject"], r["status"], r["evidence"] or "",
                r["next_due_at"], r["fsrs_card"] or "",
            ))
        proj_kp_hashes = {}
        for r in pcon.execute(
            """
            SELECT k.kp_id, k.title, k.subject, k.status, k.evidence, rev.next_due_at, rev.fsrs_card
            FROM proj_kps k LEFT JOIN proj_reviews rev ON k.kp_id = rev.kp_id
            """
        ):
            proj_kp_hashes[r["kp_id"]] = _digest((
                r["kp_id"], r["title"], r["subject"], r["status"], r["evidence"] or "",
                r["next_due_at"], r["fsrs_card"] or "",
            ))
        if legacy_kp_hashes != proj_kp_hashes:
            val_diffs = [k for k in legacy_kp_hashes if proj_kp_hashes.get(k) != legacy_kp_hashes[k]]
            errors.append(f"[第2关KP哈希不符] 值差={len(val_diffs)} (样例: {val_diffs[:5]})")

        # Open stuck points
        legacy_open_stk = {
            r["id"]: (r["id"], r["title"], r["subject"], r["kp_id"], r["status"], r["recheck_at"])
            for r in lcon.execute("SELECT * FROM stuck_points WHERE status != 'closed'")
        }
        proj_open_stk = {
            r["id"]: (r["id"], r["title"], r["subject"], r["kp_id"], r["status"], r["recheck_at"])
            for r in pcon.execute("SELECT * FROM proj_stuck WHERE status != 'closed'")
        }
        if legacy_open_stk != proj_open_stk:
            errors.append(f"[第2关未关闭卡点不符] legacy={legacy_open_stk} != proj={proj_open_stk}")

        # === Layer 3: Derived set identity ===
        legacy_archived = {r[0] for r in lcon.execute("SELECT kp_id FROM knowledge_points WHERE status = '已归档'")}
        proj_archived = {r[0] for r in pcon.execute("SELECT kp_id FROM proj_kps WHERE status = '已归档'")}
        if legacy_archived != proj_archived:
            errors.append(f"[第3关归档KP集合不符] diff={legacy_archived ^ proj_archived}")

        legacy_nails = _compute_nails(vcon.execute("SELECT word, direction, review_rating FROM review_log ORDER BY id").fetchall())
        proj_nails = _compute_nails(pcon.execute("SELECT word, direction, review_rating FROM proj_vocab_log ORDER BY id").fetchall())
        if legacy_nails != proj_nails:
            errors.append(f"[第3关钉子户集合不符] legacy={len(legacy_nails)} != proj={len(proj_nails)}")
    finally:
        lcon.close()
        vcon.close()
        pcon.close()

    # === Layer 4: Full drop & rebuild hash identity + synthetic isolation ===
    orig_global_hash, orig_table_hashes = compute_projection_hashes(projections_db)
    with tempfile.TemporaryDirectory(prefix="reconcile_replay_") as tmpdir:
        replay_db = Path(tmpdir) / "projections_replay.db"
        rebuild_all(events_db, replay_db)
        replay_global_hash, replay_table_hashes = compute_projection_hashes(replay_db)
        if orig_global_hash != replay_global_hash:
            diff_tbls = [t for t in orig_table_hashes if orig_table_hashes[t] != replay_table_hashes.get(t)]
            errors.append(f"[第4关重放投影哈希不符] 差异表: {diff_tbls}")

    syn_violations = verify_synthetic_isolation(events_db, projections_db)
    for v in syn_violations:
        errors.append(f"[探针隔离失败] {v}")

    report = {
        "passed": len(errors) == 0,
        "layer1_counts": counts_report,
        "layer2_words_verified": len(legacy_word_hashes),
        "layer2_kps_verified": len(legacy_kp_hashes),
        "layer2_open_stuck_verified": len(legacy_open_stk),
        "addendum_exam_freq_words_verified": exam_freq_checked,
        "layer3_archived_kps": len(legacy_archived),
        "layer3_nails_count": len(legacy_nails),
        "layer4_projection_global_sha256": orig_global_hash,
        "synthetic_isolation_violations": len(syn_violations),
        "errors": errors,
    }
    return len(errors) == 0, errors, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="4-layer migration reconciliation (v1.3 Section 4.4)")
    parser.add_argument("--learning-db", type=Path, required=True)
    parser.add_argument("--vocab-db", type=Path, required=True)
    parser.add_argument("--exam-freq-csv", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    ctx = get_runtime(args.data_dir)
    passed, _, report = reconcile(
        learning_db=args.learning_db,
        vocab_db=args.vocab_db,
        events_db=ctx.events_db,
        projections_db=ctx.projections_db,
        exam_freq_csv=args.exam_freq_csv,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
