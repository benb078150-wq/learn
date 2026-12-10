"""Flow 1: Rules Flow (规矩流 R1-R5) & single-source pointer compiler (Blueprint v1.3).

All state transitions go strictly through `core.gate.TransitionGate.try_advance()`.
Enforces:
- Rule budget cap <= 19 (只降不升: adding a rule requires cutting an old rule or net_delta <= 0)
- Shandong Zhuanshengben syllabus scope & single-source conflict check (R2)
- Station count non-increasing cap <= 69 unless authorized by a graduated Intake item (R3)
- Ben confirmation (`[自报·Ben确认]`, cross_checkable=False), version bump, SHA256 & handoff (R4)
- Target flow ack + real non-synthetic first-evidence activation + 2x regression detection (R5)
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from core.events import EventRecord, EventStore
from core.flows import load_all_flows, load_registry
from core.gate import GateRejectedError, TransitionGate
from core.handoff import create_handoff
from core.runtime import CONFIG_DIR, FLOWS_DIR
from scripts.check_flow_graph import run_checks as run_flow_graph_checks


class RulesFlowError(RuntimeError):
    """Raised when a rules-flow invariant (budget, syllabus, station cap, single-source) fails."""


def compile_protocol_pointers(flows_dir: Path | None = None) -> tuple[str, dict[str, str]]:
    """Compile human-readable single-source pointer doc & per-flow SHA256 map from flows JSON."""
    fdir = flows_dir or FLOWS_DIR
    reg = load_registry(fdir)
    flows = load_all_flows(fdir)
    lines = [
        "# 站点表唯一真源指针摘要（自动编译生成，手改无效）",
        "",
        f"- Schema 版本：`{reg.get('schema_version')}`",
        f"- 站数红线：`{reg.get('expected_total_stations')}` 站（只减不增，新增站必须先走新件窗口）",
        "",
        "| 流 | 所属块 | 站数 | 真源 JSON | SHA256(前12位) |",
        "|---|---|---|---|---|",
    ]
    section_hashes: dict[str, str] = {}
    for entry in reg["flows"]:
        fid = entry["flow_id"]
        fpath = fdir / entry["file"]
        raw = fpath.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        section_hashes[fid] = digest
        st_count = len(flows[fid].get("stations", []))
        lines.append(f"| {entry['name']} (`{fid}`) | {entry['block']} | {st_count} | `config/flows/{entry['file']}` | `{digest[:12]}` |")
    return "\n".join(lines) + "\n", section_hashes


class RulesFlow:
    def __init__(
        self,
        store: EventStore,
        *,
        flows_dir: Path | None = None,
        expected_events_path: Path | None = None,
        runtime_config_path: Path | None = None,
    ):
        self.store = store
        self.flows_dir = flows_dir or FLOWS_DIR
        self.expected_events_path = expected_events_path or (CONFIG_DIR / "expected_events.json")
        self.runtime_cfg = json.loads((runtime_config_path or (CONFIG_DIR / "runtime.json")).read_text(encoding="utf-8"))
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, proposal_id: str) -> str:
        return f"card_rule_{proposal_id}"

    def _next_rule_version(self) -> int:
        max_ver = 0
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if ev.event_type == "rule.published":
                    max_ver = max(max_ver, int(ev.payload.get("rule_version", 0)))
        return max_ver + 1

    def _has_graduated_intake(self, intake_item_id: str | None) -> bool:
        if not intake_item_id or not self.store.db_path.exists():
            return False
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            if ev.flow_id == "intake" and ev.entity_id == intake_item_id and ev.event_type == "intake.graduated":
                return True
        return False

    def r1_propose(
        self,
        *,
        proposal_id: str,
        target_flow: str,
        reason: str,
        cut_old_rule: str = "",
        net_rule_delta: int = 0,
        session_style_only: bool = False,
        actor: str = "ben",
    ) -> EventRecord:
        """R1 提案立项: enforce rule cap 只降不升, advance to R2 (or R4 if session_style_only)."""
        if not target_flow.strip() or not reason.strip():
            raise RulesFlowError("R1 拒收：target_flow 与 reason 不能为空")
        if net_rule_delta > 0:
            raise RulesFlowError(f"R1 拒收：违反规则总量只降不升红线 (net_rule_delta={net_rule_delta} > 0)")
        if not session_style_only and not cut_old_rule.strip() and net_rule_delta >= 0:
            raise RulesFlowError("R1 拒收：新增或修改制度规矩必须声明 cut_old_rule（拟砍旧规矩）或显式减量说明 (net_rule_delta < 0)")

        self.store.append(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            event_type="rule.proposed",
            station_from="R1",
            station_to="R1",
            actor=actor,
            evidence_kind="verified",
            payload={
                "proposal_id": proposal_id,
                "target_flow": target_flow,
                "cut_old_rule": cut_old_rule,
                "net_rule_delta": int(net_rule_delta),
                "reason": reason,
                "session_style_only": bool(session_style_only),
            },
        )
        next_st = "R4" if session_style_only else "R2"
        return self.gate.try_advance(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            from_station="R1",
            to_station=next_st,
        )

    def r2_quality_review(
        self,
        *,
        proposal_id: str,
        syllabus_in_scope: bool,
        conflict_check: str,
        single_source_ok: bool,
        notes: str = "",
        actor: str = "script",
    ) -> EventRecord:
        """R2 内容质量与大纲审查: reject out-of-syllabus or single-source violation (loop R1)."""
        passed = bool(syllabus_in_scope) and conflict_check == "pass" and bool(single_source_ok)
        self.store.append(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            event_type="rule.quality_reviewed",
            station_from="R2",
            station_to="R2",
            actor=actor,
            evidence_kind="verified",
            payload={
                "syllabus_in_scope": bool(syllabus_in_scope),
                "conflict_check": conflict_check,
                "single_source_ok": bool(single_source_ok),
                "notes": notes,
                "passed": passed,
            },
        )
        # R2 -> R3 vs R2 -> R1 pass/fail gate delegated directly to Gate + rules.json R2 branch predicates
        try:
            return self.gate.try_advance(
                flow_id="rules",
                entity_id=proposal_id,
                card_id=self._card_id(proposal_id),
                from_station="R2",
                to_station="R3",
            )
        except GateRejectedError as exc:
            self.gate.try_advance(
                flow_id="rules",
                entity_id=proposal_id,
                card_id=self._card_id(proposal_id),
                from_station="R2",
                to_station="R1",
            )
            raise RulesFlowError(
                f"R2 审查未过（已退回 R1）：syllabus_in_scope={syllabus_in_scope}, "
                f"conflict_check={conflict_check!r}, single_source_ok={single_source_ok} ({exc})"
            ) from exc

    def r3_compile_and_verify(
        self,
        *,
        proposal_id: str,
        current_rule_count: int,
        proposed_new_stations: int = 0,
        graduated_intake_id: str | None = None,
        flows_dir_override: Path | None = None,
    ) -> tuple[EventRecord, str, dict[str, str]]:
        """R3 站点表编译与一致核验: enforces rule_cap<=19, station_cap<=69 & check_flow_graph."""
        rule_cap = int(self.runtime_cfg.get("rule_cap", 19))
        station_budget = int(self.runtime_cfg.get("station_count_budget", 69))
        fdir = flows_dir_override or self.flows_dir

        if proposed_new_stations > 0 and not self._has_graduated_intake(graduated_intake_id):
            create_handoff(
                self.store,
                from_flow="rules",
                from_station="R3",
                to_flow="intake",
                to_station="N1",
                kind="rule_change",
                payload={"proposal_id": proposal_id, "reason": "新增站必须先走新件窗口(N1-N4)转正"},
            )
            raise RulesFlowError(
                f"R3 拒收：违反「站数只减不增」红线（拟增 {proposed_new_stations} 站，且缺少已转正的新件窗口凭证）"
            )

        ok, errs, summary = run_flow_graph_checks(fdir, self.expected_events_path)
        if not ok:
            raise RulesFlowError(f"R3 站图静态检查失败 ({len(errs)} 项): {'; '.join(errs[:3])}")
        if summary["total_stations"] > station_budget and not self._has_graduated_intake(graduated_intake_id):
            raise RulesFlowError(f"R3 拒收：总站数 {summary['total_stations']} > {station_budget}")

        pointer_md, section_hashes = compile_protocol_pointers(fdir)
        combined_hash = hashlib.sha256(pointer_md.encode("utf-8")).hexdigest()

        self.store.append(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            event_type="rule.compiled_and_verified",
            station_from="R3",
            station_to="R3",
            actor="script",
            evidence_kind="verified",
            payload={
                "rule_count": current_rule_count,
                "rule_cap": rule_cap,
                "total_stations": summary["total_stations"],
                "section_hash": combined_hash,
                "section_hashes": section_hashes,
            },
        )
        # rule_count <= 19 cap delegated directly to Gate + rules.json R3 predicate (field_in_range 0..19)
        try:
            passed = self.gate.try_advance(
                flow_id="rules",
                entity_id=proposal_id,
                card_id=self._card_id(proposal_id),
                from_station="R3",
                to_station="R4",
            )
        except GateRejectedError as exc:
            raise RulesFlowError(f"R3 拒收（Gate 拦截）：{exc}") from exc
        return passed, pointer_md, section_hashes

    def r4_ben_decide(
        self,
        *,
        proposal_id: str,
        approved: bool,
        ben_note: str,
        target_flow: str,
        target_station: str = "L1",
        section_hash: str = "",
        due_at: str | None = None,
    ) -> tuple[EventRecord, EventRecord | None]:
        """R4 Ben拍板生效: approved -> bump rule_version + create handoff -> R5; rejected -> END."""
        if not approved:
            self.store.append(
                flow_id="rules",
                entity_id=proposal_id,
                card_id=self._card_id(proposal_id),
                event_type="rule.rejected",
                station_from="R4",
                station_to="END",
                actor="ben",
                evidence_kind="self_report",
                payload={"proposal_id": proposal_id, "note": ben_note, "cross_checkable": False},
            )
            # Record decision without bumping rule_version; card really reaches END via Gate.
            passed = self.gate.try_advance(
                flow_id="rules",
                entity_id=proposal_id,
                card_id=self._card_id(proposal_id),
                from_station="R4",
                to_station="END",
            )
            return passed, None

        new_ver = self._next_rule_version()
        self.store.append(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            event_type="rule.published",
            station_from="R4",
            station_to="R4",
            actor="script",
            evidence_kind="verified",
            payload={
                "proposal_id": proposal_id,
                "rule_version": new_ver,
                "target_flow": target_flow,
                "section_hash": section_hash,
            },
        )
        ho = create_handoff(
            self.store,
            from_flow="rules",
            from_station="R4",
            to_flow=target_flow,
            to_station=target_station,
            kind="rule_change",
            due_at=due_at,
            fulfill_probe=f"rule.activated:{proposal_id}",
            payload={
                "proposal_id": proposal_id,
                "rule_version": new_ver,
                "section_hash": section_hash,
            },
        )
        passed = self.gate.try_advance(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            from_station="R4",
            to_station="R5",
            provided_self_reports={"ben_confirm_approval": {"note": ben_note}},
        )
        return passed, ho

    def r5_verify_activation(
        self,
        *,
        proposal_id: str,
        handoff_id: str,
        first_evidence_event_id: str,
        projections_db: Path | str | None = None,
    ) -> EventRecord:
        """R5 专场签收与首例激活: verifies handoff.acked AND real non-synthetic first evidence."""
        # Verify handoff was acked
        acked = False
        evidence_found = False
        for ev in self.store.iter_events(include_synthetic=True, upcast=False):
            if ev.event_type == "handoff.acked" and ev.payload.get("handoff_id") == handoff_id:
                acked = True
            if ev.event_id == first_evidence_event_id:
                if ev.is_synthetic:
                    raise RulesFlowError("R5 拒收：首例激活凭证严禁使用 synthetic 合成事件")
                evidence_found = True

        if not acked:
            raise RulesFlowError(f"R5 拒收：交接单 {handoff_id} 尚未被目标流签收 (handoff.acked)")
        if not evidence_found:
            raise RulesFlowError(f"R5 拒收：账本中不存在首例激活事件 {first_evidence_event_id}")

        # Mirror handoff.acked onto proposal entity so Gate R5 verifies both credentials
        self.store.append(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            event_type="handoff.acked",
            station_from="R5",
            station_to="R5",
            actor="gate",
            evidence_kind="verified",
            payload={"handoff_id": handoff_id, "proposal_id": proposal_id},
        )
        self.store.append(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            event_type="rule.activated",
            station_from="R5",
            station_to="R5",
            actor="gate",
            evidence_kind="verified",
            payload={
                "proposal_id": proposal_id,
                "handoff_id": handoff_id,
                "first_evidence_event_id": first_evidence_event_id,
            },
        )
        return self.gate.try_advance(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            from_station="R5",
            to_station="END",
        )

    def r5_record_regression_check(self, *, proposal_id: str, consecutive_failures: int) -> EventRecord | None:
        """If an activated rule fails reconciliation probe 2 times in a row, mark regressed -> W5."""
        if consecutive_failures < 2:
            return None
        rec, _ = self.store.append(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            event_type="rule.regressed",
            station_from="R5",
            station_to="R5",
            actor="clock",
            evidence_kind="verified",
            payload={"proposal_id": proposal_id, "consecutive_failures": consecutive_failures},
        )
        create_handoff(
            self.store,
            from_flow="rules",
            from_station="R5",
            to_flow="weekly",
            to_station="W5",
            kind="escalation",
            payload={
                "proposal_id": proposal_id,
                "remediation_action": f"规矩 {proposal_id} 连续 {consecutive_failures} 次探针破功，转半月复盘处置",
            },
        )
        # 终态重开规则 (a)：卡已在 END 时 R5 -> handoff:weekly:W5 仍放行（gate 所有者定，
        # 2026-12-10）。证据不齐时直调会抛 GateRejectedError——失败出声，不许静默跳过。
        self.gate.try_advance(
            flow_id="rules",
            entity_id=proposal_id,
            card_id=self._card_id(proposal_id),
            from_station="R5",
            to_station="handoff:weekly:W5",
        )
        return rec
