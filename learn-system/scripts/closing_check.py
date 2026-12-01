#!/usr/bin/env python3
"""收尾对账脚本（2026-12-01 定稿第一批，P4.2）：只读核对账面证据，
回答一个问题——「今天该落的账，都落了吗？」

设计口径（Claude 咨询定稿）：
- 只读两个账本（learning.db / vocab.db）查证据，不调用被查的命令，防循环依赖。
- 缺项分两种：「适用且缺」= 阻塞（退出码 1）；「脚本判错/源不可用」走 owe 逃生口。
- owe：记在 data/owe.json，每条带原因码，48 小时到期，同时最多 2 条活 owe；
  到期未清的缺项重新阻塞。故障（源真不可用）单列横幅，不占 owe 上限。
- 最终逃生口只有 Ben 本人一句「今天先学，账记着」（reason=ben_deferred），原话记进 note。
- 脚本自身异常必须非零退出（main 里兜底），不许静默装正常。
- 对账后顺手刷新仪表盘导出（2026-12-01 降单路）：只跑 dashboard_export.py
  刷新 dashboard.json，复习空间同步只走 dashboard-sync 定时路；导出失败退出码 2。
  对账本仍只读（导出本身也只读账本）。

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
        if len(live) > OWE_MAX_ACTIVE:
            print(f"[失败] 活 owe 有 {len(live)} 条，超过上限 {OWE_MAX_ACTIVE} 条", file=sys.stderr)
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
    live = active_owes(owes, day, now)
    if len(live) >= OWE_MAX_ACTIVE and not any(o.get("check") == check for o in live):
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
