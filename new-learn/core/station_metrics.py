"""Per-station WIP & dwell-time metrics calculator (v1.3 Section 7.3 & 3.5)."""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime
from pathlib import Path

from .clock import TZ_SHANGHAI, now_dt
from .flows import load_all_flows


def _parse_ts(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SHANGHAI)
    return dt.astimezone(TZ_SHANGHAI)


def compute_station_flow_metrics(
    projections_db: Path | str,
    flows_dir: Path | None = None,
    *,
    now: datetime | None = None,
) -> list[dict]:
    """Compute WIP count, avg/max/p90 dwell hours, and overdue count for every active station."""
    cur_now = now or now_dt()
    flows = load_all_flows(flows_dir)
    sla_map: dict[tuple[str, str], float | None] = {}
    for fid, flow in flows.items():
        for st in flow.get("stations", []):
            sla_h = (st.get("timeout") or {}).get("sla_hours")
            sla_map[(fid, st["station_id"])] = float(sla_h) if sla_h is not None else None

    p_path = Path(projections_db)
    if not p_path.exists():
        return []
    uri = p_path.resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=10.0)
    try:
        rows = con.execute(
            "SELECT card_id, flow_id, current_station, entered_station_at FROM proj_cards"
        ).fetchall()
    finally:
        con.close()

    buckets: dict[tuple[str, str], list[float]] = {}
    for _cid, fid, sid, entered_at in rows:
        age_h = max(0.0, (cur_now - _parse_ts(entered_at)).total_seconds() / 3600.0)
        buckets.setdefault((fid, sid), []).append(age_h)

    results: list[dict] = []
    for (fid, sid), ages in sorted(buckets.items()):
        ages_sorted = sorted(ages)
        n = len(ages_sorted)
        p90_idx = min(n - 1, max(0, math.ceil(0.9 * n) - 1))
        sla_h = sla_map.get((fid, sid))
        overdue = sum(1 for a in ages_sorted if sla_h is not None and a > sla_h)
        results.append(
            {
                "flow_id": fid,
                "station_id": sid,
                "wip_count": n,
                "avg_age_h": round(sum(ages_sorted) / n, 2),
                "max_age_h": round(ages_sorted[-1], 2),
                "p90_age_h": round(ages_sorted[p90_idx], 2),
                "sla_hours": sla_h,
                "overdue_count": overdue,
            }
        )
    return results
