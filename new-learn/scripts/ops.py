#!/usr/bin/env python3
"""新系统操作 CLI（Step 6 接线 2026-12-09）：替代旧 learn.py / vocab.py / closing_check.py 的操作面。

子命令（全部走 flow/gate 入口落账，禁止直写 SQL；读命令只读投影）：
  vocab-today [--day D] [--lock]   今日词队列（钉子户置顶、到期正/反、刹车阀、反向新卡仅 tier1≤10、新词定额读 config/ops_settings.json）
                                   默认 peek 只读；--lock 才走 V2 装配落账锁定当日名单
  vocab-grade --word W --rating R [--direction fwd|rev] [--clue] [--twice-confirmed]
  vocab-enrich --word W --hook H --example E
  vocab-relearn [--word W --rating R]   无参=列当日待回炉；带参=走 V4 完成一词回炉
  vocab-nails                      钉子户名单（V6 口径，与对账 _compute_nails 同源）
  vocab-stats                      词汇总览（总数/已学/分层/今日到期），供复盘与导出复用
  kp-due [--day D]                 KP 到期队列（FSRS 保持率分诊序，与演练对账同逻辑）
  kp-checklist --kp ID --items a,b,c    K2 拉块清单
  kp-activate --kp ID [--defer-until D --defer-count N --defer-choice clear|split|drop]   K3 讲解激活/顺延
  session-open --id S --type T --protocol PATH   L1 开场（盘哈希现算现验）
  session-grid --id S --grid G --minutes M       L3 五格计时落账
  session-close-log --id S --subject X --summary T --metric-name N --metric-value V   L4 收尾落账
  session-close-check [--day D] [--rest]         L5 收尾对账（缺项退出码 1；--rest 走休息日/省电绿灯）
  session-owe --check C --reason R [--day D] [--note T]   L5 owe 逃生口（须 Ben 拍板后才许调）
  brief                            全局概览 JSON（KP/卡点/owe/词/周定额），供每日待办与复盘取数
  watch-audit                      D1 审计 + 单聚合 Healthchecks 成功心跳（canary-watch 改线入口）
  backup-verify                    B1→B2→B4→B5 全链真跑（本地裸仓真推真拉回校验）
  backup-offline-pack --out PATH   B3 离线单词包（JSON 落备份目录 + 渲染 Markdown 到 --out）

环境：默认 STUDY_ENV=prod、数据目录 = 本包 data/；可用 NEW_LEARN_DATA_DIR 覆盖（演练/测试）。
失败口径：flow 拒收或取数失败一律非零退出并把原因打到 stderr，不许吞成 0/空。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

os.environ.setdefault("STUDY_ENV", "prod")

from core.clock import TZ_SHANGHAI, now_dt, today_ymd  # noqa: E402
from core.evaluators import (  # noqa: E402
    compute_calendar_and_prompt_count,
    compute_condition_states,
    compute_duty_readings,
    compute_silence_inputs,
    compute_w1_inputs,
)
from core.events import EventStore  # noqa: E402
from core.fsrs_adapter import retrievability  # noqa: E402
from core.projections import rebuild_all  # noqa: E402
from core.runtime import get_runtime  # noqa: E402
from flows.backup_flow import BackupFlow  # noqa: E402
from flows.kp_flow import KPFlow  # noqa: E402
from flows.session_flow import SessionFlow, compute_file_sha256  # noqa: E402
from flows.vocab_flow import VocabFlow, brake_valve_cap  # noqa: E402
from flows.watch_flow import WatchFlow  # noqa: E402
from flows.weekly_flow import WeeklyFlow  # noqa: E402
from scripts.reconcile_migration import _compute_nails  # noqa: E402

KP_DUE_STATUSES = ("已讲解", "理解待验证", "练习中", "需复习", "已掌握")
TIER_NAMES = {1: "真题层1（≥3年）", 2: "真题层2（2年）", 3: "真题层3（1年）",
              4: "未现层·原A1", 5: "未现层·原A2", 6: "未现层·原B", 7: "未现层·原C"}


def fail(msg: str) -> int:
    print(f"[失败] ops: {msg}", file=sys.stderr)
    return 1


def _ctx():
    return get_runtime()


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def _quota_base() -> int:
    cfg = json.loads((PACKAGE_ROOT / "config" / "ops_settings.json").read_text(encoding="utf-8"))
    return int(cfg["daily_new_quota"])


def _vocab_snapshot(day: str) -> dict:
    """与 e2e 演练同日对账同逻辑（已验与旧 vocab.py today 逐项一致）。"""
    ctx = _ctx()
    con = _ro(ctx.projections_db)
    try:
        saved_new = {r[0] for r in con.execute("SELECT word FROM proj_today_picks WHERE date=? AND kind='new'", (day,))}
        saved_rev = {r[0] for r in con.execute("SELECT word FROM proj_today_picks WHERE date=? AND kind='rev_new'", (day,))}
        due_fwd = sorted(r[0] for r in con.execute(
            "SELECT word FROM proj_vocab WHERE introduced=1 AND due<=?", (day,)) if r[0] not in saved_new)
        due_rev = sorted(r[0] for r in con.execute(
            "SELECT word FROM proj_vocab WHERE rev_introduced=1 AND rev_due<=?", (day,)) if r[0] not in saved_rev)
        rev_new_pool = sorted(r[0] for r in con.execute(
            "SELECT word FROM proj_vocab WHERE introduced=1 AND rev_introduced=0 AND tier=1") if r[0] not in saved_new)
        new_pool = [r[0] for r in con.execute(
            "SELECT word FROM proj_vocab WHERE introduced=0 ORDER BY tier ASC, exam_total_count DESC, word ASC")]
        nails = sorted(f"{w}:{d}" for w, d in _compute_nails(
            con.execute("SELECT word, direction, review_rating FROM proj_vocab_log ORDER BY id").fetchall()))
    finally:
        con.close()
    load = len(due_fwd) + len(due_rev)
    cap = brake_valve_cap(load, _quota_base())
    return {
        "day": day,
        "due_fwd": due_fwd, "due_rev": due_rev,
        "due_count": load, "load_count": load,
        "quota_base": _quota_base(), "valve_cap": cap,
        "new_candidates": new_pool[:cap],
        "rev_new_candidates": rev_new_pool[:10],
        "rev_new_pool_count": len(rev_new_pool),
        "nails": nails,
    }


def cmd_vocab_today(args) -> int:
    day = args.day or today_ymd()
    ctx = _ctx()
    rebuild_all(ctx.events_db, ctx.projections_db)
    snap = _vocab_snapshot(day)
    if args.lock:
        store = EventStore(ctx.events_db)
        vf = VocabFlow(store)
        res = vf.v2_assemble_daily_queue(
            day=day, daily_new_quota=snap["quota_base"],
            due_fwd_words=snap["due_fwd"], due_rev_words=snap["due_rev"],
            new_candidates=snap["new_candidates"], rev_new_candidates=snap["rev_new_candidates"],
            nails_words=[n.split(":")[0] for n in snap["nails"]],
        )
        rebuild_all(ctx.events_db, ctx.projections_db)
        snap["locked"] = {"new_fwd": res["new_fwd"], "new_rev": res["new_rev"],
                          "effective_new_cap": res["effective_new_cap"]}
    out = {
        "due_reviews": snap["due_fwd"],
        "new_words": snap["new_candidates"],
        "rev_due": snap["due_rev"],
        "rev_new": snap["rev_new_candidates"],
        "valve_cap": snap["valve_cap"],
        "quota_base": snap["quota_base"],
        "due_count": snap["due_count"],
        "load_count": snap["load_count"],
        "nails": snap["nails"],
        "nails_count": len(snap["nails"]),
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


def cmd_vocab_grade(args) -> int:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    vf = VocabFlow(store)
    if args.direction == "rev":
        rec, info = vf.v7_grade_reverse(word=args.word, rating=args.rating,
                                        twice_spelling_confirmed=args.twice_confirmed)
    else:
        rec, info = vf.v3_grade_forward(word=args.word, rating=args.rating, used_clue=args.clue)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"graded": args.word, "direction": args.direction, "rating": args.rating,
                      "event_id": rec.event_id, "info": info}, ensure_ascii=False))
    return 0


def cmd_vocab_enrich(args) -> int:
    ctx = _ctx()
    vf = VocabFlow(EventStore(ctx.events_db))
    rec = vf.v5_enrich_weak_word(word=args.word, hook=args.hook, example=args.example)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"enriched": args.word, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def _pending_relearn(day: str) -> list[str]:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    r1, done = set(), set()
    he_missing = []
    word_he: dict[str, tuple[str, str]] = {}
    for ev in store.iter_events(include_synthetic=False, upcast=False):
        p = ev.payload
        if ev.event_type in ("vocab.word_upserted", "vocab.enriched"):
            word_he[p["word"]] = ((p.get("hook") or "").strip(), (p.get("example") or "").strip())
        if ev.ts[:10] != day:
            continue
        if ev.event_type == "vocab.graded" and int(p.get("review_rating") or 0) == 1:
            r1.add(p["word"])
        elif ev.event_type == "vocab.relearn_completed":
            done.add(p["word"])
    for w in sorted(r1):
        h, ex = word_he.get(w, ("", ""))
        if not (h and ex):
            he_missing.append(w)
    return sorted(r1 - done), he_missing


def cmd_vocab_relearn(args) -> int:
    day = args.day or today_ymd()
    ctx = _ctx()
    if args.word:
        vf = VocabFlow(EventStore(ctx.events_db))
        rec = vf.v4_complete_relearn(word=args.word, relearn_rating=args.rating, source_tag=getattr(args, "source_tag", "") or "")
        rebuild_all(ctx.events_db, ctx.projections_db)
        print(json.dumps({"relearned": args.word, "rating": args.rating, "event_id": rec.event_id}, ensure_ascii=False))
        return 0
    pending, he_missing = _pending_relearn(day)
    print(json.dumps({"day": day, "pending_relearn": pending, "missing_hook_example": he_missing},
                     ensure_ascii=False, indent=1))
    return 0


def cmd_vocab_nails(args) -> int:
    ctx = _ctx()
    rebuild_all(ctx.events_db, ctx.projections_db)
    con = _ro(ctx.projections_db)
    try:
        nails = sorted(f"{w}:{d}" for w, d in _compute_nails(
            con.execute("SELECT word, direction, review_rating FROM proj_vocab_log ORDER BY id").fetchall()))
    finally:
        con.close()
    print(json.dumps({"nails": nails, "count": len(nails)}, ensure_ascii=False, indent=1))
    return 0


def cmd_vocab_stats(args) -> int:
    ctx = _ctx()
    rebuild_all(ctx.events_db, ctx.projections_db)
    day = today_ymd()
    con = _ro(ctx.projections_db)
    try:
        total = con.execute("SELECT COUNT(*) FROM proj_vocab").fetchone()[0]
        learned = con.execute("SELECT COUNT(*) FROM proj_vocab WHERE introduced=1").fetchone()[0]
        tiers = []
        for t in range(1, 8):
            tt = con.execute("SELECT COUNT(*) FROM proj_vocab WHERE tier=?", (t,)).fetchone()[0]
            tl = con.execute("SELECT COUNT(*) FROM proj_vocab WHERE tier=? AND introduced=1", (t,)).fetchone()[0]
            tiers.append({"name": TIER_NAMES[t], "total": tt, "learned": tl, "unlearned": tt - tl})
        due_fwd = con.execute("SELECT COUNT(*) FROM proj_vocab WHERE introduced=1 AND due<=?", (day,)).fetchone()[0]
        due_rev = con.execute("SELECT COUNT(*) FROM proj_vocab WHERE rev_introduced=1 AND rev_due<=?", (day,)).fetchone()[0]
    finally:
        con.close()
    print(json.dumps({"total": total, "learned": learned, "unlearned": total - learned,
                      "due_today": due_fwd + due_rev, "due_fwd": due_fwd, "due_rev": due_rev,
                      "tiers": tiers}, ensure_ascii=False, indent=1))
    return 0


def _kp_due(day: str) -> list[dict]:
    ctx = _ctx()
    now = now_dt()
    con = _ro(ctx.projections_db)
    try:
        ph = ",".join("?" for _ in KP_DUE_STATUSES)
        rows = con.execute(
            f"SELECT r.kp_id, r.next_due_at, r.fsrs_card, k.title, k.subject, k.status "
            f"FROM proj_reviews r JOIN proj_kps k ON k.kp_id = r.kp_id "
            f"WHERE r.next_due_at <= ? AND k.status IN ({ph}) ORDER BY r.next_due_at ASC, r.kp_id ASC",
            (day, *KP_DUE_STATUSES)).fetchall()
    finally:
        con.close()

    def key(r):
        fc = r["fsrs_card"] or ""
        if fc.strip():
            try:
                d = json.loads(fc)
                if d.get("stability") and d.get("last_review"):
                    return (0, retrievability(fc, now), r["next_due_at"], r["kp_id"])
            except Exception:
                pass
        return (1, 0.0, r["next_due_at"], r["kp_id"])

    return [{"kp_id": r["kp_id"], "title": r["title"], "subject": r["subject"], "status": r["status"],
             "next_due_at": r["next_due_at"]} for r in sorted(rows, key=key)]


def cmd_kp_due(args) -> int:
    ctx = _ctx()
    rebuild_all(ctx.events_db, ctx.projections_db)
    due = _kp_due(args.day or today_ymd())
    print(json.dumps({"due_count": len(due), "due": due}, ensure_ascii=False, indent=1))
    return 0


def cmd_kp_checklist(args) -> int:
    ctx = _ctx()
    kf = KPFlow(EventStore(ctx.events_db))
    items = [s.strip() for s in args.items.split(",") if s.strip()]
    rec = kf.k2_pull_block_checklist(kp_id=args.kp, items=items, override_reason=args.override_reason or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"checklist_pulled": args.kp, "items": items, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_kp_activate(args) -> int:
    ctx = _ctx()
    kf = KPFlow(EventStore(ctx.events_db))
    rec = kf.k3_activate_taught(kp_id=args.kp, defer_until=args.defer_until,
                                defer_count=args.defer_count, defer_choice=args.defer_choice)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"activated": args.kp, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_kp_attempt(args) -> int:
    ctx = _ctx()
    kf = KPFlow(EventStore(ctx.events_db))
    res = kf.k4_log_attempt(kp_id=args.kp, question=args.question, answer=args.answer,
                            result=args.result, hint_level=args.hint_level, verdict=args.verdict,
                            method=args.method or "", method_ok=args.method_ok,
                            is_mixed=bool(args.method))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"attempt_logged": args.kp, "result": args.result, "detail": res},
                     ensure_ascii=False, default=str))
    return 0


def cmd_kp_create(args) -> int:
    import uuid
    ctx = _ctx()
    kf = KPFlow(EventStore(ctx.events_db))
    kp_id = args.id or f"kp_{uuid.uuid4().hex[:10]}"
    rec = kf.k1_create_kp(kp_id=kp_id, subject=args.subject, title=args.title,
                          description=args.description or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"kp_created": kp_id, "subject": args.subject, "title": args.title,
                      "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_kp_archive(args) -> int:
    ctx = _ctx()
    kf = KPFlow(EventStore(ctx.events_db))
    if args.unarchive:
        rec = kf.k7_unarchive(kp_id=args.kp)
        action = "unarchived"
    else:
        rec = kf.k7_archive(kp_id=args.kp, reason=args.reason or "")
        action = "archived"
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({action: args.kp, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_kp_review(args) -> int:
    ctx = _ctx()
    kf = KPFlow(EventStore(ctx.events_db))
    res = kf.k6_delayed_review(kp_id=args.kp, rating=args.rating, hint_level=args.hint_level)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"reviewed": args.kp, "rating": args.rating, "detail": res},
                     ensure_ascii=False, default=str))
    return 0


def cmd_session_open(args) -> int:
    ctx = _ctx()
    sf = SessionFlow(EventStore(ctx.events_db))
    proto = Path(args.protocol)
    if not proto.exists():
        return fail(f"规矩文件不存在：{proto}")
    res = sf.l1_open_session(session_id=args.id, session_type=args.type, protocol_file=proto,
                             expected_protocol_sha256=compute_file_sha256(proto))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"opened": args.id, "reread_stamp": res.get("reread_stamp")}, ensure_ascii=False))
    return 0


def cmd_session_grid(args) -> int:
    ctx = _ctx()
    sf = SessionFlow(EventStore(ctx.events_db))
    rec = sf.l3_record_units(session_id=args.id, grid_entries=[{"grid": args.grid, "minutes": args.minutes}])
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"grid_logged": args.grid, "minutes": args.minutes, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_session_close_log(args) -> int:
    ctx = _ctx()
    sf = SessionFlow(EventStore(ctx.events_db))
    res = sf.l4_prefill_and_log_closing(session_id=args.id, subject=args.subject, summary=args.summary,
                                        metric_name=args.metric_name, metric_value=args.metric_value)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"closed_log": args.id, "draft": res.get("draft")}, ensure_ascii=False))
    return 0


def _latest_session_id(day: str) -> str | None:
    ctx = _ctx()
    con = _ro(ctx.projections_db)
    try:
        row = con.execute("SELECT id FROM proj_sessions WHERE substr(created_at,1,10)=? ORDER BY created_at DESC LIMIT 1",
                          (day,)).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def cmd_session_close_check(args) -> int:
    day = args.day or today_ymd()
    ctx = _ctx()
    rebuild_all(ctx.events_db, ctx.projections_db)
    sf = SessionFlow(EventStore(ctx.events_db))
    sid = args.id or _latest_session_id(day)
    if args.rest:
        sid = sid or f"rest_{day}"
        res = sf.l5_closing_audit(session_id=sid, day=day, rest_or_power_save=True)
    else:
        if not sid:
            return fail(f"{day} 在 proj_sessions 里找不到场次，无法收尾对账（如实为休息日用 --rest）")
        res = sf.l5_closing_audit(session_id=sid, day=day)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"session_id": sid, "day": day, "passed": res["passed"], "gaps": res.get("gaps", [])},
                     ensure_ascii=False, indent=1))
    return 0 if res["passed"] else 1


def cmd_session_owe(args) -> int:
    ctx = _ctx()
    sf = SessionFlow(EventStore(ctx.events_db))
    rec = sf.l5_record_owe(day=args.day or today_ymd(), check_name=args.check, reason=args.reason, note=args.note or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"owe_recorded": args.check, "reason": args.reason, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_brief(args) -> int:
    ctx = _ctx()
    rebuild_all(ctx.events_db, ctx.projections_db)
    day = today_ymd()
    now_iso = now_dt().isoformat()
    con = _ro(ctx.projections_db)
    try:
        kp_total = con.execute("SELECT COUNT(*) FROM proj_kps WHERE status!='已归档'").fetchone()[0]
        status_counts = dict(con.execute(
            "SELECT status, COUNT(*) FROM proj_kps WHERE status!='已归档' GROUP BY status").fetchall())
        stuck = [dict(r) for r in con.execute(
            "SELECT id, title, subject, status, recheck_at FROM proj_stuck WHERE status IN ('open','rechecking') ORDER BY created_at")]
        owes = [dict(r) for r in con.execute(
            "SELECT owe_key, day, check_name, reason, expires_at FROM proj_owes WHERE expires_at>? ORDER BY expires_at",
            (now_iso,))]
        last_session = con.execute("SELECT MAX(created_at) FROM proj_sessions").fetchone()[0]
        last_vocab = con.execute("SELECT MAX(review_time) FROM proj_vocab_log").fetchone()[0]
    finally:
        con.close()
    snap = _vocab_snapshot(day)
    weekly = json.loads((PACKAGE_ROOT / "config" / "weekly_quota.json").read_text(encoding="utf-8"))
    out = {
        "day": day,
        "kp": {"total": kp_total, "status_counts": status_counts, "due_count": len(_kp_due(day))},
        "stuck_open": stuck,
        "owes_active": owes,
        "vocab": {"due_fwd": len(snap["due_fwd"]), "due_rev": len(snap["due_rev"]),
                  "load_count": snap["load_count"], "valve_cap": snap["valve_cap"],
                  "quota_base": snap["quota_base"], "rev_new": len(snap["rev_new_candidates"]),
                  "nails_count": len(snap["nails"])},
        "weekly_quotas": [{"label": q["label"], "items": q["items"], "per": q.get("per", "周")}
                          for q in weekly.get("quotas", [])],
        "last_session_at": last_session,
        "last_vocab_review_time": last_vocab,
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


def _load_observed_crons(observed_file: str | None) -> tuple[list[str], str]:
    if observed_file:
        p = Path(observed_file)
        raw = p.read_text(encoding="utf-8").strip()
        if raw.startswith("["):
            items = [str(x).strip() for x in json.loads(raw) if str(x).strip()]
        else:
            items = [line.strip() for line in raw.splitlines() if line.strip() and not line.strip().startswith("#")]
        return sorted(set(items)), "external_file"
    sched = json.loads((PACKAGE_ROOT / "config" / "schedules.json").read_text(encoding="utf-8"))
    return sorted(s["id"] for s in sched.get("schedules", []) if s.get("status") == "active"), "schedules_fallback"


def cmd_watch_audit(args) -> int:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    if ctx.events_db.exists():
        rebuild_all(ctx.events_db, ctx.projections_db)
    wf = WatchFlow(store, ctx)
    observed, observed_source = _load_observed_crons(getattr(args, "observed_crons_file", None))
    first7 = today_ymd() <= "2026-12-16"  # 切换日 2026-12-09 起头 7 天收紧宽限
    cond_states = compute_condition_states(ctx.events_db, ctx.projections_db)
    sil_inputs = compute_silence_inputs(ctx.events_db, ctx.projections_db)
    run_id = f"canary_{today_ymd()}"

    try:
        res = wf.d1_audit_and_probe(
            run_id=run_id,
            observed_cron_ids=observed,
            first_7_days=first7,
            condition_states=cond_states,
            run_synthetic_probe=True,
        )
    except Exception as exc:
        d5_fail = wf.d5_govern_alerts_and_aggregate_heartbeat(
            run_id=f"{run_id}_d1err",
            alerts=[{
                "title": "D1 审计或合成探针异常",
                "tier": 0,
                "category": "约束",
                "remediation_action": f"立即核查 D1 报错并补登记/修复探针：{exc}",
            }],
            local_missing_events=[],
            days_without_ben_input=sil_inputs["days_without_ben_input"],
            probe_ok=False,
        )
        print(f"[失败] watch-audit D1 异常，已打 /fail：{exc}", file=sys.stderr)
        print(json.dumps({
            "run_id": run_id,
            "heartbeat_ok": d5_fail["heartbeat_ok"],
            "external_endpoint": d5_fail["external_endpoint"],
            "error": str(exc),
        }, ensure_ascii=False, indent=1))
        return 1

    missing = res["expected_report"]["missing"]
    probe_ok = bool(res["synthetic_probe_ok"])
    alerts = [
        {
            "title": f"预期事件缺席: {m['id']} ({m['event_type']})",
            "tier": 0,
            "category": "约束",
            "remediation_action": f"检查 {m['producer']} 定时入口与日志，补跑并核验产出",
        }
        for m in missing
    ]
    d5_res = wf.d5_govern_alerts_and_aggregate_heartbeat(
        run_id=run_id,
        alerts=alerts,
        local_missing_events=missing,
        days_without_ben_input=sil_inputs["days_without_ben_input"],
        probe_ok=probe_ok,
    )
    out = {
        "run_id": res["run_id"],
        "observed_source": observed_source,
        "registered_crons": res["registered_crons"],
        "condition_states": cond_states,
        "missing_expected": missing,
        "synthetic_probe_ok": probe_ok,
        "heartbeat_ok": d5_res["heartbeat_ok"],
        "external_endpoint": d5_res["external_endpoint"],
        "heartbeat_http_status": d5_res.get("heartbeat_http_status"),
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    if not d5_res["heartbeat_ok"]:
        print(
            f"[失败] watch-audit 检出 {len(missing)} 项预期事件缺席 / probe_ok={probe_ok}，已打 {d5_res['external_endpoint']}",
            file=sys.stderr,
        )
        return 1
    return 0


def cmd_watch_duty(args) -> int:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    if ctx.events_db.exists():
        rebuild_all(ctx.events_db, ctx.projections_db)
    readings = compute_duty_readings(ctx.events_db, ctx.projections_db)
    wf = WatchFlow(store, ctx)
    res = wf.d3_duty_checkup(report_id=f"duty_{today_ymd()}", mechanism_readings=readings)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"readings": readings, "result": res}, ensure_ascii=False, indent=1))
    return 0


def cmd_watch_silence(args) -> int:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    if ctx.events_db.exists():
        rebuild_all(ctx.events_db, ctx.projections_db)
    inp = compute_silence_inputs(ctx.events_db, ctx.projections_db)
    wf = WatchFlow(store, ctx)
    res = wf.d4_silence_state_machine(
        run_id=f"silence_{today_ymd()}",
        prev_state=inp["prev_state"],
        is_planned_pause_or_rest=inp["is_planned_pause_or_rest"],
    )
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"inputs": inp, "result": res}, ensure_ascii=False, indent=1))
    return 0


def cmd_watch_sweep(args) -> int:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    if ctx.events_db.exists():
        rebuild_all(ctx.events_db, ctx.projections_db)
    day = args.day or today_ymd()
    cal = compute_calendar_and_prompt_count(ctx.events_db, day=day)
    wf = WatchFlow(store, ctx)
    res = wf.d2_sweep_wip_and_timeouts(
        run_id=f"sweep_{day}",
        calendar_blocks=cal["calendar_blocks"],
        prompts_sent_today=cal["prompts_sent_today"],
    )
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"calendar": cal, "overdue_cards": len(res["overdue_cards"]), "overdue_handoffs": len(res["overdue_handoffs"])}, ensure_ascii=False, indent=1))
    return 0


def cmd_weekly_quota(args) -> int:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    if ctx.events_db.exists():
        rebuild_all(ctx.events_db, ctx.projections_db)
    day = args.day or today_ymd()
    inp = compute_w1_inputs(ctx.projections_db, day=day)
    wk = WeeklyFlow(store)
    res = wk.w1_recompute_quota(
        day=day,
        exam_date=args.exam_date,
        subject_states=inp["subject_states"],
        due_dates_14d=inp["due_dates_14d"],
        thermometer_stats=inp["thermometer_stats"],
    )
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"inputs": inp, "result": res}, ensure_ascii=False, indent=1))
    return 0


def cmd_backup_verify(args) -> int:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    bf = BackupFlow(store, ctx)
    bid = f"bkp_{today_ymd()}"
    # B5 硬断言要求线上投影与 B1 快照边界同集：先把投影重建到当前事件集，再做热备
    rebuild_all(ctx.events_db, ctx.projections_db)
    b1 = bf.b1_online_hot_backup(backup_id=bid)
    b2 = bf.b2_verify_integrity(backup_id=bid, backup_path=Path(b1["backup_path"]),
                                expected_rows=int(b1["source_rows"]), expected_max_seq=int(b1["source_max_seq"]))
    b4 = bf.b4_push_dual_sandbox_remotes(backup_id=bid, backup_path=Path(b1["backup_path"]))
    b5 = bf.b5_restore_drill_and_probe(backup_id=bid, online_projections_db=ctx.projections_db)
    print(json.dumps({"backup_id": bid, "b1_path": str(b1["backup_path"]), "b2": b2, "b4_remotes": b4["remotes"],
                      "b5": b5}, ensure_ascii=False, indent=1, default=str))
    return 0


def cmd_backup_offline_pack(args) -> int:
    ctx = _ctx()
    bf = BackupFlow(EventStore(ctx.events_db), ctx)
    bid = f"weekly_{today_ymd()}"
    res = bf.b3_export_offline_vocab_pack(backup_id=bid)
    pack = json.loads(Path(res["path"]).read_text(encoding="utf-8"))
    lines = [f"# 离线单词包（{today_ymd()} 生成，未来 7 天到期）", "",
             f"正向 {res['fwd_count']} 词、反向 {res['rev_count']} 词（反向仅 tier1）。", "", "## 正向到期", ""]
    for w in pack["fwd_due"]:
        lines.append(f"- {w['word']} — {w['meaning']}（到期 {str(w['due'])[:10]}）")
    lines += ["", "## 反向到期", ""]
    for w in pack["rev_due"]:
        lines.append(f"- {w['word']} — {w['meaning']}（到期 {str(w['rev_due'])[:10]}）")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"pack_json": str(res["path"]), "markdown": str(out),
                      "fwd_count": res["fwd_count"], "rev_count": res["rev_count"]}, ensure_ascii=False))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="新系统操作 CLI（ops）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("vocab-today"); p.add_argument("--day"); p.add_argument("--lock", action="store_true")
    p.set_defaults(fn=cmd_vocab_today)
    p = sub.add_parser("vocab-grade"); p.add_argument("--word", required=True); p.add_argument("--rating", type=int, required=True)
    p.add_argument("--direction", choices=["fwd", "rev"], default="fwd"); p.add_argument("--clue", action="store_true")
    p.add_argument("--twice-confirmed", action="store_true"); p.set_defaults(fn=cmd_vocab_grade)
    p = sub.add_parser("vocab-enrich"); p.add_argument("--word", required=True); p.add_argument("--hook", required=True)
    p.add_argument("--example", required=True); p.set_defaults(fn=cmd_vocab_enrich)
    p = sub.add_parser("vocab-relearn"); p.add_argument("--day"); p.add_argument("--word"); p.add_argument("--rating", type=int, default=3); p.add_argument("--source-tag", default="")
    p.set_defaults(fn=cmd_vocab_relearn)
    p = sub.add_parser("vocab-nails"); p.set_defaults(fn=cmd_vocab_nails)
    p = sub.add_parser("vocab-stats"); p.set_defaults(fn=cmd_vocab_stats)
    p = sub.add_parser("kp-due"); p.add_argument("--day"); p.set_defaults(fn=cmd_kp_due)
    p = sub.add_parser("kp-checklist"); p.add_argument("--kp", required=True); p.add_argument("--items", required=True)
    p.add_argument("--override-reason"); p.set_defaults(fn=cmd_kp_checklist)
    p = sub.add_parser("kp-activate"); p.add_argument("--kp", required=True); p.add_argument("--defer-until")
    p.add_argument("--defer-count", type=int, default=0); p.add_argument("--defer-choice"); p.set_defaults(fn=cmd_kp_activate)
    p = sub.add_parser("kp-attempt"); p.add_argument("--kp", required=True); p.add_argument("--question", required=True)
    p.add_argument("--answer", required=True); p.add_argument("--result", required=True, choices=["right", "wrong", "partial"])
    p.add_argument("--hint-level", type=int, default=0); p.add_argument("--verdict", required=True)
    p.add_argument("--method"); p.add_argument("--method-ok", type=int, choices=[0, 1]); p.set_defaults(fn=cmd_kp_attempt)
    p = sub.add_parser("kp-create"); p.add_argument("--subject", required=True, choices=["math", "english", "computer", "chinese"])
    p.add_argument("--title", required=True); p.add_argument("--description"); p.add_argument("--id"); p.set_defaults(fn=cmd_kp_create)
    p = sub.add_parser("kp-archive"); p.add_argument("--kp", required=True); p.add_argument("--reason")
    p.add_argument("--unarchive", action="store_true"); p.set_defaults(fn=cmd_kp_archive)
    p = sub.add_parser("kp-review"); p.add_argument("--kp", required=True); p.add_argument("--rating", type=int, required=True)
    p.add_argument("--hint-level", type=int, default=0); p.set_defaults(fn=cmd_kp_review)
    p = sub.add_parser("session-open"); p.add_argument("--id", required=True)
    p.add_argument("--type", required=True, choices=["evening", "vocab", "exercise", "english"])
    p.add_argument("--protocol", required=True); p.set_defaults(fn=cmd_session_open)
    p = sub.add_parser("session-grid"); p.add_argument("--id", required=True); p.add_argument("--grid", required=True)
    p.add_argument("--minutes", type=float, required=True); p.set_defaults(fn=cmd_session_grid)
    p = sub.add_parser("session-close-log"); p.add_argument("--id", required=True); p.add_argument("--subject", required=True)
    p.add_argument("--summary", required=True); p.add_argument("--metric-name", required=True)
    p.add_argument("--metric-value", type=float, required=True); p.set_defaults(fn=cmd_session_close_log)
    p = sub.add_parser("session-close-check"); p.add_argument("--day"); p.add_argument("--id")
    p.add_argument("--rest", action="store_true"); p.set_defaults(fn=cmd_session_close_check)
    p = sub.add_parser("session-owe"); p.add_argument("--check", required=True); p.add_argument("--reason", required=True)
    p.add_argument("--day"); p.add_argument("--note"); p.set_defaults(fn=cmd_session_owe)
    p = sub.add_parser("brief"); p.set_defaults(fn=cmd_brief)
    p = sub.add_parser("watch-audit"); p.add_argument("--observed-crons-file"); p.set_defaults(fn=cmd_watch_audit)
    p = sub.add_parser("watch-duty"); p.set_defaults(fn=cmd_watch_duty)
    p = sub.add_parser("watch-silence"); p.set_defaults(fn=cmd_watch_silence)
    p = sub.add_parser("watch-sweep"); p.add_argument("--day"); p.set_defaults(fn=cmd_watch_sweep)
    p = sub.add_parser("weekly-quota"); p.add_argument("--day"); p.add_argument("--exam-date", default="2027-04-18"); p.set_defaults(fn=cmd_weekly_quota)
    p = sub.add_parser("backup-verify"); p.set_defaults(fn=cmd_backup_verify)
    p = sub.add_parser("backup-offline-pack"); p.add_argument("--out", required=True); p.set_defaults(fn=cmd_backup_offline_pack)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except Exception as e:
        return fail(f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    sys.exit(main())
