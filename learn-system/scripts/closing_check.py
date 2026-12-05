#!/usr/bin/env python3
"""收尾对账脚本（2026-12-01 定稿第一批，P4.2）：只读核对账面证据，
回答一个问题——「今天该落的账，都落了吗？」

设计口径（Claude 咨询定稿）：
- 只读两个账本（learning.db / vocab.db）查证据，不调用被查的命令，防循环依赖。
- 缺项分两种：「适用且缺」= 阻塞（退出码 1）；「脚本判错/源不可用」走 owe 逃生口。
- owe：记在 data/owe.json，每条带原因码，48 小时到期，同时最多 2 条活 owe
  （跨天累计：未到期的都算，昨天未到期的也占额度；缺项覆盖匹配时只认当日 owe）；
  到期未清的缺项重新阻塞。故障（源真不可用）单列横幅，不占 owe 上限。
- 最终逃生口只有 Ben 本人一句「今天先学，账记着」（reason=ben_deferred），原话记进 note。
- 脚本自身异常必须非零退出（main 里兜底），不许静默装正常。
- 对账后顺手刷新仪表盘导出（2026-12-01 降单路）：只跑 dashboard_export.py
  刷新 dashboard.json，复习空间同步只走 dashboard-sync 定时路；导出失败退出码 2。
  对账本仍只读（导出本身也只读账本）。
- 块清单检查（2026-12-01 晚加）：今天新教的 KP（首次 attempt 在今天）必须有
  当天块清单覆盖且勾全（或有顺延声明），清单由 scripts/block_checklist.py
  拉、存 data/block_checklists/，解析复用该脚本的 parse_checklist。清单两个
  来源同为正式覆盖：真题台账拉取，以及台账零行 KP 按知识点本身建单
  （2026-12-03 晚 Ben 拍板断死循环，规则原文在 block_checklist.py 文件头）。
- 判定门检查（2026-12-02 晚加，治抢跑）：今天每条 attempt 必须配一条
  verdict_gate.py 的当场判定记录，少一条报 verdict_gap（见 run_checks 第 6 类）。
- 疑似重复检查（2026-12-03 晚加）：同日内容指纹全同的记录标 [疑似重复]
  只警告不删（第 7 类）；周定额一致性核对（同晚加）：生成段与
  data/weekly_quota.json 真源比对，不一致报 weekly_quota_mismatch（第 8 类）。
- 五格计时检查（2026-12-04 晚加）：记录周（2026-12-07 起）当晚有学习活动
  却缺五格实测计时（grid_timings 表），报 grid_timing_gap（第 9 类），
  缺格只标缺数、不许补编——排课闸定标的数据完整性靠这一门。

用法:
  closing_check.py [YYYY-MM-DD]        对账（默认今天，Asia/Shanghai）
  closing_check.py owe <check> <reason> [note]   给某项缺项记一条 owe
原因码: checker_bug / source_unavailable / ben_deferred / session_not_held
"""
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")
OWE_PATH = BASE / "data" / "owe.json"
OWE_TTL_HOURS = 48
OWE_MAX_ACTIVE = 2
REASONS = ("checker_bug", "source_unavailable", "ben_deferred", "session_not_held")


def now_local() -> datetime:
    return datetime.now(TZ)


def load_owes() -> list:
    if not OWE_PATH.exists():
        return []
    try:
        data = json.loads(OWE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"[失败] owe.json 损坏，无法解析: {e}", file=sys.stderr)
        sys.exit(2)


def save_owes(owes: list):
    OWE_PATH.write_text(json.dumps(owes, ensure_ascii=False, indent=1), encoding="utf-8")
    back = json.loads(OWE_PATH.read_text(encoding="utf-8"))
    if back != owes:
        print("[失败] owe.json 写入回读不一致", file=sys.stderr)
        sys.exit(2)


def active_owes(owes: list, day: str, now: datetime) -> list:
    """当日未到期 owe：只用于缺项覆盖匹配（一条 owe 只覆盖当日同名缺项）。"""
    out = []
    for o in owes:
        if o.get("day") != day:
            continue
        try:
            exp = datetime.fromisoformat(o["expires_at"])
        except Exception:
            continue
        if exp > now:
            out.append(o)
    return out


def live_owes_all(owes: list, now: datetime) -> list:
    """全部未到期 owe（不限当日）：只用于上限计数。
    旧版上限只数当日 owe，昨天未到期的 owe 不计数，跨天叠加可超过
    「同时最多 2 条活 owe」的文档口径（2026-12-03 盲检 B8 修）。"""
    out = []
    for o in owes:
        try:
            exp = datetime.fromisoformat(o["expires_at"])
        except Exception:
            continue
        if exp > now:
            out.append(o)
    return out


def run_checks(day: str):
    """返回 (缺项列表, 故障列表)。缺项: [{check, detail}]；故障: [str]。"""
    gaps, faults = [], []
    ldb = BASE / "data" / "learning.db"
    vdb = BASE / "data" / "vocab.db"
    if not ldb.exists():
        faults.append(f"learning.db 不存在: {ldb}")
        return gaps, faults
    con = sqlite3.connect(f"file:{ldb}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    # 1) review 流水缺项：今天有 KP 被复验（reviews.last_reviewed_at 是今天）
    #    却没有当天的 review_events 流水——2026-11-28 起十天零落账就是这个形状
    tables = {r["name"] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    reviewed = con.execute(
        "SELECT kp_id FROM reviews WHERE substr(last_reviewed_at, 1, 10) = ?", (day,)).fetchall()
    if reviewed:
        if "review_events" not in tables:
            gaps.append({"check": "review_events_gap",
                         "detail": f"{len(reviewed)} 个 KP 今天有复验，但 review_events 表不存在（流水零落账）"})
        else:
            missing = []
            for r in reviewed:
                n = con.execute(
                    "SELECT COUNT(*) AS n FROM review_events WHERE kp_id = ? AND substr(created_at, 1, 10) = ?",
                    (r["kp_id"], day)).fetchone()["n"]
                if n == 0:
                    missing.append(r["kp_id"])
            if missing:
                gaps.append({"check": "review_events_gap",
                             "detail": f"{len(missing)} 个 KP 今天有复验却无 review_events 流水: {missing[:5]}"})

    # 2) 有会话无指标：今天记了 session 却一条 metric 都没有（收尾记账欠账）
    n_sessions = con.execute(
        "SELECT COUNT(*) AS n FROM sessions WHERE substr(created_at, 1, 10) = ?", (day,)).fetchone()["n"]
    n_metrics = con.execute(
        "SELECT COUNT(*) AS n FROM metrics WHERE day = ?", (day,)).fetchone()["n"]
    if n_sessions > 0 and n_metrics == 0:
        gaps.append({"check": "session_no_metric",
                     "detail": f"今天有 {n_sessions} 条 session，但 metrics 今天 0 条（收尾指标未记）"})

    # 3) 复验逾期：rechecking 且 recheck_at 已过（含今天之前），仍挂在池里
    overdue = con.execute(
        "SELECT id, title, recheck_at FROM stuck_points WHERE status = 'rechecking' AND recheck_at < ?",
        (day,)).fetchall()
    if overdue:
        gaps.append({"check": "recheck_overdue",
                     "detail": f"{len(overdue)} 条卡点复验逾期未处理: "
                               + "；".join(f"{r['title']}（{r['recheck_at']}）" for r in overdue[:3])})

    # 5) 块清单（2026-12-01 Ben 定，治「教不全/忘拉单子」）：今天首次出现 attempt 的 KP
    #    视为今天新教，必须有当天块清单覆盖；当天清单有未勾项且无顺延声明，
    #    同样报缺项。解析逻辑复用 block_checklist.parse_checklist。覆盖认两种来源：
    #    台账拉取的清单与台账零行 KP 按知识点本身建的清单（来源行标明
    #    「无真题台账行，清单来自大纲与课堂内容」）同为正式覆盖——零行 KP 不再
    #    永远报缺项、只能拿 owe 顶（2026-12-03 晚 Ben 拍板，盲检 B3 落地）。
    # 无 KP 的 attempt（kp_id 为 NULL，练习题未挂 KP）不进块清单门：它的 first_day
    # 会聚成一个 NULL 组，required 里混进 None 后 sorted() 直接 TypeError 崩
    # （2026-12-03 盲检在副本上复现：当日首条无 KP attempt 即崩，退出码 2）。
    first_days = con.execute(
        "SELECT kp_id, MIN(substr(created_at, 1, 10)) AS first_day FROM attempts "
        "WHERE kp_id IS NOT NULL GROUP BY kp_id").fetchall()
    required_ids = [r["kp_id"] for r in first_days if r["first_day"] == day]
    if required_ids:
        titles = {r["kp_id"]: r["title"] for r in
                  con.execute("SELECT kp_id, title FROM knowledge_points").fetchall()}
        required = {titles.get(k, k) for k in required_ids}
        covered, unchecked_files = set(), []
        cl_dir = BASE / "data" / "block_checklists"
        if cl_dir.exists():
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "block_checklist", BASE / "scripts" / "block_checklist.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            for f in sorted(cl_dir.glob("*.md")):
                fdate, fkps, unchecked, has_defer, _src = mod.parse_checklist(f)
                if fdate != day:
                    continue
                covered.update(fkps)
                if unchecked > 0 and not has_defer:
                    unchecked_files.append(f"{f.name}（未勾 {unchecked} 项）")
        missing = sorted(required - covered)
        if missing:
            gaps.append({"check": "block_checklist_missing",
                         "detail": "今天新教 KP 无当天块清单覆盖: " + "、".join(missing[:5])})
        if unchecked_files:
            gaps.append({"check": "block_checklist_unchecked",
                         "detail": "块清单未勾全且无顺延声明: " + "；".join(unchecked_files[:3])})

    # 6) 判定门（2026-12-02 晚 Ben 定，治「抢跑」：答完没给判定就出下一题）：
    #    今天每条 attempt 必须配一条当场判定记录（verdict_gate.py hit 落盘到
    #    data/verdict_log/<日期>.jsonl）。attempt 有、判定记录少 = 有作答没当场判。
    n_attempts = con.execute(
        "SELECT COUNT(*) AS n FROM attempts WHERE substr(created_at, 1, 10) = ?", (day,)).fetchone()["n"]
    if n_attempts > 0:
        vfile = BASE / "data" / "verdict_log" / f"{day}.jsonl"
        n_verdicts = 0
        if vfile.exists():
            for line in vfile.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    json.loads(line)
                    n_verdicts += 1
                except json.JSONDecodeError:
                    faults.append(f"判定记录 {vfile.name} 有坏行: {line[:80]}")
        if n_verdicts < n_attempts:
            gaps.append({"check": "verdict_gap",
                         "detail": f"今天 {n_attempts} 条 attempt 落账，只有 {n_verdicts} 条当场判定记录"
                                   f"（判定门）——有作答没当场判就往下走了"})

    # 7) 疑似重复（2026-12-03 Ben 拍板，盲检待裁「写账防重复」落地）：
    #    无编号写入已改系统自动编号（learn.py gen_auto_id，时间戳＋递增序），
    #    编号不再撞车；内容指纹只作警告——同一天出现「类型＋关键内容」全同的
    #    两条以上，在这里标 [疑似重复] 供人确认，不许拦截写入、不许自动删。
    #    learn 事件没有结构化「时长」字段（时长只写在 session summary 文本里，
    #    随 summary 一并进指纹），指纹定义：
    #    attempt=(kp_id, question, answer, result)、mistake=(kp_id, category,
    #    cause, correction)、session=(subject, summary)、metric=(name, value)。
    dup_found = []
    dup_queries = [
        ("attempt", "SELECT kp_id, question, COUNT(*) AS n FROM attempts "
                     "WHERE substr(created_at, 1, 10) = ? GROUP BY kp_id, question, answer, result "
                     "HAVING n >= 2"),
        ("mistake", "SELECT kp_id, category, COUNT(*) AS n FROM mistakes "
                    "WHERE substr(created_at, 1, 10) = ? GROUP BY kp_id, category, cause, correction "
                    "HAVING n >= 2"),
        ("session", "SELECT subject, summary, COUNT(*) AS n FROM sessions "
                    "WHERE substr(created_at, 1, 10) = ? GROUP BY subject, summary "
                    "HAVING n >= 2"),
        ("metric", "SELECT name, value, COUNT(*) AS n FROM metrics "
                   "WHERE day = ? GROUP BY name, value HAVING n >= 2"),
    ]
    for label, q in dup_queries:
        for r in con.execute(q, (day,)).fetchall():
            keys = [str(r[k]) for k in r.keys() if k != "n"]
            dup_found.append(f"{label}「{' / '.join(keys)}」×{r['n']}")
    if dup_found:
        gaps.append({"check": "suspected_duplicate",
                     "detail": "[疑似重复] 今天有内容全同的记录（只警告、不自动删，人工确认）："
                               + "；".join(dup_found[:5])})

    # 9) 五格计时齐全（2026-12-04 Ben 批准排课闸四步处理，记录周自 2026-12-07 起）：
    #    排课闸定标靠每晚五格实测计时（learn.py grid_timing 事件 → grid_timings 表）。
    #    记录周起，当天有学习活动（session 或 attempt 落账）却缺格计时——一条没有、
    #    或五格（grid1..grid5）没记齐——报 grid_timing_gap：缺格只标缺数，
    #    不许收尾凭记忆补编（补编的数会污染 12-14 定标）。2026-12-07 之前不查。
    if day >= "2026-12-07" and (n_sessions > 0 or n_attempts > 0):
        if "grid_timings" not in tables:
            gaps.append({"check": "grid_timing_gap",
                         "detail": "今天有学习活动，但 grid_timings 表不存在（计时通道未建/从未落账）"})
        else:
            timed = {r["grid"] for r in con.execute(
                "SELECT DISTINCT grid FROM grid_timings WHERE day = ?", (day,))}
            grid_names = {"grid1": "格1卡点拆解", "grid2": "格2轮换槽", "grid3": "格3混题",
                          "grid4": "格4计算机", "grid5": "格5补单词账"}
            missing = [g for g in grid_names if g not in timed]
            if missing:
                gaps.append({"check": "grid_timing_gap",
                             "detail": f"五格计时缺 {len(missing)} 格: "
                                       + "、".join(grid_names[g] for g in missing)
                                       + "（只标缺数、不许补编；该格今晚确实没开，走 owe 说明）"})
    con.close()

    # 4) 单词：今天抽了新词名单，却整天一条评分流水都没有（场没开或评分丢了）
    if vdb.exists():
        vcon = sqlite3.connect(f"file:{vdb}?mode=ro", uri=True)
        vtables = {r[0] for r in vcon.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "today_picks" in vtables and "review_log" in vtables:
            n_picks = vcon.execute(
                "SELECT COUNT(*) FROM today_picks WHERE date = ?", (day,)).fetchone()[0]
            day_start_ms = int(datetime.fromisoformat(day).replace(tzinfo=TZ).timestamp() * 1000)
            n_grades = vcon.execute(
                "SELECT COUNT(*) FROM review_log WHERE review_time >= ? AND review_time < ?",
                (day_start_ms, day_start_ms + 86400000)).fetchone()[0]
            if n_picks > 0 and n_grades == 0:
                gaps.append({"check": "vocab_picks_ungraded",
                             "detail": f"今天抽了 {n_picks} 个新词名单，但 review_log 今天 0 条评分"})
        vcon.close()
    else:
        faults.append(f"vocab.db 不存在: {vdb}")

    # 8) 周定额一致性（2026-12-03 Ben 拍板，盲检待裁 R3 最小版落地）：
    #    data/weekly_quota.json 是周定额唯一真源，协议第二节、相关任务书、
    #    Notion 待同步文本里的生成段必须与它一致；不一致标缺项，跑
    #    scripts/quota_sync.py 重新生成。真源文件不存在时跳过（老副本无此件）。
    quota_json = BASE / "data" / "weekly_quota.json"
    if quota_json.exists():
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "quota_sync", BASE / "scripts" / "quota_sync.py")
            qmod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(qmod)
            mism = qmod.collect_mismatches()
            if mism:
                gaps.append({"check": "weekly_quota_mismatch",
                             "detail": "周定额与真源 weekly_quota.json 不一致: "
                                       + "；".join(mism[:4])
                                       + "（跑 scripts/quota_sync.py 重新生成）"})
        except Exception as e:
            faults.append(f"周定额一致性核对自身失败: {type(e).__name__}: {e}")
    return gaps, faults


def refresh_dashboard_export() -> bool:
    """收尾顺手刷新仪表盘导出（2026-12-01 降单路，定稿第一批第 4 件）。

    复习空间只走 dashboard-sync 定时路同步，收尾不再手动 syncDashboard；
    这里只跑同一条导出命令把 data/dashboard.json 刷到最新，定时路下轮带走。
    导出失败必须出声：打印失败行并返回 False，调用方按故障计。
    """
    import subprocess
    r = subprocess.run([sys.executable, str(BASE / "scripts/dashboard_export.py")],
                       capture_output=True, text=True, timeout=300)
    if r.returncode == 0:
        print("[导出刷新] dashboard.json 已刷新，待定时同步带走")
        return True
    tail = (r.stderr or r.stdout or "").strip().splitlines()
    print(f"[故障] 仪表盘导出刷新失败（退出码 {r.returncode}）: {tail[-1] if tail else '无输出'}")
    return False


def cmd_check(day: str) -> int:
    now = now_local()
    gaps, faults = run_checks(day)
    owes = load_owes()
    live = active_owes(owes, day, now)
    for f in faults:
        print(f"[故障] {f}（源不可用，附探针证据如上；故障不占 owe 上限）")
    if not gaps:
        print(f"[对账] {day} 无缺项" + (f"；故障 {len(faults)} 条见上" if faults else ""))
        code = 0 if not faults else 1
    else:
        uncovered = []
        for g in gaps:
            owe = next((o for o in live if o.get("check") == g["check"]), None)
            if owe:
                print(f"[owe 覆盖] {g['check']}: {g['detail']}（原因 {owe['reason']}，到期 {owe['expires_at']}）")
            else:
                uncovered.append(g)
                print(f"[缺项] {g['check']}: {g['detail']}")
        if len(live_owes_all(owes, now)) > OWE_MAX_ACTIVE:
            print(f"[失败] 活 owe 有 {len(live_owes_all(owes, now))} 条，超过上限 {OWE_MAX_ACTIVE} 条", file=sys.stderr)
            code = 1
        elif uncovered:
            print(f"[对账] {day} 有 {len(uncovered)} 项未覆盖缺项，收尾不放行；"
                  f"处理：补账，或 closing_check.py owe <check> <原因码> [备注] 记 owe", file=sys.stderr)
            code = 1
        else:
            print(f"[对账] {day} 缺项均有 owe 覆盖，放行")
            code = 0
    if not refresh_dashboard_export():
        return 2
    return code


def cmd_owe(check: str, reason: str, note: str) -> int:
    if reason not in REASONS:
        print(f"[失败] 原因码必须是 {'/'.join(REASONS)} 之一", file=sys.stderr)
        return 1
    now = now_local()
    day = now.date().isoformat()
    owes = load_owes()
    live_all = live_owes_all(owes, now)
    if len(live_all) >= OWE_MAX_ACTIVE and not any(o.get("check") == check for o in live_all):
        print(f"[失败] 活 owe 已达上限 {OWE_MAX_ACTIVE} 条，先清旧账再记新的", file=sys.stderr)
        return 1
    owes = [o for o in owes if not (o.get("day") == day and o.get("check") == check)]
    owes.append({
        "day": day, "check": check, "reason": reason, "note": note,
        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "expires_at": (now + timedelta(hours=OWE_TTL_HOURS)).isoformat(),
    })
    save_owes(owes)
    print(f"[ok] owe 已记: {day} {check}（{reason}，48 小时到期）")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "owe":
        if len(args) < 3:
            print("用法: closing_check.py owe <check> <原因码> [备注]", file=sys.stderr)
            return 1
        return cmd_owe(args[1], args[2], args[3] if len(args) > 3 else "")
    day = args[0] if args else now_local().date().isoformat()
    try:
        datetime.fromisoformat(day)
    except ValueError:
        print(f"[失败] 日期格式不对: {day}", file=sys.stderr)
        return 1
    return cmd_check(day)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        # 脚本自身异常必须出声：非零退出，不许静默装正常
        print(f"[失败] closing_check 自身异常: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
