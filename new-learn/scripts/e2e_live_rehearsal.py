#!/usr/bin/env python3
"""End-to-End Live-Data Sandbox Rehearsal & Migration-Fidelity Projection Parity Report.

Scope & Honesty Note (2026-12-09 fix-2026-12 Batch 0):
- This script does NOT invoke legacy `vocab.py` / `learn.py` / `opening_brief.py` subprocesses.
  Its Section 1 comparison executes the SAME SQL/Python snapshot helpers against the read-only
  legacy DB tables vs. the migrated `projections.db` tables — proving **migration data fidelity
  and projection-query parity**, NOT black-box behavioral equivalence against legacy scripts
  (true subprocess differential verification belongs to the dedicated `diff_legacy_vs_new.py`).
- Steps performed (100% sandbox, strictly read-only on inputs):
  1. Opens supplied live DB copies (`--learning-db`, `--vocab-db`) strictly READ-ONLY (`?mode=ro`).
  2. Migrates them into an isolated sandbox `events.db` -> `projections.db` and runs 4-layer reconciliation.
  3. Runs identical snapshot queries against legacy tables vs. `projections.db` (due_fwd, due_rev,
     load_total, brake-valve cap, tier-1 rev_new pool, nails, due KPs + FSRS triage order, stuck pool).
  4. Runs a full sandbox evening session end-to-end (`L1 -> L2 -> L3 -> L4 -> L5 -> L6 -> Y1..Y5`,
     all external writes stubbed) on the migrated ledger.
  5. Writes `rehearsal_report.md` and `rehearsal_report.json` into `--out-dir` (outside git repo!).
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

from core.clock import TZ_SHANGHAI, today_ymd
from core.events import EventStore
from core.fsrs_adapter import retrievability
from core.projections import rebuild_all, verify_synthetic_isolation
from core.runtime import get_runtime
from flows.kp_flow import KPFlow
from flows.session_flow import SessionFlow, compute_file_sha256
from flows.sync_flow import SyncFlow
from flows.vocab_flow import VocabFlow, brake_valve_cap
from scripts.migrate_from_legacy import migrate
from scripts.reconcile_migration import _compute_nails, reconcile

KP_DUE_STATUSES = ("已讲解", "理解待验证", "练习中", "需复习", "已掌握")


def _ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def _compute_vocab_today_snapshot(con: sqlite3.Connection, words_tbl: str, picks_tbl: str, rlog_tbl: str, day: str, quota_base: int) -> dict:
    saved_new = {r[0] for r in con.execute(f'SELECT word FROM "{picks_tbl}" WHERE date=? AND kind=\'new\'', (day,))}
    saved_rev = {r[0] for r in con.execute(f'SELECT word FROM "{picks_tbl}" WHERE date=? AND kind=\'rev_new\'', (day,))}

    due_fwd = sorted(
        r[0] for r in con.execute(f'SELECT word FROM "{words_tbl}" WHERE introduced=1 AND due<=?', (day,))
        if r[0] not in saved_new
    )
    due_rev = sorted(
        r[0] for r in con.execute(f'SELECT word FROM "{words_tbl}" WHERE rev_introduced=1 AND rev_due<=?', (day,))
        if r[0] not in saved_rev
    )
    load_total = len(due_fwd) + len(due_rev)
    eff_new_cap = brake_valve_cap(load_total, quota_base)
    rev_new_pool = sorted(
        r[0] for r in con.execute(f'SELECT word FROM "{words_tbl}" WHERE introduced=1 AND rev_introduced=0 AND tier=1')
        if r[0] not in saved_new
    )
    nails = sorted(
        f"{w}:{d}" for w, d in _compute_nails(
            con.execute(f'SELECT word, direction, review_rating FROM "{rlog_tbl}" ORDER BY id').fetchall()
        )
    )
    return {
        "due_fwd_count": len(due_fwd),
        "due_fwd_words": due_fwd,
        "due_rev_count": len(due_rev),
        "due_rev_words": due_rev,
        "load_total": load_total,
        "effective_new_cap": eff_new_cap,
        "rev_new_tier1_pool_count": len(rev_new_pool),
        "nails_count": len(nails),
        "nails_list": nails,
    }


def _compute_kp_due_snapshot(con: sqlite3.Connection, kp_tbl: str, rev_tbl: str, stuck_tbl: str, day: str, now: datetime) -> dict:
    placeholders = ",".join("?" for _ in KP_DUE_STATUSES)
    rows = con.execute(
        f'SELECT r.kp_id, r.next_due_at, r.fsrs_card, k.title, k.subject, k.status '
        f'FROM "{rev_tbl}" r JOIN "{kp_tbl}" k ON k.kp_id = r.kp_id '
        f'WHERE r.next_due_at <= ? AND k.status IN ({placeholders}) ORDER BY r.next_due_at ASC, r.kp_id ASC',
        (day, *KP_DUE_STATUSES),
    ).fetchall()

    def _triage_key(r: sqlite3.Row) -> tuple:
        fc = r["fsrs_card"] or ""
        if fc.strip():
            try:
                d = json.loads(fc)
                if d.get("stability") and d.get("last_review"):
                    return (0, retrievability(fc, now), r["next_due_at"], r["kp_id"])
            except Exception:
                pass
        return (1, 0.0, r["next_due_at"], r["kp_id"])

    sorted_due = sorted(rows, key=_triage_key)
    status_dist = dict(con.execute(f'SELECT status, COUNT(*) FROM "{kp_tbl}" GROUP BY status ORDER BY status').fetchall())
    stuck_unclosed = sorted(
        f"{r['id']}:{r['status']}:{r['recheck_at'] or ''}"
        for r in con.execute(f'SELECT id, status, recheck_at FROM "{stuck_tbl}" WHERE status IN (\'open\', \'rechecking\')')
    )
    return {
        "due_kp_count": len(sorted_due),
        "due_kp_ordered_ids": [r["kp_id"] for r in sorted_due],
        "status_distribution": status_dist,
        "unclosed_stuck": stuck_unclosed,
    }


def run_rehearsal(
    *,
    learning_db: Path,
    vocab_db: Path,
    out_dir: Path,
    exam_freq_csv: Path | None = None,
    day: str | None = None,
    daily_new_quota: int = 12,
) -> dict:
    os.environ["STUDY_ENV"] = "sandbox"
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx = get_runtime(out_dir / "sandbox_data")
    d = day or today_ymd()
    now = datetime.fromisoformat(f"{d}T20:30:00+08:00").astimezone(TZ_SHANGHAI)
    # 2026-12-11 单子修法：V2 谓词按“今天”验 pick 日期；彩排用固定场景日时，
    # 须把虚拟时钟拨到场景日，否则锁队 fan-out 的 V2→V3/V7/V6 会被拒。
    # 跑完在 return 前恢复环境变量（本函数单点返回）。
    _saved_clock = os.environ.get("STUDY_CLOCK")
    _saved_clock_file = os.environ.get("STUDY_CLOCK_FILE")
    _clock_file = out_dir / "clock.json"
    _clock_file.write_text(json.dumps({"now": f"{d}T20:00:00+08:00"}), encoding="utf-8")
    os.environ["STUDY_CLOCK"] = "mock"
    os.environ["STUDY_CLOCK_FILE"] = str(_clock_file)

    # Step 1: Migrate live DB copies into sandbox events.db + rebuild projections.db
    mig = migrate(
        learning_db=learning_db,
        vocab_db=vocab_db,
        events_db=ctx.events_db,
        projections_db=ctx.projections_db,
        exam_freq_csv=exam_freq_csv,
        watermark_path=out_dir / "rehearsal_watermark.json",
    )
    rec_ok, rec_errs, rec_rep = reconcile(
        learning_db=learning_db,
        vocab_db=vocab_db,
        events_db=ctx.events_db,
        projections_db=ctx.projections_db,
        exam_freq_csv=exam_freq_csv,
    )

    # Step 2: Same-day Legacy vs New side-by-side comparison BEFORE mutating sandbox session
    lcon = _ro(learning_db)
    vcon = _ro(vocab_db)
    pcon = _ro(ctx.projections_db)
    try:
        legacy_vocab = _compute_vocab_today_snapshot(vcon, "words", "today_picks", "review_log", d, daily_new_quota)
        new_vocab = _compute_vocab_today_snapshot(pcon, "proj_vocab", "proj_today_picks", "proj_vocab_log", d, daily_new_quota)

        legacy_kp = _compute_kp_due_snapshot(lcon, "knowledge_points", "reviews", "stuck_points", d, now)
        new_kp = _compute_kp_due_snapshot(pcon, "proj_kps", "proj_reviews", "proj_stuck", d, now)

        # Pick 1 real practiced KP & 1 real tier-1 word from live data for the E2E session run
        sample_kp_row = pcon.execute("SELECT kp_id, title FROM proj_kps WHERE status IN ('已讲解','练习中') ORDER BY kp_id LIMIT 1").fetchone()
        sample_word_row = pcon.execute("SELECT word FROM proj_vocab WHERE tier=1 AND introduced=1 ORDER BY word LIMIT 1").fetchone()
        sample_kp_id = sample_kp_row["kp_id"] if sample_kp_row else None
        sample_word = sample_word_row["word"] if sample_word_row else None
    finally:
        lcon.close()
        vcon.close()
        pcon.close()

    parity = {
        "vocab_due_fwd_exact_match": legacy_vocab["due_fwd_words"] == new_vocab["due_fwd_words"],
        "vocab_due_rev_exact_match": legacy_vocab["due_rev_words"] == new_vocab["due_rev_words"],
        "vocab_brake_valve_exact_match": legacy_vocab["effective_new_cap"] == new_vocab["effective_new_cap"],
        "vocab_rev_new_tier1_pool_exact_match": legacy_vocab["rev_new_tier1_pool_count"] == new_vocab["rev_new_tier1_pool_count"],
        "vocab_nails_exact_match": legacy_vocab["nails_list"] == new_vocab["nails_list"],
        "kp_due_order_exact_match": legacy_kp["due_kp_ordered_ids"] == new_kp["due_kp_ordered_ids"],
        "kp_status_dist_exact_match": legacy_kp["status_distribution"] == new_kp["status_distribution"],
        "stuck_unclosed_exact_match": legacy_kp["unclosed_stuck"] == new_kp["unclosed_stuck"],
    }

    # Step 3: Run full sandbox E2E evening session (L1 -> L2 -> L3 -> V2/V3/V4/V5 -> K4 -> L4 -> L5 -> L6 -> Y1..Y5)
    store = EventStore(ctx.events_db)
    vocab_flow = VocabFlow(store)
    kp_flow = KPFlow(store)
    session_flow = SessionFlow(store)
    sync_flow = SyncFlow(store, ctx)

    proto = out_dir / "rehearsal_protocol.md"
    proto.write_text("两条腿协议 · 沙箱全链演练凭证文件", encoding="utf-8")
    proto_sha = compute_file_sha256(proto)

    sid = f"rehearsal_evening_{d}"
    l1_res = session_flow.l1_open_session(
        session_id=sid,
        session_type="evening",
        protocol_file=proto,
        expected_protocol_sha256=proto_sha,
        opening_brief_generated=True,
        now=now,
    )
    session_flow.l2_mindmap_check(session_id=sid, minutes=10.0, now=now)
    v2_res = vocab_flow.v2_assemble_daily_queue(
        day=d,
        daily_new_quota=daily_new_quota,
        due_fwd_words=new_vocab["due_fwd_words"][:5],
        due_rev_words=new_vocab["due_rev_words"][:5],
        new_candidates=[],
        rev_new_candidates=[],
        nails_words=[x.split(":")[0] for x in new_vocab["nails_list"][:3]],
    )
    if sample_word:
        vocab_flow.v3_grade_forward(word=sample_word, rating=1, now=now)

    # Complete ALL same-day pending relearns & weak-word enriches inside sandbox before L5
    # so fresh mid-session live DB snapshots (e.g., Ben's ongoing evening session) rehearse cleanly
    # without relaxing L5's strict daily closing audit semantics!
    today_r1: set[str] = set()
    today_relearned: set[str] = set()
    today_weak: set[str] = set()
    word_he: dict[str, tuple[str, str]] = {}
    for ev in store.iter_events(include_synthetic=False, upcast=False):
        p = ev.payload
        if ev.event_type in ("vocab.word_upserted", "vocab.enriched"):
            word_he[p["word"]] = ((p.get("hook") or "").strip(), (p.get("example") or "").strip())
        if ev.ts[:10] != d:
            continue
        if ev.event_type == "vocab.graded":
            rt = int(p.get("review_rating") or 0)
            if rt == 1:
                today_r1.add(p["word"])
                today_weak.add(p["word"])
            elif rt == 2:
                today_weak.add(p["word"])
        elif ev.event_type == "vocab.relearn_completed":
            today_relearned.add(p["word"])

    sandbox_relearned: list[str] = []
    for w in sorted(today_r1 - today_relearned):
        vocab_flow.v4_complete_relearn(word=w, relearn_rating=3, now=now)
        sandbox_relearned.append(w)

    sandbox_enriched: list[str] = []
    for w in sorted(today_weak):
        h, ex = word_he.get(w, ("", ""))
        if not (h and ex):
            vocab_flow.v5_enrich_weak_word(
                word=w,
                hook=h or f"沙箱演练记忆钩子({w})",
                example=ex or f"During the sandbox rehearsal we carefully practiced {w} in context today.",
            )
            sandbox_enriched.append(w)
    if sample_kp_id:
        kp_flow.k4_log_attempt(
            kp_id=sample_kp_id,
            question="沙箱演练变式题",
            answer="正确推导",
            result="right",
            hint_level=0,
            verdict="独立解出，步步清晰",
            now=now,
        )
    session_flow.l3_record_units(
        session_id=sid,
        grid_entries=[
            {"grid": "grid1", "minutes": 20.0},
            {"grid": "grid2", "minutes": 20.0},
            {"grid": "grid5", "minutes": 15.0},
        ],
        now=now,
    )
    l4_res = session_flow.l4_prefill_and_log_closing(
        session_id=sid,
        subject="evening",
        summary=f"沙箱活数据端到端演练 {d}",
        metric_name="rehearsal_evening_done",
        metric_value=1.0,
        now=now,
    )
    l5_res = session_flow.l5_closing_audit(session_id=sid, day=d, now=now)
    l6_res = session_flow.l6_archive_summary(session_id=sid, day=d, now=now)

    # Rebuild projections & execute Y1..Y5 sandbox sync
    rebuild_all(ctx.events_db, ctx.projections_db)
    y1 = sync_flow.y1_build_snapshot(
        run_id=f"sync_{d}",
        weekly_quota_markdown="# 每周要做（沙箱演练）\n英语 30 题",
        daily_todo_markdown=f"# 每日待办（{d}）\n完成晚间场演练",
        now=now,
    )
    y2 = sync_flow.y2_chunk_and_sign(run_id=f"sync_{d}", snapshot=y1["snapshot"], notion_payload=y1["notion_payload"], now=now)
    sync_flow.y3_deliver(run_id=f"sync_{d}", parts=y2["parts"], notion_payload=y1["notion_payload"], notion_hashes=y2["notion_hashes"], now=now)
    y4 = sync_flow.y4_mechanical_verify(run_id=f"sync_{d}", expected_snapshot_sha256=y2["snapshot_sha256"], expected_notion_hashes=y2["notion_hashes"], now=now)
    sync_flow.y5_stamp_result(run_id=f"sync_{d}", status="ok", now=now)

    syn_v = verify_synthetic_isolation(ctx.events_db, ctx.projections_db)

    all_passed = rec_ok and all(parity.values()) and l5_res["passed"] and y4["verified"] and len(syn_v) == 0
    report = {
        "passed": all_passed,
        "rehearsal_day": d,
        "source_learning_db": str(learning_db.resolve()),
        "source_vocab_db": str(vocab_db.resolve()),
        "migration_events_inserted": mig["events_inserted"],
        "four_layer_reconcile_passed": rec_ok,
        "four_layer_reconcile_errors": rec_errs,
        "same_day_parity": parity,
        "legacy_vs_new_numbers": {
            "vocab_due_fwd": {"legacy": legacy_vocab["due_fwd_count"], "new": new_vocab["due_fwd_count"]},
            "vocab_due_rev": {"legacy": legacy_vocab["due_rev_count"], "new": new_vocab["due_rev_count"]},
            "vocab_load_total": {"legacy": legacy_vocab["load_total"], "new": new_vocab["load_total"]},
            "vocab_effective_new_cap": {"legacy": legacy_vocab["effective_new_cap"], "new": new_vocab["effective_new_cap"]},
            "vocab_rev_new_tier1_pool": {"legacy": legacy_vocab["rev_new_tier1_pool_count"], "new": new_vocab["rev_new_tier1_pool_count"]},
            "vocab_nails_count": {"legacy": legacy_vocab["nails_count"], "new": new_vocab["nails_count"]},
            "kp_due_count": {"legacy": legacy_kp["due_kp_count"], "new": new_kp["due_kp_count"]},
            "stuck_unclosed_count": {"legacy": len(legacy_kp["unclosed_stuck"]), "new": len(new_kp["unclosed_stuck"])},
        },
        "e2e_session": {
            "session_id": sid,
            "reread_stamp": l1_res["reread_stamp"],
            "sample_word_graded": sample_word,
            "sandbox_relearned_words": sandbox_relearned,
            "sandbox_enriched_words": sandbox_enriched,
            "sample_kp_attempted": sample_kp_id,
            "v2_queue_locked": {"due_fwd": len(v2_res["due_fwd"]), "pinned_nails": len(v2_res["pinned_nails"])},
            "l4_prefill_draft": l4_res["draft"],
            "l5_audit_passed": l5_res["passed"],
            "l6_summary_lines": l6_res["lines"],
            "sync_y4_verified": y4["verified"],
        },
        "synthetic_isolation_violations": syn_v,
    }

    (out_dir / "rehearsal_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        f"# 沙箱活数据迁移保真核对与端到端演练报告（{d}）",
        "",
        f"- **总结论**：`{'PASS' if all_passed else 'FAIL'}`",
        f"- **源库（只读副本）**：`{learning_db.name}` + `{vocab_db.name}`",
        f"- **迁移事件数**：{mig['events_inserted']} 条｜**四层对账**：`{'PASS' if rec_ok else 'FAIL'}`",
        "- **口径说明**：下表由同一查询函数分别读旧表与 `projections.db`，验证的是**搬运保真与投影同口径一致**（未调用老系统脚本子进程；真黑盒行为差分由 `diff_legacy_vs_new.py` 承担）。",
        "",
        "## 一、旧表 vs 新投影同口径逐项核对（搬运保真）",
        "",
        "| 核对项 | 旧表查询值 | 新投影查询值 | 逐项一致 |",
        "|---|---|---|---|",
    ]
    num_map = report["legacy_vs_new_numbers"]
    rows_md = [
        ("单词正向到期数 (due_fwd)", num_map["vocab_due_fwd"]["legacy"], num_map["vocab_due_fwd"]["new"], parity["vocab_due_fwd_exact_match"]),
        ("单词反向到期数 (due_rev)", num_map["vocab_due_rev"]["legacy"], num_map["vocab_due_rev"]["new"], parity["vocab_due_rev_exact_match"]),
        ("单词总到期负载 (load_total)", num_map["vocab_load_total"]["legacy"], num_map["vocab_load_total"]["new"], parity["vocab_due_fwd_exact_match"] and parity["vocab_due_rev_exact_match"]),
        ("刹车阀生效新词上限", num_map["vocab_effective_new_cap"]["legacy"], num_map["vocab_effective_new_cap"]["new"], parity["vocab_brake_valve_exact_match"]),
        ("反向新卡候选池 (仅 tier==1)", num_map["vocab_rev_new_tier1_pool"]["legacy"], num_map["vocab_rev_new_tier1_pool"]["new"], parity["vocab_rev_new_tier1_pool_exact_match"]),
        ("钉子户名单数 (nails)", num_map["vocab_nails_count"]["legacy"], num_map["vocab_nails_count"]["new"], parity["vocab_nails_exact_match"]),
        ("KP 到期队列数＋FSRS分诊序", num_map["kp_due_count"]["legacy"], num_map["kp_due_count"]["new"], parity["kp_due_order_exact_match"]),
        ("KP 各状态分布", len(legacy_kp["status_distribution"]), len(new_kp["status_distribution"]), parity["kp_status_dist_exact_match"]),
        ("未关闭卡点池 (open/rechecking)", num_map["stuck_unclosed_count"]["legacy"], num_map["stuck_unclosed_count"]["new"], parity["stuck_unclosed_exact_match"]),
    ]
    for label, lv, nv, ok in rows_md:
        md_lines.append(f"| {label} | {lv} | {nv} | {'PASS' if ok else 'FAIL'} |")

    md_lines += [
        "",
        "## 二、端到端晚间场真跑（L1 → L6 → Y1–Y5 全沙箱打桩）",
        "",
        f"- **L1 盘哈希签收**：`{l1_res['reread_stamp']}`",
        f"- **词流演练（V2/V3/V4/V5）**：样例词 `{sample_word}` 评 1；沙箱收尾前补齐当日全部待回炉词 {len(sandbox_relearned)} 个（`{sandbox_relearned}`）与缺钩子/例句弱词 {len(sandbox_enriched)} 个（`{sandbox_enriched}`）",
        f"- **KP 流演练（K4）**：真实 KP `{sample_kp_id}` 过判定门（非空 verdict）并喂入 KP FSRS",
        f"- **L4 预填草稿（仅数字痕迹）**：`{json.dumps(l4_res['draft'], ensure_ascii=False)}`",
        f"- **L5 收尾对账**：`passed={l5_res['passed']}`（零盲区拦截全部绿灯）",
        f"- **Y1–Y5 同步桩验真**：`verified={y4['verified']}`（仪表盘 0 diff + Notion 双页哈希一致）",
        f"- **19 张业务投影表探针隔离**：`violations={len(syn_v)}`",
        "",
    ]
    (out_dir / "rehearsal_report.md").write_text("\n".join(md_lines), encoding="utf-8")
    if _saved_clock is None:
        os.environ.pop("STUDY_CLOCK", None)
    else:
        os.environ["STUDY_CLOCK"] = _saved_clock
    if _saved_clock_file is None:
        os.environ.pop("STUDY_CLOCK_FILE", None)
    else:
        os.environ["STUDY_CLOCK_FILE"] = _saved_clock_file
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sandbox E2E live-data rehearsal & migration-fidelity projection parity report (does not invoke legacy scripts)"
    )
    parser.add_argument("--learning-db", type=Path, required=True)
    parser.add_argument("--vocab-db", type=Path, required=True)
    parser.add_argument("--exam-freq-csv", type=Path, default=None)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--day", type=str, default=None, help="YYYY-MM-DD (defaults to Asia/Shanghai today)")
    parser.add_argument("--daily-new-quota", type=int, default=12)
    args = parser.parse_args(argv)

    rep = run_rehearsal(
        learning_db=args.learning_db,
        vocab_db=args.vocab_db,
        out_dir=args.out_dir,
        exam_freq_csv=args.exam_freq_csv,
        day=args.day,
        daily_new_quota=args.daily_new_quota,
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
