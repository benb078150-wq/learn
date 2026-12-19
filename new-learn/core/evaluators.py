"""Read-only self-evaluators computing real mechanism inputs from events.db & projections.db (fix-2026-12 Batch 1).

Eliminates caller-fed / manually stubbed inputs for production Watch & Weekly flows:
1. `compute_condition_states()`       -> D1 conditional_triggered expected-event truth map (4 items)
2. `compute_duty_readings()`          -> D3 fixed-threshold duty checkup real measurements (9 items)
3. `compute_silence_inputs()`         -> D4 prev_state, planned pause/rest flag & days_without_ben_input
4. `compute_calendar_and_prompt_count()` -> D2 weekly M1 calendar_blocks & today's sent prompt count
5. `compute_w1_inputs()`              -> W1 subject mastery_prob/sample_count, 14d due dates & thermometer stats

Strictly read-only (opens SQLite with `?mode=ro`); never mutates any ledger or projection.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from .clock import TZ_SHANGHAI, now_dt, today_ymd
from .events import EventStore
from .fsrs_adapter import retrievability
from .runtime import CONFIG_DIR

SUBJECTS = ("math", "english", "computer", "chinese")
DEFAULT_EXAM_WEIGHT = 100.0
MOCK2_DATES = frozenset({"2027-01-13", "2027-01-14"})


def _ro_connect(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SHANGHAI)
    return dt.astimezone(TZ_SHANGHAI)


def _is_planned_pause_or_rest(events_db: Path, projections_db: Path, day: str) -> bool:
    if day in MOCK2_DATES:
        return True
    pcon = _ro_connect(projections_db)
    if pcon is not None:
        try:
            row = pcon.execute("SELECT 1 FROM proj_rest_days WHERE day = ?", (day,)).fetchone()
            if row is not None:
                return True
        except sqlite3.Error:
            pass
        finally:
            pcon.close()
    if events_db.exists():
        store = EventStore(events_db)
        for ev in store.iter_events(include_synthetic=False, upcast=False):
            if ev.event_type == "weekly.stage_switched":
                stage = str(ev.payload.get("stage", "")).lower()
                if "pause" in stage or "rest" in stage or "spring_festival" in stage:
                    start_d = str(ev.payload.get("start_day") or ev.ts[:10])
                    end_d = str(ev.payload.get("end_day") or start_d)
                    if start_d <= day <= end_d:
                        return True
    return False


def _fsrs_optimizer_deps_installed() -> bool:
    return (
        importlib.util.find_spec("torch") is not None
        and importlib.util.find_spec("fsrs_optimizer") is not None
    )


def _monthly_two_days_since(pcon: sqlite3.Connection, cur_date: date) -> tuple[int | None, int | None]:
    cold_max: str | None = None
    essay_max: str | None = None
    for r in pcon.execute("SELECT name, day FROM proj_metrics"):
        nm = (r["name"] or "").lower()
        d = (r["day"] or "")[:10]
        if not d:
            continue
        if "cold_test" in nm or "冷测" in nm:
            if cold_max is None or d > cold_max:
                cold_max = d
        if "essay" in nm or "大作文" in nm:
            if essay_max is None or d > essay_max:
                essay_max = d
    cold_days = (cur_date - date.fromisoformat(cold_max)).days if cold_max else None
    essay_days = (cur_date - date.fromisoformat(essay_max)).days if essay_max else None
    return cold_days, essay_days


def compute_condition_states(
    events_db: Path | str,
    projections_db: Path | str,
    *,
    now: datetime | None = None,
) -> dict[str, bool]:
    """Evaluator #1: compute real boolean states for all 5 conditional_triggered expected events."""
    cur = now or now_dt()
    day = cur.date().isoformat()
    edb, pdb = Path(events_db), Path(projections_db)

    is_pause = _is_planned_pause_or_rest(edb, pdb, day)
    has_due_recheck_or_mastered = False
    monthly_due = True
    vocab_log_count = 0

    pcon = _ro_connect(pdb)
    if pcon is not None:
        try:
            stk_due = pcon.execute(
                "SELECT COUNT(*) FROM proj_stuck WHERE status = 'rechecking' AND recheck_at IS NOT NULL AND substr(recheck_at,1,10) <= ?",
                (day,),
            ).fetchone()[0]
            kp_m_due = pcon.execute(
                "SELECT COUNT(*) FROM proj_kps k JOIN proj_reviews r ON k.kp_id = r.kp_id "
                "WHERE k.status = '已掌握' AND r.next_due_at IS NOT NULL AND substr(r.next_due_at,1,10) <= ?",
                (day,),
            ).fetchone()[0]
            has_due_recheck_or_mastered = (int(stk_due) + int(kp_m_due)) > 0

            cold_days, essay_days = _monthly_two_days_since(pcon, cur.date())
            monthly_due = (cold_days is None or cold_days >= 28) or (essay_days is None or essay_days >= 28)

            vocab_log_count = int(pcon.execute("SELECT COUNT(*) FROM proj_vocab_log").fetchone()[0])
        finally:
            pcon.close()

    # 2026-12-11 单子修法：场次开着但没锁队 → 盯守报出来。
    # 条件不用 session.opened：2026-12-11 晚实测场次开着却没有 session.opened
    # 事件（开场没走 L1 落盘），用“今天已有背词动作”作场次开着的实测信号。
    vocab_active_today = False
    queue_locked_today = False
    if edb.exists():
        store = EventStore(edb)
        for ev in store.iter_events(include_synthetic=False, upcast=False):
            if ev.ts[:10] != day:
                continue
            if ev.event_type in ("vocab.graded", "vocab.relearn_completed"):
                vocab_active_today = True
            elif ev.event_type == "vocab.queue_locked" and ev.payload.get("date") == day:
                queue_locked_today = True

    return {
        "exp_cond_vocab_graded": not is_pause,
        "exp_cond_kp_review_sparse": has_due_recheck_or_mastered,
        "exp_cond_monthly_two_metrics": monthly_due,
        "exp_cond_fsrs_param_fit": (vocab_log_count >= 400) and _fsrs_optimizer_deps_installed(),
        "exp_cond_vocab_queue_locked": vocab_active_today and not queue_locked_today,
    }


def compute_duty_readings(
    events_db: Path | str,
    projections_db: Path | str,
    *,
    now: datetime | None = None,
    grace_days: int = 7,
) -> list[dict]:
    """Evaluator #2: compute all 9 D3 duty checklist readings directly from events.db & projections.db."""
    cur = now or now_dt()
    edb, pdb = Path(events_db), Path(projections_db)
    cutoff_7d = (cur - timedelta(days=7)).isoformat()
    cutoff_14d = (cur - timedelta(days=14)).isoformat()
    cutoff_7d_day = (cur.date() - timedelta(days=7)).isoformat()

    # Event-level metrics
    r1_checked = 0
    r1_pulled_same_day = 0
    passed_7d = 0
    self_rep_7d = 0
    alerts_14d = 0
    actionable_alerts_14d = 0
    earliest_event_ts: datetime | None = None

    if edb.exists():
        store = EventStore(edb)
        for ev in store.iter_events(include_synthetic=False, upcast=False):
            ev_dt = _parse_iso(ev.ts)
            if earliest_event_ts is None or ev_dt < earliest_event_ts:
                earliest_event_ts = ev_dt
            if ev.event_type == "vocab.graded" and ev.ts >= cutoff_14d:
                if int(ev.payload.get("review_rating") or 0) == 1 and "due_after" in ev.payload:
                    r1_checked += 1
                    if str(ev.payload["due_after"])[:10] <= ev.ts[:10]:
                        r1_pulled_same_day += 1
            elif ev.event_type == "station.passed" and ev.ts >= cutoff_7d:
                passed_7d += 1
                if ev.evidence_kind == "self_report":
                    self_rep_7d += 1
            elif ev.event_type == "handoff.created" and ev.payload.get("kind") == "escalation" and ev.ts >= cutoff_14d:
                alerts_14d += 1
                body = ev.payload.get("body") or {}
                if (body.get("remediation_action") or "").strip():
                    actionable_alerts_14d += 1

    system_age_days = ((cur - earliest_event_ts).total_seconds() / 86400.0) if earliest_event_ts else 0.0
    past_grace = system_age_days >= float(grace_days)

    same_day_pull_rate = round(r1_pulled_same_day / r1_checked, 4) if r1_checked > 0 else 1.0
    self_report_ok_score = round(1.0 - (self_rep_7d / passed_7d), 4) if passed_7d > 0 else 1.0
    alert_action_rate = round(actionable_alerts_14d / alerts_14d, 4) if alerts_14d > 0 else 1.0

    # Projection-level metrics
    kp_fed_cards = 0
    kp_mastered = 0
    session_metric_rate = 1.0
    monthly_score = 0.0
    weak_he_rate = 1.0
    active_mat_rate = 1.0

    pcon = _ro_connect(pdb)
    if pcon is not None:
        try:
            kp_fed_cards = int(
                pcon.execute("SELECT COUNT(*) FROM proj_reviews WHERE last_reviewed_at IS NOT NULL AND last_reviewed_at != ''").fetchone()[0]
            )
            kp_mastered = int(pcon.execute("SELECT COUNT(*) FROM proj_kps WHERE status = '已掌握'").fetchone()[0])

            # Active study days in last 7 days vs days having both session & metric
            att_days = {
                r[0] for r in pcon.execute("SELECT DISTINCT substr(created_at,1,10) FROM proj_attempts WHERE substr(created_at,1,10) >= ?", (cutoff_7d_day,))
            }
            v_days: set[str] = set()
            for (rt_ms,) in pcon.execute("SELECT review_time FROM proj_vocab_log"):
                sec = float(rt_ms) / 1000.0 if float(rt_ms) >= 1e12 else float(rt_ms)
                d_str = datetime.fromtimestamp(sec, tz=TZ_SHANGHAI).date().isoformat()
                if d_str >= cutoff_7d_day:
                    v_days.add(d_str)
            active_days = att_days | v_days
            if active_days:
                ses_days = {r[0] for r in pcon.execute("SELECT DISTINCT substr(created_at,1,10) FROM proj_sessions WHERE substr(created_at,1,10) >= ?", (cutoff_7d_day,))}
                met_days = {r[0] for r in pcon.execute("SELECT DISTINCT day FROM proj_metrics WHERE day >= ?", (cutoff_7d_day,))}
                complete_days = active_days & ses_days & met_days
                session_metric_rate = round(len(complete_days) / len(active_days), 4)

            cold_days, essay_days = _monthly_two_days_since(pcon, cur.date())
            monthly_score = (0.5 if (cold_days is not None and cold_days < 28) else 0.0) + (
                0.5 if (essay_days is not None and essay_days < 28) else 0.0
            )

            r1_words = [r[0] for r in pcon.execute("SELECT DISTINCT word FROM proj_vocab_log WHERE review_rating = 1")]
            if r1_words:
                ph = ",".join("?" for _ in r1_words)
                ok_he = sum(
                    1
                    for r in pcon.execute(f"SELECT hook, example FROM proj_vocab WHERE word IN ({ph})", tuple(r1_words))
                    if (r["hook"] or "").strip() and (r["example"] or "").strip()
                )
                weak_he_rate = round(ok_he / len(r1_words), 4)

            active_mats = [
                r[0] for r in pcon.execute("SELECT material_id FROM proj_materials WHERE role = 'active_binding' AND complete = 1")
            ]
            if active_mats:
                ph = ",".join("?" for _ in active_mats)
                used_14d = {
                    r[0]
                    for r in pcon.execute(
                        f"SELECT DISTINCT material_id FROM proj_material_uses WHERE material_id IN ({ph}) AND ts >= ?",
                        (*active_mats, cutoff_14d),
                    )
                }
                active_mat_rate = round(len(used_14d) / len(active_mats), 4)
        finally:
            pcon.close()

    return [
        {"id": "vocab_fsrs_same_day_pull", "value": same_day_pull_rate, "min_threshold": 1.0, "overdue_grace_exceeded": past_grace},
        {"id": "kp_fsrs_fed_cards", "value": float(kp_fed_cards), "min_threshold": 1.0, "overdue_grace_exceeded": past_grace},
        {"id": "session_metric_continuity", "value": session_metric_rate, "min_threshold": 1.0, "overdue_grace_exceeded": past_grace},
        {"id": "kp_mastered_count", "value": float(kp_mastered), "min_threshold": 1.0, "overdue_grace_exceeded": past_grace},
        {"id": "monthly_two_items_freshness", "value": monthly_score, "min_threshold": 1.0, "overdue_grace_exceeded": past_grace},
        {"id": "weak_word_hook_example_rate", "value": weak_he_rate, "min_threshold": 0.95, "overdue_grace_exceeded": past_grace},
        {"id": "active_materials_14d_usage_rate", "value": active_mat_rate, "min_threshold": 0.5, "overdue_grace_exceeded": past_grace},
        {"id": "self_report_ratio_ok", "value": self_report_ok_score, "min_threshold": 0.70, "overdue_grace_exceeded": past_grace},
        {"id": "alert_actionability_rate", "value": alert_action_rate, "min_threshold": 1.0, "overdue_grace_exceeded": past_grace},
    ]


def compute_silence_inputs(
    events_db: Path | str,
    projections_db: Path | str,
    *,
    now: datetime | None = None,
) -> dict:
    """Evaluator #3: compute D4 prev_state, planned pause/rest flag & days_without_ben_input."""
    cur = now or now_dt()
    day = cur.date().isoformat()
    edb, pdb = Path(events_db), Path(projections_db)

    prev_state = "normal"
    last_ben_ts: datetime | None = None
    earliest_ts: datetime | None = None
    if edb.exists():
        store = EventStore(edb)
        for ev in store.iter_events(include_synthetic=False, upcast=False):
            dt = _parse_iso(ev.ts)
            if earliest_ts is None or dt < earliest_ts:
                earliest_ts = dt
            if ev.event_type == "watch.silence_state_updated":
                prev_state = str(ev.payload.get("next_state") or "normal")
            if ev.actor == "ben":
                if last_ben_ts is None or dt > last_ben_ts:
                    last_ben_ts = dt

    # 若账本已有非合成事件但从未记录过 actor="ben"，不静默返回 0（fail-open 盲区），
    # 而是以最早事件时间起算无 Ben 输入天数；同时透出 has_ben_input 标记。
    ref_ts = last_ben_ts or earliest_ts
    days_without_ben = int((cur - ref_ts).total_seconds() // 86400) if ref_ts else 0
    return {
        "prev_state": prev_state,
        "is_planned_pause_or_rest": _is_planned_pause_or_rest(edb, pdb, day),
        "days_without_ben_input": max(0, days_without_ben),
        "has_ben_input": last_ben_ts is not None,
    }


def compute_calendar_and_prompt_count(
    events_db: Path | str,
    *,
    day: str | None = None,
) -> dict:
    """Evaluator #4: extract latest M1 weekly calendar_blocks and count today's sent proactive prompts."""
    d = day or today_ymd()
    edb = Path(events_db)
    latest_blocks: list[dict] = []
    sent_today = 0

    if edb.exists():
        store = EventStore(edb)
        for ev in store.iter_events(include_synthetic=False, upcast=False):
            if ev.event_type == "material.calendar_updated":
                latest_blocks = list(ev.payload.get("calendar_blocks") or [])
            elif ev.event_type == "watch.prompt_queued" and ev.ts[:10] == d:
                if ev.payload.get("decision") == "send_now":
                    sent_today += 1

    return {"day": d, "calendar_blocks": latest_blocks, "prompts_sent_today": sent_today}


def compute_w1_inputs(
    projections_db: Path | str,
    *,
    day: str | None = None,
    now: datetime | None = None,
    ops_settings_path: Path | None = None,
) -> dict:
    """Evaluator #5: compute W1 subject_states, 14-day due forecast list & 7-day vocab thermometer stats."""
    cur = now or now_dt()
    d = day or cur.date().isoformat()
    base_date = date.fromisoformat(d)
    end_14d = (base_date + timedelta(days=13)).isoformat()
    cutoff_7d_ts = int((cur - timedelta(days=7)).timestamp())

    pcon = _ro_connect(Path(projections_db))
    due_dates_14d: list[str] = []
    subject_states: list[dict] = []
    thermo_total = 0
    thermo_pass = 0

    if pcon is not None:
        try:
            for subj in SUBJECTS:
                # 1. KP FSRS retrievability on reviewed KPs
                retentions: list[float] = []
                for (fc,) in pcon.execute(
                    "SELECT r.fsrs_card FROM proj_kps k JOIN proj_reviews r ON k.kp_id = r.kp_id "
                    "WHERE k.subject = ? AND k.status != '已归档' AND r.last_reviewed_at IS NOT NULL AND r.last_reviewed_at != ''",
                    (subj,),
                ):
                    if (fc or "").strip():
                        retentions.append(retrievability(fc, cur))

                # 2. Attempts accuracy on subject
                att_rows = pcon.execute(
                    "SELECT a.result FROM proj_attempts a JOIN proj_kps k ON a.kp_id = k.kp_id WHERE k.subject = ?",
                    (subj,),
                ).fetchall()
                att_n = len(att_rows)
                att_ok = sum(1 for (res,) in att_rows if res == "right")

                # 3. For english, also include introduced vocab FSRS retrievability
                vocab_rets: list[float] = []
                if subj == "english":
                    for (fc,) in pcon.execute("SELECT fsrs_card FROM proj_vocab WHERE introduced = 1 AND fsrs_card != ''"):
                        vocab_rets.append(retrievability(fc, cur))

                samples = len(retentions) + att_n + len(vocab_rets)
                if samples == 0:
                    # Honest uninformative prior (0.5) with sample_count=1 -> widest uncertainty interval
                    mastery_prob = 0.5
                    sample_count = 1
                else:
                    parts: list[float] = []
                    if retentions:
                        parts.append(sum(retentions) / len(retentions))
                    if att_n:
                        parts.append(att_ok / att_n)
                    if vocab_rets:
                        parts.append(sum(vocab_rets) / len(vocab_rets))
                    mastery_prob = round(sum(parts) / len(parts), 4)
                    sample_count = samples

                subject_states.append(
                    {
                        "subject": subj,
                        "exam_weight": DEFAULT_EXAM_WEIGHT,
                        "mastery_prob": mastery_prob,
                        "sample_count": sample_count,
                    }
                )

            # 14-day due dates (vocab fwd + rev + KP)
            for (due_v,) in pcon.execute("SELECT due FROM proj_vocab WHERE introduced = 1 AND due IS NOT NULL"):
                dd = str(due_v)[:10]
                if d <= dd <= end_14d:
                    due_dates_14d.append(dd)
            for (rdue_v,) in pcon.execute("SELECT rev_due FROM proj_vocab WHERE rev_introduced = 1 AND rev_due IS NOT NULL"):
                dd = str(rdue_v)[:10]
                if d <= dd <= end_14d:
                    due_dates_14d.append(dd)
            for (kdue,) in pcon.execute(
                "SELECT r.next_due_at FROM proj_reviews r JOIN proj_kps k ON r.kp_id = k.kp_id "
                "WHERE k.status != '已归档' AND r.next_due_at IS NOT NULL"
            ):
                dd = str(kdue)[:10]
                if d <= dd <= end_14d:
                    due_dates_14d.append(dd)

            # 7-day forward vocab thermometer stats
            for rt_raw, rating in pcon.execute("SELECT review_time, review_rating FROM proj_vocab_log WHERE direction = 'fwd'"):
                sec = int(float(rt_raw) / 1000.0) if float(rt_raw) >= 1e12 else int(rt_raw)
                if sec >= cutoff_7d_ts:
                    thermo_total += 1
                    if int(rating) >= 3:
                        thermo_pass += 1
        finally:
            pcon.close()
    else:
        subject_states = [
            {"subject": s, "exam_weight": DEFAULT_EXAM_WEIGHT, "mastery_prob": 0.5, "sample_count": 1}
            for s in SUBJECTS
        ]

    # Days since last quota adjustment from ops_settings.json
    settings_file = ops_settings_path or (CONFIG_DIR / "ops_settings.json")
    days_since_adj = 999
    is_currently_cut = False
    if settings_file.exists():
        cfg = json.loads(settings_file.read_text(encoding="utf-8"))
        eff = (cfg.get("effective_date") or "")[:10]
        if eff:
            days_since_adj = max(0, (base_date - date.fromisoformat(eff)).days)
        is_currently_cut = int(cfg.get("daily_new_quota", 12)) < 12

    return {
        "day": d,
        "subject_states": subject_states,
        "due_dates_14d": sorted(due_dates_14d),
        "thermometer_stats": {
            "accuracy_7d": round(thermo_pass / thermo_total, 4) if thermo_total > 0 else 0.0,
            "sample_count": thermo_total,
            "days_since_last_adjust": days_since_adj,
            "is_currently_cut": is_currently_cut,
        },
    }
