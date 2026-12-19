"""Deterministic projection engine (projections.db) rebuilt purely from events.db.

Implements v1.3 critical invariants:
- Every projection table can be dropped and deterministically reconstructed from events.db
  via `rebuild_all()`, passing every event through `upcasters.upcast_event()`.
- Day-1 Synthetic Probe Isolation (Build Note #1 & v1.3 Mandatory Gate #15):
  ALL business projection tables physically skip any event with `is_synthetic == True`
  or `payload.get("synthetic") is True`. Synthetic events ONLY land in
  `proj_synthetic_probes` and `proj_watch_health`.
- `verify_synthetic_isolation()` inspects EVERY business projection table individually
  to assert ZERO synthetic leakage.
- `compute_projection_hashes()` produces per-table and global SHA256 digests for
  B5 restore verification (`重放投影全表哈希 == 线上投影哈希`).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from .events import EventRecord, EventStore

BUSINESS_PROJECTION_TABLES = (
    "proj_kps",
    "proj_reviews",
    "proj_review_events",
    "proj_attempts",
    "proj_mistakes",
    "proj_stuck",
    "proj_sessions",
    "proj_metrics",
    "proj_archive_log",
    "proj_grid_timings",
    "proj_vocab",
    "proj_vocab_log",
    "proj_today_picks",
    "proj_materials",
    "proj_material_uses",
    "proj_owes",
    "proj_rest_days",
    "proj_checklists",
    "proj_calibration",
)

SYSTEM_PROJECTION_TABLES = (
    "proj_cards",
    "proj_handoffs",
    "proj_station_metrics",
    "proj_synthetic_probes",
    "proj_watch_health",
    "proj_known_gaps",
    "proj_rules_active",
    "proj_syschanges",
    "proj_intake",
    "proj_capability_attempts",
)

PROJECTIONS_SCHEMA = """
CREATE TABLE proj_cards (
  card_id            TEXT PRIMARY KEY,
  flow_id            TEXT NOT NULL,
  entity_id          TEXT NOT NULL,
  current_station    TEXT NOT NULL,
  entered_flow_at    TEXT NOT NULL,
  entered_station_at TEXT NOT NULL,
  self_report_count  INTEGER NOT NULL DEFAULT 0,
  tags_json          TEXT NOT NULL DEFAULT '[]',
  last_event_seq     INTEGER NOT NULL
);

CREATE TABLE proj_handoffs (
  handoff_id    TEXT PRIMARY KEY,
  from_flow     TEXT NOT NULL,
  from_station  TEXT NOT NULL,
  to_flow       TEXT NOT NULL,
  to_station    TEXT NOT NULL,
  kind          TEXT NOT NULL,
  status        TEXT NOT NULL,
  due_at        TEXT,
  fulfill_probe TEXT NOT NULL DEFAULT '',
  body_json     TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  acked_at      TEXT,
  fulfilled_at  TEXT,
  evidence_json TEXT
);

CREATE TABLE proj_station_metrics (
  flow_id       TEXT NOT NULL,
  station_id    TEXT NOT NULL,
  wip_count     INTEGER NOT NULL DEFAULT 0,
  oldest_ts     TEXT,
  PRIMARY KEY (flow_id, station_id)
);

CREATE TABLE proj_synthetic_probes (
  event_id      TEXT PRIMARY KEY,
  seq           INTEGER NOT NULL,
  ts            TEXT NOT NULL,
  flow_id       TEXT NOT NULL,
  entity_id     TEXT NOT NULL,
  event_type    TEXT NOT NULL,
  payload_json  TEXT NOT NULL
);

CREATE TABLE proj_watch_health (
  key           TEXT PRIMARY KEY,
  status        TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  detail_json   TEXT NOT NULL
);

CREATE TABLE proj_known_gaps (
  gap_id        TEXT PRIMARY KEY,
  recorded_at   TEXT NOT NULL,
  detail_json   TEXT NOT NULL
);

CREATE TABLE proj_rules_active (
  proposal_id   TEXT PRIMARY KEY,
  rule_version  INTEGER NOT NULL DEFAULT 0,
  target_flow   TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL,
  section_hash  TEXT NOT NULL DEFAULT '',
  detail_json   TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE proj_syschanges (
  change_id     TEXT PRIMARY KEY,
  title         TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL,
  detail_json   TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE proj_intake (
  item_id       TEXT PRIMARY KEY,
  name          TEXT NOT NULL DEFAULT '',
  category      TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL,
  detail_json   TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE proj_capability_attempts (
  capability_id TEXT PRIMARY KEY,
  outcome       TEXT NOT NULL,
  reason        TEXT NOT NULL DEFAULT '',
  recorded_at   TEXT NOT NULL
);

-- === Business projection tables (MUST NEVER contain synthetic events) ===

CREATE TABLE proj_kps (
  kp_id         TEXT PRIMARY KEY,
  title         TEXT NOT NULL,
  subject       TEXT NOT NULL,
  description   TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL,
  evidence      TEXT NOT NULL DEFAULT '',
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE proj_reviews (
  kp_id            TEXT PRIMARY KEY,
  next_due_at      TEXT,
  streak_ok        INTEGER NOT NULL DEFAULT 0,
  streak_fail      INTEGER NOT NULL DEFAULT 0,
  last_result      TEXT,
  last_reviewed_at TEXT,
  fsrs_card        TEXT NOT NULL DEFAULT ''
);

CREATE TABLE proj_review_events (
  id          INTEGER PRIMARY KEY,
  kp_id       TEXT NOT NULL,
  rating      INTEGER,
  result      TEXT,
  hint_level  INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL
);

CREATE TABLE proj_attempts (
  event_id    TEXT PRIMARY KEY,
  kp_id       TEXT,
  question    TEXT NOT NULL DEFAULT '',
  answer      TEXT NOT NULL DEFAULT '',
  result      TEXT NOT NULL DEFAULT '',
  hint_level  INTEGER NOT NULL DEFAULT 0,
  created_at  TEXT NOT NULL,
  method      TEXT NOT NULL DEFAULT '',
  method_ok   INTEGER,
  verdict     TEXT NOT NULL DEFAULT ''
);

CREATE TABLE proj_mistakes (
  event_id    TEXT PRIMARY KEY,
  kp_id       TEXT,
  category    TEXT NOT NULL DEFAULT '',
  cause       TEXT NOT NULL DEFAULT '',
  correction  TEXT NOT NULL DEFAULT '',
  created_at  TEXT NOT NULL
);

CREATE TABLE proj_stuck (
  id          TEXT PRIMARY KEY,
  kp_id       TEXT,
  subject     TEXT NOT NULL,
  title       TEXT NOT NULL,
  detail      TEXT NOT NULL DEFAULT '',
  status      TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  closed_at   TEXT,
  recheck_at  TEXT
);

CREATE TABLE proj_sessions (
  id          TEXT PRIMARY KEY,
  subject     TEXT NOT NULL DEFAULT '',
  summary     TEXT NOT NULL DEFAULT '',
  created_at  TEXT NOT NULL
);

CREATE TABLE proj_metrics (
  id          INTEGER PRIMARY KEY,
  name        TEXT NOT NULL,
  value       REAL,
  note        TEXT NOT NULL DEFAULT '',
  day         TEXT NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE TABLE proj_archive_log (
  id          INTEGER PRIMARY KEY,
  kp_id       TEXT NOT NULL,
  prev_status TEXT NOT NULL,
  action      TEXT NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE TABLE proj_grid_timings (
  event_id    TEXT PRIMARY KEY,
  day         TEXT NOT NULL,
  grid        TEXT NOT NULL,
  started_at  TEXT,
  ended_at    TEXT,
  minutes     REAL NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE TABLE proj_vocab (
  word                  TEXT PRIMARY KEY,
  phonetic              TEXT NOT NULL DEFAULT '',
  meaning               TEXT NOT NULL DEFAULT '',
  fsrs_card             TEXT NOT NULL DEFAULT '',
  introduced            INTEGER NOT NULL DEFAULT 0,
  due                   TEXT,
  example               TEXT NOT NULL DEFAULT '',
  hook                  TEXT NOT NULL DEFAULT '',
  rev_card              TEXT NOT NULL DEFAULT '',
  rev_introduced        INTEGER NOT NULL DEFAULT 0,
  rev_due               TEXT,
  tier                  INTEGER NOT NULL DEFAULT 4,
  exam_years_covered    INTEGER,
  exam_total_count      INTEGER,
  exam_years_list       TEXT NOT NULL DEFAULT '',
  exam_year_counts_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE proj_vocab_log (
  id              INTEGER PRIMARY KEY,
  card_id         INTEGER,
  word            TEXT NOT NULL,
  direction       TEXT NOT NULL,
  review_time     INTEGER NOT NULL,
  review_rating   INTEGER NOT NULL,
  review_state    INTEGER,
  review_duration INTEGER
);

CREATE TABLE proj_today_picks (
  date  TEXT NOT NULL,
  word  TEXT NOT NULL,
  kind  TEXT NOT NULL,
  PRIMARY KEY (date, word, kind)
);

CREATE TABLE proj_materials (
  material_id   TEXT PRIMARY KEY,
  path          TEXT NOT NULL,
  subject       TEXT NOT NULL DEFAULT '',
  role          TEXT NOT NULL,
  complete      INTEGER NOT NULL DEFAULT 1,
  sha256        TEXT NOT NULL,
  triggers_json TEXT NOT NULL DEFAULT '{}',
  created_at    TEXT NOT NULL
);

CREATE TABLE proj_material_uses (
  use_id      TEXT PRIMARY KEY,
  material_id TEXT NOT NULL,
  session_id  TEXT NOT NULL DEFAULT '',
  kp_id       TEXT NOT NULL DEFAULT '',
  ts          TEXT NOT NULL
);

CREATE TABLE proj_owes (
  owe_key     TEXT PRIMARY KEY,
  day         TEXT NOT NULL,
  check_name  TEXT NOT NULL,
  reason      TEXT NOT NULL,
  note        TEXT NOT NULL DEFAULT '',
  substep     TEXT NOT NULL DEFAULT '',
  words_json  TEXT NOT NULL DEFAULT '[]',
  expires_at  TEXT NOT NULL
);

CREATE TABLE proj_rest_days (
  day        TEXT PRIMARY KEY,
  note       TEXT NOT NULL DEFAULT '',
  marked_at  TEXT NOT NULL
);

CREATE TABLE proj_checklists (
  filename    TEXT PRIMARY KEY,
  day         TEXT,
  subject     TEXT,
  kps_json    TEXT NOT NULL DEFAULT '[]',
  total       INTEGER NOT NULL DEFAULT 0,
  unchecked   INTEGER NOT NULL DEFAULT 0,
  defer_until TEXT,
  defer_count INTEGER NOT NULL DEFAULT 0,
  defer_choice TEXT
);

CREATE TABLE proj_calibration (
  event_id          TEXT PRIMARY KEY,
  entity_id         TEXT NOT NULL,
  predicted_score   REAL,
  actual_score      REAL,
  calibration_delta REAL,
  ts                TEXT NOT NULL
);
"""


def _apply_event(con: sqlite3.Connection, ev: EventRecord) -> None:
    p = ev.payload

    # === HARD DAY-1 SYNTHETIC ISOLATION ===
    # Synthetic events NEVER touch any business projection table.
    if ev.is_synthetic or bool(p.get("synthetic")):
        con.execute(
            """
            INSERT OR REPLACE INTO proj_synthetic_probes
              (event_id, seq, ts, flow_id, entity_id, event_type, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ev.event_id,
                ev.seq,
                ev.ts,
                ev.flow_id,
                ev.entity_id,
                ev.event_type,
                json.dumps(p, ensure_ascii=False, sort_keys=True),
            ),
        )
        con.execute(
            """
            INSERT OR REPLACE INTO proj_watch_health (key, status, updated_at, detail_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                f"synthetic_probe:{ev.flow_id}",
                "ok",
                ev.ts,
                json.dumps({"last_event_id": ev.event_id, "event_type": ev.event_type}, ensure_ascii=False),
            ),
        )
        return

    # --- System projections ---
    if ev.event_type == "station.passed":
        cur = con.execute(
            "SELECT entered_flow_at, self_report_count, tags_json FROM proj_cards WHERE card_id = ?",
            (ev.card_id,),
        ).fetchone()
        entered_flow = cur[0] if cur else ev.ts
        sr_count = (cur[1] if cur else 0) + (1 if ev.evidence_kind == "self_report" else 0)
        tags_json = cur[2] if cur else "[]"
        con.execute(
            """
            INSERT OR REPLACE INTO proj_cards
              (card_id, flow_id, entity_id, current_station, entered_flow_at,
               entered_station_at, self_report_count, tags_json, last_event_seq)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ev.card_id,
                ev.flow_id,
                ev.entity_id,
                ev.station_to or ev.station_from or "UNKNOWN",
                entered_flow,
                ev.ts,
                sr_count,
                tags_json,
                ev.seq,
            ),
        )
        return

    if ev.event_type == "handoff.created":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_handoffs
              (handoff_id, from_flow, from_station, to_flow, to_station, kind,
               status, due_at, fulfill_probe, body_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?)
            """,
            (
                p["handoff_id"],
                p["from_flow"],
                p["from_station"],
                p["to_flow"],
                p["to_station"],
                p["kind"],
                p.get("due_at"),
                p.get("fulfill_probe", ""),
                json.dumps(p.get("body", {}), ensure_ascii=False, sort_keys=True),
                ev.ts,
            ),
        )
        return

    if ev.event_type == "handoff.acked":
        con.execute(
            "UPDATE proj_handoffs SET status = 'acked', acked_at = ? WHERE handoff_id = ?",
            (ev.ts, p["handoff_id"]),
        )
        return

    if ev.event_type == "handoff.fulfilled":
        con.execute(
            "UPDATE proj_handoffs SET status = 'fulfilled', fulfilled_at = ?, evidence_json = ? WHERE handoff_id = ?",
            (ev.ts, json.dumps(p.get("evidence", {}), ensure_ascii=False, sort_keys=True), p["handoff_id"]),
        )
        return

    if ev.event_type == "migration.known_gaps":
        con.execute(
            "INSERT OR REPLACE INTO proj_known_gaps (gap_id, recorded_at, detail_json) VALUES (?, ?, ?)",
            (ev.entity_id, ev.ts, json.dumps(p, ensure_ascii=False, sort_keys=True)),
        )
        return

    if ev.event_type in ("rule.proposed", "rule.published", "rule.rejected", "rule.activated", "rule.regressed"):
        status_map = {
            "rule.proposed": "proposed",
            "rule.published": "published",
            "rule.rejected": "rejected",
            "rule.activated": "activated",
            "rule.regressed": "regressed",
        }
        cur = con.execute(
            "SELECT rule_version, target_flow, section_hash FROM proj_rules_active WHERE proposal_id = ?",
            (ev.entity_id,),
        ).fetchone()
        rver = int(p.get("rule_version") if p.get("rule_version") is not None else (cur[0] if cur else 0))
        tflow = p.get("target_flow") or (cur[1] if cur else "")
        shash = p.get("section_hash") or (cur[2] if cur else "")
        con.execute(
            """
            INSERT OR REPLACE INTO proj_rules_active
              (proposal_id, rule_version, target_flow, status, section_hash, detail_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (ev.entity_id, rver, tflow, status_map[ev.event_type], shash, json.dumps(p, ensure_ascii=False, sort_keys=True), ev.ts),
        )
        return

    if ev.event_type in (
        "syschange.contract_extracted",
        "syschange.sandbox_built",
        "syschange.tests_passed",
        "syschange.reconciled",
        "syschange.published",
        "syschange.first_run_verified",
        "syschange.rolled_back",
    ):
        cur = con.execute("SELECT title FROM proj_syschanges WHERE change_id = ?", (ev.entity_id,)).fetchone()
        title = p.get("title") or (cur[0] if cur else "")
        con.execute(
            "INSERT OR REPLACE INTO proj_syschanges (change_id, title, status, detail_json, updated_at) VALUES (?, ?, ?, ?, ?)",
            (ev.entity_id, title, ev.event_type.split(".", 1)[1], json.dumps(p, ensure_ascii=False, sort_keys=True), ev.ts),
        )
        return

    if ev.event_type in ("intake.registered", "intake.pilot_output", "intake.pilot_paused", "intake.reviewed", "intake.graduated", "intake.retired"):
        cur = con.execute("SELECT name, category FROM proj_intake WHERE item_id = ?", (ev.entity_id,)).fetchone()
        name = p.get("name") or (cur[0] if cur else "")
        cat = p.get("category") or (cur[1] if cur else "")
        con.execute(
            "INSERT OR REPLACE INTO proj_intake (item_id, name, category, status, detail_json, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (ev.entity_id, name, cat, ev.event_type.split(".", 1)[1], json.dumps(p, ensure_ascii=False, sort_keys=True), ev.ts),
        )
        return

    if ev.event_type == "capability.attempted":
        con.execute(
            "INSERT OR REPLACE INTO proj_capability_attempts (capability_id, outcome, reason, recorded_at) VALUES (?, ?, ?, ?)",
            (p["capability_id"], p["outcome"], p.get("reason") or "", ev.ts),
        )
        return

    # --- Business projections (guaranteed non-synthetic) ---
    et = ev.event_type
    if et == "kp.upserted":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_kps
              (kp_id, title, subject, description, status, evidence, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["kp_id"],
                p["title"],
                p["subject"],
                p.get("description") or "",
                p["status"],
                p.get("evidence") or "",
                p["created_at"],
                p["updated_at"],
            ),
        )
    elif et == "kp.review_state_upserted":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_reviews
              (kp_id, next_due_at, streak_ok, streak_fail, last_result, last_reviewed_at, fsrs_card)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["kp_id"],
                p.get("next_due_at"),
                int(p.get("streak_ok") or 0),
                int(p.get("streak_fail") or 0),
                p.get("last_result"),
                p.get("last_reviewed_at"),
                p.get("fsrs_card") or "",
            ),
        )
    elif et == "kp.review_logged":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_review_events
              (id, kp_id, rating, result, hint_level, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (p["id"], p["kp_id"], p.get("rating"), p.get("result"), int(p.get("hint_level") or 0), p["created_at"]),
        )
    elif et == "attempt.logged":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_attempts
              (event_id, kp_id, question, answer, result, hint_level, created_at, method, method_ok, verdict)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["event_id"],
                p.get("kp_id"),
                p.get("question") or "",
                p.get("answer") or "",
                p.get("result") or "",
                int(p.get("hint_level") or 0),
                p["created_at"],
                p.get("method") or "",
                p.get("method_ok"),
                p.get("verdict") or "",
            ),
        )
    elif et == "mistake.logged":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_mistakes
              (event_id, kp_id, category, cause, correction, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                p["event_id"],
                p.get("kp_id"),
                p.get("category") or "",
                p.get("cause") or "",
                p.get("correction") or "",
                p["created_at"],
            ),
        )
    elif et == "stuck.upserted":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_stuck
              (id, kp_id, subject, title, detail, status, created_at, closed_at, recheck_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["id"],
                p.get("kp_id"),
                p["subject"],
                p["title"],
                p.get("detail") or "",
                p["status"],
                p["created_at"],
                p.get("closed_at"),
                p.get("recheck_at"),
            ),
        )
    elif et == "session.logged":
        con.execute(
            "INSERT OR REPLACE INTO proj_sessions (id, subject, summary, created_at) VALUES (?, ?, ?, ?)",
            (p["id"], p.get("subject") or "", p.get("summary") or "", p["created_at"]),
        )
    elif et == "metric.logged":
        con.execute(
            "INSERT OR REPLACE INTO proj_metrics (id, name, value, note, day, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (p["id"], p["name"], p.get("value"), p.get("note") or "", p["day"], p["created_at"]),
        )
    elif et == "kp.archive_logged":
        con.execute(
            "INSERT OR REPLACE INTO proj_archive_log (id, kp_id, prev_status, action, created_at) VALUES (?, ?, ?, ?, ?)",
            (p["id"], p["kp_id"], p["prev_status"], p["action"], p["created_at"]),
        )
    elif et == "grid_timing.logged":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_grid_timings
              (event_id, day, grid, started_at, ended_at, minutes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["event_id"],
                p["day"],
                p["grid"],
                p.get("started_at"),
                p.get("ended_at"),
                float(p["minutes"]),
                p["created_at"],
            ),
        )
    elif et == "vocab.word_upserted":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_vocab
              (word, phonetic, meaning, fsrs_card, introduced, due, example, hook,
               rev_card, rev_introduced, rev_due, tier, exam_years_covered,
               exam_total_count, exam_years_list, exam_year_counts_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["word"],
                p.get("phonetic") or "",
                p.get("meaning") or "",
                p.get("fsrs_card") or "",
                int(p.get("introduced") or 0),
                p.get("due"),
                p.get("example") or "",
                p.get("hook") or "",
                p.get("rev_card") or "",
                int(p.get("rev_introduced") or 0),
                p.get("rev_due"),
                int(p.get("tier") or 4),
                p.get("exam_years_covered"),
                p.get("exam_total_count"),
                p.get("exam_years_list") or "",
                json.dumps(p.get("exam_year_counts") or {}, ensure_ascii=False, sort_keys=True),
            ),
        )
    elif et == "vocab.graded":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_vocab_log
              (id, card_id, word, direction, review_time, review_rating, review_state, review_duration)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["id"],
                p.get("card_id"),
                p["word"],
                p["direction"],
                int(p["review_time"]),
                int(p["review_rating"]),
                p.get("review_state"),
                p.get("review_duration"),
            ),
        )
    elif et == "vocab.today_pick_recorded":
        con.execute(
            "INSERT OR REPLACE INTO proj_today_picks (date, word, kind) VALUES (?, ?, ?)",
            (p["date"], p["word"], p["kind"]),
        )
    elif et == "material.registered":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_materials
              (material_id, path, subject, role, complete, sha256, triggers_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["material_id"],
                p["path"],
                p.get("subject") or "",
                p["role"],
                1 if p.get("complete", True) else 0,
                p["sha256"],
                json.dumps(p.get("triggers") or {}, ensure_ascii=False, sort_keys=True),
                ev.ts,
            ),
        )
    elif et == "material.used":
        con.execute(
            "INSERT OR REPLACE INTO proj_material_uses (use_id, material_id, session_id, kp_id, ts) VALUES (?, ?, ?, ?, ?)",
            (ev.event_id, p["material_id"], p.get("session_id") or "", p.get("kp_id") or "", ev.ts),
        )
    elif et == "owe.recorded":
        # proj_owes: owe.recorded 插行，owe.cleared 删行（2026-12-18 销账新增）。
        # 事件日志里两条事件都保留，可审计；expiry 仍由读者执行
        #（ops brief 按 `expires_at > now` 分 active/expired）。
        # `substep` has no event field and stays ''.
        con.execute(
            """
            INSERT OR REPLACE INTO proj_owes
              (owe_key, day, check_name, reason, note, substep, words_json, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["owe_key"],
                p["day"],
                p["check_name"],
                p["reason"],
                p.get("note") or "",
                p.get("substep") or "",
                json.dumps(p.get("words") or [], ensure_ascii=False),
                p["expires_at"],
            ),
        )
    elif et == "owe.cleared":
        # 2026-12-18 销账：只删投影行，不动事件日志。重放顺序即追加顺序，
        # cleared 恒在 recorded 之后；若同一 owe_key 之后又重记，recorded
        # 分支会重新插行。
        con.execute("DELETE FROM proj_owes WHERE owe_key = ?", (p["owe_key"],))
    elif et in ("session.opened", "session.closed_audit") and p.get("rest_or_power_save"):
        # proj_rest_days: NO dedicated rest-day marking event exists in the
        # codebase (no `rest_day.marked` producer). The only rest signals in
        # the event log are the session rest flags, so the projection derives
        # from them: L1 `session.opened` with rest_or_power_save="rest" /
        # "power_save", and L5 `session.closed_audit` with
        # rest_or_power_save=True (`ops session-close-check --rest`).
        # `weekly.stage_switched` pause/rest windows are NOT duplicated here:
        # evaluators already read those directly from events.db.
        mode = str(p.get("rest_or_power_save"))
        con.execute(
            "INSERT OR REPLACE INTO proj_rest_days (day, note, marked_at) VALUES (?, ?, ?)",
            (p.get("day") or ev.ts[:10], f"rest_or_power_save={mode}", ev.ts),
        )
    elif et == "session.closed_audit" and not p.get("rest_or_power_save") and not ev.is_synthetic:
        # 2026-12-17 修：已收尾但 L4 缺失的场次（如 12-16）没有 session.logged，
        # 投影侧以收尾审计为准补一行 proj_sessions——只补缺行，绝不覆盖 L4 的实录
        # （subject/summary 未知记空串；created_at 取审计时间，与 L4 行同为收尾时间口径）。
        # 休息审计走上一分支（proj_rest_days），不进场次表；合成探针不进业务投影。
        sid = ev.entity_id
        if sid and not con.execute("SELECT 1 FROM proj_sessions WHERE id = ?", (sid,)).fetchone():
            con.execute(
                "INSERT INTO proj_sessions (id, subject, summary, created_at) VALUES (?, '', '', ?)",
                (sid, ev.ts),
            )
    elif et == "kp.checklist_pulled":
        # proj_checklists: driven by K2 `kp.checklist_pulled` (+ K3 deferral
        # below). SCHEMA MISMATCH (kept, not silently renamed): the table's
        # PK column is named `filename` but no checklist event carries a
        # filename and no code reads this table; the row key is the kp_id.
        # `subject` is looked up from proj_kps when already projected,
        # else ''. A fresh pull resets the deferral state.
        items = [str(x) for x in (p.get("items") or [])]
        subj_row = con.execute("SELECT subject FROM proj_kps WHERE kp_id = ?", (p["kp_id"],)).fetchone()
        con.execute(
            """
            INSERT OR REPLACE INTO proj_checklists
              (filename, day, subject, kps_json, total, unchecked,
               defer_until, defer_count, defer_choice)
            VALUES (?, ?, ?, ?, ?, ?, NULL, 0, NULL)
            """,
            (
                p["kp_id"],
                ev.ts[:10],
                subj_row[0] if subj_row else "",
                json.dumps([p["kp_id"]], ensure_ascii=False),
                len(items),
                len(items),
            ),
        )
    elif et == "kp.checklist_deferred":
        # K3 deferral: update the pulled row; insert a stub row if the pull
        # event is absent (defensive — replay order normally guarantees it).
        cur = con.execute(
            "SELECT total FROM proj_checklists WHERE filename = ?", (p["kp_id"],)
        ).fetchone()
        if cur is None:
            unc = int(p.get("unchecked_count") or 0)
            con.execute(
                """
                INSERT INTO proj_checklists
                  (filename, day, subject, kps_json, total, unchecked,
                   defer_until, defer_count, defer_choice)
                VALUES (?, ?, '', ?, ?, ?, ?, ?, ?)
                """,
                (
                    p["kp_id"],
                    ev.ts[:10],
                    json.dumps([p["kp_id"]], ensure_ascii=False),
                    unc,
                    unc,
                    p.get("defer_until"),
                    int(p.get("defer_count") or 0),
                    p.get("defer_choice"),
                ),
            )
        else:
            con.execute(
                """
                UPDATE proj_checklists
                   SET unchecked = ?, defer_until = ?, defer_count = ?, defer_choice = ?
                 WHERE filename = ?
                """,
                (
                    int(p.get("unchecked_count") or 0),
                    p.get("defer_until"),
                    int(p.get("defer_count") or 0),
                    p.get("defer_choice"),
                    p["kp_id"],
                ),
            )
    elif et == "calibration.delta_recorded":
        con.execute(
            """
            INSERT OR REPLACE INTO proj_calibration
              (event_id, entity_id, predicted_score, actual_score, calibration_delta, ts)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                ev.event_id,
                ev.entity_id,
                p.get("predicted_score"),
                p.get("actual_score"),
                p.get("calibration_delta"),
                ev.ts,
            ),
        )


def rebuild_all(events_db: Path | str, projections_db: Path | str) -> dict[str, int]:
    """Drop & deterministically rebuild projections.db solely from events.db."""
    store = EventStore(events_db)
    events = store.iter_events(include_synthetic=True, upcast=True)

    p_path = Path(projections_db)
    p_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = p_path.with_name(f".{p_path.name}.rebuild.tmp")
    if tmp.exists():
        tmp.unlink()

    con = sqlite3.connect(tmp, timeout=10.0)
    try:
        con.executescript(PROJECTIONS_SCHEMA)
        for ev in events:
            _apply_event(con, ev)

        # Recompute station WIP metrics from proj_cards
        con.execute(
            """
            INSERT OR REPLACE INTO proj_station_metrics (flow_id, station_id, wip_count, oldest_ts)
            SELECT flow_id, current_station, COUNT(*), MIN(entered_station_at)
            FROM proj_cards
            GROUP BY flow_id, current_station
            """
        )
        con.commit()

        counts = {}
        for tbl in (*BUSINESS_PROJECTION_TABLES, *SYSTEM_PROJECTION_TABLES):
            counts[tbl] = int(con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
    finally:
        con.close()

    tmp.replace(p_path)
    return counts


def compute_projection_hashes(projections_db: Path | str) -> tuple[str, dict[str, str]]:
    """Return (global_sha256, per_table_sha256) for B5 restore & replay verification."""
    p_path = Path(projections_db)
    uri = p_path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        per_table: dict[str, str] = {}
        overall = hashlib.sha256()
        all_tables = sorted((*BUSINESS_PROJECTION_TABLES, *SYSTEM_PROJECTION_TABLES))
        for tbl in all_tables:
            h = hashlib.sha256()
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{tbl}")')]
            order_by = ", ".join(f'"{c}"' for c in cols)
            for row in con.execute(f'SELECT * FROM "{tbl}" ORDER BY {order_by}'):
                h.update(json.dumps(list(row), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                h.update(b"\n")
            digest = h.hexdigest()
            per_table[tbl] = digest
            overall.update(f"{tbl}:{digest}\n".encode("utf-8"))
        return overall.hexdigest(), per_table
    finally:
        con.close()


def verify_synthetic_isolation(events_db: Path | str, projections_db: Path | str) -> list[str]:
    """v1.3 Mandatory Gate #15: verify EVERY business projection table has 0 synthetic rows.

    Returns a list of violation descriptions (empty list == PASS).
    """
    store = EventStore(events_db)
    syn_events = [e for e in store.iter_events(include_synthetic=True, upcast=False) if e.is_synthetic]
    if not syn_events:
        return []

    syn_ids = {e.event_id for e in syn_events}
    syn_entities = {e.entity_id for e in syn_events}
    syn_words = {str(e.payload.get("word")) for e in syn_events if e.payload.get("word")}
    syn_kps = {str(e.payload.get("kp_id")) for e in syn_events if e.payload.get("kp_id")}
    syn_mats = {str(e.payload.get("material_id")) for e in syn_events if e.payload.get("material_id")}
    markers = syn_ids | syn_entities | syn_words | syn_kps | syn_mats
    markers.discard("")

    p_path = Path(projections_db)
    uri = p_path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=10.0)
    violations: list[str] = []
    try:
        for tbl in BUSINESS_PROJECTION_TABLES:
            rows = con.execute(f'SELECT * FROM "{tbl}"').fetchall()
            for r in rows:
                row_vals = {str(v) for v in r if v is not None}
                leaked = row_vals & markers
                if leaked:
                    violations.append(f"业务投影表 {tbl} 泄漏合成探针标识: {sorted(leaked)[:3]}")
                    break
    finally:
        con.close()
    return violations
