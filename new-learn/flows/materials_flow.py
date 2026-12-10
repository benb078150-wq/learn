"""Flow 7: Materials Flow (材料流 M1-M6, auto_heal=false) — Blueprint v1.3.

Directly fixes "37 teaching materials, 17 unused & 20 used once then buried":
- M1: File existence + SHA256 deduplication; weekly class schedule image/data goes
      straight through M1 -> `material.calendar_updated` for prompt avoidance (no separate mechanism).
- M2: Shandong syllabus check + 100% page/image extraction completeness check (missing pages lock
      `incomplete` and block M3, e.g. 名词复习卷第5页) + 4-role classification
      (`active_binding` / `stage_gated` / `archive_source` / `deprecated`).
- M3: HARD trigger-binding gate — `active_binding` MUST bind >=1 trigger (`kp_ids`/`slot`/`session_type`/`stage_from`)
      or is rejected; compiles `知识库/索引.md` view directly from events.
- M4: On-demand automatic routing attaching material paths + index pointers to matching sessions/KPs/slots.
- M5: Usage evidencing (`material.used`, tracking `last_used_at`, `use_count`, and drawn episodes for 每日积累.md).
- M6: 14-day dormancy audit for `active_binding` + `complete==True` materials -> Ben 3-way disposition
      (`rebind` -> M3, `reclassify` -> END, `deprecate` -> END).
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

from core.clock import TZ_SHANGHAI, now_dt
from core.events import EventRecord, EventStore
from core.gate import GateRejectedError, TransitionGate
from core.runtime import FLOWS_DIR

VALID_ROLES = frozenset({"active_binding", "stage_gated", "archive_source", "deprecated"})
VALID_TRIGGER_KEYS = frozenset({"kp_ids", "slot", "session_type", "stage_from"})


class MaterialsFlowError(RuntimeError):
    """Raised when a Materials Flow gate rejects duplicate, incomplete, or triggerless material."""


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SHANGHAI)
    return dt.astimezone(TZ_SHANGHAI)


class MaterialsFlow:
    def __init__(self, store: EventStore, *, flows_dir: Path | None = None):
        self.store = store
        self.flows_dir = flows_dir or FLOWS_DIR
        self.gate = TransitionGate(store, flows_dir=self.flows_dir)

    def _card_id(self, material_id: str) -> str:
        return f"card_mat_{material_id}"

    def _card_current_station(self, entity_id: str, card_id: str) -> str | None:
        """该卡在该实体下的当前站：最近一条 station.passed 的去向；无记录返回 None。"""
        cur: str | None = None
        if not self.store.db_path.exists():
            return None
        for ev in self.store.iter_entity_events("materials", entity_id, include_synthetic=False, upcast=False):
            if ev.event_type == "station.passed" and ev.card_id == card_id:
                cur = ev.station_to or ev.station_from
        return cur

    def _latest_unused_routing_session(self, material_id: str, *, exclude_session_id: str | None = None) -> str | None:
        """最近一次“路由出去但未取用”的场次：有 material.routed、无对应
        material.used、且未记过 material.routed_unused。无则返回 None。

        按路由顺序取最近一条；每轮 m4 取代时都会标记前一条（归纳成立），
        故正常只会有一条待标记（老数据多条时只标最近一条，其余可从
        事件账的 routed-without-used 推导）。
        """
        routed: list[str] = []
        used: set[str] = set()
        marked: set[str] = set()
        if not self.store.db_path.exists():
            return None
        for ev in self.store.iter_entity_events("materials", material_id, include_synthetic=False, upcast=False):
            sid = (ev.payload or {}).get("session_id")
            if ev.event_type == "material.routed" and sid:
                routed.append(sid)
            elif ev.event_type == "material.used" and sid:
                used.add(sid)
            elif ev.event_type == "material.routed_unused" and sid:
                marked.add(sid)
        for sid in reversed(routed):
            if sid == exclude_session_id:
                continue
            if sid not in used and sid not in marked:
                return sid
        return None

    def _load_materials_state(self) -> dict[str, dict]:
        mats: dict[str, dict] = {}
        if not self.store.db_path.exists():
            return mats
        for ev in self.store.iter_events(include_synthetic=False, upcast=False):
            p = ev.payload
            mid = p.get("material_id")
            if not mid:
                continue
            if ev.event_type == "material.registered":
                prev = mats.get(mid, {})
                mats[mid] = {
                    "material_id": mid,
                    "path": p["path"],
                    "subject": p.get("subject", ""),
                    "role": p.get("role", "pending"),
                    "complete": bool(p.get("complete", False)),
                    "sha256": p["sha256"],
                    "triggers": dict(p.get("triggers") or {}),
                    "index_ref": p.get("index_ref", prev.get("index_ref", "")),
                    "registered_at": prev.get("registered_at", ev.ts),
                    "last_used_at": prev.get("last_used_at"),
                    "use_count": int(prev.get("use_count", 0)),
                    "drawn_episodes": list(prev.get("drawn_episodes", [])),
                }
            elif ev.event_type == "material.quality_verified" and mid in mats:
                mats[mid]["role"] = p["role"]
                mats[mid]["complete"] = bool(p["complete"])
                mats[mid]["syllabus_checked"] = bool(p["syllabus_checked"])
                mats[mid]["index_ref"] = p.get("index_ref", "")
            elif ev.event_type == "material.triggers_bound" and mid in mats:
                mats[mid]["triggers"] = dict(p["triggers"])
            elif ev.event_type == "material.used" and mid in mats:
                mats[mid]["last_used_at"] = ev.ts
                mats[mid]["use_count"] = int(mats[mid]["use_count"]) + 1
                if p.get("episode_id"):
                    mats[mid]["drawn_episodes"].append(p["episode_id"])
            elif ev.event_type == "material.disposition_done" and mid in mats:
                if p.get("new_role"):
                    mats[mid]["role"] = p["new_role"]
        return mats

    def m1_ingest_material(
        self,
        *,
        material_id: str,
        file_path: Path,
        subject: str,
        source: str = "ben_upload",
        weekly_calendar_blocks: list[dict] | None = None,
        now: datetime | None = None,
    ) -> dict:
        """M1 源头入库: hashes file, rejects duplicate SHA256; weekly schedule ingests calendar blocks."""
        if not file_path.exists() or not file_path.is_file():
            raise MaterialsFlowError(f"M1 拒收：材料文件不存在 {file_path}")
        if file_path.stat().st_size == 0:
            raise MaterialsFlowError(f"M1 拒收：文件损坏或为空 {file_path}")

        sha = _sha256_file(file_path)
        existing = self._load_materials_state()
        for em in existing.values():
            if em["sha256"] == sha and em["material_id"] != material_id:
                raise MaterialsFlowError(f"M1 拒收：重复文件哈希 ({sha[:12]} 已存于 {em['material_id']})")

        cur = now or now_dt()
        self.store.append(
            flow_id="materials",
            entity_id=material_id,
            card_id=self._card_id(material_id),
            event_type="material.registered",
            station_from="M1",
            station_to="M1",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "material_id": material_id,
                "path": str(file_path.resolve()),
                "subject": subject,
                "source": source,
                "role": "pending",
                "complete": False,
                "sha256": sha,
                "triggers": {},
            },
        )
        cal_count = 0
        if weekly_calendar_blocks:
            # v1.3 Revision Item 9: weekly class schedule goes through M1 -> calendar events
            self.store.append(
                flow_id="materials",
                entity_id=material_id,
                card_id=self._card_id(material_id),
                event_type="material.calendar_updated",
                station_from="M1",
                station_to="M1",
                actor="script",
                evidence_kind="verified",
                ts=cur.isoformat(),
                payload={"material_id": material_id, "calendar_blocks": weekly_calendar_blocks},
            )
            cal_count = len(weekly_calendar_blocks)

        self.gate.try_advance(
            flow_id="materials", entity_id=material_id, card_id=self._card_id(material_id), from_station="M1", to_station="M2"
        )
        return {"material_id": material_id, "sha256": sha, "calendar_blocks_ingested": cal_count, "next_station": "M2"}

    def m2_quality_and_completeness_gate(
        self,
        *,
        material_id: str,
        syllabus_checked: bool,
        complete: bool,
        role: str,
        missing_pages_note: str = "",
        index_ref: str = "",
        now: datetime | None = None,
    ) -> dict:
        """M2 内容质量与完整度关: missing pages lock `incomplete` and block M3; archive_source/deprecated -> END."""
        if role not in VALID_ROLES:
            raise MaterialsFlowError(f"M2 拒收 ({material_id})：非法角色 role={role!r}")
        if not syllabus_checked:
            raise MaterialsFlowError(f"M2 拒收 ({material_id})：必须完成山东专升本大纲归属核查")

        cur = now or now_dt()
        self.store.append(
            flow_id="materials",
            entity_id=material_id,
            card_id=self._card_id(material_id),
            event_type="material.quality_verified",
            station_from="M2",
            station_to="M2",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "material_id": material_id,
                "syllabus_checked": True,
                "complete": bool(complete),
                "missing_pages_note": missing_pages_note,
                "role": role,
                "index_ref": index_ref,
            },
        )
        to_st = "END" if role in ("archive_source", "deprecated") else "M3"
        # M2 completeness & syllabus gate delegated directly to Gate + materials.json M2 predicate
        try:
            self.gate.try_advance(
                flow_id="materials", entity_id=material_id, card_id=self._card_id(material_id), from_station="M2", to_station=to_st
            )
        except GateRejectedError as exc:
            raise MaterialsFlowError(
                f"M2 完整度/质量关锁死 ({material_id})：{missing_pages_note or exc}"
            ) from exc
        return {"material_id": material_id, "role": role, "next_station": to_st}

    def m3_bind_triggers(self, *, material_id: str, triggers: dict, now: datetime | None = None) -> dict:
        """M3 触发器绑定: HARD rejects active_binding with empty triggers (kills 建了不用!)."""
        mats = self._load_materials_state()
        m = mats.get(material_id)
        if m is None:
            raise MaterialsFlowError(f"M3 拒收：未知材料 {material_id!r}")
        if not m.get("complete"):
            raise MaterialsFlowError(f"M3 拒收 ({material_id})：材料处于 incomplete，请先在 M2 补齐提取")

        clean = {k: v for k, v in (triggers or {}).items() if k in VALID_TRIGGER_KEYS and v}
        cur = now or now_dt()
        self.store.append(
            flow_id="materials",
            entity_id=material_id,
            card_id=self._card_id(material_id),
            event_type="material.triggers_bound",
            station_from="M3",
            station_to="M3",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"material_id": material_id, "triggers": clean},
        )
        # M3 non-empty trigger gate for active_binding delegated directly to Gate + materials.json M3 predicate
        try:
            self.gate.try_advance(
                flow_id="materials", entity_id=material_id, card_id=self._card_id(material_id), from_station="M3", to_station="M4"
            )
        except GateRejectedError as exc:
            raise MaterialsFlowError(
                f"M3 硬门拒收 ({material_id})：active_binding 材料必须至少绑定一个触发器 ({exc})"
            ) from exc
        # Re-emit material.registered projection update only after Gate passes
        self.store.append(
            flow_id="materials",
            entity_id=material_id,
            card_id=self._card_id(material_id),
            event_type="material.registered",
            station_from="M3",
            station_to="M3",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "material_id": material_id,
                "path": m["path"],
                "subject": m["subject"],
                "role": m["role"],
                "complete": True,
                "sha256": m["sha256"],
                "triggers": clean,
            },
        )
        return {"material_id": material_id, "triggers": clean, "next_station": "M4"}

    def m4_route_for_context(
        self,
        *,
        session_id: str,
        kp_ids: list[str] | None = None,
        slot: str | None = None,
        session_type: str | None = None,
        stage_active: str | None = None,
        now: datetime | None = None,
    ) -> list[dict]:
        """M4 按需自动路由推送: reverse-lookup bound materials and attach path + index_ref."""
        cur = now or now_dt()
        kp_set = set(kp_ids or [])
        mats = self._load_materials_state()
        routed: list[dict] = []

        for m in mats.values():
            if m["role"] not in ("active_binding", "stage_gated") or not m.get("complete"):
                continue
            tr = m.get("triggers") or {}
            matched_by: list[str] = []
            if kp_set and set(tr.get("kp_ids") or []) & kp_set:
                matched_by.append("kp_ids")
            if slot and tr.get("slot") == slot:
                matched_by.append("slot")
            if session_type and tr.get("session_type") == session_type:
                matched_by.append("session_type")
            if stage_active and tr.get("stage_from") == stage_active:
                matched_by.append("stage_from")

            if matched_by:
                mid = m["material_id"]
                # Superseded routing: the material was routed for an earlier
                # session and never used there. Mark it routed_unused (M5
                # action: "路由出去但当场未取用记routed_unused供复盘") and return
                # the card M5->M4 first, so this new routing stamps a real
                # M4->M5 transition instead of idempotent-replaying on M5.
                # Only when the card is still waiting at M5; any other card
                # position is left for this routing's own gate to judge loudly.
                if self._card_current_station(mid, self._card_id(mid)) == "M5":
                    prev = self._latest_unused_routing_session(mid, exclude_session_id=session_id)
                    if prev is not None:
                        self.m5_mark_routed_unused(material_id=mid, session_id=prev, now=cur)
                self.store.append(
                    flow_id="materials",
                    entity_id=mid,
                    card_id=self._card_id(mid),
                    event_type="material.routed",
                    station_from="M4",
                    station_to="M4",
                    actor="script",
                    evidence_kind="verified",
                    ts=cur.isoformat(),
                    payload={
                        "material_id": mid,
                        "session_id": session_id,
                        "matched_by": matched_by,
                        "path": m["path"],
                        "index_ref": m.get("index_ref", ""),
                    },
                )
                self.gate.try_advance(
                    flow_id="materials", entity_id=mid, card_id=self._card_id(mid), from_station="M4", to_station="M5"
                )
                routed.append({"material_id": mid, "path": m["path"], "index_ref": m.get("index_ref", ""), "matched_by": matched_by})
        return routed

    def m5_record_usage(
        self,
        *,
        material_id: str,
        session_id: str,
        kp_id: str = "",
        section: str = "",
        episode_id: str = "",
        now: datetime | None = None,
    ) -> EventRecord:
        """M5 取用留证与复用记账: prevents duplicate episode draws and refreshes last_used_at."""
        mats = self._load_materials_state()
        m = mats.get(material_id)
        if m is None:
            raise MaterialsFlowError(f"M5 拒收：未知材料 {material_id!r}")
        if episode_id and episode_id in m.get("drawn_episodes", []):
            raise MaterialsFlowError(f"M5 防重抽拦截 ({material_id})：期号 {episode_id} 已抽用过")

        cur = now or now_dt()
        self.store.append(
            flow_id="materials",
            entity_id=material_id,
            card_id=self._card_id(material_id),
            event_type="material.used",
            station_from="M5",
            station_to="M5",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "material_id": material_id,
                "session_id": session_id,
                "kp_id": kp_id,
                "section": section,
                "episode_id": episode_id,
                "sha256_8": m["sha256"][:8],
            },
        )
        return self.gate.try_advance(
            flow_id="materials", entity_id=material_id, card_id=self._card_id(material_id), from_station="M5", to_station="M4"
        )

    def m5_mark_routed_unused(
        self, *, material_id: str, session_id: str, now: datetime | None = None
    ) -> EventRecord:
        """M5 路由未取用记账：某场次路由出去的材料当场没被取用，记一笔供复盘。

        只许标记最近一次路由（卡正在 M5 等取用证的那一次）：已取用的不能
        记、已记过的不能重记、更早的路由（卡已属于后一次路由）不能记。
        记完卡回 M4（待下次路由）；M6 复盘消费此事件。
        """
        mats = self._load_materials_state()
        m = mats.get(material_id)
        if m is None:
            raise MaterialsFlowError(f"M5 拒收：未知材料 {material_id!r}")
        if not (session_id or "").strip():
            raise MaterialsFlowError("M5 拒收：记未取用必须指明 session_id")
        routed_ev = None
        used = False
        marked = False
        latest_routed: str | None = None
        for ev in self.store.iter_entity_events("materials", material_id, include_synthetic=False, upcast=False):
            sid = (ev.payload or {}).get("session_id")
            if ev.event_type == "material.routed":
                latest_routed = sid
                if sid == session_id:
                    routed_ev = ev
            elif ev.event_type == "material.used" and sid == session_id:
                used = True
            elif ev.event_type == "material.routed_unused" and sid == session_id:
                marked = True
        if routed_ev is None:
            raise MaterialsFlowError(f"M5 拒收 ({material_id})：未被路由给场次 {session_id!r}，无从记未取用")
        if used:
            raise MaterialsFlowError(f"M5 拒收 ({material_id})：场次 {session_id!r} 已取用，不能记未取用")
        if marked:
            raise MaterialsFlowError(f"M5 拒收 ({material_id})：场次 {session_id!r} 已记过未取用")
        if latest_routed != session_id:
            raise MaterialsFlowError(
                f"M5 拒收 ({material_id})：只能标记最近一次路由（最近是场次 {latest_routed!r}，不是 {session_id!r}）"
            )
        if self._card_current_station(material_id, self._card_id(material_id)) != "M5":
            raise MaterialsFlowError(f"M5 拒收 ({material_id})：卡不在 M5（不在等取用证的状态）")
        cur = now or now_dt()
        self.store.append(
            flow_id="materials",
            entity_id=material_id,
            card_id=self._card_id(material_id),
            event_type="material.routed_unused",
            station_from="M5",
            station_to="M4",
            actor="script",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={
                "material_id": material_id,
                "session_id": session_id,
                "matched_by": (routed_ev.payload or {}).get("matched_by", []),
                "path": (routed_ev.payload or {}).get("path", m["path"]),
                "index_ref": (routed_ev.payload or {}).get("index_ref", m.get("index_ref", "")),
            },
        )
        return self.gate.try_advance(
            flow_id="materials", entity_id=material_id, card_id=self._card_id(material_id), from_station="M5", to_station="M4"
        )

    def m6_audit_dormant_materials(self, *, now: datetime | None = None, dormant_days: int = 14) -> list[dict]:
        """M6 沉睡审计: flags active_binding + complete materials with >=14d zero material.used."""
        cur = now or now_dt()
        mats = self._load_materials_state()
        dormant: list[dict] = []
        for m in mats.values():
            if m["role"] != "active_binding" or not m.get("complete"):
                continue
            ref_ts = _parse_iso(m["last_used_at"] or m["registered_at"])
            idle_days = (cur - ref_ts).total_seconds() / 86400.0
            if idle_days >= float(dormant_days):
                mid = m["material_id"]
                self.store.append(
                    flow_id="materials",
                    entity_id=mid,
                    card_id=self._card_id(mid),
                    event_type="material.dormant_flagged",
                    station_from="M6",
                    station_to="M6",
                    actor="clock",
                    evidence_kind="verified",
                    ts=cur.isoformat(),
                    payload={"material_id": mid, "idle_days": round(idle_days, 1)},
                )
                # Audit moves the card to M6 (materials.json M3/M4/M5->M6 branches,
                # evidence = material.dormant_flagged) so m6_dispose can stamp from
                # M6. A rejected move is recorded per-material, not fatal to the
                # whole audit. (Known edge: a triggerless material left an empty
                # triggers_bound event by a failed M3; its M3->M6 predicate then
                # evaluates that orphan and refuses — flagged but not moved.)
                cur_station = self._card_current_station(mid, self._card_id(mid))
                moved = False
                move_note = ""
                if cur_station in ("M3", "M4", "M5"):
                    try:
                        self.gate.try_advance(
                            flow_id="materials", entity_id=mid, card_id=self._card_id(mid),
                            from_station=cur_station, to_station="M6",
                        )
                        moved = True
                    except GateRejectedError as exc:
                        move_note = str(exc)[:120]
                elif cur_station == "M6":
                    moved = True
                    move_note = "already at M6"
                else:
                    move_note = f"card at {cur_station}, no M6 branch"
                dormant.append(
                    {
                        "material_id": mid,
                        "idle_days": round(idle_days, 1),
                        "path": m["path"],
                        "card_moved": moved,
                        "move_note": move_note,
                    }
                )
        return dormant

    def m6_dispose_dormant(self, *, material_id: str, choice: str, new_role: str | None = None, now: datetime | None = None) -> EventRecord:
        """M6 三选一处置: rebind -> M3; reclassify/deprecate -> END."""
        if choice not in ("rebind", "reclassify", "deprecate"):
            raise MaterialsFlowError(f"M6 拒收：非法处置选项 {choice!r}")
        cur = now or now_dt()
        final_role = "deprecated" if choice == "deprecate" else (new_role if choice == "reclassify" else "active_binding")
        if choice == "reclassify" and final_role not in ("stage_gated", "archive_source"):
            raise MaterialsFlowError("M6 reclassify 必须指定 new_role 为 stage_gated 或 archive_source")

        self.store.append(
            flow_id="materials",
            entity_id=material_id,
            card_id=self._card_id(material_id),
            event_type="material.disposition_done",
            station_from="M6",
            station_to="M6",
            actor="ben",
            evidence_kind="verified",
            ts=cur.isoformat(),
            payload={"material_id": material_id, "choice": choice, "new_role": final_role},
        )
        to_st = "M3" if choice == "rebind" else "END"
        return self.gate.try_advance(
            flow_id="materials", entity_id=material_id, card_id=self._card_id(material_id), from_station="M6", to_station=to_st
        )

    def render_index_markdown(self) -> str:
        """Compile 知识库/索引.md view directly from events (single source of truth)."""
        mats = self._load_materials_state()
        lines = ["# 知识库索引（由事件账自动投影生成）", "", "| ID | 科目 | 角色 | 完整 | 使用次数 | 最近使用 |", "|---|---|---|---|---|---|"]
        for mid in sorted(mats):
            m = mats[mid]
            lines.append(
                f"| {mid} | {m['subject']} | {m['role']} | {'是' if m['complete'] else '缺页'} | {m['use_count']} | {m['last_used_at'] or '-'} |"
            )
        return "\n".join(lines) + "\n"
