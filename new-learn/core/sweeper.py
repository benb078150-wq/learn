"""Business-agnostic sweeper: timeouts, WIP, expected events, handoffs & prompt policy (v1.3 Section 3.5).

Enforces v1.3 prompt & watch specifications:
- Prompt timing: fixed + event moments ONLY (no routine learning [Design Decision]).
- Weekly calendar avoidance: reads weekly schedule calendar events ingested via materials.M1
  (`material.calendar_updated`) to avoid `class` and `sleep` windows — never hardcoded.
- Daily interrupt cap (default 3/day); overflow deferred to next session opening.
- If-then phrase style (implementation intention).
- Expected events: splits `unconditional_periodic` vs `conditional_triggered`; NEVER marks
  absent when trigger condition is unmet; supports tightened first-7-days grace period.
  Cold-start rule (2026-12-10): an unconditional event type NEVER seen is NOT missing
  until its first full period+grace has elapsed since the switch
  (`config/runtime.json` switch_record.switched_at) — a biweekly review cannot be
  "missing" one day after the switch. Such items are reported as `not_yet_due`,
  never as `missing`.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .clock import TZ_SHANGHAI, now_dt
from .events import EventStore
from .flows import load_all_flows
from .handoff import create_handoff
from .runtime import CONFIG_DIR
from .station_metrics import compute_station_flow_metrics


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SHANGHAI)
    return dt.astimezone(TZ_SHANGHAI)


def switch_time() -> datetime | None:
    """新系统切换点（config/runtime.json switch_record.switched_at）；读不到返回 None。

    冷启动判据的锚点：D3/W4/W5/D6 这类新流在旧系统里不存在，其首个截止期
    从切换点起算，不从迁移来的旧事件账起算。
    """
    try:
        cfg = json.loads((CONFIG_DIR / "runtime.json").read_text(encoding="utf-8"))
        raw = (cfg.get("switch_record") or {}).get("switched_at")
        return _parse_iso(raw) if raw else None
    except Exception:
        return None


def is_valid_if_then_prompt(text: str) -> bool:
    """Validate implementation-intention if-then format (Chinese or English)."""
    t = text.strip()
    if not t:
        return False
    has_cn = ("如果" in t) and ("我就" in t or "就" in t)
    low = t.lower()
    has_en = ("if " in low) and ("then " in low)
    return has_cn or has_en


def is_blocked_by_calendar(now: datetime, calendar_blocks: list[dict]) -> tuple[bool, str]:
    """Check if `now` falls inside any weekly-schedule `class` or `sleep` block (from M1)."""
    for blk in calendar_blocks:
        kind = (blk.get("kind") or "").lower()
        if kind not in ("class", "sleep"):
            continue
        start = _parse_iso(blk["start"])
        end = _parse_iso(blk["end"])
        if start <= now < end:
            return True, f"命中当周课表/日历避让窗口({kind}: {blk.get('label', '')})"
    return False, ""


def evaluate_prompt_delivery(
    *,
    prompt_text: str,
    trigger_kind: str,
    now: datetime,
    calendar_blocks: list[dict],
    prompts_sent_today: int,
    daily_cap: int = 3,
) -> dict:
    """Decide whether a proactive prompt may be sent now or must be deferred to next opening."""
    if trigger_kind not in ("fixed_time", "event_moment"):
        return {
            "decision": "reject",
            "reason": f"非法提问时刻类型 {trigger_kind!r}（仅允许 fixed_time 或 event_moment，不做作息学习）",
        }
    if not is_valid_if_then_prompt(prompt_text):
        return {
            "decision": "reject",
            "reason": "提问句式不符合 if-then 一键成约规范（须含「如果...就...」）",
        }
    blocked, reason = is_blocked_by_calendar(now, calendar_blocks)
    if blocked:
        return {"decision": "defer_to_opening", "reason": reason}
    if prompts_sent_today >= daily_cap:
        return {
            "decision": "defer_to_opening",
            "reason": f"已达每日打扰上限 ({prompts_sent_today}/{daily_cap})，并入下次开场清单",
        }
    return {"decision": "send_now", "reason": "ok"}


def check_expected_events(
    store: EventStore,
    *,
    expected_events_path: Path | None = None,
    now: datetime | None = None,
    first_7_days: bool = False,
    condition_states: dict[str, bool] | None = None,
) -> dict:
    """Evaluate expected_events.json against events.db and aggregate local missing list.

    `condition_states` maps expected_event `id` -> True (condition met, event expected)
    or False (condition unmet -> NEVER report missing). Defaults to False for
    `conditional_triggered` entries unless explicitly True.
    """
    cur_now = now or now_dt()
    exp_path = expected_events_path or (CONFIG_DIR / "expected_events.json")
    cfg = json.loads(exp_path.read_text(encoding="utf-8"))
    cond_map = condition_states or {}

    # Latest timestamp per event_type (excluding synthetic unless event_type itself is probe)
    latest_by_type: dict[str, datetime] = {}
    if store.db_path.exists():
        for ev in store.iter_events(include_synthetic=True, upcast=False):
            if ev.is_synthetic and ev.event_type != "watch.synthetic_probe_passed":
                continue
            ts = _parse_iso(ev.ts)
            prev = latest_by_type.get(ev.event_type)
            if prev is None or ts > prev:
                latest_by_type[ev.event_type] = ts

    missing: list[dict] = []
    skipped_unmet: list[str] = []
    healthy: list[str] = []
    not_yet_due: list[dict] = []
    switched_at = switch_time()

    for item in cfg.get("expected_events", []):
        eid = item["id"]
        etype = item["event_type"]
        cat = item["category"]
        if cat == "conditional_triggered" and not cond_map.get(eid, False):
            skipped_unmet.append(eid)
            continue

        period_h = float(item["period_hours"])
        grace_h = float(item["first_7d_grace_hours"] if first_7_days else item["grace_hours"])
        max_age_h = period_h + grace_h
        last_ts = latest_by_type.get(etype)

        if last_ts is None:
            # 从未出现过：只有在切换点起已满一个完整周期+宽限，才算缺席；
            # 否则是首个截止期还没到（冷启动），记 not_yet_due，不报 missing。
            if switched_at is not None:
                age_since_switch_h = round((cur_now - switched_at).total_seconds() / 3600.0, 2)
                if age_since_switch_h < max_age_h:
                    not_yet_due.append(
                        {
                            "id": eid,
                            "event_type": etype,
                            "producer": f"{item['producer_flow']}.{item['producer_station']}",
                            "age_since_switch_hours": age_since_switch_h,
                            "first_due_in_hours": round(max_age_h - age_since_switch_h, 2),
                        }
                    )
                    continue
            age_h = None
            is_missing = True
        else:
            age_h = round((cur_now - last_ts).total_seconds() / 3600.0, 2)
            is_missing = age_h > max_age_h

        if is_missing:
            missing.append(
                {
                    "id": eid,
                    "event_type": etype,
                    "producer": f"{item['producer_flow']}.{item['producer_station']}",
                    "age_hours": age_h,
                    "allowed_hours": max_age_h,
                    "first_7_days": first_7_days,
                }
            )
        else:
            healthy.append(eid)

    return {
        "checked_at": cur_now.isoformat(),
        "first_7_days": first_7_days,
        "healthy_count": len(healthy),
        "skipped_condition_unmet": skipped_unmet,
        "not_yet_due": not_yet_due,
        "missing": missing,
        "all_ok": len(missing) == 0,
    }


def sweep_cards_and_handoffs(
    store: EventStore,
    projections_db: Path | str,
    *,
    flows_dir: Path | None = None,
    now: datetime | None = None,
    calendar_blocks: list[dict] | None = None,
    prompts_sent_today: int = 0,
    daily_cap: int = 3,
) -> dict:
    """Scan proj_cards for SLA breaches and proj_handoffs for overdue tickets."""
    cur_now = now or now_dt()
    flows = load_all_flows(flows_dir)
    cal = calendar_blocks or []
    wip_metrics = compute_station_flow_metrics(projections_db, flows_dir, now=cur_now)

    p_path = Path(projections_db)
    overdue_cards: list[dict] = []
    overdue_handoffs: list[dict] = []
    prompts_queued: list[dict] = []
    sent_counter = prompts_sent_today

    if p_path.exists():
        uri = p_path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=10.0)
        try:
            for cid, fid, eid, sid, entered_at in con.execute(
                "SELECT card_id, flow_id, entity_id, current_station, entered_station_at FROM proj_cards"
            ):
                flow = flows.get(fid)
                if not flow:
                    continue
                st = next((s for s in flow["stations"] if s["station_id"] == sid), None)
                if not st:
                    continue
                sla_h = (st.get("timeout") or {}).get("sla_hours")
                if sla_h is None:
                    continue
                age_h = (cur_now - _parse_iso(entered_at)).total_seconds() / 3600.0
                if age_h > float(sla_h):
                    item = {
                        "card_id": cid,
                        "flow_id": fid,
                        "entity_id": eid,
                        "station_id": sid,
                        "age_hours": round(age_h, 2),
                        "sla_hours": float(sla_h),
                        "action": st["timeout"]["action"],
                        "terminal_target": st["timeout"]["terminal_target"],
                    }
                    overdue_cards.append(item)
                    if flow.get("block") == "learning":
                        prompt_text = f"如果现在有空，我就先处理 {fid}.{sid} 超时项（{eid}）？[一键确认成约]"
                        ev_res = evaluate_prompt_delivery(
                            prompt_text=prompt_text,
                            trigger_kind="fixed_time",
                            now=cur_now,
                            calendar_blocks=cal,
                            prompts_sent_today=sent_counter,
                            daily_cap=daily_cap,
                        )
                        if ev_res["decision"] == "send_now":
                            sent_counter += 1
                        prompts_queued.append({"card_id": cid, "prompt": prompt_text, **ev_res})
                        store.append(
                            flow_id="watch",
                            entity_id=cid,
                            card_id=f"card_watch_prompt_{cid}",
                            event_type="watch.prompt_queued",
                            station_from="D2",
                            station_to="D2",
                            actor="clock",
                            evidence_kind="system",
                            payload={"card_id": cid, "prompt": prompt_text, **ev_res},
                        )

            for hid, ff, fs, tf, ts_st, kind, status, due_at in con.execute(
                "SELECT handoff_id, from_flow, from_station, to_flow, to_station, kind, status, due_at "
                "FROM proj_handoffs WHERE status IN ('open', 'acked') AND due_at IS NOT NULL"
            ):
                if cur_now > _parse_iso(due_at):
                    overdue_handoffs.append(
                        {
                            "handoff_id": hid,
                            "from": f"{ff}.{fs}",
                            "to": f"{tf}.{ts_st}",
                            "kind": kind,
                            "status": status,
                            "due_at": due_at,
                        }
                    )
                    create_handoff(
                        store,
                        from_flow="watch",
                        from_station="D2",
                        to_flow="watch",
                        to_station="D5",
                        kind="escalation",
                        payload={
                            "overdue_handoff_id": hid,
                            "remediation_action": f"催办或核查逾期交接单 {hid} ({ff}.{fs}->{tf}.{ts_st})",
                        },
                        actor="clock",
                    )
        finally:
            con.close()

    # NOTE: watch.swept is written exactly once, by the caller (flows/watch_flow.py
    # d2_sweep_wip_and_timeouts), which owns the run_id evidence the D2 gate checks.
    # This helper must NOT write it too (was double-writing: one here, one in the flow).
    return {
        "wip_metrics": wip_metrics,
        "overdue_cards": overdue_cards,
        "overdue_handoffs": overdue_handoffs,
        "prompts_queued": prompts_queued,
    }
