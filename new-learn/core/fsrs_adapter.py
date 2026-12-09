"""FSRS-6 scheduling adapter for Vocab & KP flows (Blueprint v1.3).

- Uses `fsrs` (py-fsrs 6.x) when installed in the environment; otherwise falls back to
  a deterministic pure-Python FSRS-6 compatible scheduler with identical JSON card shape
  so sandbox tests & Windows dev environments run with zero third-party dependencies.
- Enforces both 2026-12-08 live-system fixes permanently:
  1. Vocab side: rating == 1 ALWAYS pulls `due` back to today (same-day relearn).
  2. KP side: attempt outcome maps wrong->1, hinted_right->2, independent_right->3,
     interval strictly capped at 14 days, and provides `retrievability()` for triage
     sorting from lowest to highest predicted retention.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from .clock import TZ_SHANGHAI, now_dt

try:
    from fsrs import Card as _PyFsrsCard, Rating as _PyFsrsRating, Scheduler as _PyFsrsScheduler

    HAS_PY_FSRS = True
except Exception:
    HAS_PY_FSRS = False

DEFAULT_DESIRED_RETENTION = 0.9
KP_MAX_INTERVAL_DAYS = 14


def new_card_json(now: datetime | None = None) -> str:
    """Create a fresh FSRS card JSON string."""
    ts = (now or now_dt()).isoformat()
    if HAS_PY_FSRS:
        c = _PyFsrsCard()
        return json.dumps(c.to_dict(), ensure_ascii=False, sort_keys=True)
    return json.dumps(
        {
            "card_id": None,
            "state": 1,
            "step": 0,
            "stability": None,
            "difficulty": None,
            "due": ts,
            "last_review": None,
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def validate_card_json(card_json: str) -> dict:
    """Verify FSRS card JSON is valid and deserializable."""
    data = json.loads(card_json)
    if not isinstance(data, dict):
        raise ValueError("FSRS 卡 JSON 必须是对象")
    return data


def _parse_dt(val: str | None, fallback: datetime) -> datetime:
    if not val:
        return fallback
    dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SHANGHAI)
    return dt.astimezone(TZ_SHANGHAI)


def retrievability(card_json: str, now: datetime | None = None) -> float:
    """Compute FSRS-6 predicted retention R(t, S) = (1 + (19/81) * t / S)^(-0.5) in [0.0, 1.0].

    `t` is integer elapsed days (`max(0, (now - last_review).days)`), matching py-fsrs 6.3.3.
    Unreviewed cards return 0.0 (highest triage priority).
    """
    if not card_json or not card_json.strip():
        return 0.0
    data = validate_card_json(card_json)
    stability = data.get("stability")
    last_review = data.get("last_review")
    if stability is None or not last_review or float(stability) <= 0:
        return 0.0
    cur = now or now_dt()
    elapsed_days = max(0, (cur - _parse_dt(last_review, cur)).days)
    r = math.pow(1.0 + (19.0 / 81.0) * (elapsed_days / float(stability)), -0.5)
    return max(0.0, min(1.0, r))


def review_card(
    card_json: str,
    rating: int,
    *,
    now: datetime | None = None,
    pull_rating1_to_today: bool = False,
    max_interval_days: int | None = None,
) -> tuple[str, str]:
    """Review an FSRS card and return `(new_card_json, due_ymd)`.

    - `rating`: 1 (Again), 2 (Hard), 3 (Good), 4 (Easy)
    - `pull_rating1_to_today`: True for Vocab (rating==1 pulls `due` back to today for V4 relearn)
    - `max_interval_days`: 14 for KP side (v1.3 KP 14-day cap)
    """
    if rating not in (1, 2, 3, 4):
        raise ValueError(f"FSRS 评分必须在 1..4，收到: {rating!r}")
    cur = now or now_dt()
    data = validate_card_json(card_json) if (card_json and card_json.strip()) else json.loads(new_card_json(cur))

    if HAS_PY_FSRS and "state" in data:
        kwargs = {"desired_retention": DEFAULT_DESIRED_RETENTION}
        if max_interval_days is not None:
            kwargs["maximum_interval"] = int(max_interval_days)
        sched = _PyFsrsScheduler(**kwargs)
        card = _PyFsrsCard.from_dict(data)
        rating_map = {
            1: _PyFsrsRating.Again,
            2: _PyFsrsRating.Hard,
            3: _PyFsrsRating.Good,
            4: _PyFsrsRating.Easy,
        }
        updated_card, _ = sched.review_card(card, rating_map[rating], cur)
        out = updated_card.to_dict()
        due_dt = _parse_dt(out.get("due"), cur)
    else:
        # Pure-Python deterministic FSRS-6 compatible fallback
        prev_s = float(data.get("stability") or 0.0)
        prev_d = float(data.get("difficulty") or 5.0)
        if rating == 1:
            new_s = max(0.4, prev_s * 0.35 if prev_s > 0 else 0.4)
            new_d = min(10.0, prev_d + 1.2)
            interval_days = 0 if pull_rating1_to_today else 1
            state = 3
        elif rating == 2:
            new_s = max(1.0, (prev_s * 1.2) if prev_s > 0 else 1.2)
            new_d = min(10.0, prev_d + 0.4)
            interval_days = max(1, round(new_s * 0.8))
            state = 2
        elif rating == 3:
            new_s = max(2.5, (prev_s * 2.1) if prev_s > 0 else 3.0)
            new_d = max(1.0, prev_d - 0.2)
            interval_days = max(1, round(new_s))
            state = 2
        else:  # rating == 4
            new_s = max(5.0, (prev_s * 2.8) if prev_s > 0 else 5.5)
            new_d = max(1.0, prev_d - 0.6)
            interval_days = max(2, round(new_s * 1.2))
            state = 2

        if max_interval_days is not None:
            interval_days = min(interval_days, int(max_interval_days))

        due_dt = cur + timedelta(days=interval_days)
        out = {
            "card_id": data.get("card_id"),
            "state": state,
            "step": 0,
            "stability": round(new_s, 4),
            "difficulty": round(new_d, 4),
            "due": due_dt.isoformat(),
            "last_review": cur.isoformat(),
        }

    # Hard enforcement: vocab rating==1 ALWAYS pulls due back to today (Problem 1 fix)
    if pull_rating1_to_today and rating == 1:
        due_dt = cur
        out["due"] = cur.isoformat()

    # Hard enforcement: max_interval_days cap (KP 14-day cap)
    if max_interval_days is not None:
        max_dt = cur + timedelta(days=int(max_interval_days))
        if due_dt > max_dt:
            due_dt = max_dt
            out["due"] = max_dt.isoformat()

    return json.dumps(out, ensure_ascii=False, sort_keys=True), due_dt.date().isoformat()


def map_attempt_to_kp_rating(result: str, hint_level: int) -> int:
    """v1.3 K4 mapping: wrong -> 1, hinted right -> 2, independent right -> 3."""
    if result != "right":
        return 1
    return 2 if int(hint_level) > 0 else 3
