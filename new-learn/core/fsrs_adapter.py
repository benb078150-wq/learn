"""FSRS-6 scheduling adapter for Vocab & KP flows (Blueprint v1.3).

- Grading REQUIRES the real `fsrs` library (py-fsrs 6.3.3). If the library is
  missing, `review_card` raises instead of silently computing fake numbers:
  the old hand-rolled fallback (fixed S multipliers / D steps) is deleted, it
  was not FSRS-6 and it wrote non-FSRS values into real cards.
- `retrievability()` uses the library's own `get_card_retrievability` when
  available; without the library it uses the FSRS-6 default formula
  R = (1 + factor*t/S)^(-w20), factor = 0.9^(-1/w20) - 1, w20 = 0.1542,
  with integer elapsed days -- the same numbers the library computes.
- Enforces both 2026-12-08 live-system fixes permanently:
  1. Vocab side: rating == 1 ALWAYS pulls `due` back to today (same-day relearn).
  2. KP side: attempt outcome maps wrong->1, hinted_right->2, independent_right->3,
     interval strictly capped at 14 days, and provides `retrievability()` for triage
     sorting from lowest to highest predicted retention.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone

from .clock import TZ_SHANGHAI, now_dt

try:
    from fsrs import Card as _PyFsrsCard, Rating as _PyFsrsRating, Scheduler as _PyFsrsScheduler

    HAS_PY_FSRS = True
except Exception:
    HAS_PY_FSRS = False

DEFAULT_DESIRED_RETENTION = 0.9
KP_MAX_INTERVAL_DAYS = 14

# Learning/relearning steps: OFF, by decision -- restored to the old system's
# explicit configuration (vocab.py:114 / learn.py:83, both
# `learning_steps=(), relearning_steps=()`).
# - Ben 2026-12-06 ruling: keep as-is; none of the three alternatives won
#   (A/B did not fix Good skipping a day; C pushed Again/Hard back to +0 days,
#   which collides with the day-granular due column). Revisit at personal
#   fitting with review_log data, as that ruling promised.
# - Re-decided 2026-12-10 by Muse on Ben's delegation ("那就看你的吧"):
#   keep steps off. Same-day consolidation is handled by the process (the
#   2026-12-08 same-day relearn list), not by the scheduler. The rebuild had
#   silently dropped this configuration and run the library default instead.
LEARNING_STEPS: tuple = ()
RELEARNING_STEPS: tuple = ()

# FSRS-6 default forgetting-curve constants (py-fsrs 6.3.3 defaults):
# w20 = 0.1542, factor = 0.9^(-1/w20) - 1, decay = -w20. R(S, S) == 0.9 by construction.
_FSRS6_W20 = 0.1542
_FSRS6_FACTOR = 0.9 ** (-1.0 / _FSRS6_W20) - 1.0
_FSRS6_DECAY = -_FSRS6_W20


def _make_scheduler(**extra):
    """Single source for the Scheduler configuration: retention 0.9, steps off
    (see LEARNING_STEPS above), plus any per-call extra (e.g. maximum_interval)."""
    if not HAS_PY_FSRS:
        raise RuntimeError(
            "py-fsrs 未安装，无法建调度器：装回 fsrs==6.3.3 再跑，"
            "不许用手写公式替算（2026-12-10 假调度器教训）"
        )
    kwargs = {
        "desired_retention": DEFAULT_DESIRED_RETENTION,
        "learning_steps": LEARNING_STEPS,
        "relearning_steps": RELEARNING_STEPS,
    }
    kwargs.update(extra)
    return _PyFsrsScheduler(**kwargs)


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


def _fsrs6_retrievability_formula(stability: float, elapsed_days: int) -> float:
    """FSRS-6 default forgetting curve with integer elapsed days."""
    return math.pow(1.0 + _FSRS6_FACTOR * (elapsed_days / float(stability)), _FSRS6_DECAY)


def retrievability(card_json: str, now: datetime | None = None) -> float:
    """Compute FSRS predicted retention R(t, S) in [0.0, 1.0]. Unreviewed cards return 0.0 (highest triage priority)."""
    if not card_json or not card_json.strip():
        return 0.0
    data = validate_card_json(card_json)
    stability = data.get("stability")
    last_review = data.get("last_review")
    if stability is None or not last_review or float(stability) <= 0:
        return 0.0
    cur = now or now_dt()
    if HAS_PY_FSRS:
        try:
            card = _PyFsrsCard.from_dict(data)
        except Exception:
            # Card dicts without a library-shaped card_id (e.g. synthetic
            # test cards) fall through to the identical FSRS-6 formula below.
            card = None
        if card is not None:
            r = _make_scheduler().get_card_retrievability(card, cur.astimezone(timezone.utc))
            return round(max(0.0, min(1.0, float(r))), 6)
    elapsed_days = max(0, (cur - _parse_dt(last_review, cur)).days)
    r = _fsrs6_retrievability_formula(float(stability), elapsed_days)
    return round(max(0.0, min(1.0, r)), 6)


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

    Requires the real py-fsrs library. If it is missing, raises instead of
    computing substitute numbers (fail loud, never fake FSRS values).
    """
    if rating not in (1, 2, 3, 4):
        raise ValueError(f"FSRS 评分必须在 1..4，收到: {rating!r}")
    if not HAS_PY_FSRS:
        raise RuntimeError(
            "py-fsrs 未安装，拒绝评分：装回 fsrs==6.3.3 再评，"
            "不许用手写公式替算（2026-12-10 假调度器教训）"
        )
    cur = now or now_dt()
    data = validate_card_json(card_json) if (card_json and card_json.strip()) else json.loads(new_card_json(cur))
    if "state" not in data:
        if not data:
            # Empty card ('{}') = word never given a card: grade it as a new card.
            data = json.loads(new_card_json(cur))
        elif data.get("stability") is not None or data.get("last_review"):
            # Legacy partial KP card (stability/last_review only): complete it
            # as a Review-state card so the real stability is kept, not discarded.
            data = dict(data)
            if data.get("card_id") is None:
                data["card_id"] = int(datetime.now(timezone.utc).timestamp() * 1000) % 10**13
            data["state"] = 2
            data.setdefault("step", None)
            data.setdefault("difficulty", None)
            data.setdefault("due", data.get("last_review") or cur.isoformat())
            data.setdefault("last_review", None)
        else:
            raise ValueError("FSRS 卡 JSON 缺少 state，无法评分")
    elif data.get("card_id") is None:
        # Library-shaped cards always carry an int card_id; a missing one is
        # not a scheduling input, so fill it rather than failing the session.
        data = dict(data)
        data["card_id"] = int(datetime.now(timezone.utc).timestamp() * 1000) % 10**13

    kwargs = {}
    if max_interval_days is not None:
        kwargs["maximum_interval"] = int(max_interval_days)
    sched = _make_scheduler(**kwargs)
    rating_map = {
        1: _PyFsrsRating.Again,
        2: _PyFsrsRating.Hard,
        3: _PyFsrsRating.Good,
        4: _PyFsrsRating.Easy,
    }
    if data.get("state") == 2 and data.get("stability") is not None and data.get("difficulty") is None:
        # Legacy partial KP card (stability but no difficulty): the library
        # asserts difficulty is not None for Review cards, so fill it with
        # the library's own initial difficulty for this rating. Stability kept.
        data = dict(data)
        data["difficulty"] = sched._initial_difficulty(rating=rating_map[rating], clamp=True)
    card = _PyFsrsCard.from_dict(data)
    # py-fsrs requires review_datetime to be timezone-aware UTC.
    updated_card, _ = sched.review_card(card, rating_map[rating], cur.astimezone(timezone.utc))
    out = updated_card.to_dict()
    due_dt = _parse_dt(out.get("due"), cur)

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
