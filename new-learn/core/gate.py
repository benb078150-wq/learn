"""Sole transition-stamping authority (Gate) for all 11 flows + Intake Window.

Enforces v1.3 Sections 2, 3.3, and Revision Items 3, 6, 7:
- ONLY Gate.try_advance() can emit `station.passed` events.
- Scripts and models submit raw evidence events; they cannot directly move cards.
- Self-reported credentials are only allowed when explicitly declared in the
  station table, tagged `evidence_kind="self_report"`, stamped with reserved
  `audit_sampled`/`audit_passed` fields (auditing disabled per v1.2/v1.3), and
  carry explicit `cross_checkable` boundary metadata (口头复述/Ben确认/越门=False).
- Attempting to attach an auto-healer to a learning/verify station raises immediately.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Callable

from .events import EventRecord, EventStore, build_reserved_fields
from .flows import assert_auto_heal_policy, get_station, load_all_flows
from .predicates import evaluate_predicate


class GateRejectedError(RuntimeError):
    """Raised when transition evidence is missing, invalid, or forbidden."""


class SelfHealForbiddenError(RuntimeError):
    """Raised when code attempts to register a self-healer on an auto_heal=false station."""


class TransitionGate:
    def __init__(self, store: EventStore, flows_dir: Path | None = None):
        self.store = store
        self.flows = load_all_flows(flows_dir)
        self._healers: dict[tuple[str, str], Callable] = {}

    def _entry_stations(self, flow: dict) -> list[str]:
        """该流允许新建卡的入口站：取 JSON 声明的 `entry_stations`。

        多入口是声明行为（watch D1/D3/D4/D6、weekly W1/W2/W6、vocab V1/V2
        各自用独立 card_id 从不同入口开新卡）；字段缺失时退回站表第一站。
        """
        entries = flow.get("entry_stations") or []
        if entries:
            return list(entries)
        stations = flow.get("stations", [])
        return [stations[0]["station_id"]] if stations else []

    def _check_current_station(
        self,
        *,
        flow_id: str,
        card_id: str,
        from_station: str,
        to_station: str,
        entry_stations: list[str],
        current_station: str | None,
        reopen_from_end: bool = False,
    ) -> None:
        """当前站校验：卡不存在只许从入口站新建；在站只许从当前站出发；
        END 为终态，只许重开到两类去向——`handoff:*` 伪站（跨流路由），或流 JSON
        里以 `reopen_from_end: true` 声明的重开站（如 X6→X1 回滚）。
        """
        if current_station is None:
            if from_station not in entry_stations:
                raise GateRejectedError(
                    f"无卡新建被拒：{flow_id} 卡 {card_id} 尚无过站记录（新卡），"
                    f"只能从入口站 {sorted(entry_stations)} 进入，调用想从 {from_station} 进入（-> {to_station}）"
                )
            return
        if current_station == "END":
            if to_station.startswith("handoff:") or reopen_from_end:
                return
            raise GateRejectedError(
                f"卡已终结：{flow_id} 卡 {card_id} 已在 END（终态），任何再推进都被拒绝"
                f"（调用想从 {from_station} -> {to_station}；终态只许重开到 handoff:* "
                f"伪站或 JSON 声明的重开站）"
            )
        if current_station != from_station:
            raise GateRejectedError(
                f"站序错位：{flow_id} 卡 {card_id} 当前在 {current_station}，"
                f"调用想从 {from_station} 出发（-> {to_station}）"
            )

    def register_auto_healer(self, flow_id: str, station_id: str, fn: Callable) -> None:
        """Physically forbid registering self-healers on any auto_heal=false station."""
        if flow_id not in self.flows:
            raise GateRejectedError(f"未知流: {flow_id}")
        st = get_station(self.flows[flow_id], station_id)
        assert_auto_heal_policy(flow_id, st)
        if not st.get("auto_heal", False):
            raise SelfHealForbiddenError(
                f"物理拦截：{flow_id}.{station_id} 声明 auto_heal=false（学习/核对站只许停下报警，禁止挂载自愈器）"
            )
        self._healers[(flow_id, station_id)] = fn

    def _collect_entity_event_types(self, flow_id: str, entity_id: str, *, include_synthetic: bool) -> dict[str, list[EventRecord]]:
        by_type: dict[str, list[EventRecord]] = {}
        if not self.store.db_path.exists():
            return by_type
        for ev in self.store.iter_entity_events(
            flow_id,
            entity_id,
            include_synthetic=include_synthetic,
            upcast=True,
        ):
            by_type.setdefault(ev.event_type, []).append(ev)
        return by_type

    def _validate_transition(
        self,
        *,
        flow_id: str,
        entity_id: str,
        card_id: str,
        from_station: str,
        to_station: str,
        provided_self_reports: dict[str, dict] | None = None,
        synthetic: bool = False,
        _route_only: bool = False,
    ) -> dict:
        """只读校验（`try_advance` 与 `precheck` 共享，同一输入同过同拒）。

        顺序：流/站存在 → auto_heal 红线 → 分支声明 → 当前站校验 →
        exit_evidence 凭证与 predicate → 分支 predicate。
        当前站校验含两条例外：① 幂等重入——卡最新一枚戳记恰好是本次转移
        （from->to）时跳过站序拒绝，仍跑完全部校验，通过后调用方不写新戳；
        ② 终态重开——卡在 END 时只许去 `handoff:*` 伪站，或流 JSON 以
        `reopen_from_end: true` 声明的重开站，其余一律拒绝。
        全程不写事件、不改卡状态；不通过时抛 `GateRejectedError`。

        `_route_only`（私有，默认 False，仅 `precheck_route` 可传 True）：
        为 True 时跳过 exit_evidence 凭证校验与分支谓词求值，只验
        “分支存在 + 当前站”。除 `precheck_route` 外，任何调用方都不许传
        True——把跳过开关做成通用参数面等于给全系统留一扇“跳过凭证”
        的后门（2026-12-15 原子性 ①⑤，v3 §5.2）。
        """
        if flow_id not in self.flows:
            raise GateRejectedError(f"未知流: {flow_id}")
        flow = self.flows[flow_id]
        st = get_station(flow, from_station)
        assert_auto_heal_policy(flow_id, st)

        # Verify target is a declared branch target of from_station
        matching_branches = [b for b in st.get("branches", []) if b["to"] == to_station]
        if not matching_branches:
            valid_targets = sorted({b["to"] for b in st.get("branches", [])})
            raise GateRejectedError(
                f"非法跃迁：{flow_id}.{from_station} 不允许直接跳至 {to_station}（允许目标: {valid_targets}）"
            )

        ev_by_type = self._collect_entity_event_types(flow_id, entity_id, include_synthetic=synthetic)
        provided_self_reports = provided_self_reports or {}

        # 当前站校验：只认 from，不认 to（伪站 handoff:* 与 END 只作去向，不影响本校验）。
        # 卡当前站按卡查（与 proj_cards 同源同键）：同一卡的过站记录可能分属不同
        # entity（如 vocab 的 `word:{w}` 与 `word:{w}:fwd`），只按 entity 查会漏戳记。
        entry_stations = self._entry_stations(flow)
        last_stamp = self.store.latest_card_station_passed(
            flow_id, card_id, include_synthetic=synthetic
        )
        current_station = (
            (last_stamp.station_to or last_stamp.station_from)
            if last_stamp is not None
            else None
        )
        # 幂等重入：卡最新一枚戳记恰好是本次转移（from->to）时，仍跑完全部校验
        # （分支、凭证、predicate 一个不少），通过后不写新戳、返回已有戳记。
        # 只认“最新戳记 == 本次转移”——卡在 to 站但不是经 from 走过来的
        # （如词卡在 V2 却调 V5->V2），仍是站序错位，必须出声拒绝，不能静默放过。
        # 自环（from == to，如 V5->V5）不走重入：每次循环迭代都是一次真实转移，必须落戳。
        idempotent_replay = (
            last_stamp is not None
            and from_station != to_station
            and last_stamp.station_from == from_station
            and last_stamp.station_to == to_station
        )
        if not idempotent_replay:
            reopen_from_end = any(
                b.get("to") == to_station and bool(b.get("reopen_from_end"))
                for b in matching_branches
            )
            self._check_current_station(
                flow_id=flow_id,
                card_id=card_id,
                from_station=from_station,
                to_station=to_station,
                entry_stations=entry_stations,
                current_station=current_station,
                reopen_from_end=reopen_from_end,
            )

        # Lazy cross-entity event loader (only invoked when a predicate needs it, e.g. no_open_linked_stuck)
        _all_events_cache: list[EventRecord] | None = None

        def _load_all_events() -> list[EventRecord]:
            nonlocal _all_events_cache
            if _all_events_cache is None:
                _all_events_cache = self.store.iter_events(include_synthetic=synthetic, upcast=False)
            return _all_events_cache

        missing: list[str] = []
        failed_predicates: list[str] = []
        predicates_evaluated: list[dict] = []
        pending_self_reports: list[tuple[dict, dict]] = []
        evidence_refs: list[dict] = []
        used_self_report = False
        any_cross_checkable = False

        # Pass 1: validate evidence presence and evaluate exit_evidence predicates BEFORE any writes
        # (_route_only 时整段跳过：路由预检不验凭证；见 _validate_transition docstring)
        for req in ([] if _route_only else st.get("exit_evidence", [])):
            key = req["key"]
            kind = req["kind"]
            req_type = req["required_event_type"]
            cross_checkable = bool(req.get("cross_checkable", False))
            is_optional = bool(req.get("optional", False))
            pred = req.get("predicate")

            if is_optional and req_type not in ev_by_type and key not in provided_self_reports:
                continue

            if kind == "self_report":
                hits = ev_by_type.get(req_type, [])
                if hits:
                    latest = hits[-1]
                    if pred is not None:
                        ok, detail = evaluate_predicate(
                            pred,
                            ev_by_type=ev_by_type,
                            entity_id=entity_id,
                            all_events_loader=_load_all_events,
                        )
                        predicates_evaluated.append({
                            "scope": "exit_evidence",
                            "key": key,
                            "op": pred["op"],
                            "passed": ok,
                            "detail": detail,
                        })
                        if not ok:
                            failed_predicates.append(f"{key} ({detail})")
                            continue
                    evidence_refs.append({
                        "key": key,
                        "kind": "self_report",
                        "event_id": latest.event_id,
                        "cross_checkable": cross_checkable,
                    })
                    used_self_report = True
                    any_cross_checkable = any_cross_checkable or cross_checkable
                elif key in provided_self_reports:
                    sr = provided_self_reports[key]
                    if not isinstance(sr, dict) or not str(sr.get("note", "")).strip():
                        missing.append(f"{key} (自报缺少 note)")
                        continue
                    pending_self_reports.append((req, sr))
                    used_self_report = True
                    any_cross_checkable = any_cross_checkable or cross_checkable
                else:
                    missing.append(f"{key} (缺少自报凭证 {req_type})")
            else:
                hits = ev_by_type.get(req_type, [])
                if not hits:
                    missing.append(f"{key} (缺少硬凭证事件 {req_type})")
                    continue
                if pred is not None:
                    ok, detail = evaluate_predicate(
                        pred,
                        ev_by_type=ev_by_type,
                        entity_id=entity_id,
                        all_events_loader=_load_all_events,
                    )
                    predicates_evaluated.append({
                        "scope": "exit_evidence",
                        "key": key,
                        "op": pred["op"],
                        "passed": ok,
                        "detail": detail,
                    })
                    if not ok:
                        failed_predicates.append(f"{key} ({detail})")
                        continue
                latest = hits[-1]
                evidence_refs.append({
                    "key": key,
                    "kind": kind,
                    "event_id": latest.event_id,
                    "cross_checkable": False,
                })

        # Evaluate target branch predicate(s) declared in flows/*.json
        # (_route_only 时整段跳过：路由预检不验分支谓词)
        branch_preds = (
            [b.get("predicate") for b in matching_branches if b.get("predicate") is not None]
            if not _route_only
            else []
        )
        if branch_preds:
            branch_ok = False
            branch_attempts: list[dict] = []
            for b_pred in branch_preds:
                ok, detail = evaluate_predicate(
                    b_pred,
                    ev_by_type=ev_by_type,
                    entity_id=entity_id,
                    all_events_loader=_load_all_events,
                )
                branch_attempts.append({
                    "scope": "branch",
                    "key": f"{from_station}->{to_station}",
                    "op": b_pred["op"],
                    "passed": ok,
                    "detail": detail,
                })
                if ok:
                    branch_ok = True
                    break
            predicates_evaluated.extend(branch_attempts)
            if not branch_ok:
                last_detail = "; ".join(a["detail"] for a in branch_attempts)
                failed_predicates.append(f"分支 {from_station}->{to_station} ({last_detail})")

        if missing or failed_predicates:
            parts: list[str] = []
            if missing:
                parts.append(f"缺失凭证: {'; '.join(missing)}")
            if failed_predicates:
                parts.append(f"Predicate未通过: {'; '.join(failed_predicates)}")
            raise GateRejectedError(
                f"过站被拒 ({flow_id}.{from_station} -> {to_station})，{' | '.join(parts)}"
            )

        return {
            "flow": flow,
            "station": st,
            "entry_stations": entry_stations,
            "current_station": current_station,
            "evidence_refs": evidence_refs,
            "predicates_evaluated": predicates_evaluated,
            "pending_self_reports": pending_self_reports,
            "used_self_report": used_self_report,
            "any_cross_checkable": any_cross_checkable,
            "idempotent_replay": idempotent_replay,
            "existing_stamp": last_stamp if idempotent_replay else None,
        }

    def precheck(
        self,
        *,
        flow_id: str,
        entity_id: str,
        card_id: str,
        from_station: str,
        to_station: str,
        provided_self_reports: dict[str, dict] | None = None,
        synthetic: bool = False,
    ) -> dict:
        """Dry-run：与 `try_advance` 跑完全相同的校验（分支声明、证据事件、
        predicate、当前站），但不写 `station.passed`、不写自报证据事件、不改卡状态。

        用途：流方法先 precheck、通过后再写证据事件、最后 try_advance——
        这样 gate 拒绝时不会留下可复用的证据事件。
        通过返回校验摘要（含 `idempotent_replay`：卡已在目标站时为 True，
        此时 `try_advance` 也不会写新戳）；不通过与 `try_advance` 一样抛 `GateRejectedError`。
        """
        ctx = self._validate_transition(
            flow_id=flow_id,
            entity_id=entity_id,
            card_id=card_id,
            from_station=from_station,
            to_station=to_station,
            provided_self_reports=provided_self_reports,
            synthetic=synthetic,
        )
        return {
            "allowed": True,
            "flow_id": flow_id,
            "entity_id": entity_id,
            "card_id": card_id,
            "from_station": from_station,
            "to_station": to_station,
            "current_station": ctx["current_station"],
            "entry_stations": ctx["entry_stations"],
            "evidence_refs": ctx["evidence_refs"],
            "predicates_evaluated": ctx["predicates_evaluated"],
            "pending_self_reports": [req["key"] for req, _ in ctx["pending_self_reports"]],
            "idempotent_replay": ctx["idempotent_replay"],
            "existing_stamp_id": (
                ctx["existing_stamp"].event_id if ctx["existing_stamp"] is not None else None
            ),
        }

    def precheck_route(
        self,
        *,
        flow_id: str,
        entity_id: str,
        card_id: str,
        from_station: str,
        to_station: str,
        synthetic: bool = False,
    ) -> dict:
        """路由预检（2026-12-15 原子性 ①⑤，v3 §5.2）：只验“分支存在 +
        当前站”，不验 exit_evidence 凭证与分支谓词，不写任何事件。

        只保证“这条边存在且卡在 from 站”，不保证写分后终检能过。
        不接受 provided_self_reports（路由预检不验凭证，自报无处可放）。
        返回值强制带 route_only: True，且不含 evidence_refs /
        predicates_evaluated（这两项在路由预检里无定义，缺键本身就是
        第二重标记）。全仓唯一传 _route_only 的调用方。
        """
        ctx = self._validate_transition(
            flow_id=flow_id,
            entity_id=entity_id,
            card_id=card_id,
            from_station=from_station,
            to_station=to_station,
            synthetic=synthetic,
            _route_only=True,
        )
        return {
            "allowed": True,
            "route_only": True,
            "current_station": ctx["current_station"],
            "entry_stations": ctx["entry_stations"],
            "idempotent_replay": ctx["idempotent_replay"],
            "existing_stamp_id": (
                ctx["existing_stamp"].event_id if ctx["existing_stamp"] is not None else None
            ),
        }

    def try_advance(
        self,
        *,
        flow_id: str,
        entity_id: str,
        card_id: str,
        from_station: str,
        to_station: str,
        provided_self_reports: dict[str, dict] | None = None,
        synthetic: bool = False,
        source_tag: str = "gate",
    ) -> EventRecord:
        """Verify all exit_evidence & declarative JSON predicates and stamp `station.passed` (schema_ver=3).

        幂等重入：卡最新一枚戳记恰好是本次转移时，校验照常跑，通过后不写新戳、返回已有戳记。
        """
        ctx = self._validate_transition(
            flow_id=flow_id,
            entity_id=entity_id,
            card_id=card_id,
            from_station=from_station,
            to_station=to_station,
            provided_self_reports=provided_self_reports,
            synthetic=synthetic,
        )
        if ctx["idempotent_replay"]:
            return ctx["existing_stamp"]
        st = ctx["station"]
        evidence_refs = ctx["evidence_refs"]
        predicates_evaluated = ctx["predicates_evaluated"]
        pending_self_reports = ctx["pending_self_reports"]
        used_self_report = ctx["used_self_report"]
        any_cross_checkable = ctx["any_cross_checkable"]

        # Pass 2: persist newly supplied self-report evidence events only after all checks passed
        for req, sr in pending_self_reports:
            key = req["key"]
            req_type = req["required_event_type"]
            cross_checkable = bool(req.get("cross_checkable", False))
            sr_rec, _ = self.store.append(
                flow_id=flow_id,
                entity_id=entity_id,
                card_id=card_id,
                event_type=req_type,
                station_from=from_station,
                station_to=from_station,
                actor="ben",
                evidence_kind="self_report",
                source_tag=source_tag,
                synthetic=synthetic,
                payload={
                    "self_report_key": key,
                    "note": sr["note"],
                    "cross_checkable": cross_checkable,
                },
                reserved=build_reserved_fields({"audit_sampled": None, "audit_passed": None}),
            )
            if req.get("predicate") is not None:
                predicates_evaluated.append({
                    "scope": "exit_evidence",
                    "key": key,
                    "op": req["predicate"]["op"],
                    "passed": True,
                    "detail": f"provided_self_report.{key} note nonempty",
                })
            evidence_refs.append({
                "key": key,
                "kind": "self_report",
                "event_id": sr_rec.event_id,
                "cross_checkable": cross_checkable,
            })

        stamp_id = f"stp_{uuid.uuid4().hex[:12]}"
        overall_kind = "self_report" if used_self_report else "verified"
        rec, _ = self.store.append(
            flow_id=flow_id,
            entity_id=entity_id,
            card_id=card_id,
            event_type="station.passed",
            station_from=from_station,
            station_to=to_station,
            actor="gate",
            evidence_kind=overall_kind,
            source_tag=source_tag,
            synthetic=synthetic,
            payload={
                "stamp_id": stamp_id,
                "poka_yoke_level": st.get("poka_yoke_level", "control"),
                "evidence_refs": evidence_refs,
                "cross_checkable": any_cross_checkable,
                "predicates_evaluated": predicates_evaluated,
            },
            reserved=build_reserved_fields(),
            allow_gate_event=True,
        )
        return rec
