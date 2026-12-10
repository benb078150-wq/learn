"""Flow 10: Watch Flow (盯守流 D1-D6) — Blueprint v1.3.

Enforces:
- D1 (auto_heal=False): 16-cron registry audit + expected_events.json check (splitting
  unconditional_periodic vs conditional_triggered with `trigger_condition` + first-7-day
  tightening) + daily `synthetic: true` probe verified against all 19 business tables.
- D2 (auto_heal=False): WIP & timeout sweeper enforcing fixed+event timing, weekly M1
  calendar avoidance, daily interrupt cap, and if-then phrasing.
- D3 (auto_heal=False): Fixed-threshold + grace-period duty check (9 items: healthy/watchlist/overdue),
  reserving `burn_rate_meta` & `audit_passed` fields (disabled per v1.2/v1.3).
- D4 (auto_heal=False): Real-study-event-only silence & power-save state machine
  (`normal -> silent_48h_asked -> power_save -> recovery_d1 -> recovery_d2 -> normal`).
- D5 (auto_heal=True, HTTP retry only): Mandatory `remediation_action` on every alert,
  per-channel daily budget (L1 <= 5/day, excess merged into digest), >=3d no-Ben-input
  auto-degrade mode (keep Tier-0/提分 only), AND **LOCAL AGGREGATION -> STRICTLY ONE
  external Healthchecks ping (`external_check_count == 1`)**; non_study crons NEVER trigger `/fail`.
- D6 (auto_heal=False): Sandbox small-dose chaos drill (`synthetic: true` only) vs Prod
  monthly announced drill (`announced=True` required — physically forbids random prod faults!).
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from core.adapters import get_adapters
from core.clock import TZ_SHANGHAI, now_dt
from core.events import EventRecord, EventStore, build_reserved_fields
from core.gate import TransitionGate
from core.handoff import create_handoff
from core.projections import rebuild_all, verify_synthetic_isolation
from core.runtime import CONFIG_DIR, FLOWS_DIR, RuntimeContext
from core.sweeper import check_expected_events, sweep_cards_and_handoffs

REAL_STUDY_EVENT_TYPES = frozenset({"attempt.logged", "kp.review_logged", "vocab.graded"})


class WatchFlowError(RuntimeError):
    """Raised when a Watch Flow invariant (unregistered cron, missing remediation, prod random fault) fails."""


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SHANGHAI)
    return dt.astimezone(TZ_SHANGHAI)


class WatchFlow:
    def __init__(
        self,
        store: EventStore,
        ctx: RuntimeContext,
        *,
        flows_dir: Path | None = None,
        schedules_path: Path | None = None,
        expected_events_path: Path | None = None,
    ):
        self.store = store
        self.ctx = ctx
        self.adapters = get_adapters(ctx)
        self.flows_dir = flows_dir or FLOWS_DIR
        self.schedules_path = schedules_path or (CONFIG_DIR / "schedules.json")
        self.expected_events_path = expected_events_path or (CONFIG_DIR / "expected_events.json")
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, run_id: str) -> str:
        return f"card_watch_{run_id}"

    def d1_audit_and_probe(
        self,
        *,
        run_id: str,
        observed_cron_ids: list[str],
        first_7_days: bool = False,
        condition_states: dict[str, bool] | None = None,
        run_synthetic_probe: bool = True,
        now: datetime | None = None,
    ) -> dict:
        """D1 闹钟扫账、预期事件与合成探针."""
        cur = now or now_dt()
        sched_cfg = json.loads(self.schedules_path.read_text(encoding="utf-8"))
        registered_ids = {s["id"] for s in sched_cfg.get("schedules", [])}
        unregistered = sorted(set(observed_cron_ids) - registered_ids)
        if unregistered:
            raise WatchFlowError(f"D1 拒放行：发现未入册的定时任务（补齐问题九防漏登记）: {unregistered}")
        # 反向核对（2026-12-10 新增，只报告不拒放行）：在册 active 但调度器侧
        # 没出现的任务（被悄悄删了/停了）。已过 one_shot_date 的一次性任务豁免。
        active_registered = {s["id"] for s in sched_cfg.get("schedules", []) if s.get("status") == "active"}
        today_str = cur.strftime("%Y-%m-%d")
        for s in sched_cfg.get("schedules", []):
            if s.get("status") == "active" and s.get("one_shot_date") and s["one_shot_date"] < today_str:
                active_registered.discard(s["id"])
        registered_but_not_observed = sorted(active_registered - set(observed_cron_ids))

        exp_report = check_expected_events(
            self.store,
            expected_events_path=self.expected_events_path,
            now=cur,
            first_7_days=first_7_days,
            condition_states=condition_states,
        )
        for m in exp_report["missing"]:
            self.store.append(
                flow_id="watch",
                entity_id=m["id"],
                card_id=self._card_id(run_id),
                event_type="expected_event.missing",
                station_from="D1",
                station_to="D5",
                actor="clock",
                evidence_kind="verified",
                ts=cur.isoformat(),
                payload=m,
            )

        probe_ok = True
        if run_synthetic_probe:
            self.store.append(
                flow_id="vocab",
                entity_id="word:__d1_daily_probe__:fwd",
                card_id="card_d1_daily_probe",
                event_type="vocab.graded",
                actor="clock",
                evidence_kind="system",
                synthetic=True,
                ts=cur.isoformat(),
                payload={
                    "id": 999997,
                    "word": "__d1_daily_probe__",
                    "direction": "fwd",
                    "review_time": int(cur.timestamp()),
                    "review_rating": 3,
                },
            )
            rebuild_all(self.ctx.events_db, self.ctx.projections_db)
            violations = verify_synthetic_isolation(self.ctx.events_db, self.ctx.projections_db)
            if violations:
                probe_ok = False
                raise WatchFlowError(f"D1 每日合成探针污染业务投影：{violations}")
            self.store.append(
                flow_id="watch",
                entity_id=run_id,
                card_id=self._card_id(run_id),
                event_type="watch.synthetic_probe_passed",
                station_from="D1",
                station_to="D1",
                actor="clock",
                evidence_kind="verified",
                ts=cur.isoformat(),
                payload={"run_id": run_id, "business_tables_clean": True},
            )

        self.store.append(
            flow_id="watch",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="watch.registry_audited",
            station_from="D1",
            station_to="D1",
            actor="clock",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "run_id": run_id,
                "registered_crons": len(registered_ids),
                "unregistered_crons": 0,
                "registered_but_not_observed": registered_but_not_observed,
                "missing_expected_count": len(exp_report["missing"]),
                "skipped_condition_unmet": exp_report["skipped_condition_unmet"],
                "synthetic_probe_ok": probe_ok,
            },
        )
        to_st = "D5" if exp_report["missing"] else "D2"
        self.gate.try_advance(
            flow_id="watch", entity_id=run_id, card_id=self._card_id(run_id), from_station="D1", to_station=to_st
        )
        return {
            "run_id": run_id,
            "registered_crons": len(registered_ids),
            "registered_but_not_observed": registered_but_not_observed,
            "expected_report": exp_report,
            "synthetic_probe_ok": probe_ok,
            "next_station": to_st,
        }

    def d2_sweep_wip_and_timeouts(
        self,
        *,
        run_id: str,
        calendar_blocks: list[dict] | None = None,
        prompts_sent_today: int = 0,
        now: datetime | None = None,
    ) -> dict:
        """D2 站流量与超时扫账."""
        cur = now or now_dt()
        res = sweep_cards_and_handoffs(
            self.store,
            self.ctx.projections_db,
            flows_dir=self.flows_dir,
            now=cur,
            calendar_blocks=calendar_blocks,
            prompts_sent_today=prompts_sent_today,
        )
        self.store.append(
            flow_id="watch",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="watch.swept",
            station_from="D2",
            station_to="D2",
            actor="clock",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"run_id": run_id, "overdue_cards": len(res["overdue_cards"]), "overdue_handoffs": len(res["overdue_handoffs"])},
        )
        self.gate.try_advance(
            flow_id="watch", entity_id=run_id, card_id=self._card_id(run_id), from_station="D2", to_station="D5"
        )
        return res

    def d3_duty_checkup(
        self,
        *,
        report_id: str,
        mechanism_readings: list[dict],
        now: datetime | None = None,
    ) -> dict:
        """D3 履职体检 (固定阈值+宽限期; burn_rate_meta reserved disabled per v1.2/v1.3).

        Each reading: {id, value, min_threshold, overdue_grace_exceeded: bool}.
        - value >= min_threshold -> healthy
        - value < min_threshold and not overdue_grace_exceeded -> watchlist
        - value < min_threshold and overdue_grace_exceeded -> overdue
        """
        cur = now or now_dt()
        evaluated: list[dict] = []
        overdue_items: list[str] = []
        watchlist_items: list[str] = []

        for r in mechanism_readings:
            mid = r["id"]
            val = float(r["value"])
            thr = float(r["min_threshold"])
            past_grace = bool(r.get("overdue_grace_exceeded", False))
            if val >= thr:
                status = "healthy"
            elif not past_grace:
                status = "watchlist"
                watchlist_items.append(mid)
            else:
                status = "overdue"
                overdue_items.append(mid)
            evaluated.append({"id": mid, "value": val, "min_threshold": thr, "status": status})

        self.store.append(
            flow_id="watch",
            entity_id=report_id,
            card_id=self._card_id(report_id),
            event_type="watch.duty_report",
            station_from="D3",
            station_to="D3",
            actor="clock",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "report_id": report_id,
                "mode": "fixed_threshold_plus_grace",
                "items": evaluated,
                "watchlist": watchlist_items,
                "overdue": overdue_items,
            },
            reserved=build_reserved_fields({"burn_rate_meta": None, "audit_passed": None}),
        )
        if overdue_items:
            create_handoff(
                self.store,
                from_flow="watch",
                from_station="D3",
                to_flow="watch",
                to_station="D5",
                kind="escalation",
                payload={
                    "report_id": report_id,
                    "overdue_items": overdue_items,
                    "remediation_action": f"核查越宽限期失职机制并补齐产出: {', '.join(overdue_items)}",
                },
            )
            to_st = "D5"
        else:
            to_st = "handoff:weekly:W5"
        self.gate.try_advance(
            flow_id="watch", entity_id=report_id, card_id=self._card_id(report_id), from_station="D3", to_station=to_st
        )
        return {"report_id": report_id, "watchlist": watchlist_items, "overdue": overdue_items, "next_station": to_st}

    def d4_silence_state_machine(
        self,
        *,
        run_id: str,
        prev_state: str,
        is_planned_pause_or_rest: bool = False,
        now: datetime | None = None,
    ) -> dict:
        """D4 断档与省电状态机: reads ONLY real non-synthetic study events (attempt/review/vocab.graded)."""
        cur = now or now_dt()
        last_real_study: datetime | None = None
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if ev.event_type in REAL_STUDY_EVENT_TYPES:
                    ts = _parse_iso(ev.ts)
                    if last_real_study is None or ts > last_real_study:
                        last_real_study = ts

        if is_planned_pause_or_rest:
            next_state = prev_state
            silent_hours = 0.0
            ask_now = False
        else:
            silent_hours = round((cur - last_real_study).total_seconds() / 3600.0, 2) if last_real_study else 999.0
            ask_now = False
            if silent_hours < 24.0:
                if prev_state == "power_save":
                    next_state = "recovery_d1"
                elif prev_state == "recovery_d1":
                    next_state = "recovery_d2"
                else:
                    next_state = "normal"
            elif silent_hours >= 72.0:
                next_state = "power_save"
            elif silent_hours >= 48.0:
                next_state = "silent_48h_asked"
                ask_now = prev_state != "silent_48h_asked"  # ask ONCE per round!
            else:
                next_state = prev_state

        self.store.append(
            flow_id="watch",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="watch.silence_state_updated",
            station_from="D4",
            station_to="D4",
            actor="clock",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "run_id": run_id,
                "prev_state": prev_state,
                "next_state": next_state,
                "silent_hours": silent_hours,
                "ask_now": ask_now,
                "planned_pause_exempt": bool(is_planned_pause_or_rest),
            },
        )
        self.gate.try_advance(
            flow_id="watch", entity_id=run_id, card_id=self._card_id(run_id), from_station="D4", to_station="D5"
        )
        return {"prev_state": prev_state, "next_state": next_state, "silent_hours": silent_hours, "ask_now": ask_now}

    def d5_govern_alerts_and_aggregate_heartbeat(
        self,
        *,
        run_id: str,
        alerts: list[dict],
        local_missing_events: list[dict],
        days_without_ben_input: int = 0,
        l1_daily_budget: int = 5,
        tier0_consecutive_failures: int = 0,
        tier1_consecutive_failures: int = 0,
        l1_undelivered_hours: float = 0.0,
        probe_ok: bool = True,
        now: datetime | None = None,
    ) -> dict:
        """D5 报警治理与本地聚合外部死人开关:
        - Rejects ANY alert lacking `remediation_action`.
        - Enforces L1 daily budget (<=5; overflow merged into 1 digest).
        - Auto-degrades after >=3d without Ben input (keep only Tier-0 / 提分 alerts).
        - Locally aggregates ALL heartbeats & sends STRICTLY ONE external Healthchecks ping!
        """
        cur = now or now_dt()

        # 1. HARD check: every alert MUST include explicit remediation_action!
        for al in alerts:
            if not (al.get("remediation_action") or "").strip():
                raise WatchFlowError(f"D5 报警治理拒发：报警 {al.get('title')!r} 缺少写死的处置动作 remediation_action")

        # 2. Auto-degrade mode when >=3 consecutive days with no Ben input
        degraded_mode = int(days_without_ben_input) >= 3
        kept_alerts = [
            al for al in alerts
            if (not degraded_mode) or al.get("tier") == 0 or al.get("category") == "提分"
        ]
        suppressed_by_degrade = len(alerts) - len(kept_alerts)

        # 3. Per-channel daily alert budget (L1 <= 5; excess merged into single summary)
        sent_l1 = kept_alerts[:l1_daily_budget]
        merged_digest = kept_alerts[l1_daily_budget:]
        if merged_digest:
            self.adapters.chat.send(
                "main_chat",
                f"[报警预算合并摘要] 另有 {len(merged_digest)} 条报警已合并，详见本地日志。",
                kind="alert_digest",
                metadata={"count": len(merged_digest)},
            )
        for al in sent_l1:
            self.adapters.chat.send(
                "main_chat",
                f"[报警] {al.get('title')}｜处置：{al['remediation_action']}",
                kind="alert",
                metadata=al,
            )

        # 4. Local aggregation of ALL heartbeats -> STRICTLY ONE external Healthchecks ping!
        # Non-study group alerts never trigger /fail
        study_missing = [m for m in local_missing_events if m.get("group", "study") != "non_study"]
        should_fail_external = (
            (not bool(probe_ok))
            or len(study_missing) > 0
            or int(tier0_consecutive_failures) >= 2
            or int(tier1_consecutive_failures) >= 3
            or float(l1_undelivered_hours) > 6.0
        )

        # Write local absence manifest for local inspection (never bloat external ping)
        manifest_path = self.ctx.data_dir / "watch_local_heartbeat_manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(
                {
                    "run_id": run_id,
                    "checked_at": cur.isoformat(),
                    "degraded_mode": degraded_mode,
                    "missing_events": study_missing,
                    "should_fail_external": should_fail_external,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        hc_rec = self.adapters.healthchecks.ping(
            ok=not should_fail_external,
            summary=(
                "all green"
                if not should_fail_external
                else f"missing={len(study_missing)}, t0={tier0_consecutive_failures}, t1={tier1_consecutive_failures}"
            ),
            missing_count=len(study_missing),
        )

        self.store.append(
            flow_id="watch",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="watch.alert_dispatched",
            station_from="D5",
            station_to="D5",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "run_id": run_id,
                "sent_l1_count": len(sent_l1),
                "merged_digest_count": len(merged_digest),
                "degraded_mode": degraded_mode,
                "suppressed_by_degrade": suppressed_by_degrade,
            },
        )
        self.store.append(
            flow_id="watch",
            entity_id=run_id,
            card_id=self._card_id(run_id),
            event_type="watch.heartbeat_aggregated",
            station_from="D5",
            station_to="D5",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "run_id": run_id,
                "external_check_count": 1,
                "external_status": hc_rec["status"],
                "external_endpoint": hc_rec["endpoint"],
                "local_manifest": str(manifest_path.resolve()),
                "missing_count": len(study_missing),
            },
        )
        self.gate.try_advance(
            flow_id="watch", entity_id=run_id, card_id=self._card_id(run_id), from_station="D5", to_station="END"
        )
        return {
            "run_id": run_id,
            "degraded_mode": degraded_mode,
            "sent_l1_count": len(sent_l1),
            "merged_digest_count": len(merged_digest),
            "external_check_count": 1,
            "external_endpoint": hc_rec["endpoint"],
            "heartbeat_ok": not should_fail_external,
            "heartbeat_http_status": hc_rec.get("http_status"),
        }

    def d6_run_drill(
        self,
        *,
        drill_id: str,
        fault_kind: str,
        steady_state_hypothesis: str,
        announced: bool = False,
        now: datetime | None = None,
    ) -> dict:
        """D6 演习站: sandbox allows small-dose chaos (synthetic ONLY); prod REQUIRES announced=True!"""
        cur = now or now_dt()
        if not self.ctx.is_sandbox and not announced:
            raise WatchFlowError("D6 生产红线拦截：生产环境严禁随机注入故障，仅允许每月一次预告演习 (announced=True)")
        if not steady_state_hypothesis.strip():
            raise WatchFlowError("D6 拒收：演习必须先声明稳态假设 steady_state_hypothesis")

        # Inject strictly synthetic probe data so real business ledger is NEVER polluted
        self.store.append(
            flow_id="watch",
            entity_id=f"drill:{drill_id}",
            card_id=self._card_id(drill_id),
            event_type="vocab.graded",
            actor="clock",
            evidence_kind="system",
            synthetic=True,
            ts=cur.isoformat(),
            payload={
                "id": 999996,
                "word": f"__drill_{drill_id}__",
                "direction": "fwd",
                "review_time": int(cur.timestamp()),
                "review_rating": 1,
                "fault_kind": fault_kind,
            },
        )
        rebuild_all(self.ctx.events_db, self.ctx.projections_db)
        violations = verify_synthetic_isolation(self.ctx.events_db, self.ctx.projections_db)
        if violations:
            raise WatchFlowError(f"D6 演习合成隔离失败：{violations}")

        # Verify alert channel fires (sandbox stub)
        hc = self.adapters.healthchecks.ping(
            ok=False,
            summary=f"DRILL:{drill_id}:{fault_kind}",
            missing_count=0,
            announced_drill=bool(announced),
        )
        self.adapters.chat.send(
            "main_chat",
            f"[演习真响] {drill_id} ({fault_kind})｜处置：演习确认回执并清理演习标",
            kind="drill_alert",
            metadata={"drill_id": drill_id, "announced": bool(announced)},
        )

        self.store.append(
            flow_id="watch",
            entity_id=drill_id,
            card_id=self._card_id(drill_id),
            event_type="drill.alert_received",
            station_from="D6",
            station_to="D6",
            actor="gate",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"drill_id": drill_id, "healthchecks_endpoint": hc["endpoint"], "announced": bool(announced)},
        )
        self.store.append(
            flow_id="watch",
            entity_id=drill_id,
            card_id=self._card_id(drill_id),
            event_type="drill.experiment_recorded",
            station_from="D6",
            station_to="D6",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "drill_id": drill_id,
                "env": self.ctx.env,
                "fault_kind": fault_kind,
                "steady_state_hypothesis": steady_state_hypothesis,
                "announced": bool(announced),
                "synthetic_isolation_violations": 0,
            },
        )
        self.gate.try_advance(
            flow_id="watch", entity_id=drill_id, card_id=self._card_id(drill_id), from_station="D6", to_station="END"
        )
        return {"drill_id": drill_id, "announced": bool(announced), "alert_received": True, "business_pollution": 0}
