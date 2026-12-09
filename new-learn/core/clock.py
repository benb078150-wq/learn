"""Asia/Shanghai clock with virtual clock support (STUDY_CLOCK=mock)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    # Deterministic UTC+8 fallback when OS/Python lacks tzdata (e.g. bare Windows)
    TZ = timezone(timedelta(hours=8))


def now_local() -> datetime:
    """Return current Asia/Shanghai datetime, honoring STUDY_CLOCK=mock."""
    if os.environ.get("STUDY_CLOCK", "").strip().lower() == "mock":
        clock_file = os.environ.get("STUDY_CLOCK_FILE")
        if not clock_file:
            raise RuntimeError("STUDY_CLOCK=mock 要求同时设置 STUDY_CLOCK_FILE")
        raw = json.loads(Path(clock_file).read_text(encoding="utf-8"))
        dt = datetime.fromisoformat(raw["now"])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return dt.astimezone(TZ)
    return datetime.now(TZ)


def now_iso_ms() -> str:
    """Return Asia/Shanghai ISO8601 timestamp with millisecond precision."""
    return now_local().isoformat(timespec="milliseconds")


def today_ymd() -> str:
    return now_local().date().isoformat()


# Clean aliases
TZ_SHANGHAI = TZ
now_dt = now_local
