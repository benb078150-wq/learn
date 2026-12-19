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
  session-open [--id S] --type T --protocol PATH   L1 开场（盘哈希现算现验；--id 省略时按 s_YYYYMMDDHHMMSSffffff_0001 现拼）
  session-grid --id S --grid G --minutes M       L3 五格计时落账
  session-close-log --id S --subject X --summary T --metric-name N --metric-value V   L4 收尾落账
  session-close-check [--day D] [--rest]         L5 收尾对账（缺项退出码 1；--rest 走休息日/省电绿灯）
  session-owe --check C --reason R [--day D] [--note T]   L5 owe 逃生口（须 Ben 拍板后才许调）
  session-owe-clear --check C --reason R [--day D]   L5 owe 销账（2026-12-18 新增；reason 须显式传入 ben_decision|completed；owe 不存在/已销账时非零退出）
  session-arrange-check --day D --session-id S --arrangement F   晚间场开场清单覆盖门禁（只查覆盖不查顺序；缺项非零退出并列缺项；只读不写事件）
  brief                            全局概览 JSON（KP/卡点/owe/词/周定额），供每日待办与复盘取数
  watch-audit                      D1 审计 + 单聚合 Healthchecks 成功心跳（canary-watch 改线入口）
  backup-verify                    B1→B2→B4→B5 全链真跑（本地裸仓真推真拉回校验）
  backup-record-push --backup-id B --release R --release-url U --sha256 S --size N --parts P [--ts T]   记一次真实远程推送（backup.remote_pushed，重跑幂等；只记账不推数据）
  backup-offline-pack --out PATH   B3 离线单词包（JSON 落备份目录 + 渲染 Markdown 到 --out）
  vocab-ingest --word W --tier N --meaning M   V1 词表入库（tier 1..7 原值保真）
  vocab-nail-session --word W --root-breakdown T --confusable-contrast T   V6 钉子户专项拆解（须先过 V5 钩子/例句）
  kp-blind-judge --kp ID --judge-session-id S   K5 独立盲判验收（四条掌握项 rubrics 全过才升已掌握）
  session-mindmap --id S --minutes M [--type2-gaps JSON]   L2 前置默图与目录抽问（type-2 缺口自动交接去卡点 S1）
  session-archive-summary --id S [--day D]   L6 真数摘要归档（5 行真数 + 触发同步 Y1）
  watch-drill --drill-id D --fault-kind K --steady-state-hypothesis H [--announced]   D6 月度演习（生产须 --announced；沙箱可用 STUDY_ENV=sandbox 跑未预告演习）
  weekly-dispatch --week-id W --session-slots JSON --mastered-kp-count N   W2 周定额与月度两件派单（场次 1..3）
  weekly-midweek --week-id W --weekly-stuck-added N --vocab-due-rising-weeks N   W3 周中跟踪与站流量预警
  weekly-leg-check --week-id W --metrics JSON [--biweekly-due]   W4 每周验腿（每项指标须有 source_query）
  weekly-review --review-id R --adjustments JSON   W5 半月复盘与调整单（≤5 条，每条须落交接单到 rules.R1 或 session.L1）
  weekly-exam-score --exam-id E --exam-name N --scores JSON   W6 模考体检与阶段切换（只记分、不自动改定额）
  rules-propose --proposal-id P --target-flow F --reason R   R1 提案立项（规则总量只降不升）
  rules-review --proposal-id P --conflict-check pass|fail   R2 内容质量与大纲审查
  rules-compile --proposal-id P --current-rule-count N   R3 站点表编译与一致核验（站数 cap 69、规则 cap 23）
  rules-decide --proposal-id P --approve|--reject --ben-note T   R4 Ben 拍板生效（批准→发交接单进 R5；拒绝→END）
  rules-verify --proposal-id P --handoff-id H --first-evidence-event-id E   R5 专场签收与首例激活（须先有 handoff.acked）
  rules-regression-check --proposal-id P --consecutive-failures N   R5 回归探针（连续失败 ≥2 才记 rule.regressed 并转 W5）
  materials-register --material-id M --file PATH --subject S   M1 源头入库（文件 SHA256 查重）
  materials-review --material-id M --role R   M2 内容质量与完整度关
  materials-bind-triggers --material-id M --triggers JSON   M3 触发器绑定（active_binding 至少一触发器）
  materials-route --session-id S [--kp-ids a,b] [--slot X]   M4 按需自动路由推送
  materials-use --material-id M --session-id S   M5 取用留证与复用记账（防重抽）
  materials-audit-dormant [--dormant-days N]   M6 沉睡审计（默认 14 天未用即标沉睡）
  materials-dispose --material-id M --choice rebind|reclassify|deprecate   M6 三选一处置
  materials-index                        知识库索引 markdown（事件账投影直出，只读）
  intake-register --item-id I --name N --category C --duty-checklist a,b   N1 新件登记与大纲初筛
  intake-pilot --item-id I --output-summary T --evidence-ref R   N2 限时试跑记产出（默认进 N3）
  intake-pause --item-id I --reason R   N2 止损暂停（只写事件、不 gate 到 N3）
  intake-review --item-id I --measured-outputs N --recommendation graduate|extend|retire   N3 试跑期满复核
  intake-decide --item-id I --decision graduate|retire --ben-note T   N4 转正落流 / 冻结下架
  syschange-open --change-id C --title T [--target-code-dir PATH]   X1 改动立项与合同提取
  syschange-build --change-id C --poka-yoke-reviews JSON   X2 沙箱开发与防错分级（须 STUDY_ENV=sandbox）
  syschange-verify --change-id C [--threshold-checks JSON]   X3 凭证测试、老事件回放与规格检查
  syschange-reconcile --change-id C --reconcile-passed 0|1 --current-rule-count N --code-dir PATH   X4 数据对账与规矩增量核查
  syschange-capability --capability-id ID --outcome succeeded|skipped_with_reason   X5 上线闸前置：能力尝试留痕（无此记录 X5 拒推）
  syschange-launch --change-id C --git-sha SHA --backup-verified-sha SHA   X5 防覆盖发布与上线闸
  syschange-first-run --change-id C --observed-event-id E   X6 首跑观测通过 -> END
  syschange-rollback --change-id C --rollback-git-sha SHA --reason R   X6 事件补偿回退（写补偿事件，不手改库）
  sync-run [--run-id R] [--daily-todo-file P --weekly-quota-file P]   Y1-Y5 同步全链：默认从 data/dashboard.json + config/weekly_quota.json 渲染两页 markdown；00:00-06:00 静默窗如实留戳 skipped_window，不假装跑通
  stuck-open --stuck-id S --subject S --title T   S1 源头入池
  stuck-show --stuck-id S   读一卡点当前状态（只读）
  stuck-list                            在池卡点列表（只读）
  stuck-triage --stuck-id S [--aging-action split|downgrade]   S2 排期与老化分诊（满 10 天须显式 split/downgrade）
  stuck-deep-dive --stuck-id S --variant-verdict T --retell-note T --recheck-at D   S3 深拆与当晚四关验收
  stuck-recheck-due --stuck-id S   S4 待复验静置（未到复验日只报 due_now=false，不写事件）
  stuck-recheck --stuck-id S --rating N   S5 延迟变式复验（rating≥3 关停进 S6；<3 回 S3）
  （S6 无单独方法：关停由 S5 评 ≥3 后在方法内走完 S6 终结到 END）
  （Y1-Y5 不拆单站命令：必须整链跑，防 Y3 脱离 Y2 签名单跑）
  （D5 无单独命令：聚合心跳由 watch-audit 内调 d5；handoff.acked 签收除 L1 开场自动签收外暂无 ops 入口，见接线记录）


环境：默认 STUDY_ENV=prod、数据目录 = 本包 data/；可用 NEW_LEARN_DATA_DIR 覆盖（演练/测试）。
失败口径：flow 拒收或取数失败一律非零退出并把原因打到 stderr，不许吞成 0/空。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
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
from flows.intake_flow import IntakeFlow  # noqa: E402
from flows.kp_flow import KPFlow  # noqa: E402
from flows.materials_flow import MaterialsFlow  # noqa: E402
from flows.rules_flow import RulesFlow  # noqa: E402
from flows.session_flow import SessionFlow, compute_file_sha256  # noqa: E402
from flows.stuck_flow import StuckFlow  # noqa: E402
from flows.sync_flow import SyncFlow  # noqa: E402
from flows.syschange_flow import SysChangeFlow  # noqa: E402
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
        # 2026-12-14 ⑨修法：反向新卡候选与阀同帽 min(10, cap)，与 V2 实际锁数一致。
        "rev_new_candidates": rev_new_pool[:min(10, cap)],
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
        # 幂等：今日队列已锁就跳过重复装配（同一天开两场背词时，第二场
        # 只读队列不再重锁；重锁会重复落 pick/锁事件，白白胀账）。
        already_locked = any(
            ev.event_type == "vocab.queue_locked"
            for ev in store.iter_entity_events("vocab", f"queue:{day}", include_synthetic=False, upcast=False)
        )
        if already_locked:
            print(f"vocab-today --lock: {day} 队列已锁，跳过重复装配", file=sys.stderr)
            snap["locked"] = {"already_locked": True}
        else:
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


def cmd_vocab_stage_enrich(args) -> int:
    """2026-12-14 ⑧修法：随编随记。只写一条 vocab.enriched；投影不消费
    enriched，故不调 rebuild_all（重建是纯成本）。"""
    ctx = _ctx()
    vf = VocabFlow(EventStore(ctx.events_db))
    rec = vf.v5_stage_hook_example(word=args.word, hook=args.hook, example=args.example,
                                   direction=getattr(args, "direction", "fwd") or "fwd")
    print(json.dumps({"staged": args.word, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_vocab_close_staged(args) -> int:
    """2026-12-14 ⑧修法：收尾补齐已随编随记的词。word_upserted 喂投影，故调 rebuild_all。

    2026-12-15 晚补：卡已随评分离开 V5 且 hook 已落账时 v5_close_staged 返回
    skipped dict（不写事件），这里直接报 skipped、退出 0，不调 rebuild_all。
    """
    ctx = _ctx()
    vf = VocabFlow(EventStore(ctx.events_db))
    res = vf.v5_close_staged(word=args.word, direction=getattr(args, "direction", "fwd") or "fwd")
    if isinstance(res, dict):
        print(json.dumps({"closed_staged": args.word, **res}, ensure_ascii=False))
        return 0
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"closed_staged": args.word, "event_id": res.event_id}, ensure_ascii=False))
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


def _default_protocol_path() -> Path:
    """2026-12-15 晚：--rest 开休息场要规矩文件，默认两条腿协议（与开场步骤同一出处）。"""
    return Path(__file__).resolve().parent.parent.parent / "custom-skills" / "two-legs-study-protocol" / "SKILL.md"


def _new_session_id() -> str:
    """场次号生成（2026-12-15 晚定，连续两晚没开单的根因：--id 是自由字符串，
    代码里无格式可循，助手以“不知道格式”跳过开场）。
    格式 s_YYYYMMDDHHMMSSffffff_0001（20 位微秒时间戳 + _0001，与 12-04 后
    惯例一致，如 s_20261214224500000000_0001）；卡号即 card_session_<场次号>。"""
    return f"s_{now_dt().strftime('%Y%m%d%H%M%S%f')}_0001"


def cmd_session_open(args) -> int:
    ctx = _ctx()
    sf = SessionFlow(EventStore(ctx.events_db))
    proto = Path(args.protocol)
    if not proto.exists():
        return fail(f"规矩文件不存在：{proto}")
    sid = args.id or _new_session_id()
    res = sf.l1_open_session(session_id=sid, session_type=args.type, protocol_file=proto,
                             expected_protocol_sha256=compute_file_sha256(proto),
                             pending_handoff_ids=_split_csv(args.pending_handoff_ids) or None)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"opened": sid, "reread_stamp": res.get("reread_stamp")}, ensure_ascii=False))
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
    store = EventStore(ctx.events_db)
    sf = SessionFlow(store)
    l4_error: Exception | None = None
    res = None
    try:
        res = sf.l4_prefill_and_log_closing(session_id=args.id, subject=args.subject, summary=args.summary,
                                            metric_name=args.metric_name, metric_value=args.metric_value)
    except Exception as exc:  # noqa: BLE001 — F2：先记下 l4 的错，收尾动作跑完后再原样上抛
        l4_error = exc
    # F2 (2026-12-18 收尾跳 L4 修复)：finally 式路径——即使 l4 的 try_advance 被拒，
    # 也要跑 rebuild_all 与 v2_close_manifest（2026-12-16/17 两晚 l4 abort 后这两步全丢，
    # 才有“收尾本身跳 L4”）；被拒的错误不吞：两步跑完后原样上抛，main() 转 fail()，退出 1。
    manifest_error: Exception | None = None
    manifest = None
    try:
        # 2026-12-11 单子修法：收场去掉当天单子（退役记录，审计用；评分校验
        # 不查它，日期才是真正的过期——避免误收场后当天余下评分无路可走）。
        manifest = VocabFlow(store).v2_close_manifest()
    except Exception as exc:  # noqa: BLE001 — manifest 的错也先记下，rebuild 跑完再按序上抛
        manifest_error = exc
    rebuild_all(ctx.events_db, ctx.projections_db)
    if l4_error is not None:
        raise l4_error
    if manifest_error is not None:
        raise manifest_error
    print(json.dumps({"closed_log": args.id, "draft": (res or {}).get("draft"), "manifest_closed": manifest}, ensure_ascii=False))
    return 0


def _latest_session_id(day: str) -> str | None:
    ctx = _ctx()
    con = _ro(ctx.projections_db)
    try:
        row = con.execute("SELECT id FROM proj_sessions WHERE substr(created_at,1,10)=? ORDER BY created_at DESC LIMIT 1",
                          (day,)).fetchone()
        if row:
            return row[0]
    finally:
        con.close()
    # 2026-12-17 修：投影缺行时回落到活账 events.db（12-16 场次因 L4 缺失未进投影，
    # 兜底检查据此误报“找不到场次”）。只认当日场次证据：开场（session.opened，ts 日期
    # == day）或收尾审计（session.closed_audit，payload day == day）；休息场不计入，
    # 休息日仍走 --rest。投影与活账都找不到，才是真的无场次。
    econ = _ro(ctx.events_db)
    try:
        rows = econ.execute(
            "SELECT entity_id, event_type, payload_json FROM events "
            "WHERE event_type IN ('session.opened', 'session.closed_audit') AND substr(ts,1,10)=? "
            "ORDER BY ts DESC",
            (day,),
        ).fetchall()
        for r in rows:
            try:
                p = json.loads(r["payload_json"])
            except Exception:
                p = {}
            if p.get("rest_or_power_save"):
                continue
            if r["event_type"] == "session.opened":
                return r["entity_id"]
            if r["event_type"] == "session.closed_audit" and p.get("day") == day:
                return r["entity_id"]
        return None
    finally:
        econ.close()


def cmd_session_close_check(args) -> int:
    day = args.day or today_ymd()
    ctx = _ctx()
    rebuild_all(ctx.events_db, ctx.projections_db)
    sf = SessionFlow(EventStore(ctx.events_db))
    sid = args.id or _latest_session_id(day)
    if args.rest:
        sid = sid or f"rest_{day}"
        # 2026-12-15 晚补：休息日卡是现拼的、从未开场，直接跑 L5 会被门卫以
        # “无过站记录、只能从 L1 进”拒（与 12-14 收尾、22:20 D1 同类）。
        # L1->L5 分支的凭证要求 session.opened（rest_or_power_save），
        # 唯一的合法入口是先走 l1_open_session(rest) 开休息场，再跑 L5。
        # 卡已有过站记录时不重开（幂等重入会放行 L5->L6）。
        store = EventStore(ctx.events_db)
        if store.latest_card_station_passed("session", f"card_session_{sid}") is None:
            proto = Path(getattr(args, "protocol", None) or _default_protocol_path())
            if not proto.exists():
                return fail(f"规矩文件不存在：{proto}（--rest 须先开休息场，开场要规矩文件）")
            sf.l1_open_session(session_id=sid, session_type="evening", protocol_file=proto,
                               expected_protocol_sha256=compute_file_sha256(proto),
                               rest_or_power_save="rest")
        res = sf.l5_closing_audit(session_id=sid, day=day, rest_or_power_save=True)
    else:
        if not sid:
            return fail(f"{day} 在投影与活账里都找不到场次，无法收尾对账（如实为休息日用 --rest）")
        # 2026-12-15 晚补：场次从未开场（卡无过站记录）时不许直接跑 L5——
        # 门卫的报错（“只能从入口站 L1 进，调用想从 L5 进”）会把人往门卫 bug
        # 上引，真相是这场根本没开单。先报清真相，缺口留给开场补，别硬关。
        store = EventStore(ctx.events_db)
        if store.latest_card_station_passed("session", f"card_session_{sid}") is None:
            return fail(f"场次 {sid} 从未开场（卡无过站记录），无法收尾对账；先按开场步骤开单，或把缺口明确留出来，勿直接跑收尾")
        res = sf.l5_closing_audit(session_id=sid, day=day)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"session_id": sid, "day": day, "passed": res["passed"], "gaps": res.get("gaps", [])},
                     ensure_ascii=False, indent=1))
    return 0 if res["passed"] else 1


def cmd_session_owe(args) -> int:
    ctx = _ctx()
    sf = SessionFlow(EventStore(ctx.events_db))
    words = [w.strip() for w in (args.words or "").split(",") if w.strip()]
    rec = sf.l5_record_owe(day=args.day or today_ymd(), check_name=args.check, reason=args.reason, note=args.note or "", words=words)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"owe_recorded": args.check, "reason": args.reason, "words": words, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_session_owe_clear(args) -> int:
    """2026-12-18 新增：销账。只按 owe_key（day+check）定位；不存在/已销账
    时流层拒收，main() 统一捕获转非零退出并报原因。"""
    ctx = _ctx()
    sf = SessionFlow(EventStore(ctx.events_db))
    rec = sf.l5_clear_owe(day=args.day or today_ymd(), check_name=args.check, reason=args.reason)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"owe_cleared": args.check, "day": args.day or today_ymd(),
                      "reason": args.reason, "event_id": rec.event_id}, ensure_ascii=False))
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
            "SELECT owe_key, day, check_name, reason, expires_at, words_json FROM proj_owes WHERE expires_at>? ORDER BY expires_at",
            (now_iso,))]
        # 2026-12-15 晚补：B9 顺延语义要求过期 owe 顶到下一场开场清单首位，
        # 但旧口径只查未过期 owe，过期 owe 一到点就从 brief 里消失（12-12 那笔
        # 2026-12-15 01:22 过期后即不可见，12-13 那笔 2026-12-16 00:15 到期后同然）。
        # 改为另列 owes_expired（已过期未销账，按 expires_at 排序），开场置顶处理；
        # owes_active 口径不变（未过期），不破坏既有取数方。
        owes_expired = [dict(r) for r in con.execute(
            "SELECT owe_key, day, check_name, reason, expires_at, words_json FROM proj_owes WHERE expires_at<=? ORDER BY expires_at",
            (now_iso,))]
        for o in owes_expired:
            try:
                o["words"] = json.loads(o.pop("words_json") or "[]")
            except (ValueError, TypeError):
                o["words"] = []
                o.pop("words_json", None)
        for o in owes:
            # 2026-12-14 ⑦修法：开场 brief 输出每条 owe 的词单（旧 owe 无词单时为空单），
            # 供 B9 顺延人工置顶；不自动塞进 V2 队列。
            try:
                o["words"] = json.loads(o.pop("words_json") or "[]")
            except (ValueError, TypeError):
                o["words"] = []
                o.pop("words_json", None)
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
        "owes_expired": owes_expired,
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


# ---------------------------------------------------------------- session-arrange-check
# 2026-12-17 第③步：晚间场开场清单覆盖门禁（Ben 2026-12-17 18:35 批四步方案）。
# 只查覆盖、不查顺序；空类别（无过期 owe、无某科目到期 KP）不误拦；只读不写事件
# （取数前 rebuild_all 沿用 brief 的做法；不写任何事件——S4 的逐卡复验查询会写
# stuck.recheck_due 事件，故 #9 直接读 proj_stuck，不调 S4）。
# 13 项清单规格唯一原文在两条腿协议第二节（开场 8 步 + 清单固定/排序按情况 +
# 预计时长「估算｜不作排课依据」）；本命令只做核对，不复述规则。
# 账上可验 vs 只能认排场单自报（2026-12-17 实测区分）：
#   账上可验：#1 开单（session.opened）、#2 重读戳（同事件 reread_stamp）、
#     #4 过期 owe（proj_owes）、#9 复验逾期（proj_stuck）、#10 到期 KP（_kp_due）、
#     #11 默图（session.mindmap_checked 事件，或当日默图格计时）、#13 卡点状态（proj_stuck）。
#   只能认自报：#3 brief 五项（其中卡点池/复验逾期两项可与活账交叉核对，其余三项
#     brief 无活账来源，只验出现）、#5 昨天深拆点（账上从无 stuck.deep_done 事件，
#     2026-12-17 查全库为 0 条）、#6 今天讲了啥、#7 抽问、#8 本周本月落点。
# 60% 排课闸：本门禁绝不执行 60% 截断（协议 §12①(4)：2026-12-14 出校准报告报 Ben
# 拍板后才启用；2026-12-17 核实：校准报告未出，闸未启用——见第③步回报）。
ARRANGE_ESTIMATE_LABEL = "估算｜不作排课依据"
ARRANGE_BRIEF_KEYS = ("stuck_pool", "recheck_overdue", "block_deferral",
                      "weekly_quota_progress", "learned_chapters")
ARRANGE_MONTHLY_STATUSES = ("today", "this_week", "later", "done")


def _rebuild_with_retry(ctx) -> None:
    """取数前 rebuild_all（沿用 brief 的做法）；瞬时锁/IO 失败只重试一次，不 hammer。"""
    try:
        rebuild_all(ctx.events_db, ctx.projections_db)
    except sqlite3.OperationalError:
        time.sleep(2)
        rebuild_all(ctx.events_db, ctx.projections_db)


def _arrange_session_record(ctx, day: str, session_id: str) -> dict:
    """#1/#2 的账上证据：先查投影 proj_sessions，投影滞后时回落活账 session.opened
    （与 _latest_session_id 同源的回落逻辑；2026-12-16/17 两场均未进投影）。"""
    con = _ro(ctx.projections_db)
    try:
        row = con.execute("SELECT id, created_at FROM proj_sessions WHERE id=?", (session_id,)).fetchone()
        if row and (row["created_at"] or "")[:10] == day:
            return {"found": True, "source": "proj_sessions", "session_type": "evening",
                    "reread_stamp": None}
    finally:
        con.close()
    econ = _ro(ctx.events_db)
    try:
        row = econ.execute(
            "SELECT payload_json FROM events WHERE event_type='session.opened' AND entity_id=? "
            "ORDER BY ts DESC LIMIT 1", (session_id,)).fetchone()
        if not row:
            return {"found": False, "source": None, "session_type": None, "reread_stamp": None}
        try:
            p = json.loads(row["payload_json"])
        except (ValueError, TypeError):
            p = {}
        if (p.get("day") or "") != day:
            return {"found": False, "source": None, "session_type": None, "reread_stamp": None}
        return {"found": True, "source": "events.session.opened",
                "session_type": p.get("session_type"), "reread_stamp": p.get("reread_stamp")}
    finally:
        econ.close()


def _arrange_mindmap_evidence(ctx, day: str, session_id: str) -> dict:
    """#11 的账上证据：L2 的 session.mindmap_checked 事件优先；该事件全库极少
    （2026-12-17 查仅 2026-12-10 一条），实务中默图常走 L3 格计时落账，
    故当日 grid='mindmap' 的格计时行亦算证据（注明来源）。"""
    econ = _ro(ctx.events_db)
    try:
        row = econ.execute(
            "SELECT 1 FROM events WHERE event_type='session.mindmap_checked' AND entity_id=? "
            "AND substr(ts,1,10)=? LIMIT 1", (session_id, day)).fetchone()
        if row:
            return {"found": True, "source": "events.session.mindmap_checked"}
    finally:
        econ.close()
    con = _ro(ctx.projections_db)
    try:
        row = con.execute(
            "SELECT minutes FROM proj_grid_timings WHERE day=? AND grid='mindmap' LIMIT 1",
            (day,)).fetchone()
        if row:
            return {"found": True, "source": "proj_grid_timings(mindmap)"}
    finally:
        con.close()
    return {"found": False, "source": None}


def _arrange_live(ctx, day: str) -> dict:
    """门禁对照用的实测数据：与 brief / _kp_due 同口径取数。"""
    now_iso = now_dt().isoformat()
    con = _ro(ctx.projections_db)
    try:
        stuck = [dict(r) for r in con.execute(
            "SELECT id, title, subject, status, recheck_at FROM proj_stuck "
            "WHERE status IN ('open','rechecking') ORDER BY created_at")]
        owes_expired = [dict(r) for r in con.execute(
            "SELECT owe_key, day, check_name, reason, expires_at FROM proj_owes "
            "WHERE expires_at<=? ORDER BY expires_at", (now_iso,))]
        stuck_by_id = {s["id"]: s for s in stuck}
        recheck_overdue = [s for s in stuck
                           if s["status"] == "rechecking" and (s.get("recheck_at") or "")[:10]
                           and (s["recheck_at"] or "")[:10] < day]
    finally:
        con.close()
    due = _kp_due(day)
    by_subject: dict[str, int] = {}
    for k in due:
        by_subject[k["subject"]] = by_subject.get(k["subject"], 0) + 1
    return {"stuck": stuck, "stuck_by_id": stuck_by_id, "owes_expired": owes_expired,
            "recheck_overdue": recheck_overdue, "kp_due": due, "kp_due_by_subject": by_subject}


def cmd_session_arrange_check(args) -> int:
    day = args.day or today_ymd()
    ctx = _ctx()
    try:
        arr_path = Path(args.arrangement)
        raw = arr_path.read_text(encoding="utf-8")
    except OSError as e:
        return fail(f"排场单读不到：{args.arrangement}（{e}）")
    try:
        arr = json.loads(raw)
    except ValueError as e:
        return fail(f"排场单不是合法 JSON：{args.arrangement}（{e}）")
    if not isinstance(arr, dict):
        return fail("排场单顶层须为 JSON 对象")
    if (arr.get("day") or day) != day:
        return fail(f"排场单 day={arr.get('day')!r} 与 --day {day} 不一致")
    if (arr.get("session_id") or "") != args.session_id:
        return fail(f"排场单 session_id={arr.get('session_id')!r} 与 --session-id {args.session_id} 不一致")

    try:
        _rebuild_with_retry(ctx)
    except Exception as e:
        return fail(f"rebuild 失败（已重试一次）：{type(e).__name__}: {e}")
    try:
        live = _arrange_live(ctx, day)
        session_rec = _arrange_session_record(ctx, day, args.session_id)
        mindmap_ev = _arrange_mindmap_evidence(ctx, day, args.session_id)
    except Exception as e:
        return fail(f"取数失败：{type(e).__name__}: {e}")

    gaps: list[dict] = []
    noted: list[str] = []
    evidence: dict[str, str] = {}

    def gap(item: str, category: str, detail: str, ids: list | None = None) -> None:
        g: dict = {"item": item, "category": category, "detail": detail}
        if ids:
            g["ids"] = ids
        gaps.append(g)

    items = arr.get("items")
    if not isinstance(items, list):
        gap("#12 报完整清单＋预计时长", "missing", "排场单缺 items 清单（须为数组）")
        items = []
    refs_by_kind: dict[str, list[dict]] = {}
    for it in items:
        if isinstance(it, dict) and isinstance(it.get("kind"), str):
            refs_by_kind.setdefault(it["kind"], []).append(it)

    def _refs(kind: str) -> set:
        return {str(it.get("ref") or "") for it in refs_by_kind.get(kind, []) if it.get("ref")}

    # #1 开单：场次记录里已有当日 evening 场次号（账上可验）
    if not session_rec["found"]:
        gap("#1 开单", "missing", f"场次号 {args.session_id} 在投影与活账里都找不到 session.opened 记录")
        evidence["#1"] = "not_found"
    elif session_rec["session_type"] not in (None, "evening"):
        gap("#1 开单", "mismatch", f"场次 {args.session_id} 类型为 {session_rec['session_type']!r}，不是 evening 场")
        evidence["#1"] = f"ledger:{session_rec['source']}"
    else:
        evidence["#1"] = f"ledger:{session_rec['source']}"

    # #2 开场重读凭证：排场单须报「已重读：<文件·节>」一行（自报）；账上只验 L1 重读戳存在
    reread_line = arr.get("reread_line")
    if not isinstance(reread_line, str) or "已重读：" not in reread_line or "·" not in reread_line.split("已重读：", 1)[-1]:
        gap("#2 开场重读凭证", "missing", "开场白缺「已重读：<文件·节>」一行")
        evidence["#2"] = "self_report:missing"
    else:
        evidence["#2"] = "self_report:line_present"
        if session_rec["found"] and not session_rec.get("reread_stamp"):
            gap("#2 开场重读凭证", "mismatch", "排场单报了重读行，但账上 session.opened 无 reread_stamp")
        elif session_rec["found"]:
            evidence["#2"] = "self_report:line_present+ledger:reread_stamp"

    # #3 brief 跑通：五项均出现；卡点池/复验逾期两项与活账交叉核对
    brief = arr.get("brief")
    if not isinstance(brief, dict):
        gap("#3 brief 跑通", "missing", "排场单缺 brief 一节（须含卡点池、复验逾期、块清单顺延到期/三选一、周定额进度、已学章节五项）")
        evidence["#3"] = "self_report:missing"
    else:
        evidence["#3"] = "self_report:present"
        for key in ARRANGE_BRIEF_KEYS:
            if key not in brief or not isinstance(brief.get(key), list):
                gap("#3 brief 跑通", "missing", f"brief 缺 {key} 一项")
        if isinstance(brief.get("stuck_pool"), list):
            pool = {str(x) for x in brief["stuck_pool"]}
            missing_stuck = [s["id"] for s in live["stuck"]
                             if s["id"] not in pool and s["title"] not in pool]
            if live["stuck"] and not pool:
                gap("#3 brief 跑通", "missing", f"卡点池为空，但账上在池卡点 {len(live['stuck'])} 条", missing_stuck)
            elif missing_stuck:
                gap("#3 brief 跑通", "missing", "卡点池未覆盖账上在池卡点", missing_stuck)
        if isinstance(brief.get("recheck_overdue"), list):
            pool = {str(x) for x in brief["recheck_overdue"]}
            missing_re = [s["id"] for s in live["recheck_overdue"]
                          if s["id"] not in pool and s["title"] not in pool]
            if live["recheck_overdue"] and not pool:
                gap("#3 brief 跑通", "missing", f"复验逾期为空，但账上逾期 {len(live['recheck_overdue'])} 条", missing_re)
            elif missing_re:
                gap("#3 brief 跑通", "missing", "复验逾期未覆盖账上逾期卡点", missing_re)

    # #4 过期 owe 置顶：brief owes_expired 全在清单首位
    expired = live["owes_expired"]
    if expired:
        owe_refs = _refs("owe_expired")
        for i, o in enumerate(expired):
            key = o["owe_key"]
            if i < len(items) and isinstance(items[i], dict) \
                    and items[i].get("kind") == "owe_expired" and str(items[i].get("ref")) == key:
                continue
            if key in owe_refs:
                gap("#4 过期 owe 置顶", "not_on_top",
                    f"过期 owe {key}（{o['day']} {o['check_name']}）在清单里但不在首位", [key])
            else:
                gap("#4 过期 owe 置顶", "missing",
                    f"过期 owe {key}（{o['day']} {o['check_name']}，{o['expires_at']} 过期）未进清单首位", [key])
    evidence["#4"] = f"ledger:owes_expired={len(expired)}"

    # #5 验收昨天深拆点：只认自报（账上无 stuck.deep_done 事件可核）；没过则为今晚第一个深做名额
    ydr = arr.get("yesterday_deep_review")
    if not isinstance(ydr, dict):
        gap("#5 验收昨天深拆点", "missing", "排场单缺 yesterday_deep_review（开场先验收昨天深拆点）")
        evidence["#5"] = "self_report:missing"
    elif ydr.get("none") is True:
        noted.append("#5 昨天深拆点自报无（账上无 stuck.deep_done 事件可核，纯自报）")
        evidence["#5"] = "self_report:none"
    elif isinstance(ydr.get("stuck_id"), str) and ydr.get("stuck_id"):
        sid = ydr["stuck_id"]
        if sid not in live["stuck_by_id"]:
            gap("#5 验收昨天深拆点", "mismatch", f"昨天深拆点 {sid} 在账上卡点池里找不到", [sid])
            evidence["#5"] = "self_report:unknown_id"
        else:
            evidence["#5"] = "self_report:stuck_exists"
            if ydr.get("passed") is False:
                deep_dives = refs_by_kind.get("stuck_deep_dive", [])
                if not deep_dives or str(deep_dives[0].get("ref")) != sid:
                    gap("#5 验收昨天深拆点", "missing",
                        f"昨天深拆点 {sid} 没过，但今晚第一个深做名额不是它", [sid])
    else:
        gap("#5 验收昨天深拆点", "missing", "yesterday_deep_review 须给 stuck_id+passed，或 none=true 加原因")
        evidence["#5"] = "self_report:malformed"

    # #6 Ben 报今天讲了啥（英语除外）：只认自报；未报须有原因才放行
    tsr = arr.get("today_school_report")
    if not isinstance(tsr, dict):
        gap("#6 Ben 报今天讲了啥", "missing", "排场单缺 today_school_report")
        evidence["#6"] = "self_report:missing"
    elif tsr.get("reported") is True:
        evidence["#6"] = "self_report:reported"
    elif tsr.get("reported") is False and isinstance(tsr.get("reason"), str) and tsr["reason"].strip():
        noted.append(f"#6 今天学校讲了啥自报未报，原因：{tsr['reason']}")
        evidence["#6"] = "self_report:not_reported_with_reason"
    else:
        gap("#6 Ben 报今天讲了啥", "missing", "today_school_report 须报 reported=true，或 reported=false 加非空 reason")
        evidence["#6"] = "self_report:malformed"

    # #7 抽问 1 个点：只认自报；答不上须记卡点（卡点 id 须在账上存在）
    sq = arr.get("spot_quiz")
    if not isinstance(sq, dict):
        gap("#7 抽问 1 个点", "missing", "排场单缺 spot_quiz（按课本目录抽问 1 个点）")
        evidence["#7"] = "self_report:missing"
    elif not isinstance(sq.get("topic"), str) or not sq["topic"].strip() \
            or sq.get("result") not in ("answered", "missed"):
        gap("#7 抽问 1 个点", "missing", "spot_quiz 须给非空 topic 与 result=answered|missed")
        evidence["#7"] = "self_report:malformed"
    elif sq.get("result") == "missed":
        skid = sq.get("stuck_id")
        if not isinstance(skid, str) or not skid:
            gap("#7 抽问 1 个点", "missing", "抽问答不上，但未记卡点（须给 stuck_id）")
        elif skid not in live["stuck_by_id"]:
            gap("#7 抽问 1 个点", "mismatch", f"抽问答不上记的卡点 {skid} 在账上卡点池里找不到", [skid])
        evidence["#7"] = "self_report:missed"
    else:
        evidence["#7"] = "self_report:answered"

    # #8 查本周本月任务落点：只认自报；周定额剩余＋本月两件（单词冷测、大作文整篇限时）均须出现
    wml = arr.get("weekly_monthly_landing")
    if not isinstance(wml, dict):
        gap("#8 查本周本月任务落点", "missing", "排场单缺 weekly_monthly_landing")
        evidence["#8"] = "self_report:missing"
    else:
        evidence["#8"] = "self_report:present"
        if not isinstance(wml.get("weekly_quota_remaining"), list):
            gap("#8 查本周本月任务落点", "missing", "缺 weekly_quota_remaining（本周定额还剩哪些）")
        for key, name in (("cold_test", "单词冷测"), ("full_essay", "大作文整篇限时")):
            sub = wml.get(key)
            if not isinstance(sub, dict) or sub.get("status") not in ARRANGE_MONTHLY_STATUSES:
                gap("#8 查本周本月任务落点", "missing",
                    f"缺本月两件之一：{name}（{key}.status 须为 today|this_week|later|done）")

    # #9 复验逾期先清：账上 rechecking 且 recheck_at < 今日的卡点全进清单
    overdue = live["recheck_overdue"]
    recheck_refs = _refs("stuck_recheck")
    for s in overdue:
        if s["id"] not in recheck_refs:
            gap("#9 复验逾期先清", "missing",
                f"复验逾期卡点 {s['id']}「{s['title']}」（recheck_at {s['recheck_at']}）未进清单", [s["id"]])
    evidence["#9"] = f"ledger:recheck_overdue={len(overdue)}"

    # #10 到期 KP 按科目进清单：kp-due 全量；空科目不拦
    due = live["kp_due"]
    kp_refs = _refs("kp_due")
    missing_by_subject: dict[str, list[str]] = {}
    for k in due:
        if k["kp_id"] not in kp_refs:
            missing_by_subject.setdefault(k["subject"], []).append(k["kp_id"])
    for subject, ids in sorted(missing_by_subject.items()):
        titles = {k["kp_id"]: k["title"] for k in due}
        gap("#10 到期 KP 按科目进清单", "missing",
            f"{subject} 到期 KP {len(ids)} 条未进清单（{'; '.join(titles[i] for i in ids[:3])}"
            f"{' 等' if len(ids) > 3 else ''}）", ids)
    evidence["#10"] = f"ledger:kp_due={len(due)} by_subject={live['kp_due_by_subject']}"

    # #11 默图：自报 done=true 时账上须有默图证据（L2 事件或当日默图格计时）
    mm = arr.get("mindmap")
    if not isinstance(mm, dict) or mm.get("done") is not True:
        reason = ""
        if isinstance(mm, dict) and isinstance(mm.get("reason"), str) and mm["reason"].strip():
            reason = f"（自报原因：{mm['reason']}）"
        gap("#11 默图", "missing", f"开场前默图未做{reason}（主图＋旧章一支并查漏）")
        evidence["#11"] = "self_report:not_done"
    elif not mindmap_ev["found"]:
        gap("#11 默图", "mismatch", "排场单称默图已做，但账上无 session.mindmap_checked 事件、无当日默图格计时")
        evidence["#11"] = "self_report:done_no_ledger"
    else:
        evidence["#11"] = f"ledger:{mindmap_ev['source']}"

    # #12 报完整清单＋预计时长：预计时长须带「估算｜不作排课依据」，否则算口径违规（标签缺失，非漏排）
    minutes = arr.get("estimated_minutes")
    label = arr.get("estimate_label")
    if not isinstance(minutes, (int, float)) or isinstance(minutes, bool) or minutes <= 0:
        gap("#12 报完整清单＋预计时长", "missing", "未报预计总时长（estimated_minutes 须为正数）")
    if not isinstance(label, str) or ARRANGE_ESTIMATE_LABEL not in label:
        gap("#12 报完整清单＋预计时长", "label_violation",
            "预计时长未标「估算｜不作排课依据」（口径违规：标签缺失，非漏排）")
    evidence["#12"] = "self_report:label_checked"

    # #13 卡点“声称复测”账实判定：称“复测销账”的卡点，账上须为 rechecking 且 recheck_at 非空；
    # open 卡点只能按“拆透”排，不得按“复测销账”排
    for it in refs_by_kind.get("stuck_recheck", []):
        ref = it.get("ref")
        if not isinstance(ref, str) or not ref:
            gap("#13 卡点“声称复测”账实判定", "mismatch", "清单中有 stuck_recheck 项未给卡点 id")
            continue
        st = live["stuck_by_id"].get(ref)
        if st is None:
            gap("#13 卡点“声称复测”账实判定", "mismatch", f"卡点 {ref} 在账上卡点池里找不到", [ref])
        elif st["status"] == "open":
            gap("#13 卡点“声称复测”账实判定", "mismatch",
                f"卡点 {ref}「{st['title']}」账上是 open 且 recheck_at 为空，"
                f"不得按“复测销账”排，只能按“拆透”排", [ref])
        elif st["status"] == "rechecking" and not (st.get("recheck_at") or "").strip():
            gap("#13 卡点“声称复测”账实判定", "mismatch",
                f"卡点 {ref}「{st['title']}」账上是 rechecking 但 recheck_at 为空，不能算复测销账", [ref])
        elif st["status"] not in ("rechecking",):
            gap("#13 卡点“声称复测”账实判定", "mismatch",
                f"卡点 {ref}「{st['title']}」账上状态为 {st['status']}，不是待复验", [ref])

    out = {
        "day": day,
        "session_id": args.session_id,
        "passed": not gaps,
        "gap_count": len(gaps),
        "gaps": gaps,
        "noted": noted,
        "evidence": evidence,
        "live": {
            "expired_owes": [o["owe_key"] for o in expired],
            "recheck_overdue": [s["id"] for s in overdue],
            "kp_due_total": len(due),
            "kp_due_by_subject": live["kp_due_by_subject"],
            "stuck_open_count": len(live["stuck"]),
        },
        # 60% 排课闸：本门禁只查覆盖，永不执行 60% 截断（协议 §12①(4)：
        # 校准报告出、Ben 拍板后才启用；2026-12-17 核实校准报告未出，闸未启用）。
        "scheduling_gate_60pct": {"enforced": False,
                                  "note": "60% 闸未启用（校准报告未出）；本门禁只查覆盖，不做截断"},
    }
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if not gaps else 1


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
    # 2026-12-15 晚补：当日整轮已跑过（卡已有过站记录）时重跑必须换新卡
    # （gate 所有者定，2026-12-10 的旧口径只在卡到 END 时换 run_id 是错的：
    # 门卫的幂等重入只认“最新戳恰好等于本次转移”——卡在 D5 时 d1 想从 D1
    # 出发会被站序校验拒，2026-12-15 22:20 即此例；卡在 D2 时 d1 去 D5
    # 同样会被拒，而去向要跑完 d1 才知道。索性卡有任何过站记录就换新 run_id，
    # 整轮走新卡；当日首跑卡无记录，不换）。
    _last = store.latest_card_station_passed("watch", f"card_watch_{run_id}")
    if _last is not None:
        run_id = f"canary_{today_ymd()}_{now_dt().strftime('%H%M%S')}"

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
    # 站序链：d1 落 D2（审计干净）时须先走 d2 扫账（D2->D5），再到 d5；
    # d1 落 D5（有缺席）时直接到 d5。跳过 d2 会让卡停在 D2，d5 从 D5 出发被
    # 过站机以“站序错位”拒绝（绿路径反而断 heartbeat）。
    if res.get("next_station") == "D2":
        wf.d2_sweep_wip_and_timeouts(run_id=run_id)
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
    # 整链重跑用新卡（gate 所有者定，2026-12-10）：当日首跑已把卡推到 END，
    # 第二跑须换 backup_id，否则 B1 从 B1 出发会被当前站校验拒。带时间戳后缀
    # 即产生独立包文件（events_<bid>.db），滚动保留 4 份按 mtime 取，口径不变。
    _last = store.latest_card_station_passed("backup", f"card_backup_{bid}")
    if _last is not None and (_last.station_to or _last.station_from) == "END":
        bid = f"bkp_{today_ymd()}_{now_dt().strftime('%H%M%S')}"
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


def cmd_backup_record_push(args) -> int:
    """记录一次真实远程备份推送（2026-12-18 三件前向修复）。

    只记账、不推数据：推送本身由 backup_run.py（GitHub Release）完成，
    本命令只为那次已完成的真实推送落一条 backup.remote_pushed。
    event_id 固定为 evt_backup_<backup_id>_remote_pushed，重跑幂等
    （已存在返回 inserted=False，不重复落账）。不走 gate 过站：
    muse-backup 的 Release 推送不经过本地 B1→B5 链，卡上无站可推。
    """
    if args.size <= 0:
        return fail(f"--size 须为正整数（字节），实得 {args.size}")
    if args.parts < 1:
        return fail(f"--parts 须 ≥1，实得 {args.parts}")
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    backup_id = args.backup_id
    rec, inserted = store.append(
        flow_id="backup",
        entity_id=backup_id,
        card_id=f"card_backup_{backup_id}",
        event_type="backup.remote_pushed",
        station_from="B4",
        station_to="B4",
        actor="script",
        evidence_kind="verified",
        event_id=f"evt_backup_{backup_id}_remote_pushed",
        ts=args.ts or None,
        payload={
            "backup_id": backup_id,
            "remotes": {
                "github": "benb078150-wq/muse-backup",
                "release": args.release,
                "release_url": args.release_url,
                "sha256": args.sha256,
                "size_bytes": int(args.size),
                "parts": int(args.parts),
            },
            "source": "backup_run.py",
            "backfilled": False,
        },
    )
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"recorded": backup_id, "inserted": inserted, "event_id": rec.event_id,
                      "release": args.release}, ensure_ascii=False))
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


def cmd_outbox_drain(args) -> int:
    """读出 chat_outbox.jsonl 里未读的告警并推进水位（2026-12-10 止血新增）。

    D5 告警在 prod 只追加写 data/chat_outbox.jsonl；此前没有任何生产代码读它，
    告警发不出去。本命令是排空口：按行水位读出未读条目、打印 JSON、原子推进水位。
    本命令不删、不改 chat_outbox.jsonl（append-only 留痕）；不直接发消息——
    把未读告警发给 Ben 由 canary-watch 任务的收尾汇报做（它读本命令的输出）。
    水位文件 data/chat_outbox_watermark.json；文件被截断/轮转时水位归零重读并注明。
    """
    ctx = _ctx()
    outbox = ctx.data_dir / "chat_outbox.jsonl"
    wm_path = ctx.data_dir / "chat_outbox_watermark.json"
    if not outbox.exists():
        print(json.dumps({"unread": [], "count": 0, "total_lines": 0,
                          "note": "chat_outbox.jsonl 不存在"}, ensure_ascii=False))
        return 0
    lines = outbox.read_text(encoding="utf-8").splitlines()
    watermark_reset = False
    last_read = 0
    if wm_path.exists():
        try:
            last_read = int(json.loads(wm_path.read_text(encoding="utf-8")).get("lines_read", 0))
        except Exception:
            last_read = 0
            watermark_reset = True
    if last_read > len(lines):
        last_read = 0
        watermark_reset = True
    unread = []
    for raw in lines[last_read:]:
        try:
            unread.append(json.loads(raw))
        except Exception:
            unread.append({"raw": raw, "unparsable": True})
    new_wm = {"lines_read": len(lines), "drained_at": now_dt().isoformat(),
              "unread_count": len(unread), "watermark_reset": watermark_reset}
    tmp = wm_path.with_name(f".{wm_path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(new_wm, ensure_ascii=False, indent=1))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, wm_path)
    print(json.dumps({"unread": unread, "count": len(unread), "total_lines": len(lines),
                      "watermark_reset": watermark_reset}, ensure_ascii=False, indent=1))
    return 0


def _json_arg(text: str, name: str):
    try:
        return json.loads(text)
    except Exception as exc:
        raise ValueError(f"参数 {name} 不是合法 JSON：{exc}") from exc


def _split_csv(text: str | None) -> list[str]:
    return [s.strip() for s in (text or "").split(",") if s.strip()]


def _bool01(v) -> bool:
    return bool(int(v))


# ---------------------------------------------------------------- vocab 新增站 V1/V6
def cmd_vocab_ingest(args) -> int:
    ctx = _ctx()
    vf = VocabFlow(EventStore(ctx.events_db))
    rec = vf.v1_ingest_word(word=args.word, tier=args.tier, meaning=args.meaning, phonetic=args.phonetic or "",
                            exam_years_covered=args.exam_years_covered, exam_total_count=args.exam_total_count,
                            exam_years_list=args.exam_years_list or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"ingested": args.word, "tier": args.tier, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_vocab_nail_session(args) -> int:
    ctx = _ctx()
    vf = VocabFlow(EventStore(ctx.events_db))
    ev, stats = vf.v6_nail_session_and_check_graduation(word=args.word, direction=args.direction,
                                                        root_breakdown=args.root_breakdown,
                                                        confusable_contrast=args.confusable_contrast)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"word": args.word, "direction": args.direction, "graduated": stats.get("graduated"),
                      "stats": stats, "event_id": ev.event_id if ev else None}, ensure_ascii=False, default=str))
    return 0


# ---------------------------------------------------------------- kp K5
def cmd_kp_blind_judge(args) -> int:
    ctx = _ctx()
    kf = KPFlow(EventStore(ctx.events_db))
    rubrics = {"unprompted_recall": _bool01(args.rubric_unprompted_recall),
               "explain_conditions": _bool01(args.rubric_explain_conditions),
               "independent_apply": _bool01(args.rubric_independent_apply),
               "distinguish_confusables": _bool01(args.rubric_distinguish_confusables)}
    res = kf.k5_blind_judge(kp_id=args.kp, judge_session_id=args.judge_session_id or "",
                            judge_input_payload=_json_arg(args.judge_input_payload, "--judge-input-payload"),
                            rubrics=None if args.unavailable else rubrics, unavailable=bool(args.unavailable))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------- session L2/L6
def cmd_session_mindmap(args) -> int:
    ctx = _ctx()
    sf = SessionFlow(EventStore(ctx.events_db))
    gaps = _json_arg(args.type2_gaps, "--type2-gaps")
    if not isinstance(gaps, list):
        return fail("--type2-gaps 须为 JSON 数组（每项 {subject, title}）")
    rec = sf.l2_mindmap_check(session_id=args.id, minutes=args.minutes, type2_gaps=gaps)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"mindmap_checked": args.id, "minutes": args.minutes,
                      "type2_gap_count": len(gaps), "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_session_archive_summary(args) -> int:
    ctx = _ctx()
    sf = SessionFlow(EventStore(ctx.events_db))
    res = sf.l6_archive_summary(session_id=args.id, day=args.day)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


# ---------------------------------------------------------------- watch D6
def cmd_watch_drill(args) -> int:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    if ctx.events_db.exists():
        rebuild_all(ctx.events_db, ctx.projections_db)
    wf = WatchFlow(store, ctx)
    res = wf.d6_run_drill(drill_id=args.drill_id, fault_kind=args.fault_kind,
                          steady_state_hypothesis=args.steady_state_hypothesis, announced=bool(args.announced))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


# ---------------------------------------------------------------- weekly W2/W3/W4/W5/W6
def cmd_weekly_dispatch(args) -> int:
    ctx = _ctx()
    wk = WeeklyFlow(EventStore(ctx.events_db))
    slots = _json_arg(args.session_slots, "--session-slots")
    if not isinstance(slots, list):
        return fail("--session-slots 须为 JSON 数组（每项 {due_at, tasks}）")
    res = wk.w2_dispatch_weekly_tasks(week_id=args.week_id, session_slots=slots,
                                      days_since_cold_test=args.days_since_cold_test,
                                      days_since_full_essay=args.days_since_full_essay,
                                      mastered_kp_count=args.mastered_kp_count,
                                      oldest_practicing_kp_7d=args.oldest_practicing_kp_7d)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def cmd_weekly_midweek(args) -> int:
    ctx = _ctx()
    wk = WeeklyFlow(EventStore(ctx.events_db))
    res = wk.w3_midweek_track(week_id=args.week_id, weekly_stuck_added=args.weekly_stuck_added,
                              vocab_due_rising_weeks=args.vocab_due_rising_weeks)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def cmd_weekly_leg_check(args) -> int:
    ctx = _ctx()
    wk = WeeklyFlow(EventStore(ctx.events_db))
    metrics = _json_arg(args.metrics, "--metrics")
    if not isinstance(metrics, list):
        return fail("--metrics 须为 JSON 数组（每项 {name, source_query, ...}）")
    rec = wk.w4_leg_check(week_id=args.week_id, metrics_with_sources=metrics, biweekly_due=bool(args.biweekly_due))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"leg_checked": args.week_id, "metrics_count": len(metrics), "event_id": rec.event_id},
                     ensure_ascii=False))
    return 0


def cmd_weekly_review(args) -> int:
    ctx = _ctx()
    wk = WeeklyFlow(EventStore(ctx.events_db))
    adjustments = _json_arg(args.adjustments, "--adjustments")
    if not isinstance(adjustments, list):
        return fail("--adjustments 须为 JSON 数组（每项 {title, target, due_at?}，target 只许 rules.R1 或 session.L1）")
    res = wk.w5_biweekly_review(review_id=args.review_id, adjustments=adjustments)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def cmd_weekly_exam_score(args) -> int:
    ctx = _ctx()
    wk = WeeklyFlow(EventStore(ctx.events_db))
    scores = _json_arg(args.scores, "--scores")
    if not isinstance(scores, dict) or not scores:
        return fail("--scores 须为非空 JSON 对象（{科目: 分数}）")
    res = wk.w6_record_exam_score(exam_id=args.exam_id, exam_name=args.exam_name,
                                  scores_by_subject={k: float(v) for k, v in scores.items()},
                                  weak_question_types=_split_csv(args.weak_question_types),
                                  stage_transition=args.stage_transition)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


# ---------------------------------------------------------------- rules R1-R5
def cmd_rules_propose(args) -> int:
    ctx = _ctx()
    rf = RulesFlow(EventStore(ctx.events_db))
    rec = rf.r1_propose(proposal_id=args.proposal_id, target_flow=args.target_flow, reason=args.reason,
                        cut_old_rule=args.cut_old_rule or "", net_rule_delta=args.net_rule_delta,
                        session_style_only=bool(args.session_style_only))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"proposed": args.proposal_id, "target_flow": args.target_flow,
                      "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_rules_review(args) -> int:
    ctx = _ctx()
    rf = RulesFlow(EventStore(ctx.events_db))
    rec = rf.r2_quality_review(proposal_id=args.proposal_id, syllabus_in_scope=_bool01(args.syllabus_in_scope),
                               conflict_check=args.conflict_check, single_source_ok=_bool01(args.single_source_ok),
                               notes=args.notes or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"reviewed": args.proposal_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_rules_compile(args) -> int:
    ctx = _ctx()
    rf = RulesFlow(EventStore(ctx.events_db))
    passed, _pointer_md, _hashes = rf.r3_compile_and_verify(
        proposal_id=args.proposal_id, current_rule_count=args.current_rule_count,
        proposed_new_stations=args.proposed_new_stations, graduated_intake_id=args.graduated_intake_id)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"compiled": args.proposal_id, "event_id": passed.event_id}, ensure_ascii=False))
    return 0


def cmd_rules_decide(args) -> int:
    if args.approve and not (args.target_flow or "").strip():
        return fail("rules-decide --approve 须给 --target-flow（交接单目标流）")
    ctx = _ctx()
    rf = RulesFlow(EventStore(ctx.events_db))
    passed, ho = rf.r4_ben_decide(proposal_id=args.proposal_id, approved=bool(args.approve), ben_note=args.ben_note,
                                  target_flow=args.target_flow or "", target_station=args.target_station,
                                  section_hash=args.section_hash or "", due_at=args.due_at)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"decided": args.proposal_id, "approved": bool(args.approve),
                      "event_id": passed.event_id if passed else None,
                      "handoff_id": (ho.payload.get("handoff_id") if ho else None)}, ensure_ascii=False))
    return 0


def cmd_rules_verify(args) -> int:
    ctx = _ctx()
    rf = RulesFlow(EventStore(ctx.events_db))
    rec = rf.r5_verify_activation(proposal_id=args.proposal_id, handoff_id=args.handoff_id,
                                  first_evidence_event_id=args.first_evidence_event_id)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"activated": args.proposal_id, "handoff_id": args.handoff_id, "event_id": rec.event_id},
                     ensure_ascii=False))
    return 0


def cmd_rules_regression_check(args) -> int:
    ctx = _ctx()
    rf = RulesFlow(EventStore(ctx.events_db))
    rec = rf.r5_record_regression_check(proposal_id=args.proposal_id, consecutive_failures=args.consecutive_failures)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"proposal_id": args.proposal_id, "consecutive_failures": args.consecutive_failures,
                      "regressed": rec is not None, "event_id": rec.event_id if rec else None}, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------- materials M1-M6
def cmd_materials_register(args) -> int:
    ctx = _ctx()
    mf = MaterialsFlow(EventStore(ctx.events_db))
    res = mf.m1_ingest_material(material_id=args.material_id, file_path=Path(args.file),
                                subject=args.subject, source=args.source or "ben_upload")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False))
    return 0


def cmd_materials_review(args) -> int:
    ctx = _ctx()
    mf = MaterialsFlow(EventStore(ctx.events_db))
    res = mf.m2_quality_and_completeness_gate(material_id=args.material_id,
                                              syllabus_checked=_bool01(args.syllabus_checked),
                                              complete=_bool01(args.complete), role=args.role,
                                              missing_pages_note=args.missing_pages_note or "",
                                              index_ref=args.index_ref or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False))
    return 0


def cmd_materials_bind_triggers(args) -> int:
    ctx = _ctx()
    mf = MaterialsFlow(EventStore(ctx.events_db))
    triggers = _json_arg(args.triggers, "--triggers")
    if not isinstance(triggers, dict):
        return fail("--triggers 须为 JSON 对象（键只许 kp_ids/slot/session_type/stage_from）")
    res = mf.m3_bind_triggers(material_id=args.material_id, triggers=triggers)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False))
    return 0


def cmd_materials_route(args) -> int:
    ctx = _ctx()
    mf = MaterialsFlow(EventStore(ctx.events_db))
    routed = mf.m4_route_for_context(session_id=args.session_id, kp_ids=_split_csv(args.kp_ids) or None,
                                     slot=args.slot, session_type=args.session_type, stage_active=args.stage_active)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"routed": routed, "count": len(routed)}, ensure_ascii=False, indent=1))
    return 0


def cmd_materials_use(args) -> int:
    ctx = _ctx()
    mf = MaterialsFlow(EventStore(ctx.events_db))
    rec = mf.m5_record_usage(material_id=args.material_id, session_id=args.session_id,
                             kp_id=args.kp_id or "", section=args.section or "", episode_id=args.episode_id or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"used": args.material_id, "session_id": args.session_id, "event_id": rec.event_id},
                     ensure_ascii=False))
    return 0


def cmd_materials_audit_dormant(args) -> int:
    ctx = _ctx()
    mf = MaterialsFlow(EventStore(ctx.events_db))
    dormant = mf.m6_audit_dormant_materials(dormant_days=args.dormant_days)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"dormant": dormant, "count": len(dormant)}, ensure_ascii=False, indent=1))
    return 0


def cmd_materials_dispose(args) -> int:
    ctx = _ctx()
    mf = MaterialsFlow(EventStore(ctx.events_db))
    rec = mf.m6_dispose_dormant(material_id=args.material_id, choice=args.choice, new_role=args.new_role)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"disposed": args.material_id, "choice": args.choice, "event_id": rec.event_id},
                     ensure_ascii=False))
    return 0


def cmd_materials_index(args) -> int:
    ctx = _ctx()
    mf = MaterialsFlow(EventStore(ctx.events_db))
    print(mf.render_index_markdown())
    return 0


# ---------------------------------------------------------------- intake N1-N4
def cmd_intake_register(args) -> int:
    ctx = _ctx()
    inf = IntakeFlow(EventStore(ctx.events_db))
    rec = inf.n1_register(item_id=args.item_id, name=args.name, category=args.category,
                          syllabus_relevant=_bool01(args.syllabus_relevant),
                          duty_checklist=_split_csv(args.duty_checklist),
                          pilot_deadline_days=args.pilot_deadline_days, redirect_to=args.redirect_to)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"registered": args.item_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_intake_pilot(args) -> int:
    ctx = _ctx()
    inf = IntakeFlow(EventStore(ctx.events_db))
    rec = inf.n2_record_pilot_output(item_id=args.item_id, output_summary=args.output_summary,
                                     evidence_ref=args.evidence_ref, advance_to_review=not args.no_advance)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"pilot_output": args.item_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_intake_pause(args) -> int:
    ctx = _ctx()
    inf = IntakeFlow(EventStore(ctx.events_db))
    rec = inf.n2_pause_stop_loss(item_id=args.item_id, reason=args.reason)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"paused": args.item_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_intake_review(args) -> int:
    ctx = _ctx()
    inf = IntakeFlow(EventStore(ctx.events_db))
    rec = inf.n3_review(item_id=args.item_id, measured_outputs=args.measured_outputs,
                        maintenance_cost_note=args.maintenance_cost_note, recommendation=args.recommendation)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"reviewed": args.item_id, "recommendation": args.recommendation, "event_id": rec.event_id},
                     ensure_ascii=False))
    return 0


def cmd_intake_decide(args) -> int:
    ctx = _ctx()
    inf = IntakeFlow(EventStore(ctx.events_db))
    passed, ho = inf.n4_ben_decide(item_id=args.item_id, decision=args.decision, ben_note=args.ben_note,
                                   residual_entries_cleaned=bool(args.residual_entries_cleaned))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"decided": args.item_id, "decision": args.decision,
                      "event_id": passed.event_id if passed else None,
                      "handoff_id": (ho.payload.get("handoff_id") if ho else None)}, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------- syschange X1-X6
def cmd_syschange_open(args) -> int:
    ctx = _ctx()
    xf = SysChangeFlow(EventStore(ctx.events_db), ctx)
    rec = xf.x1_open_and_extract_contracts(change_id=args.change_id, title=args.title,
                                           target_code_dir=Path(args.target_code_dir) if args.target_code_dir else None,
                                           rule_text_only=bool(args.rule_text_only))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"opened": args.change_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_syschange_build(args) -> int:
    ctx = _ctx()
    xf = SysChangeFlow(EventStore(ctx.events_db), ctx)
    reviews = _json_arg(args.poka_yoke_reviews, "--poka-yoke-reviews")
    if not isinstance(reviews, list):
        return fail("--poka-yoke-reviews 须为 JSON 数组（每项 {station, level, why_not_control?}）")
    rec = xf.x2_sandbox_build_check(change_id=args.change_id, poka_yoke_reviews=reviews,
                                    upcaster_version_safe=_bool01(args.upcaster_version_safe),
                                    component_registry_path=Path(args.component_registry_path) if args.component_registry_path else None)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"built": args.change_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_syschange_verify(args) -> int:
    ctx = _ctx()
    xf = SysChangeFlow(EventStore(ctx.events_db), ctx)
    checks = _json_arg(args.threshold_checks, "--threshold-checks")
    if not isinstance(checks, list):
        return fail("--threshold-checks 须为 JSON 数组（每项 {name, granularity, historical_trigger_rate}）")
    rec = xf.x3_verify_tests_replay_and_thresholds(change_id=args.change_id,
                                                   credential_tests_passed=_bool01(args.credential_tests_passed),
                                                   threshold_checks=checks)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"verified": args.change_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_syschange_reconcile(args) -> int:
    ctx = _ctx()
    xf = SysChangeFlow(EventStore(ctx.events_db), ctx)
    rec = xf.x4_reconcile_and_hygiene(change_id=args.change_id, reconcile_passed=_bool01(args.reconcile_passed),
                                      current_rule_count=args.current_rule_count, code_dir=Path(args.code_dir))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"reconciled": args.change_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_syschange_capability(args) -> int:
    ctx = _ctx()
    xf = SysChangeFlow(EventStore(ctx.events_db), ctx)
    rec = xf.record_capability_attempt(capability_id=args.capability_id, outcome=args.outcome,
                                       reason=args.reason or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"capability_attempted": args.capability_id, "outcome": args.outcome,
                      "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_syschange_launch(args) -> int:
    ctx = _ctx()
    xf = SysChangeFlow(EventStore(ctx.events_db), ctx)
    rec = xf.x5_launch_gate_and_publish(change_id=args.change_id, git_sha=args.git_sha,
                                        remote_ahead_commits=args.remote_ahead_commits,
                                        is_major_cutover=bool(args.major_cutover), cutover_date=args.cutover_date,
                                        backup_verified_sha=args.backup_verified_sha)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"launched": args.change_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_syschange_first_run(args) -> int:
    ctx = _ctx()
    xf = SysChangeFlow(EventStore(ctx.events_db), ctx)
    rec = xf.x6_verify_first_run(change_id=args.change_id, observed_event_id=args.observed_event_id)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"first_run_verified": args.change_id, "event_id": rec.event_id}, ensure_ascii=False))
    return 0


def cmd_syschange_rollback(args) -> int:
    ctx = _ctx()
    xf = SysChangeFlow(EventStore(ctx.events_db), ctx)
    rec, counts = xf.x6_rollback_via_compensation(change_id=args.change_id, rollback_git_sha=args.rollback_git_sha,
                                                 reason=args.reason, projections_db=ctx.projections_db)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"rolled_back": args.change_id, "compensation_counts": counts,
                      "event_id": rec.event_id}, ensure_ascii=False, default=str))
    return 0


# ---------------------------------------------------------------- sync Y1-Y5
def _render_sync_markdowns() -> tuple[str, str]:
    """止血脚本 sync_run_once.py 的渲染口径：只排已有真实内容，不改数字。"""
    dash_path = PACKAGE_ROOT / "data" / "dashboard.json"
    if not dash_path.exists():
        raise FileNotFoundError(f"dashboard.json 不存在：{dash_path}，先跑 scripts/dashboard_export_next.py 生成")
    dash = json.loads(dash_path.read_text(encoding="utf-8"))
    today = today_ymd()
    todo_lines = [f"# 每日待办（{today}）", ""]
    for t in dash.get("today_tasks", []):
        todo_lines.append(f"- {t['name']}：{t['detail']}")
    v = dash.get("vocab", {})
    rev_due = v.get("rev_due", v.get("due_rev"))
    todo_lines.append(f"- 单词到期：{v.get('due_today')} 个（正向 {v.get('due_fwd')}、反向 {rev_due}），"
                      f"KP 到期 {dash.get('kp', {}).get('due_count')} 个")
    daily_md = "\n".join(todo_lines) + "\n"
    wq = json.loads((PACKAGE_ROOT / "config" / "weekly_quota.json").read_text(encoding="utf-8"))
    quota_lines = [f"# 每周要做（{today} 所在周，定额生效日 {wq.get('effective_date')}）", ""]
    for q in wq.get("quotas", []):
        quota_lines.append(f"- {q['label']}（{q.get('subject')}，{q.get('per', '周')}）：{q['items']}")
    quota_lines.append(f"- 摊法：{wq.get('spread')}")
    weekly_md = "\n".join(quota_lines) + "\n"
    return daily_md, weekly_md


def cmd_sync_run(args) -> int:
    ctx = _ctx()
    store = EventStore(ctx.events_db)
    if ctx.events_db.exists():
        rebuild_all(ctx.events_db, ctx.projections_db)
    run_id = args.run_id or f"sync_{today_ymd()}_{now_dt().strftime('%H%M%S')}"
    if bool(args.daily_todo_file) != bool(args.weekly_quota_file):
        return fail("sync-run：--daily-todo-file 与 --weekly-quota-file 须成对给，或都不给（走 dashboard.json 渲染）")
    if args.daily_todo_file:
        daily_md = Path(args.daily_todo_file).read_text(encoding="utf-8")
        weekly_md = Path(args.weekly_quota_file).read_text(encoding="utf-8")
        source = "files"
    else:
        daily_md, weekly_md = _render_sync_markdowns()
        source = "dashboard.json+weekly_quota.json"
    flow = SyncFlow(store, ctx)
    r1 = flow.y1_build_snapshot(run_id=run_id, weekly_quota_markdown=weekly_md, daily_todo_markdown=daily_md)
    if r1.get("skipped_window"):
        rec = flow.y5_stamp_result(run_id=run_id, status="skipped_window")
        rebuild_all(ctx.events_db, ctx.projections_db)
        print(json.dumps({"run_id": run_id, "status": "skipped_window", "source": source,
                          "note": "00:00-06:00 静默窗，Y1 未生成快照，已如实留戳 sync.stamped(skipped_window)",
                          "event_id": rec.event_id}, ensure_ascii=False, indent=1))
        return 0
    try:
        r2 = flow.y2_chunk_and_sign(run_id=run_id, snapshot=r1["snapshot"], notion_payload=r1["notion_payload"])
        r3 = flow.y3_deliver(run_id=run_id, parts=r2["parts"], notion_payload=r1["notion_payload"],
                             notion_hashes=r2["notion_hashes"])
        r4 = flow.y4_mechanical_verify(run_id=run_id, expected_snapshot_sha256=r2["snapshot_sha256"],
                                       expected_notion_hashes=r2["notion_hashes"])
        rec = flow.y5_stamp_result(run_id=run_id, status="ok")
    except Exception:
        try:
            flow.y5_stamp_result(run_id=run_id, status="failed")
            rebuild_all(ctx.events_db, ctx.projections_db)
        except Exception:
            pass
        raise
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"run_id": run_id, "status": "ok", "source": source,
                      "counts": r1["snapshot"]["counts"], "parts": len(r2["parts"]),
                      "pushed_pages": r3["pushed_pages"], "skipped_unchanged": r3["skipped_unchanged"],
                      "verified": r4["verified"], "event_id": rec.event_id}, ensure_ascii=False, indent=1))
    return 0


# ---------------------------------------------------------------- stuck S1-S6
def cmd_stuck_open(args) -> int:
    ctx = _ctx()
    sf = StuckFlow(EventStore(ctx.events_db))
    passed, info = sf.s1_ingest(stuck_id=args.stuck_id, subject=args.subject, title=args.title,
                                kp_id=args.kp_id, detail=args.detail or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps({"opened": args.stuck_id, "event_id": passed.event_id, "info": info}, ensure_ascii=False))
    return 0


def cmd_stuck_show(args) -> int:
    ctx = _ctx()
    sf = StuckFlow(EventStore(ctx.events_db))
    st = sf.get_stuck_state(args.stuck_id)
    if st is None:
        return fail(f"未知卡点 {args.stuck_id!r}")
    print(json.dumps(st, ensure_ascii=False, indent=1))
    return 0


def cmd_stuck_list(args) -> int:
    ctx = _ctx()
    sf = StuckFlow(EventStore(ctx.events_db))
    open_list = sf.list_open_stuck()
    print(json.dumps({"open": open_list, "count": len(open_list)}, ensure_ascii=False, indent=1))
    return 0


def cmd_stuck_triage(args) -> int:
    ctx = _ctx()
    sf = StuckFlow(EventStore(ctx.events_db))
    res = sf.s2_triage(stuck_id=args.stuck_id, aging_action=args.aging_action)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def cmd_stuck_deep_dive(args) -> int:
    ctx = _ctx()
    sf = StuckFlow(EventStore(ctx.events_db))
    res = sf.s3_complete_deep_dive(stuck_id=args.stuck_id, variant_attempt_right=_bool01(args.variant_right),
                                   variant_hint_level=args.variant_hint_level,
                                   variant_verdict=args.variant_verdict,
                                   oral_retell_and_contrast_note=args.retell_note,
                                   recheck_at=args.recheck_at, half_done=bool(args.half_done))
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def cmd_stuck_recheck_due(args) -> int:
    ctx = _ctx()
    sf = StuckFlow(EventStore(ctx.events_db))
    res = sf.s4_check_recheck_due(stuck_id=args.stuck_id)
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def cmd_stuck_recheck(args) -> int:
    ctx = _ctx()
    sf = StuckFlow(EventStore(ctx.events_db))
    res = sf.s5_delayed_recheck(stuck_id=args.stuck_id, rating=args.rating,
                                no_kp_override_reason=args.no_kp_override_reason or "")
    rebuild_all(ctx.events_db, ctx.projections_db)
    print(json.dumps(res, ensure_ascii=False, indent=1))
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
    p = sub.add_parser("vocab-stage-enrich"); p.add_argument("--word", required=True); p.add_argument("--hook", required=True)
    p.add_argument("--example", required=True); p.add_argument("--direction", default="fwd"); p.set_defaults(fn=cmd_vocab_stage_enrich)
    p = sub.add_parser("vocab-close-staged"); p.add_argument("--word", required=True)
    p.add_argument("--direction", default="fwd"); p.set_defaults(fn=cmd_vocab_close_staged)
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
    p = sub.add_parser("session-open"); p.add_argument("--id", required=False, default=None)
    p.add_argument("--type", required=True, choices=["evening", "vocab", "exercise", "english"])
    p.add_argument("--protocol", required=True); p.add_argument("--pending-handoff-ids")
    p.set_defaults(fn=cmd_session_open)
    p = sub.add_parser("session-grid"); p.add_argument("--id", required=True); p.add_argument("--grid", required=True)
    p.add_argument("--minutes", type=float, required=True); p.set_defaults(fn=cmd_session_grid)
    p = sub.add_parser("session-close-log"); p.add_argument("--id", required=True); p.add_argument("--subject", required=True)
    p.add_argument("--summary", required=True); p.add_argument("--metric-name", required=True)
    p.add_argument("--metric-value", type=float, required=True); p.set_defaults(fn=cmd_session_close_log)
    p = sub.add_parser("session-close-check"); p.add_argument("--day"); p.add_argument("--id"); p.add_argument("--rest", action="store_true"); p.add_argument("--protocol", default=None); p.set_defaults(fn=cmd_session_close_check)
    p = sub.add_parser("session-owe"); p.add_argument("--check", required=True); p.add_argument("--reason", required=True)
    p.add_argument("--day"); p.add_argument("--note"); p.add_argument("--words", help="逗号分隔的词单，如 exercise,immediately")
    p.set_defaults(fn=cmd_session_owe)
    p = sub.add_parser("session-owe-clear"); p.add_argument("--check", required=True); p.add_argument("--reason", required=True)
    p.add_argument("--day"); p.set_defaults(fn=cmd_session_owe_clear)
    p = sub.add_parser("session-arrange-check"); p.add_argument("--day"); p.add_argument("--session-id", required=True)
    p.add_argument("--arrangement", required=True); p.set_defaults(fn=cmd_session_arrange_check)
    p = sub.add_parser("brief"); p.set_defaults(fn=cmd_brief)
    p = sub.add_parser("watch-audit"); p.add_argument("--observed-crons-file"); p.set_defaults(fn=cmd_watch_audit)
    p = sub.add_parser("watch-duty"); p.set_defaults(fn=cmd_watch_duty)
    p = sub.add_parser("watch-silence"); p.set_defaults(fn=cmd_watch_silence)
    p = sub.add_parser("watch-sweep"); p.add_argument("--day"); p.set_defaults(fn=cmd_watch_sweep)
    p = sub.add_parser("weekly-quota"); p.add_argument("--day"); p.add_argument("--exam-date", default="2027-03-27"); p.set_defaults(fn=cmd_weekly_quota)
    p = sub.add_parser("vocab-ingest"); p.add_argument("--word", required=True); p.add_argument("--tier", type=int, required=True)
    p.add_argument("--meaning", required=True); p.add_argument("--phonetic"); p.add_argument("--exam-years-covered", type=int)
    p.add_argument("--exam-total-count", type=int); p.add_argument("--exam-years-list"); p.set_defaults(fn=cmd_vocab_ingest)
    p = sub.add_parser("vocab-nail-session"); p.add_argument("--word", required=True)
    p.add_argument("--direction", choices=["fwd", "rev"], default="fwd"); p.add_argument("--root-breakdown", required=True)
    p.add_argument("--confusable-contrast", required=True); p.set_defaults(fn=cmd_vocab_nail_session)
    p = sub.add_parser("kp-blind-judge"); p.add_argument("--kp", required=True); p.add_argument("--judge-session-id", default="")
    p.add_argument("--judge-input-payload", default="{}"); p.add_argument("--unavailable", action="store_true")
    p.add_argument("--rubric-unprompted-recall", type=int, choices=[0, 1], default=1)
    p.add_argument("--rubric-explain-conditions", type=int, choices=[0, 1], default=1)
    p.add_argument("--rubric-independent-apply", type=int, choices=[0, 1], default=1)
    p.add_argument("--rubric-distinguish-confusables", type=int, choices=[0, 1], default=1)
    p.set_defaults(fn=cmd_kp_blind_judge)
    p = sub.add_parser("session-mindmap"); p.add_argument("--id", required=True); p.add_argument("--minutes", type=float, required=True)
    p.add_argument("--type2-gaps", default="[]"); p.set_defaults(fn=cmd_session_mindmap)
    p = sub.add_parser("session-archive-summary"); p.add_argument("--id", required=True); p.add_argument("--day")
    p.set_defaults(fn=cmd_session_archive_summary)
    p = sub.add_parser("watch-drill"); p.add_argument("--drill-id", required=True); p.add_argument("--fault-kind", required=True)
    p.add_argument("--steady-state-hypothesis", required=True); p.add_argument("--announced", action="store_true")
    p.set_defaults(fn=cmd_watch_drill)
    p = sub.add_parser("weekly-dispatch"); p.add_argument("--week-id", required=True); p.add_argument("--session-slots", required=True)
    p.add_argument("--days-since-cold-test", type=int); p.add_argument("--days-since-full-essay", type=int)
    p.add_argument("--mastered-kp-count", type=int, required=True); p.add_argument("--oldest-practicing-kp-7d")
    p.set_defaults(fn=cmd_weekly_dispatch)
    p = sub.add_parser("weekly-midweek"); p.add_argument("--week-id", required=True)
    p.add_argument("--weekly-stuck-added", type=int, required=True); p.add_argument("--vocab-due-rising-weeks", type=int, required=True)
    p.set_defaults(fn=cmd_weekly_midweek)
    p = sub.add_parser("weekly-leg-check"); p.add_argument("--week-id", required=True); p.add_argument("--metrics", required=True)
    p.add_argument("--biweekly-due", action="store_true"); p.set_defaults(fn=cmd_weekly_leg_check)
    p = sub.add_parser("weekly-review"); p.add_argument("--review-id", required=True); p.add_argument("--adjustments", required=True)
    p.set_defaults(fn=cmd_weekly_review)
    p = sub.add_parser("weekly-exam-score"); p.add_argument("--exam-id", required=True); p.add_argument("--exam-name", required=True)
    p.add_argument("--scores", required=True); p.add_argument("--weak-question-types"); p.add_argument("--stage-transition")
    p.set_defaults(fn=cmd_weekly_exam_score)
    p = sub.add_parser("rules-propose"); p.add_argument("--proposal-id", required=True); p.add_argument("--target-flow", required=True)
    p.add_argument("--reason", required=True); p.add_argument("--cut-old-rule"); p.add_argument("--net-rule-delta", type=int, default=0)
    p.add_argument("--session-style-only", action="store_true"); p.set_defaults(fn=cmd_rules_propose)
    p = sub.add_parser("rules-review"); p.add_argument("--proposal-id", required=True)
    p.add_argument("--syllabus-in-scope", type=int, choices=[0, 1], default=1)
    p.add_argument("--conflict-check", default="pass"); p.add_argument("--single-source-ok", type=int, choices=[0, 1], default=1)
    p.add_argument("--notes"); p.set_defaults(fn=cmd_rules_review)
    p = sub.add_parser("rules-compile"); p.add_argument("--proposal-id", required=True)
    p.add_argument("--current-rule-count", type=int, required=True); p.add_argument("--proposed-new-stations", type=int, default=0)
    p.add_argument("--graduated-intake-id"); p.set_defaults(fn=cmd_rules_compile)
    p = sub.add_parser("rules-decide"); p.add_argument("--proposal-id", required=True)
    g = p.add_mutually_exclusive_group(required=True); g.add_argument("--approve", action="store_true"); g.add_argument("--reject", action="store_true")
    p.add_argument("--ben-note", required=True); p.add_argument("--target-flow"); p.add_argument("--target-station", default="L1")
    p.add_argument("--section-hash"); p.add_argument("--due-at"); p.set_defaults(fn=cmd_rules_decide)
    p = sub.add_parser("rules-verify"); p.add_argument("--proposal-id", required=True); p.add_argument("--handoff-id", required=True)
    p.add_argument("--first-evidence-event-id", required=True); p.set_defaults(fn=cmd_rules_verify)
    p = sub.add_parser("rules-regression-check"); p.add_argument("--proposal-id", required=True)
    p.add_argument("--consecutive-failures", type=int, required=True); p.set_defaults(fn=cmd_rules_regression_check)
    p = sub.add_parser("materials-register"); p.add_argument("--material-id", required=True); p.add_argument("--file", required=True)
    p.add_argument("--subject", required=True, choices=["math", "english", "computer", "chinese"])
    p.add_argument("--source", default="ben_upload"); p.set_defaults(fn=cmd_materials_register)
    p = sub.add_parser("materials-review"); p.add_argument("--material-id", required=True)
    p.add_argument("--syllabus-checked", type=int, choices=[0, 1], default=1)
    p.add_argument("--complete", type=int, choices=[0, 1], default=1)
    p.add_argument("--role", required=True, choices=["active_binding", "stage_gated", "archive_source", "deprecated"])
    p.add_argument("--missing-pages-note"); p.add_argument("--index-ref"); p.set_defaults(fn=cmd_materials_review)
    p = sub.add_parser("materials-bind-triggers"); p.add_argument("--material-id", required=True); p.add_argument("--triggers", required=True)
    p.set_defaults(fn=cmd_materials_bind_triggers)
    p = sub.add_parser("materials-route"); p.add_argument("--session-id", required=True); p.add_argument("--kp-ids")
    p.add_argument("--slot"); p.add_argument("--session-type"); p.add_argument("--stage-active"); p.set_defaults(fn=cmd_materials_route)
    p = sub.add_parser("materials-use"); p.add_argument("--material-id", required=True); p.add_argument("--session-id", required=True)
    p.add_argument("--kp-id"); p.add_argument("--section"); p.add_argument("--episode-id"); p.set_defaults(fn=cmd_materials_use)
    p = sub.add_parser("materials-audit-dormant"); p.add_argument("--dormant-days", type=int, default=14)
    p.set_defaults(fn=cmd_materials_audit_dormant)
    p = sub.add_parser("materials-dispose"); p.add_argument("--material-id", required=True)
    p.add_argument("--choice", required=True, choices=["rebind", "reclassify", "deprecate"]); p.add_argument("--new-role")
    p.set_defaults(fn=cmd_materials_dispose)
    p = sub.add_parser("materials-index"); p.set_defaults(fn=cmd_materials_index)
    p = sub.add_parser("intake-register"); p.add_argument("--item-id", required=True); p.add_argument("--name", required=True)
    p.add_argument("--category", required=True, choices=["提分", "约束", "运维"])
    p.add_argument("--syllabus-relevant", type=int, choices=[0, 1], default=1)
    p.add_argument("--duty-checklist", required=True); p.add_argument("--pilot-deadline-days", type=int, default=14)
    p.add_argument("--redirect-to"); p.set_defaults(fn=cmd_intake_register)
    p = sub.add_parser("intake-pilot"); p.add_argument("--item-id", required=True); p.add_argument("--output-summary", required=True)
    p.add_argument("--evidence-ref", required=True); p.add_argument("--no-advance", action="store_true")
    p.set_defaults(fn=cmd_intake_pilot)
    p = sub.add_parser("intake-pause"); p.add_argument("--item-id", required=True); p.add_argument("--reason", required=True)
    p.set_defaults(fn=cmd_intake_pause)
    p = sub.add_parser("intake-review"); p.add_argument("--item-id", required=True)
    p.add_argument("--measured-outputs", type=int, required=True); p.add_argument("--maintenance-cost-note", required=True)
    p.add_argument("--recommendation", required=True, choices=["graduate", "extend", "retire"]); p.set_defaults(fn=cmd_intake_review)
    p = sub.add_parser("intake-decide"); p.add_argument("--item-id", required=True)
    p.add_argument("--decision", required=True, choices=["graduate", "retire"]); p.add_argument("--ben-note", required=True)
    p.add_argument("--residual-entries-cleaned", action="store_true"); p.set_defaults(fn=cmd_intake_decide)
    p = sub.add_parser("syschange-open"); p.add_argument("--change-id", required=True); p.add_argument("--title", required=True)
    p.add_argument("--target-code-dir"); p.add_argument("--rule-text-only", action="store_true"); p.set_defaults(fn=cmd_syschange_open)
    p = sub.add_parser("syschange-build"); p.add_argument("--change-id", required=True)
    p.add_argument("--poka-yoke-reviews", required=True); p.add_argument("--upcaster-version-safe", type=int, choices=[0, 1], default=1)
    p.add_argument("--component-registry-path"); p.set_defaults(fn=cmd_syschange_build)
    p = sub.add_parser("syschange-verify"); p.add_argument("--change-id", required=True)
    p.add_argument("--credential-tests-passed", type=int, choices=[0, 1], default=1)
    p.add_argument("--threshold-checks", default="[]"); p.set_defaults(fn=cmd_syschange_verify)
    p = sub.add_parser("syschange-reconcile"); p.add_argument("--change-id", required=True)
    p.add_argument("--reconcile-passed", type=int, choices=[0, 1], default=1)
    p.add_argument("--current-rule-count", type=int, required=True); p.add_argument("--code-dir", required=True)
    p.set_defaults(fn=cmd_syschange_reconcile)
    p = sub.add_parser("syschange-capability"); p.add_argument("--capability-id", required=True)
    p.add_argument("--outcome", required=True, choices=["succeeded", "skipped_with_reason"]); p.add_argument("--reason")
    p.set_defaults(fn=cmd_syschange_capability)
    p = sub.add_parser("syschange-launch"); p.add_argument("--change-id", required=True); p.add_argument("--git-sha", required=True)
    p.add_argument("--remote-ahead-commits", type=int, default=0); p.add_argument("--major-cutover", action="store_true")
    p.add_argument("--cutover-date"); p.add_argument("--backup-verified-sha", required=True); p.set_defaults(fn=cmd_syschange_launch)
    p = sub.add_parser("syschange-first-run"); p.add_argument("--change-id", required=True)
    p.add_argument("--observed-event-id", required=True); p.set_defaults(fn=cmd_syschange_first_run)
    p = sub.add_parser("syschange-rollback"); p.add_argument("--change-id", required=True)
    p.add_argument("--rollback-git-sha", required=True); p.add_argument("--reason", required=True)
    p.set_defaults(fn=cmd_syschange_rollback)
    p = sub.add_parser("sync-run"); p.add_argument("--run-id"); p.add_argument("--daily-todo-file"); p.add_argument("--weekly-quota-file")
    p.set_defaults(fn=cmd_sync_run)
    p = sub.add_parser("stuck-open"); p.add_argument("--stuck-id", required=True)
    p.add_argument("--subject", required=True, choices=["math", "english", "computer", "chinese"])
    p.add_argument("--title", required=True); p.add_argument("--kp-id"); p.add_argument("--detail"); p.set_defaults(fn=cmd_stuck_open)
    p = sub.add_parser("stuck-show"); p.add_argument("--stuck-id", required=True); p.set_defaults(fn=cmd_stuck_show)
    p = sub.add_parser("stuck-list"); p.set_defaults(fn=cmd_stuck_list)
    p = sub.add_parser("stuck-triage"); p.add_argument("--stuck-id", required=True)
    p.add_argument("--aging-action", choices=["split", "downgrade"]); p.set_defaults(fn=cmd_stuck_triage)
    p = sub.add_parser("stuck-deep-dive"); p.add_argument("--stuck-id", required=True)
    p.add_argument("--variant-right", type=int, choices=[0, 1], required=True)
    p.add_argument("--variant-hint-level", type=int, required=True); p.add_argument("--variant-verdict", required=True)
    p.add_argument("--retell-note", required=True); p.add_argument("--recheck-at", required=True)
    p.add_argument("--half-done", action="store_true"); p.set_defaults(fn=cmd_stuck_deep_dive)
    p = sub.add_parser("stuck-recheck-due"); p.add_argument("--stuck-id", required=True); p.set_defaults(fn=cmd_stuck_recheck_due)
    p = sub.add_parser("stuck-recheck"); p.add_argument("--stuck-id", required=True); p.add_argument("--rating", type=int, required=True)
    p.add_argument("--no-kp-override-reason"); p.set_defaults(fn=cmd_stuck_recheck)
    p = sub.add_parser("backup-verify"); p.set_defaults(fn=cmd_backup_verify)
    p = sub.add_parser("backup-record-push"); p.add_argument("--backup-id", required=True)
    p.add_argument("--release", required=True); p.add_argument("--release-url", required=True)
    p.add_argument("--sha256", required=True); p.add_argument("--size", type=int, required=True)
    p.add_argument("--parts", type=int, required=True); p.add_argument("--ts")
    p.set_defaults(fn=cmd_backup_record_push)
    p = sub.add_parser("backup-offline-pack"); p.add_argument("--out", required=True); p.set_defaults(fn=cmd_backup_offline_pack)
    p = sub.add_parser("outbox-drain"); p.set_defaults(fn=cmd_outbox_drain)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except Exception as e:
        return fail(f"{type(e).__name__}: {e}")


if __name__ == "__main__":
    sys.exit(main())
