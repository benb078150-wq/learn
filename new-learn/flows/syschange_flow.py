"""Flow 11: System Change Flow (修系统流 X1-X6) — Blueprint v1.3.

Enforces:
- X1: Mandatory impact contract extraction (`extract_contracts.py`); rule-text-only redirects to rules.R1.
- X2: Sandbox-only development guard, poka-yoke level review, upcaster version discipline,
      component registry & `check_flow_graph` exit 0.
- X3: Credential tests + schema_ver=1 upcaster replay + threshold rationality check
      (v1.3 granularity cap: subject/question-type ONLY — KP-level thresholds physically forbidden!)
      + auto_heal boundary assertions.
- X4: 4-layer reconciliation + rule/station caps + large/sensitive file hygiene scan (0 .db, 0 >1MB).
- X5: Anti-overwrite remote check + v1.3 Mock-2 blackout window check (2027-01-11..2027-01-15)
      + v1.2/v1.3 Launch Gate (every declared capability in expected_events.json must be attempted
      at least once with explicit result record: succeeded OR skipped_with_reason).
- X6: First-live-run verification OR event-compensated rollback + deterministic projection rebuild.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from core.events import EventRecord, EventStore
from core.gate import GateRejectedError, SelfHealForbiddenError, TransitionGate
from core.handoff import create_handoff
from core.projections import rebuild_all
from core.runtime import CONFIG_DIR, FLOWS_DIR, RuntimeContext
from core.upcasters import LATEST_SCHEMA_VER, upcast_event
from scripts.check_flow_graph import run_checks as run_flow_graph_checks
from scripts.extract_contracts import extract_contracts

ALLOWED_THRESHOLD_GRANULARITIES = frozenset({"global", "subject", "question_type"})


class SysChangeError(RuntimeError):
    """Raised when any syschange gate (X1-X6) blocks progression."""


def scan_repo_hygiene(repo_dir: Path, *, max_file_bytes: int = 1_048_576) -> list[str]:
    """Ensure ZERO .db files and ZERO >1MB files exist inside the tracked code directory."""
    violations: list[str] = []
    for p in repo_dir.rglob("*"):
        if not p.is_file():
            continue
        if any(part in (".git", "__pycache__", "sandbox", "data") for part in p.parts):
            continue
        if p.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
            violations.append(f"禁止数据库文件入代码目录: {p}")
        elif p.stat().st_size > max_file_bytes:
            violations.append(f"发现超大文件 (>1MB): {p} ({p.stat().st_size}B)")
    return violations


def check_remote_not_ahead(repo_dir: Path, remote: str = "origin", branch: str = "main") -> tuple[bool, int, str]:
    """Anti-overwrite guard: compare local HEAD vs remote ref; fails if remote has unmerged commits."""
    res = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-list", "--count", f"HEAD..{remote}/{branch}"],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        # If remote branch doesn't exist yet, nothing is ahead
        return True, 0, res.stderr.strip()
    ahead = int(res.stdout.strip() or "0")
    return ahead == 0, ahead, f"remote_ahead={ahead}"


class SysChangeFlow:
    def __init__(
        self,
        store: EventStore,
        ctx: RuntimeContext,
        *,
        flows_dir: Path | None = None,
        expected_events_path: Path | None = None,
        runtime_config_path: Path | None = None,
    ):
        self.store = store
        self.ctx = ctx
        self.flows_dir = flows_dir or FLOWS_DIR
        self.expected_events_path = expected_events_path or (CONFIG_DIR / "expected_events.json")
        self.runtime_cfg = json.loads((runtime_config_path or (CONFIG_DIR / "runtime.json")).read_text(encoding="utf-8"))
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, change_id: str) -> str:
        return f"card_syschange_{change_id}"

    def record_capability_attempt(
        self,
        *,
        capability_id: str,
        outcome: str,
        reason: str = "",
        actor: str = "script",
    ) -> EventRecord:
        """Record a capability attempt for the v1.2/v1.3 X5 Launch Gate."""
        if outcome not in ("succeeded", "skipped_with_reason"):
            raise SysChangeError(f"非法能力尝试结果 outcome={outcome!r}，仅允许 succeeded 或 skipped_with_reason")
        if outcome == "skipped_with_reason" and not reason.strip():
            raise SysChangeError(f"能力 {capability_id} 跳过时必须写明原因 (如缺 torch/pandas 或样本<400)")
        rec, _ = self.store.append(
            flow_id="syschange",
            entity_id=f"cap:{capability_id}",
            card_id="card_syschange_launch_gate",
            event_type="capability.attempted",
            station_from="X5",
            station_to="X5",
            actor=actor,
            evidence_kind="verified",
            payload={"capability_id": capability_id, "outcome": outcome, "reason": reason},
        )
        return rec

    def x1_open_and_extract_contracts(
        self,
        *,
        change_id: str,
        title: str,
        target_code_dir: Path | None = None,
        rule_text_only: bool = False,
    ) -> EventRecord:
        """X1 改动立项与合同提取: mandatory static contract extraction; rule-text-only -> rules.R1."""
        if rule_text_only:
            self.store.append(
                flow_id="syschange",
                entity_id=change_id,
                card_id=self._card_id(change_id),
                event_type="syschange.contract_extracted",
                station_from="X1",
                station_to="X1",
                actor="script",
                evidence_kind="verified",
                payload={"title": title, "rule_text_only": True, "files_scanned": 0},
            )
            create_handoff(
                self.store,
                from_flow="syschange",
                from_station="X1",
                to_flow="rules",
                to_station="R1",
                kind="rule_change",
                payload={"change_id": change_id, "title": title, "reason": "仅改规矩文本不改代码，转规矩流"},
            )
            return self.gate.try_advance(
                flow_id="syschange",
                entity_id=change_id,
                card_id=self._card_id(change_id),
                from_station="X1",
                to_station="handoff:rules:R1",
            )

        if target_code_dir is None or not target_code_dir.exists():
            raise SysChangeError("X1 拒收：代码改动必须提供有效的 target_code_dir 执行合同提取")
        report = extract_contracts(target_code_dir, include_legacy_destroy_list=False)
        self.store.append(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            event_type="syschange.contract_extracted",
            station_from="X1",
            station_to="X1",
            actor="script",
            evidence_kind="verified",
            payload={
                "title": title,
                "rule_text_only": False,
                "scanned_dir": report["scanned_dir"],
                "python_files_scanned": report["python_files_scanned"],
                "total_subprocess_calls": report["total_subprocess_calls"],
                "total_dynamic_imports": report["total_dynamic_imports"],
                "unique_env_vars": report["unique_env_vars"],
                "unique_sql_tables": report["unique_sql_tables"],
            },
        )
        return self.gate.try_advance(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            from_station="X1",
            to_station="X2",
        )

    def x2_sandbox_build_check(
        self,
        *,
        change_id: str,
        poka_yoke_reviews: list[dict],
        upcaster_version_safe: bool,
        component_registry_path: Path | None = None,
    ) -> EventRecord:
        """X2 沙箱开发、防错分级与组件登记."""
        if not self.ctx.is_sandbox:
            raise SysChangeError("X2 拒收：系统开发与改动校验必须在 STUDY_ENV=sandbox 下执行")
        if not upcaster_version_safe:
            raise SysChangeError("X2 拒收：违反事件版本纪律（严禁原地改旧事件字段，只许升 schema_ver + 写 upcaster）")
        for rev in poka_yoke_reviews:
            lvl = rev.get("level")
            if lvl not in ("control", "alert"):
                raise SysChangeError(f"X2 拒收：非法防错分级 {lvl!r}")
            if lvl == "alert" and not (rev.get("why_not_control") or "").strip():
                raise SysChangeError(f"X2 拒收：告警级防错 {rev.get('station')} 必须说明为何无法做成控制级")

        comp_path = component_registry_path or (CONFIG_DIR / "component_registry.json")
        comp_data = json.loads(comp_path.read_text(encoding="utf-8"))
        valid_cats = set(comp_data.get("priority_order", ["提分", "约束", "运维"]))
        for c in comp_data.get("components", []):
            if c.get("category") not in valid_cats:
                raise SysChangeError(f"X2 拒收：组件 {c.get('id')} 归属非法: {c.get('category')!r}")

        ok, errs, summary = run_flow_graph_checks(self.flows_dir, self.expected_events_path)
        if not ok:
            raise SysChangeError(f"X2 站图静态检查失败: {'; '.join(errs[:3])}")

        self.store.append(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            event_type="syschange.sandbox_built",
            station_from="X2",
            station_to="X2",
            actor="script",
            evidence_kind="verified",
            payload={
                "poka_yoke_reviews": poka_yoke_reviews,
                "upcaster_version_safe": True,
                "components_registered": len(comp_data.get("components", [])),
                "total_stations": summary["total_stations"],
            },
        )
        return self.gate.try_advance(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            from_station="X2",
            to_station="X3",
        )

    def x3_verify_tests_replay_and_thresholds(
        self,
        *,
        change_id: str,
        credential_tests_passed: bool,
        threshold_checks: list[dict],
    ) -> EventRecord:
        """X3 凭证测试、老事件回放与规格检查 (v1.3 granularity cap <= subject/question_type)."""
        if not credential_tests_passed:
            raise SysChangeError("X3 拒收：凭证测试未全部通过（退回 X2）")

        # 1. Verify schema_ver=1 upcaster replay works deterministically
        ver, up = upcast_event("station.passed", 1, {"stamp_id": "stp_x3_replay", "evidence_refs": []})
        if ver != LATEST_SCHEMA_VER["station.passed"] or "reserved" not in up:
            raise SysChangeError("X3 拒收：schema_ver=1 老事件 upcaster 回放校验失败")

        # 2. Verify auto_heal boundary physically blocks learning station
        blocked_learning = False
        try:
            self.gate.register_auto_healer("vocab", "V3", lambda: None)
        except SelfHealForbiddenError:
            blocked_learning = True
        if not blocked_learning:
            raise SysChangeError("X3 拒收：学习站未能物理拦截自愈器注册")

        # 3. v1.3 Revision Item 1: Threshold rationality check with HARD KP-level prohibition
        for spec in threshold_checks:
            gran = (spec.get("granularity") or "").strip().lower()
            name = spec.get("name", "?")
            if gran == "kp":
                raise SysChangeError(
                    f"X3 拒收：阈值规格 {name!r} 违反粒度上限——实测现行 attempts 237 条仅覆盖 34/259 个 KP，KP 层连展示性阈值都不许挂！"
                )
            if gran not in ALLOWED_THRESHOLD_GRANULARITIES:
                raise SysChangeError(
                    f"X3 拒收：阈值规格 {name!r} 粒度 {gran!r} 非法，仅允许 {sorted(ALLOWED_THRESHOLD_GRANULARITIES)}"
                )
            rate = float(spec.get("historical_trigger_rate", 0.0))
            if rate > 0.8:
                raise SysChangeError(f"X3 拒收：阈值规格 {name!r} 历史触发率 {rate:.2f} > 0.80（极端刷屏）")

        self.store.append(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            event_type="syschange.tests_passed",
            station_from="X3",
            station_to="X3",
            actor="script",
            evidence_kind="verified",
            payload={
                "credential_tests_passed": True,
                "upcaster_replay_ok": True,
                "auto_heal_boundary_ok": True,
                "threshold_checks_count": len(threshold_checks),
                "kp_level_thresholds": 0,
            },
        )
        return self.gate.try_advance(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            from_station="X3",
            to_station="X4",
        )

    def x4_reconcile_and_hygiene(
        self,
        *,
        change_id: str,
        reconcile_passed: bool,
        current_rule_count: int,
        code_dir: Path,
    ) -> EventRecord:
        """X4 数据对账与规矩增量核查."""
        if not reconcile_passed:
            raise SysChangeError("X4 拒收：四层数据对账未通过（退回 X2）")
        rule_cap = int(self.runtime_cfg.get("rule_cap", 19))
        if current_rule_count > rule_cap:
            raise SysChangeError(f"X4 拒收：规则总量 {current_rule_count} 超出 cap={rule_cap}")
        ok, errs, _ = run_flow_graph_checks(self.flows_dir, self.expected_events_path)
        if not ok:
            raise SysChangeError(f"X4 站图与站数红线检查失败: {'; '.join(errs[:3])}")
        hygiene = scan_repo_hygiene(code_dir)
        if hygiene:
            raise SysChangeError(f"X4 代码仓卫生扫描不通过: {'; '.join(hygiene[:3])}")

        self.store.append(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            event_type="syschange.reconciled",
            station_from="X4",
            station_to="X4",
            actor="script",
            evidence_kind="verified",
            payload={
                "reconcile_passed": True,
                "rule_count": current_rule_count,
                "hygiene_violations": 0,
            },
        )
        return self.gate.try_advance(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            from_station="X4",
            to_station="X5",
        )

    def x5_launch_gate_and_publish(
        self,
        *,
        change_id: str,
        git_sha: str,
        remote_ahead_commits: int = 0,
        repo_dir: Path | None = None,
        remote: str = "origin",
        branch: str = "main",
        is_major_cutover: bool = False,
        cutover_date: str | None = None,
        backup_verified_sha: str = "",
    ) -> EventRecord:
        """X5 防覆盖发布与上线闸 (v1.2/v1.3: every declared capability attempted with result record).

        远端领先数优先实测：传 repo_dir 时真调 check_remote_not_ahead() 拿数
        （覆盖调用方喂的 remote_ahead_commits）；不传时才沿用调用方喂的值
        （兼容旧调用方/模拟脚本，默认 0）。
        """
        ahead = int(remote_ahead_commits)
        if repo_dir is not None:
            _ok, ahead, _detail = check_remote_not_ahead(Path(repo_dir), remote, branch)
        if ahead > 0:
            raise SysChangeError(f"X5 拒推：远端领先 {ahead} 个提交，禁止覆盖推送！")

        # v1.3 Revision Item 7: Mock-2 blackout window (2027-01-13/14)
        if is_major_cutover and cutover_date:
            bw = self.runtime_cfg.get("switch_blackout_window", {})
            if bw.get("start") and bw.get("end") and bw["start"] <= cutover_date <= bw["end"]:
                raise SysChangeError(
                    f"X5 拒切：切换日 {cutover_date} 落入二模周避让窗口 ({bw['start']}~{bw['end']})，必须赶在二模前或推到二模后"
                )

        # v1.2/v1.3 Launch Gate: check every declared capability in expected_events.json was attempted
        exp_cfg = json.loads(self.expected_events_path.read_text(encoding="utf-8"))
        declared_ids = [item["id"] for item in exp_cfg.get("expected_events", [])]
        attempted_caps: dict[str, dict] = {}
        produced_types: set[str] = set()
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=True, upcast=False):
                produced_types.add(ev.event_type)
                if ev.event_type == "capability.attempted":
                    cid = ev.payload["capability_id"]
                    attempted_caps[cid] = ev.payload

        never_attempted = [cid for cid in declared_ids if cid not in attempted_caps]
        if never_attempted:
            raise SysChangeError(
                f"X5 上线闸拦截：以下已声明能力从未尝试过且无结果记录 ({len(never_attempted)} 项): {never_attempted[:5]}"
            )

        if not backup_verified_sha.strip():
            raise SysChangeError("X5 拒推：缺少发布前流 9 B1 热备哈希凭证")

        self.store.append(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            event_type="syschange.release_ready",
            station_from="X5",
            station_to="X5",
            actor="script",
            evidence_kind="verified",
            payload={"change_id": change_id, "backup_verified_sha": backup_verified_sha},
        )
        self.store.append(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            event_type="syschange.published",
            station_from="X5",
            station_to="X5",
            actor="script",
            evidence_kind="verified",
            payload={
                "change_id": change_id,
                "git_sha": git_sha,
                "backup_verified_sha": backup_verified_sha,
                "capabilities_verified": len(declared_ids),
            },
        )
        return self.gate.try_advance(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            from_station="X5",
            to_station="X6",
        )

    def x6_verify_first_run(self, *, change_id: str, observed_event_id: str) -> EventRecord:
        """X6 首跑观测通过 -> END."""
        self.store.append(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            event_type="syschange.first_run_verified",
            station_from="X6",
            station_to="X6",
            actor="gate",
            evidence_kind="verified",
            payload={"change_id": change_id, "observed_event_id": observed_event_id},
        )
        return self.gate.try_advance(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            from_station="X6",
            to_station="END",
        )

    def x6_rollback_via_compensation(
        self,
        *,
        change_id: str,
        rollback_git_sha: str,
        reason: str,
        projections_db: Path | str,
    ) -> tuple[EventRecord, dict[str, int]]:
        """X6 事件补偿回退（绝不手改数据库，写补偿事件并全量重放投影）."""
        if not reason.strip() or not rollback_git_sha.strip():
            raise SysChangeError("X6 回退必须提供 rollback_git_sha 与 reason")
        rec, _ = self.store.append(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            event_type="syschange.rolled_back",
            station_from="X6",
            station_to="X1",
            actor="gate",
            evidence_kind="verified",
            payload={
                "change_id": change_id,
                "rollback_git_sha": rollback_git_sha,
                "reason": reason,
            },
        )
        counts = rebuild_all(self.store.db_path, projections_db)
        # 终态重开规则 (a)：卡已在 END 时 X6 -> X1 仍放行（syschange.json 声明
        # reopen_from_end，gate 所有者定，2026-12-10）。证据不齐时直调会抛
        # GateRejectedError——失败出声，不许静默跳过。
        self.gate.try_advance(
            flow_id="syschange",
            entity_id=change_id,
            card_id=self._card_id(change_id),
            from_station="X6",
            to_station="X1",
        )
        return rec, counts
