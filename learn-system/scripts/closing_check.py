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
- 判定门检查（2026-12-02 晚加，2026-12-06 核心批合并进 attempts.verdict）：今天每条
  attempt 必须自带非空当场判定 verdict（1:1 绑定），缺判定报 verdict_gap（见第 6 类）。
- 疑似重复检查（2026-12-03 晚加，核心批降级为 warnings）：同日内容指纹全同的记录标
  [疑似重复] 只警告不阻塞、不自动删（第 7 类）；周定额一致性核对（同晚加）：生成段与
  data/weekly_quota.json 真源比对，不一致报 weekly_quota_mismatch（第 8 类）。
- 五格计时检查（2026-12-04 晚加）：记录周（2026-12-07 起）当晚有学习活动
  却缺五格实测计时（grid_timings 表），报 grid_timing_gap（第 9 类），
  缺格只标缺数、不许补编——排课闸定标的数据完整性靠这一门。
- 活动日零落账检查（核心批新增第 10 类）：全天 learning.db 与 vocab.db 均零记录时，
  未标记休息日报 activity_zero_log 判红；跑 rest 子命令标记休息日后绿灯放行。

用法:
  closing_check.py [YYYY-MM-DD]                                  对账（默认今天，Asia/Shanghai）
  closing_check.py rest [YYYY-MM-DD] [备注]                      标记休息日（零落账绿灯放行）
  closing_check.py owe <check> <reason> [note] [--day YYYY-MM-DD] [--substep 指纹]  记 owe
原因码: checker_bug / source_unavailable / ben_deferred（豁免上限 2） / session_not_held
"""
import json
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")
# 可选隔离路径（O07）：默认仍写 BASE/data/，不跟随 LEARN_DB——G43/G45 的
# 隔离布局断言读写 tmp/data/owe.json 与 rest_days.json，改默认值会撞门。
OWE_PATH = Path(os.environ.get("CLOSING_OWE_PATH") or (BASE / "data" / "owe.json"))
REST_DAYS_PATH = Path(os.environ.get("CLOSING_REST_DAYS_PATH") or (BASE / "data" / "rest_days.json"))
OWE_TTL_HOURS = 48
OWE_MAX_ACTIVE = 2
REASONS = ("checker_bug", "source_unavailable", "ben_deferred", "session_not_held")


def now_local() -> datetime:
    return datetime.now(TZ)


def parse_ymd(s: str) -> str:
    """严格校验 YYYY-MM-DD：fromisoformat 能过还不够，必须与输入逐字相等。
    Python 3.11+ 的 fromisoformat 会放行 20261206、2026-W49-7（周日期）等
    形态，带进对账会静默查空、写进 rest/owe 会落坏键（B05）。与 learn.py
    的 metric.day / recheck_at 同口径。"""
    try:
        d = date.fromisoformat(s)
        if d.isoformat() != s:
            raise ValueError
    except Exception:
        raise ValueError(f"须为合法 YYYY-MM-DD 日期: {s}")
    return s


def load_owes() -> list:
    if not OWE_PATH.exists():
        return []
    try:
        data = json.loads(OWE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"[失败] owe.json 损坏，无法解析: {e}", file=sys.stderr)
        sys.exit(2)


def _atomic_write_text(path: Path, text: str):
    """原子写文件（同目录临时文件 + fsync + os.replace；2026-12-06 P2-4）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save_owes(owes: list):
    _atomic_write_text(OWE_PATH, json.dumps(owes, ensure_ascii=False, indent=1))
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


def learn_db_path() -> Path:
    p = os.environ.get("LEARN_DB")
    return Path(p) if p else BASE / "data" / "learning.db"


def vocab_db_path() -> Path:
    p = os.environ.get("VOCAB_DB")
    return Path(p) if p else BASE / "data" / "vocab.db"


def load_rest_days() -> dict:
    if not REST_DAYS_PATH.exists():
        return {}
    try:
        data = json.loads(REST_DAYS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"[失败] rest_days.json 损坏，无法解析: {e}", file=sys.stderr)
        sys.exit(2)


def save_rest_days(rest_days: dict):
    _atomic_write_text(REST_DAYS_PATH, json.dumps(rest_days, ensure_ascii=False, indent=1))
    back = json.loads(REST_DAYS_PATH.read_text(encoding="utf-8"))
    if back != rest_days:
        print("[失败] rest_days.json 写入回读不一致", file=sys.stderr)
        sys.exit(2)


def counted_live_owes(owes: list, now: datetime) -> list:
    """计入上限 2 的活 owe：Ben 亲自拍板的 ben_deferred 豁免上限（核心批裁定 1）。"""
    return [o for o in live_owes_all(owes, now) if o.get("reason") != "ben_deferred"]


def _owe_matches_gap(owe: dict, gap: dict) -> bool:
    if owe.get("check") != gap.get("check"):
        return False
    o_sub = (owe.get("substep") or "").strip()
    if not o_sub:
        return True
    return o_sub == (gap.get("substep") or "").strip()


def run_checks(day: str):
    """返回 (缺项列表, 警告列表, 故障列表)。
    缺项: [{check, detail, substep?}]；警告: [{check, detail}]（不阻塞）；故障: [str]。"""
    gaps, warnings, faults = [], [], []
    ldb = learn_db_path()
    vdb = vocab_db_path()
    if not ldb.exists():
        faults.append(f"learning.db 不存在: {ldb}")
        return gaps, warnings, faults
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

    # 5) 块清单（2026-12-01 Ben 定 + 核心批 B9 顺延语义）：
    first_days = con.execute(
        "SELECT kp_id, MIN(substr(created_at, 1, 10)) AS first_day FROM attempts "
        "WHERE kp_id IS NOT NULL GROUP BY kp_id").fetchall()
    required_ids = [r["kp_id"] for r in first_days if r["first_day"] == day]
    cl_dir = Path(os.environ.get("BLOCK_CHECKLIST_DIR") or (BASE / "data" / "block_checklists"))
    cl_mod = None
    if cl_dir.exists():
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "block_checklist", BASE / "scripts" / "block_checklist.py")
        cl_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cl_mod)
    # 覆盖口径与 learn.py has_block_checklist_for_kp 对齐：不限当天——前日拉的
    # 清单覆盖次日首练同样算覆盖（B11）；当日未勾清单的扫描移出 required_ids
    # 分支：今天没有新教 KP（无首次 attempt）时，未勾清单照样要检出（B04）。
    covered, unchecked_files = set(), []
    if cl_mod is not None:
        for f in sorted(cl_dir.glob("*.md")):
            info = cl_mod.parse_checklist_full(f)
            if info["date"] and info["date"] <= day and info.get("total", 0) >= 1:
                # 空清单不算覆盖（2026-12-06 dsh 终审 P1-1，与 block_checklist verify 同口径）
                covered.update(info["kps"])
            if info["date"] == day and info["unchecked"] > 0 and not info["has_defer"]:
                unchecked_files.append(f"{f.name}（未勾 {info['unchecked']} 项）")
    if required_ids:
        titles = {r["kp_id"]: r["title"] for r in
                  con.execute("SELECT kp_id, title FROM knowledge_points").fetchall()}
        required = {titles.get(k, k) for k in required_ids}
        missing = sorted(required - covered)
        if missing:
            gaps.append({"check": "block_checklist_missing",
                         "substep": "|".join(missing),
                         "detail": "今天新教 KP 无块清单覆盖: " + "、".join(missing[:5])})
    if unchecked_files:
        gaps.append({"check": "block_checklist_unchecked",
                     "substep": "|".join(unchecked_files),
                     "detail": "块清单未勾全且无顺延声明: " + "；".join(unchecked_files[:3])})
    # B9 顺延语义检查（跨日生效）：顺延已逾期、或连续顺延 ≥3 次未落三选一
    if cl_mod is not None:
        defer_overdue, defer_triple = [], []
        for f in sorted(cl_dir.glob("*.md")):
            info = cl_mod.parse_checklist_full(f)
            if info["unchecked"] <= 0 or not info["has_defer"]:
                continue
            if (info.get("defer_choice") or "").startswith("drop"):
                # 三选一已裁定 drop（明确放弃/移出本轮）＝清单生命周期终结，
                # 不再报顺延逾期（B10）
                continue
            if info["defer_count"] >= 3 and not info["defer_choice"]:
                defer_triple.append(f"{f.name}（已连续顺延 {info['defer_count']} 次，未落三选一）")
            elif info["defer_until"] and info["defer_until"] <= day:
                # 到期当天收尾仍未勾完且未再顺延即拦，不白放一天（B11）
                defer_overdue.append(f"{f.name}（原定顺延至 {info['defer_until']}，未勾 {info['unchecked']} 项）")
        if defer_overdue:
            gaps.append({"check": "block_checklist_defer_overdue",
                         "substep": "|".join(defer_overdue),
                         "detail": "块清单顺延已逾期，须并入下一场清账: " + "；".join(defer_overdue[:3])})
        if defer_triple:
            gaps.append({"check": "block_checklist_defer_triple",
                         "substep": "|".join(defer_triple),
                         "detail": "块清单连续顺延三次触发三选一（clear/split/drop）: " + "；".join(defer_triple[:3])})

    # 6) 判定门（核心批合并进 attempts.verdict，1:1 绑定每条 attempt）：
    att_cols = {r["name"] for r in con.execute("PRAGMA table_info(attempts)")}
    day_atts = con.execute(
        "SELECT event_id" + (", verdict" if "verdict" in att_cols else "")
        + " FROM attempts WHERE substr(created_at, 1, 10) = ? ORDER BY event_id",
        (day,)).fetchall()
    n_attempts = len(day_atts)
    if n_attempts > 0:
        if "verdict" in att_cols:
            missing_v = [r["event_id"] for r in day_atts if not (r["verdict"] and str(r["verdict"]).strip())]
        else:
            missing_v = [r["event_id"] for r in day_atts]
        if missing_v:
            gaps.append({"check": "verdict_gap",
                         "substep": "|".join(missing_v),
                         "detail": f"今天 {len(missing_v)}/{n_attempts} 条 attempt 缺当场判定 verdict（判定门）："
                                   + "、".join(missing_v[:5])})

    # 7) 疑似重复（核心批降级为 warnings：只告警不阻塞收尾，不占 owe 额度）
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
        warnings.append({"check": "suspected_duplicate",
                         "detail": "[疑似重复] 今天有内容全同的记录（只警告、不阻塞、不自动删，人工确认）："
                                   + "；".join(dup_found[:5])})

    # 9) 五格计时齐全（记录周自 2026-12-07 起）
    n_grid_timings = 0
    if "grid_timings" in tables:
        n_grid_timings = con.execute(
            "SELECT COUNT(*) AS n FROM grid_timings WHERE day = ?", (day,)).fetchone()["n"]
    if day >= "2026-12-07" and (n_sessions > 0 or n_attempts > 0):
        if "grid_timings" not in tables:
            gaps.append({"check": "grid_timing_gap",
                         "substep": "no_table",
                         "detail": "今天有学习活动，但 grid_timings 表不存在（计时通道未建/从未落账）"})
        else:
            timed = {r["grid"] for r in con.execute(
                "SELECT DISTINCT grid FROM grid_timings WHERE day = ?", (day,))}
            grid_names = {"grid1": "格1卡点拆解", "grid2": "格2轮换槽", "grid3": "格3混题",
                          "grid4": "格4计算机", "grid5": "格5补单词账"}
            missing = [g for g in grid_names if g not in timed]
            if missing:
                gaps.append({"check": "grid_timing_gap",
                             "substep": "|".join(missing),
                             "detail": f"五格计时缺 {len(missing)} 格: "
                                       + "、".join(grid_names[g] for g in missing)
                                       + "（只标缺数、不许补编；该格今晚确实没开，走 owe 说明）"})
    n_review_events = 0
    if "review_events" in tables:
        n_review_events = con.execute(
            "SELECT COUNT(*) AS n FROM review_events WHERE substr(created_at, 1, 10) = ?", (day,)).fetchone()["n"]
    con.close()

    # 4) 单词：今天抽了新词名单，却整天一条评分流水都没有（场没开或评分丢了）
    n_vocab_grades = 0
    if vdb.exists():
        vcon = sqlite3.connect(f"file:{vdb}?mode=ro", uri=True)
        vtables = {r[0] for r in vcon.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "words" not in vtables:
            # 文件在但没有 words 表＝0 字节残骸或未初始化：故障必须显性化，
            # 不许静默跳过单词检查、把缺库故障吞掉（B13）
            faults.append(f"vocab.db 缺 words 表（空文件或未初始化）: {vdb}")
        if "today_picks" in vtables and "review_log" in vtables:
            n_picks = vcon.execute(
                "SELECT COUNT(*) FROM today_picks WHERE date = ?", (day,)).fetchone()[0]
            day_start_ms = int(datetime.fromisoformat(day).replace(tzinfo=TZ).timestamp() * 1000)
            n_vocab_grades = vcon.execute(
                "SELECT COUNT(*) FROM review_log WHERE review_time >= ? AND review_time < ?",
                (day_start_ms, day_start_ms + 86400000)).fetchone()[0]
            if n_picks > 0 and n_vocab_grades == 0:
                gaps.append({"check": "vocab_picks_ungraded",
                             "detail": f"今天抽了 {n_picks} 个新词名单，但 review_log 今天 0 条评分"})
        vcon.close()
    else:
        faults.append(f"vocab.db 不存在: {vdb}")

    # 10) 活动日零落账判红（核心批：非休息日全天零落账必须判红；跑 rest 标记后绿灯放行）
    total_activity = n_sessions + n_attempts + n_review_events + n_metrics + n_grid_timings + n_vocab_grades
    if total_activity == 0:
        rest_days = load_rest_days()
        if day not in rest_days:
            gaps.append({"check": "activity_zero_log",
                         "detail": f"{day} 全天零落账（learning.db 与 vocab.db 均无当日记录）；"
                                   f"若为休息日请跑 closing_check.py rest {day} [备注] 标记"})

    # 8) 周定额一致性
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
    return gaps, warnings, faults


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
    gaps, warnings, faults = run_checks(day)
    owes = load_owes()
    # 系统核验自动销账（核心批）：当日活 owe 若对应缺项已不存在，自动释放额度
    live_today = active_owes(owes, day, now)
    released = []
    if live_today:
        keep = []
        for o in owes:
            if o in live_today and not any(_owe_matches_gap(o, g) for g in gaps):
                released.append(o)
            else:
                keep.append(o)
        if released:
            owes = keep
            save_owes(owes)
            for r in released:
                sub = f" [{r['substep']}]" if r.get("substep") else ""
                print(f"[owe 自动销账] {day} {r['check']}{sub}（缺项已由系统核验清零，自动释放额度）")
    live = active_owes(owes, day, now)
    rest_days = load_rest_days()
    if day in rest_days:
        note = rest_days[day].get("note", "") if isinstance(rest_days[day], dict) else str(rest_days[day])
        print(f"[休息日] {day} 已标记休息日" + (f"（{note}）" if note else ""))
    for f in faults:
        print(f"[故障] {f}（源不可用，附探针证据如上；故障不占 owe 上限）")
    for w in warnings:
        print(f"[警告] {w['check']}: {w['detail']}")
    counted = counted_live_owes(owes, now)
    if not gaps:
        print(f"[对账] {day} 无缺项" + (f"；故障 {len(faults)} 条见上" if faults else ""))
        code = 0 if not faults else 1
    else:
        uncovered = []
        for g in gaps:
            owe = next((o for o in live if _owe_matches_gap(o, g)), None)
            if owe:
                print(f"[owe 覆盖] {g['check']}: {g['detail']}（原因 {owe['reason']}，到期 {owe['expires_at']}）")
            else:
                uncovered.append(g)
                print(f"[缺项] {g['check']}: {g['detail']}")
        if len(counted) > OWE_MAX_ACTIVE:
            print(f"[失败] 活 owe 有 {len(counted)} 条（不含 ben_deferred 豁免），超过上限 {OWE_MAX_ACTIVE} 条", file=sys.stderr)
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


def cmd_rest(day: str, note: str) -> int:
    try:
        parse_ymd(day)
    except ValueError:
        print(f"[失败] 日期格式不对（须 YYYY-MM-DD）: {day}", file=sys.stderr)
        return 1
    rest_days = load_rest_days()
    rest_days[day] = {"note": note, "marked_at": now_local().strftime("%Y-%m-%d %H:%M:%S")}
    save_rest_days(rest_days)
    print(f"[ok] 已标记休息日: {day}" + (f"（{note}）" if note else ""))
    return 0


def cmd_owe(check: str, reason: str, note: str, day: str = None, substep: str = "") -> int:
    if reason not in REASONS:
        print(f"[失败] 原因码必须是 {'/'.join(REASONS)} 之一", file=sys.stderr)
        return 1
    now = now_local()
    if day is None:
        day = now.date().isoformat()
    else:
        try:
            parse_ymd(day)
        except ValueError:
            print(f"[失败] --day 日期格式不对（须 YYYY-MM-DD）: {day}", file=sys.stderr)
            return 1
    owes = load_owes()
    substep = (substep or "").strip()
    counted = counted_live_owes(owes, now)
    is_renewal = any(o.get("check") == check and (o.get("substep") or "").strip() == substep for o in counted)
    if reason != "ben_deferred" and len(counted) >= OWE_MAX_ACTIVE and not is_renewal:
        print(f"[失败] 活 owe 已达上限 {OWE_MAX_ACTIVE} 条，先清旧账再记新的（ben_deferred 豁免上限）", file=sys.stderr)
        return 1
    # 续记同名（同 check + 同 substep）owe 时把旧条目一并替换（不分是否同一天），防跨天叠加顶破上限
    owes = [o for o in owes if not (o.get("check") == check and (o.get("substep") or "").strip() == substep)]
    entry = {
        "day": day, "check": check, "reason": reason, "note": note,
        "created_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "expires_at": (now + timedelta(hours=OWE_TTL_HOURS)).isoformat(),
    }
    if substep:
        entry["substep"] = substep
    owes.append(entry)
    save_owes(owes)
    sub_tag = f" [{substep}]" if substep else ""
    exempt_tag = "，ben_deferred 豁免上限" if reason == "ben_deferred" else ""
    print(f"[ok] owe 已记: {day} {check}{sub_tag}（{reason}，48 小时到期{exempt_tag}）")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "owe":
        day_opt, sub_opt, pos = None, "", []
        i = 1
        while i < len(args):
            if args[i] == "--day" and i + 1 < len(args):
                day_opt = args[i + 1]; i += 2
            elif args[i] == "--substep" and i + 1 < len(args):
                sub_opt = args[i + 1]; i += 2
            else:
                pos.append(args[i]); i += 1
        if len(pos) < 2:
            print("用法: closing_check.py owe <check> <原因码> [备注] [--day YYYY-MM-DD] [--substep 指纹]", file=sys.stderr)
            return 1
        return cmd_owe(pos[0], pos[1], pos[2] if len(pos) > 2 else "", day=day_opt, substep=sub_opt)
    if args and args[0] == "rest":
        day = args[1] if len(args) > 1 else now_local().date().isoformat()
        note = args[2] if len(args) > 2 else ""
        return cmd_rest(day, note)
    day = args[0] if args else now_local().date().isoformat()
    try:
        parse_ymd(day)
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
