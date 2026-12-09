#!/usr/bin/env python3
"""Idempotent legacy-to-events.db migration script (Blueprint v1.3 Section 4.2, 4.3 & Addendum).

- Opens legacy `learning.db` and `vocab.db` strictly READ-ONLY (`?mode=ro`).
- Translates all legacy rows into deterministic `event_id` events (`mig:...`) so repeated
  runs are 100% idempotent (`INSERT OR IGNORE`, 0 duplicates).
- Supports Addendum真源存档:
  * `exam_freq_original.csv` (plus companion `.preview.csv` / `.bak` if present): archived as
    `role="archive_source"` in `proj_materials`, AND its per-word year coverage (`years_covered`,
    `total_count`, `years`) is merged into `mig:v:word:<word>`.
  * `data/ocr/2021.txt` .. `2026.txt` (when `--ocr-dir` is supplied and present): archived as
    `role="archive_source"` materials with file SHA256.
- Records `migration.known_gaps` transparently without fabricating missing history.
- Writes `migration_watermark.json` and supports `--incremental --watermark <path>`.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.clock import TZ_SHANGHAI, now_iso_ms
from core.events import EventStore, build_reserved_fields
from core.projections import rebuild_all
from core.runtime import get_runtime


def _ro_connect(db_path: Path) -> sqlite3.Connection:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _epoch_to_iso(val: int | float | None, fallback: str) -> str:
    if val is None:
        return fallback
    num = float(val)
    sec = num / 1000.0 if num >= 1e12 else num
    return datetime.fromtimestamp(sec, tz=TZ_SHANGHAI).isoformat(timespec="milliseconds")
def _row_hash(values: tuple) -> str:
    raw = json.dumps(list(values), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


def _load_exam_freq(csv_path: Path | None) -> tuple[dict[str, dict], list[dict]]:
    if not csv_path or not csv_path.exists():
        return {}, []
    word_map: dict[str, dict] = {}
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            w = (row.get("word") or "").strip()
            if not w:
                continue
            years_covered = int(row["years_covered"]) if (row.get("years_covered") or "").strip() != "" else 0
            total_count = int(row["total_count"]) if (row.get("total_count") or "").strip() != "" else 0
            years_str = (row.get("years") or "").strip()
            year_counts: dict[str, int] = {}
            for yr in ("2021", "2022", "2023", "2024", "2025", "2026"):
                if yr in row and str(row[yr]).strip() != "":
                    year_counts[yr] = int(row[yr])
            word_map[w] = {
                "exam_years_covered": years_covered,
                "exam_total_count": total_count,
                "exam_years_list": years_str,
                "exam_year_counts": year_counts,
            }

    archive_files: list[dict] = [
        {"path": str(csv_path.resolve()), "name": csv_path.name, "sha256": _sha256_file(csv_path), "kind": "primary"}
    ]
    for suffix in (".preview.csv", ".bak"):
        companion = csv_path.with_name(csv_path.name + suffix)
        if companion.exists():
            archive_files.append(
                {"path": str(companion.resolve()), "name": companion.name, "sha256": _sha256_file(companion), "kind": suffix}
            )
    return word_map, archive_files


def migrate(
    *,
    learning_db: Path,
    vocab_db: Path,
    events_db: Path,
    projections_db: Path,
    exam_freq_csv: Path | None = None,
    ocr_dir: Path | None = None,
    watermark_path: Path | None = None,
    incremental: bool = False,
) -> dict:
    store = EventStore(events_db)
    prior_wm: dict = {}
    if incremental:
        if not watermark_path or not watermark_path.exists():
            raise FileNotFoundError(f"增量迁移需要有效水位文件: {watermark_path}")
        prior_wm = json.loads(watermark_path.read_text(encoding="utf-8"))

    exam_freq_map, exam_archive_files = _load_exam_freq(exam_freq_csv)
    batch: list[dict] = []
    ts_now = now_iso_ms()

    def queue(
        *,
        event_id: str,
        flow_id: str,
        entity_id: str,
        card_id: str,
        event_type: str,
        payload: dict,
        ts: str | None = None,
        source_tag: str = "migration:legacy",
    ) -> None:
        batch.append(
            {
                "event_id": event_id,
                "ts": ts or ts_now,
                "flow_id": flow_id,
                "entity_id": entity_id,
                "card_id": card_id,
                "event_type": event_type,
                "station_from": None,
                "station_to": None,
                "actor": "migration",
                "evidence_kind": "system",
                "source_tag": source_tag,
                "payload": payload,
                "reserved": build_reserved_fields(),
                "synthetic": False,
            }
        )

    # === 1. learning.db ===
    lcon = _ro_connect(learning_db)
    try:
        new_wm_l: dict = {"mutable_hashes": {}, "append_max_id": {}, "append_seen_ids": {}}
        old_l = prior_wm.get("learning", {})
        old_l_hashes = old_l.get("mutable_hashes", {})
        old_l_max = old_l.get("append_max_id", {})
        old_l_seen = {k: set(v) for k, v in old_l.get("append_seen_ids", {}).items()}

        # knowledge_points (mutable)
        kp_hashes: dict[str, str] = {}
        kp_status_counts: dict[str, int] = {}
        for r in lcon.execute("SELECT * FROM knowledge_points ORDER BY kp_id"):
            d = dict(r)
            kp_status_counts[d["status"]] = kp_status_counts.get(d["status"], 0) + 1
            rh = _row_hash((d["kp_id"], d["title"], d["subject"], d["description"], d["status"], d["evidence"], d["updated_at"]))
            kp_hashes[d["kp_id"]] = rh
            if not incremental:
                ev_id = f"mig:l:kp:{d['kp_id']}"
                queue(event_id=ev_id, flow_id="kp", entity_id=d["kp_id"], card_id=f"card_kp_{d['kp_id']}", event_type="kp.upserted", payload=d, ts=d["created_at"], source_tag="migration:learning.db:knowledge_points")
            elif old_l_hashes.get("knowledge_points", {}).get(d["kp_id"]) != rh:
                ev_id = f"mig:inc:kp:{d['kp_id']}:{rh}"
                queue(event_id=ev_id, flow_id="kp", entity_id=d["kp_id"], card_id=f"card_kp_{d['kp_id']}", event_type="kp.upserted", payload=d, ts=d["updated_at"], source_tag="migration:inc:knowledge_points")
        new_wm_l["mutable_hashes"]["knowledge_points"] = kp_hashes

        # reviews (mutable)
        rev_hashes: dict[str, str] = {}
        unreviewed_kp_cards = 0
        for r in lcon.execute("SELECT * FROM reviews ORDER BY kp_id"):
            d = dict(r)
            if not d.get("last_reviewed_at"):
                unreviewed_kp_cards += 1
            rh = _row_hash((d["kp_id"], d["next_due_at"], d["streak_ok"], d["streak_fail"], d["last_result"], d["last_reviewed_at"], d["fsrs_card"]))
            rev_hashes[d["kp_id"]] = rh
            if not incremental:
                queue(event_id=f"mig:l:rev:{d['kp_id']}", flow_id="kp", entity_id=d["kp_id"], card_id=f"card_kp_{d['kp_id']}", event_type="kp.review_state_upserted", payload=d, ts=d["last_reviewed_at"] or ts_now, source_tag="migration:learning.db:reviews")
            elif old_l_hashes.get("reviews", {}).get(d["kp_id"]) != rh:
                queue(event_id=f"mig:inc:rev:{d['kp_id']}:{rh}", flow_id="kp", entity_id=d["kp_id"], card_id=f"card_kp_{d['kp_id']}", event_type="kp.review_state_upserted", payload=d, ts=d["last_reviewed_at"] or ts_now, source_tag="migration:inc:reviews")
        new_wm_l["mutable_hashes"]["reviews"] = rev_hashes

        # review_events (append-only int id)
        max_re = 0
        min_re = int(old_l_max.get("review_events", 0)) if incremental else -1
        for r in lcon.execute("SELECT * FROM review_events ORDER BY id"):
            d = dict(r)
            max_re = max(max_re, int(d["id"]))
            if int(d["id"]) > min_re:
                queue(event_id=f"mig:l:rev_ev:{d['id']}", flow_id="kp", entity_id=d["kp_id"], card_id=f"card_kp_{d['kp_id']}", event_type="kp.review_logged", payload=d, ts=d["created_at"], source_tag="migration:learning.db:review_events")
        new_wm_l["append_max_id"]["review_events"] = max_re

        # attempts (append-only text event_id)
        seen_att: list[str] = []
        prior_att = old_l_seen.get("attempts", set()) if incremental else set()
        for r in lcon.execute("SELECT * FROM attempts ORDER BY created_at, event_id"):
            d = dict(r)
            seen_att.append(d["event_id"])
            if d["event_id"] not in prior_att:
                kp_key = d["kp_id"] or "unassigned"
                queue(event_id=f"mig:l:att:{d['event_id']}", flow_id="kp", entity_id=kp_key, card_id=f"card_kp_{kp_key}", event_type="attempt.logged", payload=d, ts=d["created_at"], source_tag="migration:learning.db:attempts")
        new_wm_l["append_seen_ids"]["attempts"] = seen_att

        # mistakes (append-only text event_id)
        seen_mis: list[str] = []
        prior_mis = old_l_seen.get("mistakes", set()) if incremental else set()
        for r in lcon.execute("SELECT * FROM mistakes ORDER BY created_at, event_id"):
            d = dict(r)
            seen_mis.append(d["event_id"])
            if d["event_id"] not in prior_mis:
                kp_key = d["kp_id"] or "unassigned"
                queue(event_id=f"mig:l:mis:{d['event_id']}", flow_id="kp", entity_id=kp_key, card_id=f"card_kp_{kp_key}", event_type="mistake.logged", payload=d, ts=d["created_at"], source_tag="migration:learning.db:mistakes")
        new_wm_l["append_seen_ids"]["mistakes"] = seen_mis

        # stuck_points (mutable)
        stk_hashes: dict[str, str] = {}
        for r in lcon.execute("SELECT * FROM stuck_points ORDER BY id"):
            d = dict(r)
            rh = _row_hash((d["id"], d["kp_id"], d["subject"], d["title"], d["detail"], d["status"], d["closed_at"], d["recheck_at"]))
            stk_hashes[d["id"]] = rh
            if not incremental:
                queue(event_id=f"mig:l:stk:{d['id']}", flow_id="stuck", entity_id=d["id"], card_id=f"card_stuck_{d['id']}", event_type="stuck.upserted", payload=d, ts=d["created_at"], source_tag="migration:learning.db:stuck_points")
            elif old_l_hashes.get("stuck_points", {}).get(d["id"]) != rh:
                queue(event_id=f"mig:inc:stk:{d['id']}:{rh}", flow_id="stuck", entity_id=d["id"], card_id=f"card_stuck_{d['id']}", event_type="stuck.upserted", payload=d, ts=d["closed_at"] or ts_now, source_tag="migration:inc:stuck_points")
        new_wm_l["mutable_hashes"]["stuck_points"] = stk_hashes

        # sessions (append-only text id)
        seen_ses: list[str] = []
        prior_ses = old_l_seen.get("sessions", set()) if incremental else set()
        for r in lcon.execute("SELECT * FROM sessions ORDER BY created_at, id"):
            d = dict(r)
            seen_ses.append(d["id"])
            if d["id"] not in prior_ses:
                queue(event_id=f"mig:l:ses:{d['id']}", flow_id="session", entity_id=d["id"], card_id=f"card_session_{d['id']}", event_type="session.logged", payload=d, ts=d["created_at"], source_tag="migration:learning.db:sessions")
        new_wm_l["append_seen_ids"]["sessions"] = seen_ses

        # metrics (append-only int id)
        max_met = 0
        min_met = int(old_l_max.get("metrics", 0)) if incremental else -1
        for r in lcon.execute("SELECT * FROM metrics ORDER BY id"):
            d = dict(r)
            max_met = max(max_met, int(d["id"]))
            if int(d["id"]) > min_met:
                queue(event_id=f"mig:l:met:{d['id']}", flow_id="session", entity_id=f"metric:{d['id']}", card_id=f"card_metric_{d['day']}", event_type="metric.logged", payload=d, ts=d["created_at"], source_tag="migration:learning.db:metrics")
        new_wm_l["append_max_id"]["metrics"] = max_met

        # archive_log (append-only int id)
        max_arc = 0
        min_arc = int(old_l_max.get("archive_log", 0)) if incremental else -1
        for r in lcon.execute("SELECT * FROM archive_log ORDER BY id"):
            d = dict(r)
            max_arc = max(max_arc, int(d["id"]))
            if int(d["id"]) > min_arc:
                queue(event_id=f"mig:l:arc:{d['id']}", flow_id="kp", entity_id=d["kp_id"], card_id=f"card_kp_{d['kp_id']}", event_type="kp.archive_logged", payload=d, ts=d["created_at"], source_tag="migration:learning.db:archive_log")
        new_wm_l["append_max_id"]["archive_log"] = max_arc

        # grid_timings (append-only text event_id)
        seen_gt: list[str] = []
        prior_gt = old_l_seen.get("grid_timings", set()) if incremental else set()
        for r in lcon.execute("SELECT * FROM grid_timings ORDER BY created_at, event_id"):
            d = dict(r)
            seen_gt.append(d["event_id"])
            if d["event_id"] not in prior_gt:
                queue(event_id=f"mig:l:gt:{d['event_id']}", flow_id="session", entity_id=f"gt:{d['day']}:{d['grid']}", card_id=f"card_session_{d['day']}", event_type="grid_timing.logged", payload=d, ts=d["created_at"], source_tag="migration:learning.db:grid_timings")
        new_wm_l["append_seen_ids"]["grid_timings"] = seen_gt
    finally:
        lcon.close()

    # === 2. vocab.db ===
    vcon = _ro_connect(vocab_db)
    try:
        new_wm_v: dict = {"mutable_hashes": {}, "append_max_id": {}, "append_seen_picks": []}
        old_v = prior_wm.get("vocab", {})
        old_v_hashes = old_v.get("mutable_hashes", {})
        old_v_max = old_v.get("append_max_id", {})
        old_v_picks = set(old_v.get("append_seen_picks", []))

        word_hashes: dict[str, str] = {}
        for r in vcon.execute("SELECT * FROM words ORDER BY word"):
            d = dict(r)
            ef = exam_freq_map.get(d["word"])
            if ef:
                d.update(ef)
            rh = _row_hash((
                d["word"], d["tier"], d["introduced"], d["due"], d["fsrs_card"],
                d["rev_introduced"], d["rev_due"], d["rev_card"], d["hook"], d["example"],
                d.get("exam_years_covered"), d.get("exam_total_count"), d.get("exam_years_list"),
            ))
            word_hashes[d["word"]] = rh
            if not incremental:
                queue(event_id=f"mig:v:word:{d['word']}", flow_id="vocab", entity_id=f"word:{d['word']}", card_id=f"card_vocab_{d['word']}", event_type="vocab.word_upserted", payload=d, source_tag="migration:vocab.db:words")
            elif old_v_hashes.get("words", {}).get(d["word"]) != rh:
                queue(event_id=f"mig:inc:word:{d['word']}:{rh}", flow_id="vocab", entity_id=f"word:{d['word']}", card_id=f"card_vocab_{d['word']}", event_type="vocab.word_upserted", payload=d, source_tag="migration:inc:words")
        new_wm_v["mutable_hashes"]["words"] = word_hashes

        max_rl = 0
        min_rl = int(old_v_max.get("review_log", 0)) if incremental else -1
        null_duration_count = 0
        for r in vcon.execute("SELECT * FROM review_log ORDER BY id"):
            d = dict(r)
            if d.get("review_duration") is None:
                null_duration_count += 1
            max_rl = max(max_rl, int(d["id"]))
            if int(d["id"]) > min_rl:
                ev_ts = _epoch_to_iso(d.get("review_time"), ts_now)
                queue(event_id=f"mig:v:rlog:{d['id']}", flow_id="vocab", entity_id=f"word:{d['word']}:{d['direction']}", card_id=f"card_vocab_{d['word']}_{d['direction']}", event_type="vocab.graded", payload=d, ts=ev_ts, source_tag="migration:vocab.db:review_log")
        new_wm_v["append_max_id"]["review_log"] = max_rl

        seen_picks: list[str] = []
        for r in vcon.execute("SELECT * FROM today_picks ORDER BY date, kind, word"):
            d = dict(r)
            pkey = f"{d['date']}:{d['kind']}:{d['word']}"
            seen_picks.append(pkey)
            if not incremental or pkey not in old_v_picks:
                pick_ts = f"{d['date']}T08:00:00.000+08:00"
                queue(event_id=f"mig:v:pick:{pkey}", flow_id="vocab", entity_id=f"word:{d['word']}", card_id=f"card_vocab_{d['word']}", event_type="vocab.today_pick_recorded", payload=d, ts=pick_ts, source_tag="migration:vocab.db:today_picks")
        new_wm_v["append_seen_picks"] = seen_picks
    finally:
        vcon.close()

    # === 3. Addendum: exam_freq_original.csv & data/ocr/2021.txt..2026.txt ===
    archived_materials: list[str] = []
    for af in exam_archive_files:
        sha = af["sha256"]
        mid = f"mat_exam_freq_{af['kind']}_{sha[:12]}"
        ev_id = f"mig:mat:exam_freq_original:{af['kind']}:{sha[:12]}"
        queue(
            event_id=ev_id,
            flow_id="materials",
            entity_id=mid,
            card_id=f"card_mat_{mid}",
            event_type="material.registered",
            payload={
                "material_id": mid,
                "path": af["path"],
                "subject": "english",
                "role": "archive_source",
                "complete": True,
                "sha256": sha,
                "triggers": {"consumer": "vocab.V1", "kind": af["kind"]},
            },
            source_tag="migration:addendum:exam_freq_original",
        )
        archived_materials.append(af["name"])

    ocr_found: list[str] = []
    ocr_missing: list[str] = []
    for yr in range(2021, 2027):
        fname = f"{yr}.txt"
        fpath = (ocr_dir / fname) if ocr_dir else None
        if fpath and fpath.exists():
            sha = _sha256_file(fpath)
            mid = f"mat_ocr_en_{yr}_{sha[:12]}"
            queue(
                event_id=f"mig:mat:ocr:en:{yr}:{sha[:12]}",
                flow_id="materials",
                entity_id=mid,
                card_id=f"card_mat_{mid}",
                event_type="material.registered",
                payload={
                    "material_id": mid,
                    "path": str(fpath.resolve()),
                    "subject": "english",
                    "role": "archive_source",
                    "complete": True,
                    "sha256": sha,
                    "triggers": {"consumer": "vocab.V1", "year": yr},
                },
                source_tag=f"migration:addendum:ocr:{yr}",
            )
            ocr_found.append(fname)
        else:
            ocr_missing.append(fname)

    # === 4. Transparent known_gaps record (NEVER fabricate missing history) ===
    gaps_payload = {
        "mastered_kp_count": kp_status_counts.get("已掌握", 0),
        "unreviewed_kp_cards": unreviewed_kp_cards,
        "vocab_review_duration_null_count": null_duration_count,
        "exam_freq_archived_files": archived_materials,
        "ocr_files_migrated": ocr_found,
        "ocr_files_absent_in_source": ocr_missing,
        "note": "历史空缺原样留档不造假；OCR原卷仅在提供--ocr-dir且文件存在时入库",
    }
    gaps_sha = _row_hash((json.dumps(gaps_payload, sort_keys=True, ensure_ascii=False),))
    queue(
        event_id=f"mig:audit:known_gaps:{gaps_sha}",
        flow_id="system",
        entity_id="known_gaps_baseline",
        card_id="card_system_migration",
        event_type="migration.known_gaps",
        payload=gaps_payload,
        source_tag="migration:audit",
    )

    inserted, skipped = store.append_batch(batch)
    proj_counts = rebuild_all(events_db, projections_db)

    watermark = {
        "schema_version": "1.3",
        "updated_at": ts_now,
        "learning_db": str(learning_db.resolve()),
        "vocab_db": str(vocab_db.resolve()),
        "learning": new_wm_l,
        "vocab": new_wm_v,
        "exam_freq_archived_files": exam_archive_files,
        "ocr_files_migrated": ocr_found,
    }
    if watermark_path:
        watermark_path.parent.mkdir(parents=True, exist_ok=True)
        watermark_path.write_text(json.dumps(watermark, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "mode": "incremental" if incremental else "full",
        "events_attempted": len(batch),
        "events_inserted": inserted,
        "events_skipped_idempotent": skipped,
        "projection_counts": proj_counts,
        "exam_freq_words_merged": len(exam_freq_map),
        "ocr_files_migrated": ocr_found,
        "ocr_files_absent": ocr_missing,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Idempotent migration from legacy SQLite DBs to events.db")
    parser.add_argument("--learning-db", type=Path, required=True)
    parser.add_argument("--vocab-db", type=Path, required=True)
    parser.add_argument("--exam-freq-csv", type=Path, default=None)
    parser.add_argument("--ocr-dir", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--watermark", type=Path, default=None)
    parser.add_argument("--incremental", action="store_true")
    args = parser.parse_args(argv)

    ctx = get_runtime(args.data_dir)
    wm = args.watermark or (ctx.data_dir / "migration_watermark.json")
    result = migrate(
        learning_db=args.learning_db,
        vocab_db=args.vocab_db,
        events_db=ctx.events_db,
        projections_db=ctx.projections_db,
        exam_freq_csv=args.exam_freq_csv,
        ocr_dir=args.ocr_dir,
        watermark_path=wm,
        incremental=args.incremental,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
