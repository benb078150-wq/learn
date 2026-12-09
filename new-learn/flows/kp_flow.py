"""Flow 3: Knowledge Point Flow (知识点流 K1-K7, auto_heal=false) — Blueprint v1.3.

Enforces:
- K1: Valid subject (math/english/computer/chinese), title character gate (ban newline/tab/pipe/fake kp_id),
      duplicate title rejection, initial status `未学习`, KP FSRS card init (14-day cap).
- K2: Block checklist gate (`len(items) >= 1` required, explicit ledger or zero-row syllabus fallback),
      OR explicit Ben override `[自报·越门]` (`cross_checkable=False`).
- K3: Teach activation (`已讲解`) requiring all checklist items checked OR valid deferral (`<= today+30d`);
      3rd consecutive deferral PHYSICALLY REQUIRES `defer_choice in ("clear", "split", "drop")`.
- K4: Practice & verdict gate (`练习中`) — blocks attempts on `未学习`/`已归档` KPs, requires non-empty
      `verdict`, feeds KP FSRS card (wrong->1, hinted->2, independent->3, max 14d), tracks >=2 independent
      unhinted right answers + 0 open linked stuck points to unlock K5.
- K5: Independent blind judge — CODE-LEVEL strips/rejects any instant self-eval fields, verifies all 4
      mastery rubrics + `judge_session_id`; `unjudged` NEVER promotes to K6; fail loops K4 + handoff stuck.S1.
- K6: Mastered (`已掌握`) maintenance & delayed review — rating==1 auto-demotes to `需复习` -> K4.
- K7: Archive freeze (`已归档`) — ONLY via `kp.archive_logged`, blocks all writes until `kp.unarchived`.
"""
from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from core.clock import now_dt, now_iso_ms, today_ymd
from core.events import EventRecord, EventStore
from core.fsrs_adapter import (
    KP_MAX_INTERVAL_DAYS,
    map_attempt_to_kp_rating,
    new_card_json,
    retrievability,
    review_card,
)
from core.gate import TransitionGate
from core.handoff import create_handoff
from core.runtime import FLOWS_DIR

VALID_SUBJECTS = frozenset({"math", "english", "computer", "chinese"})
FAKE_KP_ID_RE = re.compile(r"^kp_[0-9a-f]{6,}$", re.IGNORECASE)
FORBIDDEN_BLIND_JUDGE_KEYS = frozenset({
    "instant_self_eval",
    "self_eval",
    "self_confidence",
    "teaching_transcript",
    "subjective_note",
})
MASTERY_RUBRICS = (
    "unprompted_recall",
    "explain_conditions",
    "independent_apply",
    "distinguish_confusables",
)


class KPFlowError(RuntimeError):
    """Raised when a KP Flow gate blocks an invalid action or missing credential."""


def validate_kp_title(title: str) -> str:
    t = (title or "").strip()
    if not t:
        raise KPFlowError("K1 拒收：KP 标题不能为空")
    if any(ch in t for ch in ("\n", "\r", "\t", "|")):
        raise KPFlowError(f"K1 拒收：标题未过字符门（禁止换行/制表/竖线）: {t!r}")
    if FAKE_KP_ID_RE.match(t):
        raise KPFlowError(f"K1 拒收：标题疑似伪 kp_id 占位符: {t!r}")
    return t


class KPFlow:
    def __init__(self, store: EventStore, *, flows_dir: Path | None = None):
        self.store = store
        self.flows_dir = flows_dir or FLOWS_DIR
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, kp_id: str) -> str:
        return f"card_kp_{kp_id}"

    def _next_int_id(self, event_type: str) -> int:
        mx = 0
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if ev.event_type == event_type:
                    mx = max(mx, int(ev.payload.get("id") or 0))
        return mx + 1

    def get_kp_state(self, kp_id: str) -> dict | None:
        kp: dict | None = None
        rev: dict | None = None
        if not self.store.db_path.exists():
            return None
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            p = ev.payload
            if ev.event_type == "kp.upserted" and p.get("kp_id") == kp_id:
                kp = dict(p)
            elif ev.event_type == "kp.review_state_upserted" and p.get("kp_id") == kp_id:
                rev = dict(p)
        if kp is None:
            return None
        kp["review_state"] = rev or {}
        return kp

    def _assert_not_archived(self, kp_id: str, action: str) -> dict:
        st = self.get_kp_state(kp_id)
        if st is None:
            raise KPFlowError(f"{action} 拒收：未知知识点 {kp_id!r}")
        if st["status"] == "已归档":
            raise KPFlowError(f"K7 归档硬拦截：{kp_id} 已归档，严禁执行 {action}（须先 kp.unarchived 解冻）")
        return st

    def _all_titles(self) -> set[tuple[str, str]]:
        titles: dict[str, tuple[str, str]] = {}
        if self.store.db_path.exists():
            for ev in self.store.iter_events(include_synthetic=False, upcast=False):
                if ev.event_type == "kp.upserted":
                    p = ev.payload
                    titles[p["kp_id"]] = (p["subject"], p["title"].strip())
        return set(titles.values())

    def k1_create_kp(
        self,
        *,
        kp_id: str,
        subject: str,
        title: str,
        description: str = "",
        in_shandong_syllabus: bool = True,
        now: datetime | None = None,
    ) -> EventRecord:
        """K1 大纲建档与挂材."""
        if not in_shandong_syllabus:
            raise KPFlowError("K1 拒收：严禁超纲内容建档（须以山东专升本大纲为界）")
        if subject not in VALID_SUBJECTS:
            raise KPFlowError(f"K1 拒收：非法学科 {subject!r}，允许 {sorted(VALID_SUBJECTS)}")
        clean_title = validate_kp_title(title)
        if (subject, clean_title) in self._all_titles():
            raise KPFlowError(f"K1 拒收：学科 {subject} 下已存在同名知识点 {clean_title!r}")

        ts = (now or now_dt()).isoformat()
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.upserted",
            station_from="K1",
            station_to="K1",
            actor="script",
            evidence_kind="verified",
            payload={
                "kp_id": kp_id,
                "title": clean_title,
                "subject": subject,
                "description": description,
                "status": "未学习",
                "evidence": "",
                "created_at": ts,
                "updated_at": ts,
            },
        )
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.review_state_upserted",
            station_from="K1",
            station_to="K1",
            actor="script",
            evidence_kind="verified",
            payload={
                "kp_id": kp_id,
                "next_due_at": None,
                "streak_ok": 0,
                "streak_fail": 0,
                "last_result": None,
                "last_reviewed_at": None,
                "fsrs_card": new_card_json(now),
            },
        )
        return self.gate.try_advance(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            from_station="K1",
            to_station="K2",
        )

    def k1_rename_kp(self, *, kp_id: str, new_title: str) -> EventRecord:
        """K1 rename (never creates duplicate; blocked if archived)."""
        st = self._assert_not_archived(kp_id, "rename")
        clean = validate_kp_title(new_title)
        updated = {k: v for k, v in st.items() if k != "review_state"}
        updated["title"] = clean
        updated["updated_at"] = now_iso_ms()
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.renamed",
            station_from="K1",
            station_to="K1",
            actor="script",
            evidence_kind="verified",
            payload={"kp_id": kp_id, "old_title": st["title"], "new_title": clean},
        )
        rec, _ = self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.upserted",
            station_from="K1",
            station_to="K1",
            actor="script",
            evidence_kind="verified",
            payload=updated,
        )
        return rec

    def k2_pull_block_checklist(
        self,
        *,
        kp_id: str,
        items: list[str],
        source: str = "ledger",
        override_reason: str = "",
    ) -> EventRecord:
        """K2 新块拉单 (块清单门): rejects empty items unless Ben explicitly overrides with reason."""
        self._assert_not_archived(kp_id, "pull_checklist")
        if override_reason.strip():
            # Ben override path [自报·越门] (cross_checkable=False)
            self.store.append(
                flow_id="kp",
                entity_id=kp_id,
                card_id=self._card_id(kp_id),
                event_type="kp.checklist_pulled",
                station_from="K2",
                station_to="K2",
                actor="ben",
                evidence_kind="self_report",
                payload={"kp_id": kp_id, "items": items or ["[越门直放]"], "source": "ben_override", "override_reason": override_reason.strip()},
            )
            return self.gate.try_advance(
                flow_id="kp",
                entity_id=kp_id,
                card_id=self._card_id(kp_id),
                from_station="K2",
                to_station="K3",
                provided_self_reports={"ben_override_gate": {"note": override_reason.strip()}},
            )

        clean_items = [str(x).strip() for x in items if str(x).strip()]
        if not clean_items:
            raise KPFlowError(f"K2 块清单门拦截 ({kp_id})：空清单拒过（子项数必须 >= 1）")
        if source not in ("ledger", "syllabus_zero_row_fallback"):
            raise KPFlowError(f"K2 拒收：非法清单来源 {source!r}")

        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.checklist_pulled",
            station_from="K2",
            station_to="K2",
            actor="script",
            evidence_kind="verified",
            payload={"kp_id": kp_id, "items": clean_items, "source": source},
        )
        return self.gate.try_advance(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            from_station="K2",
            to_station="K3",
        )

    def k3_activate_taught(
        self,
        *,
        kp_id: str,
        unchecked_count: int = 0,
        defer_until: str | None = None,
        defer_count: int = 0,
        defer_choice: str | None = None,
        now: datetime | None = None,
    ) -> EventRecord:
        """K3 讲解激活 (已讲解): enforces checklist complete OR valid defer; 3rd defer -> clear/split/drop."""
        st = self._assert_not_archived(kp_id, "activate_taught")
        cur = now or now_dt()
        cur_date = cur.date()

        if unchecked_count > 0:
            if not defer_until:
                raise KPFlowError(f"K3 拦截 ({kp_id})：尚有 {unchecked_count} 个未勾子项且未提供合法顺延日期 defer_until")
            du = date.fromisoformat(defer_until)
            if du < cur_date or du > cur_date + timedelta(days=30):
                raise KPFlowError(f"K3 拦截 ({kp_id})：顺延日期 {defer_until} 超出合法窗口 (today..today+30d)")
            next_defer_count = int(defer_count) + 1
            if next_defer_count >= 3:
                if defer_choice not in ("clear", "split", "drop"):
                    raise KPFlowError(
                        f"K3 顺延三次三选一硬门 ({kp_id})：第 {next_defer_count} 次顺延必须由 Ben 明确选择 clear / split / drop"
                    )
            self.store.append(
                flow_id="kp",
                entity_id=kp_id,
                card_id=self._card_id(kp_id),
                event_type="kp.checklist_deferred",
                station_from="K3",
                station_to="K3",
                actor="ben",
                evidence_kind="verified",
                payload={
                    "kp_id": kp_id,
                    "unchecked_count": unchecked_count,
                    "defer_until": defer_until,
                    "defer_count": next_defer_count,
                    "defer_choice": defer_choice,
                },
            )
            if defer_choice == "split":
                self.store.append(
                    flow_id="kp",
                    entity_id=kp_id,
                    card_id=self._card_id(kp_id),
                    event_type="kp.activated_taught",
                    station_from="K3",
                    station_to="K3",
                    actor="script",
                    evidence_kind="verified",
                    payload={"kp_id": kp_id, "action": "split_back_to_k2"},
                )
                return self.gate.try_advance(
                    flow_id="kp", entity_id=kp_id, card_id=self._card_id(kp_id), from_station="K3", to_station="K2"
                )
            if defer_choice == "drop":
                self.store.append(
                    flow_id="kp",
                    entity_id=kp_id,
                    card_id=self._card_id(kp_id),
                    event_type="kp.activated_taught",
                    station_from="K3",
                    station_to="K3",
                    actor="script",
                    evidence_kind="verified",
                    payload={"kp_id": kp_id, "action": "drop_to_k7"},
                )
                return self.gate.try_advance(
                    flow_id="kp", entity_id=kp_id, card_id=self._card_id(kp_id), from_station="K3", to_station="K7"
                )

        # Activate KP to 已讲解 and reset first due date to tomorrow
        updated = {k: v for k, v in st.items() if k != "review_state"}
        updated["status"] = "已讲解"
        updated["updated_at"] = cur.isoformat()
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.upserted",
            station_from="K3",
            station_to="K3",
            actor="script",
            evidence_kind="verified",
            payload=updated,
        )
        rev = dict(st.get("review_state") or {"kp_id": kp_id, "fsrs_card": new_card_json(cur)})
        rev["next_due_at"] = (cur_date + timedelta(days=1)).isoformat()
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.review_state_upserted",
            station_from="K3",
            station_to="K3",
            actor="script",
            evidence_kind="verified",
            payload=rev,
        )
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.activated_taught",
            station_from="K3",
            station_to="K3",
            actor="script",
            evidence_kind="verified",
            payload={"kp_id": kp_id, "status": "已讲解", "next_due_at": rev["next_due_at"]},
        )
        return self.gate.try_advance(
            flow_id="kp", entity_id=kp_id, card_id=self._card_id(kp_id), from_station="K3", to_station="K4"
        )

    def k4_log_attempt(
        self,
        *,
        kp_id: str,
        question: str,
        answer: str,
        result: str,
        hint_level: int,
        verdict: str,
        method: str = "",
        method_ok: int | None = None,
        is_mixed: bool = False,
        now: datetime | None = None,
    ) -> dict:
        """K4 练习与理解验证: blocks 未学习/已归档, enforces non-empty verdict, feeds KP FSRS (14d cap)."""
        st = self._assert_not_archived(kp_id, "attempt")
        if st["status"] == "未学习":
            raise KPFlowError(f"K4 拦截 ({kp_id})：严禁未学先考（当前状态为未学习，须先过 K2/K3）")
        if not (verdict or "").strip():
            raise KPFlowError(f"K4 判定门拦截 ({kp_id})：verdict 不能为空（先判定落账才许下一题）")
        if result not in ("right", "wrong", "partial"):
            raise KPFlowError(f"K4 拒收：非法 result={result!r}")
        if is_mixed and (not method.strip() or method_ok is None):
            raise KPFlowError(f"K4 拒收 ({kp_id})：混题必须同时记录 method 与 method_ok")

        cur = now or now_dt()
        att_id = f"att_{uuid.uuid4().hex[:12]}"
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="attempt.logged",
            station_from="K4",
            station_to="K4",
            actor="ben",
            evidence_kind="verified",
            payload={
                "event_id": att_id,
                "kp_id": kp_id,
                "question": question,
                "answer": answer,
                "result": result,
                "hint_level": int(hint_level),
                "created_at": cur.isoformat(),
                "method": method,
                "method_ok": method_ok,
                "verdict": verdict.strip(),
            },
        )
        # Transition status 已讲解/需复习 -> 练习中
        if st["status"] in ("已讲解", "需复习"):
            updated = {k: v for k, v in st.items() if k != "review_state"}
            updated["status"] = "练习中"
            updated["updated_at"] = cur.isoformat()
            self.store.append(
                flow_id="kp",
                entity_id=kp_id,
                card_id=self._card_id(kp_id),
                event_type="kp.upserted",
                station_from="K4",
                station_to="K4",
                actor="script",
                evidence_kind="verified",
                payload=updated,
            )

        # Feed KP FSRS card (wrong->1, hinted->2, independent->3, max 14 days!)
        rating = map_attempt_to_kp_rating(result, hint_level)
        rev = dict(st.get("review_state") or {"kp_id": kp_id, "streak_ok": 0, "streak_fail": 0, "fsrs_card": ""})
        new_card, new_due = review_card(
            rev.get("fsrs_card", ""),
            rating,
            now=cur,
            pull_rating1_to_today=False,
            max_interval_days=KP_MAX_INTERVAL_DAYS,
        )
        rev["fsrs_card"] = new_card
        rev["next_due_at"] = new_due
        rev["last_result"] = result
        rev["last_reviewed_at"] = cur.isoformat()
        if result == "right":
            rev["streak_ok"] = int(rev.get("streak_ok") or 0) + 1
            rev["streak_fail"] = 0
        else:
            rev["streak_fail"] = int(rev.get("streak_fail") or 0) + 1
            rev["streak_ok"] = 0
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.review_state_upserted",
            station_from="K4",
            station_to="K4",
            actor="script",
            evidence_kind="verified",
            payload=rev,
        )

        # Check independent unhinted right attempts count & open linked stuck points
        indep_ok = 0
        open_stuck_ids: dict[str, str] = {}
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            p = ev.payload
            if ev.event_type == "attempt.logged" and p.get("kp_id") == kp_id:
                if p.get("result") == "right" and int(p.get("hint_level") or 0) == 0 and (p.get("verdict") or "").strip():
                    indep_ok += 1
            elif ev.event_type == "stuck.upserted" and p.get("kp_id") == kp_id:
                open_stuck_ids[p["id"]] = p["status"]
        open_stuck = [sid for sid, status in open_stuck_ids.items() if status not in ("closed", "downgraded")]
        ready_k5 = indep_ok >= 2 and len(open_stuck) == 0

        if ready_k5:
            self.gate.try_advance(
                flow_id="kp", entity_id=kp_id, card_id=self._card_id(kp_id), from_station="K4", to_station="K5"
            )

        return {
            "attempt_id": att_id,
            "fsrs_rating": rating,
            "next_due_at": new_due,
            "predicted_retention": retrievability(new_card, cur),
            "independent_right_count": indep_ok,
            "open_stuck_count": len(open_stuck),
            "advanced_to_k5": ready_k5,
        }

    def k5_blind_judge(
        self,
        *,
        kp_id: str,
        judge_session_id: str,
        judge_input_payload: dict,
        rubrics: dict[str, bool] | None,
        unavailable: bool = False,
        now: datetime | None = None,
    ) -> dict:
        """K5 独立盲判验收: strips/rejects instant self-eval; unjudged NEVER promotes to K6."""
        st = self._assert_not_archived(kp_id, "blind_judge")
        cur = now or now_dt()

        # Code-level rejection of instant self-eval / teaching process leakage into blind judge
        leaked = sorted(set(judge_input_payload.keys()) & FORBIDDEN_BLIND_JUDGE_KEYS)
        if leaked:
            raise KPFlowError(
                f"K5 盲判隔离红线拦截 ({kp_id})：盲判输入严禁包含即时自评或讲解过程字段: {leaked}"
            )

        if unavailable:
            self.store.append(
                flow_id="kp",
                entity_id=kp_id,
                card_id=self._card_id(kp_id),
                event_type="blind_judge.unjudged",
                station_from="K5",
                station_to="K5",
                actor="script",
                evidence_kind="system",
                payload={"kp_id": kp_id, "reason": "blind_judge_unavailable"},
            )
            return {"kp_id": kp_id, "outcome": "unjudged", "promoted": False}

        if not judge_session_id.strip():
            raise KPFlowError("K5 拒收：缺少独立盲判 judge_session_id")
        if not isinstance(rubrics, dict) or any(k not in rubrics for k in MASTERY_RUBRICS):
            raise KPFlowError(f"K5 拒收：rubrics 必须完整包含四条掌握项 {MASTERY_RUBRICS}")

        all_pass = all(bool(rubrics[k]) for k in MASTERY_RUBRICS)
        if not all_pass:
            failed_keys = [k for k in MASTERY_RUBRICS if not rubrics[k]]
            self.store.append(
                flow_id="kp",
                entity_id=kp_id,
                card_id=self._card_id(kp_id),
                event_type="blind_judge.failed",
                station_from="K5",
                station_to="K4",
                actor="model",
                evidence_kind="verified",
                payload={"kp_id": kp_id, "judge_session_id": judge_session_id, "failed_rubrics": failed_keys},
            )
            create_handoff(
                self.store,
                from_flow="kp",
                from_station="K5",
                to_flow="stuck",
                to_station="S1",
                kind="one_off_task",
                payload={"kp_id": kp_id, "subject": st["subject"], "title": f"{st['title']} 盲判未过 ({','.join(failed_keys)})"},
            )
            return {"kp_id": kp_id, "outcome": "failed", "failed_rubrics": failed_keys, "promoted": False}

        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="blind_judge.passed",
            station_from="K5",
            station_to="K5",
            actor="model",
            evidence_kind="verified",
            payload={
                "kp_id": kp_id,
                "judge_session_id": judge_session_id,
                "rubrics": {k: True for k in MASTERY_RUBRICS},
                "no_instant_self_eval_asserted": True,
            },
        )
        self.gate.try_advance(
            flow_id="kp", entity_id=kp_id, card_id=self._card_id(kp_id), from_station="K5", to_station="K6"
        )
        # Promote status to 已掌握
        updated = {k: v for k, v in st.items() if k != "review_state"}
        updated["status"] = "已掌握"
        updated["evidence"] = f"blind_judge:{judge_session_id}"
        updated["updated_at"] = cur.isoformat()
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.upserted",
            station_from="K6",
            station_to="K6",
            actor="gate",
            evidence_kind="verified",
            payload=updated,
        )
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.mastered",
            station_from="K6",
            station_to="K6",
            actor="gate",
            evidence_kind="verified",
            payload={"kp_id": kp_id, "judge_session_id": judge_session_id},
        )
        return {"kp_id": kp_id, "outcome": "passed", "promoted": True}

    def k6_delayed_review(self, *, kp_id: str, rating: int, hint_level: int = 0, now: datetime | None = None) -> dict:
        """K6 已掌握维护与延迟复测: rating==1 auto-demotes to 需复习 -> K4."""
        st = self._assert_not_archived(kp_id, "review")
        if rating not in (1, 2, 3, 4):
            raise KPFlowError(f"K6 拒收：rating={rating!r} 非法")
        cur = now or now_dt()
        rid = self._next_int_id("kp.review_logged")
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.review_logged",
            station_from="K6",
            station_to="K6",
            actor="ben",
            evidence_kind="verified",
            payload={
                "id": rid,
                "kp_id": kp_id,
                "rating": int(rating),
                "result": "right" if rating >= 3 else "wrong",
                "hint_level": int(hint_level),
                "created_at": cur.isoformat(),
            },
        )
        if rating == 1:
            updated = {k: v for k, v in st.items() if k != "review_state"}
            updated["status"] = "需复习"
            updated["updated_at"] = cur.isoformat()
            self.store.append(
                flow_id="kp",
                entity_id=kp_id,
                card_id=self._card_id(kp_id),
                event_type="kp.upserted",
                station_from="K6",
                station_to="K4",
                actor="gate",
                evidence_kind="verified",
                payload=updated,
            )
            self.store.append(
                flow_id="kp",
                entity_id=kp_id,
                card_id=self._card_id(kp_id),
                event_type="kp.demoted_to_review",
                station_from="K6",
                station_to="K4",
                actor="gate",
                evidence_kind="verified",
                payload={"kp_id": kp_id, "rating": 1},
            )
            self.gate.try_advance(
                flow_id="kp", entity_id=kp_id, card_id=self._card_id(kp_id), from_station="K6", to_station="K4"
            )
            return {"kp_id": kp_id, "demoted": True, "next_station": "K4"}

        self.gate.try_advance(
            flow_id="kp", entity_id=kp_id, card_id=self._card_id(kp_id), from_station="K6", to_station="END"
        )
        return {"kp_id": kp_id, "demoted": False, "next_station": "END"}

    def k7_archive(self, *, kp_id: str, reason: str, now: datetime | None = None) -> EventRecord:
        """K7 归档冻结: only valid path into 已归档."""
        st = self._assert_not_archived(kp_id, "archive")
        cur = now or now_dt()
        aid = self._next_int_id("kp.archive_logged")
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.archive_logged",
            station_from="K7",
            station_to="K7",
            actor="ben",
            evidence_kind="verified",
            payload={"id": aid, "kp_id": kp_id, "prev_status": st["status"], "action": f"archive:{reason}", "created_at": cur.isoformat()},
        )
        updated = {k: v for k, v in st.items() if k != "review_state"}
        updated["status"] = "已归档"
        updated["updated_at"] = cur.isoformat()
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.upserted",
            station_from="K7",
            station_to="K7",
            actor="gate",
            evidence_kind="verified",
            payload=updated,
        )
        return self.gate.try_advance(
            flow_id="kp", entity_id=kp_id, card_id=self._card_id(kp_id), from_station="K7", to_station="END"
        )

    def k7_unarchive(self, *, kp_id: str, now: datetime | None = None) -> EventRecord:
        """K7 解冻: restores exact prev_status from archive_log."""
        st = self.get_kp_state(kp_id)
        if st is None or st["status"] != "已归档":
            raise KPFlowError(f"K7 解冻拒收：{kp_id} 当前不是已归档状态")
        prev_status = "未学习"
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            if ev.event_type == "kp.archive_logged" and ev.payload.get("kp_id") == kp_id:
                prev_status = ev.payload["prev_status"]
        cur = now or now_dt()
        updated = {k: v for k, v in st.items() if k != "review_state"}
        updated["status"] = prev_status
        updated["updated_at"] = cur.isoformat()
        self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.upserted",
            station_from="K7",
            station_to="K4",
            actor="gate",
            evidence_kind="verified",
            payload=updated,
        )
        rec, _ = self.store.append(
            flow_id="kp",
            entity_id=kp_id,
            card_id=self._card_id(kp_id),
            event_type="kp.unarchived",
            station_from="K7",
            station_to="K4",
            actor="ben",
            evidence_kind="verified",
            payload={"kp_id": kp_id, "restored_status": prev_status},
        )
        return rec
