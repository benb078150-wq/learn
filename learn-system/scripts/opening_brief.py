#!/usr/bin/env python3
"""开场脚本（2026-12-03 Ben 晚间场亲自派活，源于当晚开场事故）。

干一件事：晚间场开场时照活账本生成一份可直接照念的开场清单，
治「开场靠凭记忆口述、把五格报成四件、把格内安排换错」——收尾有
closing_check.py 代码对账，开场此前没有代码管，这个脚本补开场这一头。

规则出处（单一出处，本文件只写指针、不复述原文）：
- 晚间五格格序、开场合并版、砍序与闸：两条腿协议第二节、第三节、第十节
  （~/workspace/custom-skills/two-legs-study-protocol/SKILL.md）。
- 默图在五格之前、漏项处理：协议第二节之二。
- 毕业定义与混题池口径（已毕业点＋练习中的易混题型，科内交错）：协议
  第五节、第十二节试行⑤（2026-12-03 起）。易混题型由主会话开场按账面
  练习中 KP 现场定，脚本只报毕业点数，不代定易混清单。
- 本文件只管执行清单的生成口径，细则以 evening-session 技能为准
  （~/workspace/custom-skills/evening-session/SKILL.md）。

取数口径（全部只读，不写任何账本）：
- learning.db：stuck_points（卡点池/复验日）、reviews+knowledge_points
  （KP 到期回炉、已掌握数、旧章候选）、metrics（周定额与本月两件落点）、
  attempts/sessions（最近学习动态，供目录抽问兜底）。
- vocab.db：words（正向/反向到期，口径与 vocab.py cmd_stats 一致）、
  today_picks（今日已锁定名单）。注意：不许调 vocab.py today——它会
  锁名单并置 introduced，是写操作；本脚本只读 SELECT 同口径计数。
- 新词刹车阀：与 vocab.py cmd_today 同公式（负载=正向到期+反向到期；
  ≤140 给真源定额、141–180 给 8、>180 给 0），仅作报告，实际锁定以
  vocab.py today 为准。
- 章节轮巡（协议第十二节试行②，2026-12-03 细化）：已学 KP 的最后触碰日
  = attempts 最近一天与 reviews.last_reviewed_at 取晚者（再无记录时用
  KP created_at 兜底并标注）；间隔 = clamp(距考天数×10%, 3, 14)，距考
  按正考首日 2027-03-27 算；到期者按近 30 天错题数多者优先、同数按
  逾期久者优先，单晚封顶 3 个，进格 2 轮换槽。账本 knowledge_points
  没有章节字段——轮巡以 KP 为单位（本系统现行「章」的粒度，默图旧章
  候选同口径），KP 之上的章节归属 UNKNOWN，输出如实标注，不许编造。
- 温度计（协议第十二节试行③，2026-12-03 细化）：近 7 天 vocab.db
  review_log 正向评分 ≥3 记裸答对，裸答率 = 裸答对/正向总数；样本
  <100 不调；调幅 ±2 词封顶、每周最多一次（上次调整日与状态读
  learning.db metrics「温度计调额」，其 value=调整后定额、note 记状态）；
  滞后：未砍时裸答率 <75% 进砍，已砍时 >80% 才退出。本脚本只报结论，
  定额由当晚场按结论经 vocab.py today 落，落完记 metric 才算调过。
- 排课闸（协议第十二节试行①，2026-12-04 Ben 批准四步处理）：【预计
  时长】与排课闸彻底脱钩——预计时长只是开场给 Ben 留时间的粗估，
  不作排课依据；排课闸不许再用 MIN_* 假设常数做任何计算（原「预估
  ×1.5」与「假设常数回退作闸依据」两种口径均作废）。过渡期闸未启用、
  只报不拦：候选清单按格序全摆，另附一行按项数计的 60% 试算（仅供
  参考）。单词格可展示实测时长：vocab.db review_log 的 review_time
  是每次评分的真实时刻，相邻评分间隔中位数（近 14 天、0<间隔≤600
  秒、样本 ≥30）× 今晚词数，标「实测」；其余格不标分钟数、只标项数
  （账上无单格实测时长：attempts 批量落账、sessions 无分钟字段）。
  闸的定标数据自 2026-12-07 起采集一周（五格 grid_timing 实测计时），
  2026-12-14 出校准报告、Ben 拍板后才启用闸。不设固定晚间时长
  （Ben 2026-11-26 裁定）；不许拿 Ben 的自述印象校准数字（2026-12-04）。
- 晚场四条改法（Ben 2026-12-04 20:31 批准，2026-12-05 起执行）：
  ①轮换槽对学校进度：格 2 候选（到期回炉＋章节轮巡）只取学校已讲
  范围内——章节轮巡的 KP 状态必须是已讲解/练习中，未学习的不许进
  轮换（学校进度线＝知识库板书/课件与账上已讲解状态，执行细则见
  evening-session 技能）；②开考前亮依据是执行规矩，原文在
  evening-session 技能，本脚本不复述；③卡点排期：open 且入池超
  7 天的卡点标「超期，今晚格1必排」并优先进格 1 深做候选；
  rechecking 同日到期 ≥2 个标「需错开：一场一个」；④默图欠账：
  昨日有学习活动（sessions/attempts）但无默图记录（attempts 中
  question 以「默图」开头的记录，或 grid_timings 的 mindmap 行）
  时，开场动作里报「默图欠账：昨日未做，今晚排在五格之前先补」。

毕业口径（协议第五节的代码化）：
- KP 侧：knowledge_points.status = 已掌握。
- 卡点侧：status = closed，且挂有 kp_id、且该 KP 有 last_result=pass 的
  review 记录、其日期 ≥ 卡点入池日 + 2 天（延迟复验证据）。
- closed 但拿不出延迟复验证据的，不计毕业，单独大声列出（账面与协议
  口径不一致要出声，不许悄悄吞掉、也不许拿它凑混题）。

数字纪律（Ben 2026-12-01 定，数字来源标签）：
- 实测＝脚本刚查库得到；账面＝库里既有记录；估算＝按明示假设算；
  取不到＝UNKNOWN 大声标注，不许编数。
- 账本文件读不到/查询失败＝[失败] 非零退出（退出码 2），不许吞成空清单。

用法:
  opening_brief.py [YYYY-MM-DD]    生成开场清单（默认今天，Asia/Shanghai）
"""
import json
import os
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")
LEARN_DB = BASE / "data" / "learning.db"
VOCAB_DB = BASE / "data" / "vocab.db"

WEEKDAY_CN = "一二三四五六日"
# 单位耗时假设（分钟）：只供末尾【预计时长】粗估一节用（开场给 Ben
# 留时间参考，输出明示「估算｜不作排课依据」）。2026-12-04 脱钩后
# 排课闸不许使用这组常数做任何计算——它们是 2026-12-03 脚本初版的
# 拍数、从未实测校准，见协议第十二节①四步处理。
MIN_MINDMAP = 10
MIN_PER_STUCK = 25
MIN_ROTATION = 15
MIN_PER_CHAPTER = 15
MIN_MIXED = 15
MIN_COMPUTER = 25
MIN_PER_WORD = 0.7
MIN_WORDS_CAP = 60
EXAM_DATE = "2027-03-27"  # 正考首日（鲁教学函〔2026〕37号），距考天数以此算
ROTATION_CAP = 3           # 章节轮巡单晚封顶（协议第十二节试行②）
THERMO_MIN_SAMPLE = 100    # 温度计样本门槛（协议第十二节试行③）
THERMO_STEP = 2            # 温度计单次调幅封顶（词）
THERMO_MAX = 16            # 温度计调整后定额上限（基线 14＋上浮封顶 2）


def fail(msg: str) -> int:
    print(f"[失败] {msg}", file=sys.stderr)
    return 2


def open_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    return con


def d(s) -> str:
    """日期字符串取前 10 位（YYYY-MM-DD）。"""
    return (s or "")[:10]


def days_between(a: str, b: str) -> int:
    da = datetime.strptime(a, "%Y-%m-%d").date()
    db = datetime.strptime(b, "%Y-%m-%d").date()
    return (db - da).days


def learn_db_path() -> Path:
    p = os.environ.get("LEARN_DB")
    return Path(p) if p else LEARN_DB


def vocab_db_path() -> Path:
    p = os.environ.get("VOCAB_DB")
    return Path(p) if p else VOCAB_DB


def load_new_word_quota() -> int:
    """新词日定额唯一真源（2026-12-06 P1-1 对齐 vocab.py）：读 data/new_word_quota.json，
    读不到或损坏直接抛错，不许回落写死 14。"""
    p = BASE / "data" / "new_word_quota.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("effective_date"):
        raise ValueError("new_word_quota.json 缺 effective_date 字段")
    n = data.get("new_words_per_day")
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise ValueError("new_word_quota.json 的 new_words_per_day 必须是非负整数")
    return n


def main() -> int:
    today = datetime.now(TZ).date()
    if len(sys.argv) > 1:
        try:
            today = datetime.strptime(sys.argv[1], "%Y-%m-%d").date()
        except ValueError:
            return fail(f"日期参数不合法: {sys.argv[1]}（要 YYYY-MM-DD）")
    t = today.isoformat()
    week_start = (today - timedelta(days=today.weekday())).isoformat()
    month_start = today.replace(day=1).isoformat()

    ldb = learn_db_path()
    vdb = vocab_db_path()
    for p in (ldb, vdb):
        if not p.exists():
            return fail(f"账本不存在: {p}")

    try:
        lc = open_ro(ldb)
        vc = open_ro(vdb)

        # ---------- 卡点池（stuck_points） ----------
        stuck_all = lc.execute("SELECT * FROM stuck_points").fetchall()
        unclosed = [r for r in stuck_all if r["status"] in ("open", "rechecking")]
        opens = [r for r in unclosed if r["status"] == "open"]
        rechecking = [r for r in unclosed if r["status"] == "rechecking"]
        recheck_due = [r for r in rechecking if r["recheck_at"] and d(r["recheck_at"]) <= t]
        recheck_future = [r for r in rechecking if r["recheck_at"] and d(r["recheck_at"]) > t]
        # 超期卡点（改法③）：open 且入池超 7 天 → 今晚格 1 必排
        def stuck_age(r):
            return days_between(d(r["created_at"]), t) if r["created_at"] else None
        overdue_opens = [r for r in opens
                         if stuck_age(r) is not None and stuck_age(r) > 7]
        overdue_ids = {r["id"] for r in overdue_opens}

        # ---------- 毕业（协议第五节口径） ----------
        mastered = lc.execute(
            "SELECT COUNT(*) FROM knowledge_points WHERE status='已掌握'").fetchone()[0]
        closed_rows = [r for r in stuck_all if r["status"] == "closed"]
        grad_stuck, closed_no_evidence = [], []
        for r in closed_rows:
            ev = None
            if r["kp_id"]:
                ev = lc.execute(
                    "SELECT last_reviewed_at FROM reviews WHERE kp_id=? AND last_result='pass'",
                    (r["kp_id"],)).fetchone()
            ok = False
            if ev and r["created_at"] and ev["last_reviewed_at"]:
                ok = days_between(d(r["created_at"]), d(ev["last_reviewed_at"])) >= 2
            (grad_stuck if ok else closed_no_evidence).append(r)
        graduated = mastered + len(grad_stuck)

        # ---------- KP 到期回炉（直调 learn.py due_rows，成员口径与分诊排序的单一出处） ----------
        # 2026-12-08 起 due_rows 内含 FSRS 保持率分诊排序（Ben 批准 KP 侧 FSRS
        # 只记账＋出信号）；本文件不再自维护一份 SQL，防两处口径漂移。
        import importlib.util
        _lspec = importlib.util.spec_from_file_location("learn", BASE / "scripts" / "learn.py")
        _learn = importlib.util.module_from_spec(_lspec)
        _lspec.loader.exec_module(_learn)
        kp_due = _learn.due_rows(lc)

        # ---------- 默图旧章候选（账面 last_reviewed_at 最早） ----------
        old_chapters = lc.execute(
            "SELECT k.title, k.subject, r.last_reviewed_at FROM reviews r "
            "JOIN knowledge_points k ON k.kp_id = r.kp_id "
            "WHERE r.last_reviewed_at IS NOT NULL AND r.last_reviewed_at != '' "
            "AND k.status IN ('已讲解','理解待验证','练习中','需复习') "
            "ORDER BY r.last_reviewed_at ASC LIMIT 3").fetchall()

        # ---------- 最近学习动态（目录抽问兜底） ----------
        recent_attempts = lc.execute(
            "SELECT k.title, k.subject, substr(MAX(a.created_at),1,10) AS day FROM attempts a "
            "JOIN knowledge_points k ON k.kp_id = a.kp_id "
            "GROUP BY a.kp_id ORDER BY MAX(a.created_at) DESC LIMIT 3").fetchall()
        last_session = lc.execute(
            "SELECT subject, substr(created_at,1,10) AS day FROM sessions "
            "ORDER BY created_at DESC LIMIT 1").fetchone()

        # ---------- 默图欠账（改法④：昨日有活动、无默图记录） ----------
        # 默图记录口径：attempts 里 question 以「默图」开头的记录（既有
        # 落账习惯，如 att-20261203-mm01），或 grid_timings 的 mindmap
        # 行（2026-12-07 记录周起）。昨日 sessions/attempts 任一有记录
        # 算「有学习活动」；两者都无默图记录 → 欠账。
        yday = (today - timedelta(days=1)).isoformat()
        y_activity = lc.execute(
            "SELECT (SELECT COUNT(*) FROM sessions WHERE substr(created_at,1,10)=?) "
            "+ (SELECT COUNT(*) FROM attempts WHERE substr(created_at,1,10)=?)",
            (yday, yday)).fetchone()[0]
        y_mindmap = lc.execute(
            "SELECT COUNT(*) FROM attempts WHERE substr(created_at,1,10)=? "
            "AND question LIKE '默图%'", (yday,)).fetchone()[0]
        has_gt = lc.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
            "AND name='grid_timings'").fetchone()[0]
        if has_gt:
            y_mindmap += lc.execute(
                "SELECT COUNT(*) FROM grid_timings WHERE day=? AND grid='mindmap'",
                (yday,)).fetchone()[0]
        mindmap_owe = y_activity > 0 and y_mindmap == 0

        # ---------- 周定额 / 本月两件（metrics 落账） ----------
        week_metrics = lc.execute(
            "SELECT name, value, day FROM metrics WHERE day >= ? AND day <= ? ORDER BY day",
            (week_start, t)).fetchall()
        month_metrics = lc.execute(
            "SELECT name, value, day FROM metrics WHERE day >= ? AND day <= ? ORDER BY day",
            (month_start, t)).fetchall()

        def find_metric(rows, name):
            hits = [r for r in rows if (r["name"] or "") == name]
            return hits[-1] if hits else None

        # 周定额 / 本月两件 metric 名以 cli.md 英文名为唯一准（2026-12-06 第 3 批 P1-2）
        quota_items = [
            ("英语题量定额（翻译/选词/阅读/七选五）", week_metrics, "本周", "weekly_en_quota"),
            ("英语语法线（每周至少 1 条语法 KP）", week_metrics, "本周", "weekly_en_grammar"),
            ("计算机题量定额（每周 2 套/60 题）", week_metrics, "本周", "weekly_cs_quota"),
            ("语文作文一段 + 应用文 1 文种", week_metrics, "本周", "weekly_cn_writing"),
            ("高数证明骨架（每周 1 次）", week_metrics, "本周", "weekly_math_proof"),
            ("本月两件·单词冷测", month_metrics, "本月", "cold_test_rate"),
            ("本月两件·大作文整篇限时", month_metrics, "本月", "monthly_essay_timed"),
        ]

        # ---------- 单词账（vocab.db，口径同 vocab.py） ----------
        try:
            quota_base = load_new_word_quota()
        except Exception as e:
            lc.close(); vc.close()
            return fail(f"新词定额配置 new_word_quota.json 读取失败: {e}")
        # 到期口径与 vocab.py stats/today 严格一致：排除当日 today_picks 已锁定的
        # 新词/反向新卡（它们单列在 uncleared 里数，不许混进到期把负载算虚高，
        # 否则刹车阀误降档、words_left 双算——B08）
        fwd_due = vc.execute(
            "SELECT COUNT(*) FROM words WHERE introduced=1 AND due<=? "
            "AND word NOT IN (SELECT word FROM today_picks WHERE date=? AND kind='new')",
            (t, t)).fetchone()[0]
        rev_due = vc.execute(
            "SELECT COUNT(*) FROM words WHERE rev_introduced=1 AND rev_due<=? "
            "AND word NOT IN (SELECT word FROM today_picks WHERE date=? AND kind='rev_new')",
            (t, t)).fetchone()[0]
        load_total = fwd_due + rev_due
        valve = quota_base if load_total <= 140 else (8 if load_total <= 180 else 0)
        eff_quota = max(0, min(quota_base, valve))
        picks_new = [r[0] for r in vc.execute(
            "SELECT word FROM today_picks WHERE date=? AND kind='new'", (t,))]
        picks_rev_new_words = [r[0] for r in vc.execute(
            "SELECT word FROM today_picks WHERE date=? AND kind='rev_new'", (t,))]
        picks_rev_new = len(picks_rev_new_words)
        new_uncleared = 0
        if picks_new:
            marks = ",".join("?" * len(picks_new))
            new_uncleared = vc.execute(
                f"SELECT COUNT(*) FROM words WHERE word IN ({marks}) AND due<=?",
                (*picks_new, t)).fetchone()[0]
        rev_new_uncleared = 0
        if picks_rev_new_words:
            marks = ",".join("?" * len(picks_rev_new_words))
            rev_new_uncleared = vc.execute(
                f"SELECT COUNT(*) FROM words WHERE word IN ({marks}) AND rev_due<=?",
                (*picks_rev_new_words, t)).fetchone()[0]
        tier1 = vc.execute(
            "SELECT COUNT(*), SUM(introduced) FROM words WHERE tier=1").fetchone()

        # ---------- 章节轮巡（协议第十二节试行②；改法①：只取学校已讲
        # 范围内——状态已讲解/练习中，未学习不进轮换，按构造强制） ----------
        days_to_exam = days_between(t, EXAM_DATE)
        interval = max(3, min(14, round(days_to_exam * 0.10)))
        learned = lc.execute(
            "SELECT k.kp_id, k.title, k.subject, substr(k.created_at,1,10) AS cday, "
            "  (SELECT MAX(substr(a.created_at,1,10)) FROM attempts a "
            "   WHERE a.kp_id = k.kp_id AND substr(a.created_at,1,10) <= ?) AS last_attempt, "
            "  (SELECT COUNT(*) FROM attempts a WHERE a.kp_id = k.kp_id "
            "   AND a.result = 'wrong' AND substr(a.created_at,1,10) >= ? "
            "   AND substr(a.created_at,1,10) <= ?) AS wrong30, "
            "  r.last_reviewed_at "
            "FROM knowledge_points k LEFT JOIN reviews r ON r.kp_id = k.kp_id "
            "WHERE k.status IN ('已讲解','练习中')",
            (t, (today - timedelta(days=30)).isoformat(), t)).fetchall()
        rotation_all = []
        for r in learned:
            # 触碰日只取 <= 今天的：未来日期的脏记录不许把闲置天数算成负数（O04）
            touch = max([x for x in (r["last_attempt"], d(r["last_reviewed_at"]),
                                     r["cday"]) if x and x <= t] or [""])
            idle = days_between(touch, t) if touch else None
            rotation_all.append({"title": r["title"], "subject": r["subject"],
                                 "touch": touch, "idle": idle,
                                 "wrong30": r["wrong30"] or 0})
        rotation_due = [x for x in rotation_all
                        if x["idle"] is not None and x["idle"] >= interval]
        rotation_due.sort(key=lambda x: (-x["wrong30"], -(x["idle"] or 0)))
        rotation_tonight = rotation_due[:ROTATION_CAP]

        # ---------- 温度计（协议第十二节试行③） ----------
        win_start = datetime.combine(today - timedelta(days=6),
                                     datetime.min.time(), tzinfo=TZ)
        win_end = datetime.combine(today + timedelta(days=1),
                                   datetime.min.time(), tzinfo=TZ)
        th_total, th_bare = vc.execute(
            "SELECT COUNT(*), SUM(CASE WHEN review_rating >= 3 THEN 1 ELSE 0 END) "
            "FROM review_log WHERE direction='fwd' AND review_time >= ? "
            "AND review_time < ?",
            (int(win_start.timestamp() * 1000),
             int(win_end.timestamp() * 1000))).fetchone()
        th_bare = th_bare or 0
        th_rate = (th_bare / th_total) if th_total else None
        last_adj = lc.execute(
            "SELECT value, note, day FROM metrics WHERE name = '温度计调额' AND day <= ? "
            "ORDER BY day DESC, created_at DESC LIMIT 1", (t,)).fetchone()

        # ---------- 单词每词实测耗时（第十二节试行①，只作展示） ----------
        # review_log.review_time 是每次评分的真实时刻（毫秒 epoch）：同一
        # 连续块内相邻两次评分的间隔 = 过一个词的实际周期（含看词、作答、
        # 揭晓、配钩子）。取近 14 天、0<间隔≤600 秒（超过 10 分钟视为块间
        # 休息、不算过词时间）的间隔中位数；样本 <30 视为不足 → None，
        # 单词格不展示分钟数。review_duration 列全空，不可用。
        wr_start = datetime.combine(today - timedelta(days=13),
                                    datetime.min.time(), tzinfo=TZ)
        wr_rows = vc.execute(
            "SELECT review_time FROM review_log WHERE review_time >= ? "
            "AND review_time < ? ORDER BY review_time",
            (int(wr_start.timestamp() * 1000),
             int(win_end.timestamp() * 1000))).fetchall()
        wr_ts = [r[0] / 1000.0 for r in wr_rows]
        wr_gaps = [b - a for a, b in zip(wr_ts, wr_ts[1:]) if 0 < b - a <= 600]
        word_rate_n = len(wr_gaps)
        if word_rate_n >= 30:
            word_rate_sec = statistics.median(wr_gaps)
            word_rate_min = word_rate_sec / 60.0
        else:
            word_rate_sec, word_rate_min = None, None
        lc.close()
        vc.close()
    except sqlite3.Error as e:
        extra = ("（多半是账本还没建：先跑 learn.py init 与 vocab.py init）"
                 if "no such table" in str(e) else "")
        return fail(f"查账本失败: {e}{extra}")

    # ---------- 输出 ----------
    out = []
    out.append(f"== 晚间场开场清单（{t} 周{WEEKDAY_CN[today.weekday()]}）==")
    out.append("脚本 opening_brief.py 照活账本生成（只读实测）；"
               "标签：实测=刚查库，账面=库里记录，估算=按假设算，UNKNOWN=账上取不到。")
    out.append("")
    out.append("【开场动作】")
    out.append("1. brief 已并入本清单（数据来源见末尾）。")
    if recheck_due:
        parts = []
        for r in recheck_due:
            if d(r["recheck_at"]) < t:
                tag = f"逾期 {days_between(d(r['recheck_at']), t)} 天"
            else:
                tag = "今天到期"
            parts.append(f"{r['title']}（{tag}，recheck_at {d(r['recheck_at'])}）")
        stagger = (f"同日到期 {len(recheck_due)} 个，需错开：一场一个，"
                   "余下的顺延次日晚场先验；") if len(recheck_due) >= 2 else ""
        out.append(f"2. 先验收待复验卡点 {len(recheck_due)} 个（实测｜stuck_points）："
                   + "；".join(parts) + f"。{stagger}没过的直接占今晚格 1 第一个深做名额。")
    else:
        out.append("2. 待复验卡点：今晚没有到期的（实测｜stuck_points）；昨天深拆点若未入池，先问 Ben 再补记。")
    if recent_attempts:
        ra = "；".join(f"{r['subject']}·{r['title']}（{r['day']}）" for r in recent_attempts)
        out.append(f"3. Ben 报今天学校讲了啥，按目录抽问 1 点。账面最近在练：{ra}。（没报就按这几条最近的抽。）")
    elif last_session:
        out.append(f"3. Ben 报今天学校讲了啥，按目录抽问 1 点。账面最近一场会话："
                   f"{last_session['subject']}（{last_session['day']}）。")
    else:
        out.append("3. Ben 报今天学校讲了啥，按目录抽问 1 点。账面最近学习动态：UNKNOWN（attempts/sessions 无记录）。")
    if old_chapters:
        oc = "；".join(f"{r['subject']}·{r['title']}（上次复习 {d(r['last_reviewed_at'])}）" for r in old_chapters)
        out.append(f"4. 默图（五格之前）：新章默今天所讲；旧章候选（账面｜reviews 最久没碰）：{oc}。")
    else:
        out.append("4. 默图（五格之前）：新章默今天所讲；旧章候选 UNKNOWN（reviews 无复习流水），由主会话按知识树挑。")
    if mindmap_owe:
        out.append(f"5. 默图欠账：昨日未做，今晚排在五格之前先补（昨日 {yday} 有学习活动、"
                   "账上无默图记录——attempts 默图题与 grid_timings mindmap 均无；欠账不许悄悄蒸发）。")
    # B9 块清单顺延到期 / 连续顺延三次三选一提示（核心批）
    cl_dir = Path(os.environ.get("BLOCK_CHECKLIST_DIR") or (BASE / "data" / "block_checklists"))
    if cl_dir.exists():
        import importlib.util
        _spec = importlib.util.spec_from_file_location("block_checklist", BASE / "scripts" / "block_checklist.py")
        _cl_mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_cl_mod)
        defer_due = []
        for _cf in sorted(cl_dir.glob("*.md")):
            _ci = _cl_mod.parse_checklist_full(_cf)
            if _ci["unchecked"] <= 0 or not _ci["has_defer"]:
                continue
            if (_ci.get("defer_choice") or "").startswith("drop"):
                # 三选一已裁定 drop＝生命周期终结，不再提醒（B10）
                continue
            if _ci["defer_count"] >= 3 and not _ci["defer_choice"]:
                defer_due.append(f"{_cf.name}（已连续顺延 {_ci['defer_count']} 次，须三选一：当场清完/拆小块重拉/放弃降级）")
            elif _ci["defer_until"] and _ci["defer_until"] <= t:
                defer_due.append(f"{_cf.name}（顺延到期 {_ci['defer_until']}，余 {_ci['unchecked']} 项未勾，并入今晚清账）")
        if defer_due:
            out.append("6. 块清单顺延到期/三选一（实测｜block_checklists）：" + "；".join(defer_due[:5]) + "。")
    out.append("")
    out.append("【五格】")
    # 格 1 卡点拆解
    out.append(f"格 1 卡点拆解：未销 {len(unclosed)} 个（实测｜stuck_points：open {len(opens)}、rechecking {len(rechecking)}）")
    if overdue_opens:
        out.append(f"  ⚠ 超期卡点 {len(overdue_opens)} 个（open 入池超 7 天）：今晚格 1 必排，先于其他深做。")
    for r in opens:
        age = days_between(d(r["created_at"]), t) if r["created_at"] else None
        tags = ""
        if age is not None and age > 7:
            tags += "，超期，今晚格1必排"
        if age is not None and age >= 10:
            tags += f"，已躺 {age} 天，满 10 天要先重新诊断"
        out.append(f"  - [{r['subject']}] {r['title']}（open，入池 {d(r['created_at'])}{tags}）")
    for r in recheck_future:
        out.append(f"  - [{r['subject']}] {r['title']}（rechecking，复验日 {d(r['recheck_at'])}，未到）")
    if recheck_due:
        stagger1 = "同日到期 ≥2 个，需错开：一场一个；" if len(recheck_due) >= 2 else ""
        out.append(f"  - 待复验项先在开场验收（见开场动作 2），{stagger1}没过的回本格第一个深做。")
    out.append("  深做 1–2 个，分值优先、同权重先旧后新；退出四条验收，没过标半拆。")
    # 格 2 轮换槽
    out.append(f"格 2 轮换槽：KP 到期回炉 {len(kp_due)} 条（实测｜reviews，口径同 learn.py due，"
               "已按 FSRS 预测保持率分诊排序——快忘透的在前、无真实评分数据的在后；"
               "候选只取学校已讲范围内——有复习流水的都是已学过的，未学习的 KP 不进本格）")
    for r in kp_due[:5]:
        out.append(f"  - [{r['subject']}] {r['title']}（到期 {d(r['next_due_at'])}）")
    if len(kp_due) > 5:
        out.append(f"  - ……余 {len(kp_due) - 5} 条，开场只列分诊最前 5 条。")
    out.append("  周定额落到今晚的走这一格（见下方周定额节）；卡点为空也不跳过本格。")
    # 章节轮巡（第十二节试行②）：到期项进本格，单晚封顶 3 个
    out.append(f"  章节轮巡：已学 KP {len(rotation_all)} 个（账面；只取学校已讲范围内——状态已讲解/练习中，"
               f"未学习不进轮巡），到期 {len(rotation_due)} 个"
               f"（间隔 {interval} 天＝距考 {days_to_exam} 天×10%，限 [3,14]）；今晚进槽 {len(rotation_tonight)} 个"
               f"（近 30 天错多者优先）：")
    for x in rotation_tonight:
        out.append(f"  - [{x['subject']}] {x['title']}（上次触碰 {x['touch']}，已闲置 {x['idle']} 天，"
                   f"近 30 天错 {x['wrong30']} 次）")
    if len(rotation_due) > len(rotation_tonight):
        out.append(f"  - ……余 {len(rotation_due) - len(rotation_tonight)} 个到期未进槽，滚动到明晚（不要求一晚清完）。")
    out.append("  ⚠ 章节归属 UNKNOWN：账本 knowledge_points 无章节字段，轮巡以 KP 为单位"
               "（系统现行粒度），KP 之上的章节划分账上没有、未编造。")
    # 格 3 混题（池口径：毕业点＋练习中易混题型，协议第五节/第十二节试行⑤）
    if graduated > 0:
        out.append(f"格 3 混题：毕业点 {graduated} 个（实测｜已掌握 KP {mastered} + 卡点延迟复验毕业 {len(grad_stuck)}）；"
                   "另可混练习中的易混题型（科内交错，易混清单开场按账面练习中 KP 现场定）。")
    else:
        out.append("格 3 混题：毕业点 0（实测｜已掌握 KP 0、卡点延迟复验毕业 0）；"
                   "按试行口径改从练习中的易混题型出（科内交错），无可混题型时才空着。")
    for r in closed_no_evidence:
        out.append(f"  ⚠ 账面 closed 但无延迟复验证据、不计毕业：[{r['subject']}] {r['title']}"
                   f"（closed {d(r['closed_at'])}，kp_id {'未挂' if not r['kp_id'] else '已挂'}）"
                   "——按协议第五节先补延迟复验再说。")
    # 格 4 计算机
    comp_due = [r for r in kp_due if r["subject"] == "computer"]
    comp_stuck = [r for r in unclosed if r["subject"] == "computer"]
    out.append(f"格 4 计算机：账面参考——到期回炉 {len(comp_due)} 条、未销卡点 {len(comp_stuck)} 个（实测）；"
               "今晚具体安排（套题/滚动清单/专项）开场时定，新块先拉块清单。")
    # 格 5 补单词账
    out.append(f"格 5 补单词账：正向到期 {fwd_due}、反向到期 {rev_due}（实测｜vocab.db words）")
    if picks_new:
        out.append(f"  今日新词已锁定 {len(picks_new)} 个，其中还没清 {new_uncleared} 个；反向新卡已开 {picks_rev_new} 张。")
    else:
        out.append(f"  今日名单未锁定：按配置定额与刹车阀今晚新词定额 {eff_quota} 个（真源定额 {quota_base}、刹车阀 {valve}，负载 {load_total}＝正向 {fwd_due}＋反向 {rev_due}，"
                   "公式同 vocab.py today）；反向新卡上限 10 张、只给层 1。")
    out.append(f"  层 1 进度（账面）：已学 {tier1[1] or 0}/{tier1[0]}。")
    out.append("")
    out.append(f"【周定额与本月两件】（本周自 {week_start} 起，本月自 {month_start} 起；来源：metrics 账面）")
    for label, rows, scope, metric_name in quota_items:
        hit = find_metric(rows, metric_name)
        if hit:
            out.append(f"- {label}：账面有落账——{hit['name']} = {hit['value']}（{hit['day']}）。")
        else:
            out.append(f"- {label}：{scope} metrics 无落账（name={metric_name}）→ 完成进度 UNKNOWN（账上查不到，不等于没做；落账了才能报数）。")
    out.append("")
    # ---------- 排课闸：未启用·只报不拦（第十二节试行①，2026-12-04 四步处理） ----------
    # 脱钩后本节不许使用 MIN_* 假设常数做任何计算：候选清单按格序全摆、
    # 不截断；除单词格可展示 review_log 实测时长外，其余格不标分钟数、
    # 只标项数；末尾附一行按项数计的 60% 试算（仅供参考）。定标数据
    # 2026-12-07 起采集一周（grid_timing 五格实测计时），2026-12-14
    # 出校准报告、Ben 拍板后才启用闸。
    n_deep = min(len(unclosed), 2)
    words_left = fwd_due + rev_due + new_uncleared + rev_new_uncleared
    cand = [("前置", "默图")]
    deep_order = overdue_opens + [r for r in unclosed if r["id"] not in overdue_ids]
    for r in deep_order[:n_deep]:
        tag = "（超期必排）" if r["id"] in overdue_ids else ""
        cand.append(("格 1 卡点拆解", f"卡点深做：{r['title']}{tag}"))
    cand.append(("格 2 轮换槽", "KP 到期回炉与周定额摊项"))
    for x in rotation_tonight:
        cand.append(("格 2 轮换槽", f"章节轮巡：{x['title']}"))
    cand.append(("格 3 混题", "混题"))
    cand.append(("格 4 计算机", "计算机"))
    words_meas = None
    if word_rate_min is not None and words_left > 0:
        words_meas = words_left * word_rate_min
    if words_left > 0:
        cand.append(("格 5 补单词账", f"单词（到期与未清新词 {words_left} 个）"))
    out.append("【排课闸（第十二节试行①：未启用·只报不拦）】")
    out.append("闸未启用：候选清单按格序全摆、不截断（过渡期口径，Ben 2026-12-04 "
               "批准四步处理）；【预计时长】的假设数已与本闸脱钩、不作排课依据。")
    out.append(f"候选清单（{len(cand)} 项）：")
    for g, label in cand:
        extra = ""
        if g == "格 5 补单词账" and words_meas is not None:
            extra = (f"（时长实测中位数约 {words_meas:.0f} 分钟｜review_log 近 14 天"
                     f"相邻评分间隔中位数 {word_rate_sec:.0f} 秒/词、样本 {word_rate_n} 个间隔）")
        out.append(f"  - [{g}] {label}{extra}")
    if words_left > 0 and words_meas is None:
        out.append(f"  单词格时长：实测 UNKNOWN（review_log 近 14 天可用间隔仅 "
                   f"{word_rate_n} 个、不足 30），不展示分钟数。")
    out.append("其余各格不标分钟数：账上无单格实测时长，预估假设数不作排课依据，避免假数流通。")
    n_in = int(len(cand) * 0.6)
    out.append(f"若按 60% 试算：前 {n_in} 项在内、其余 {len(cand) - n_in} 项溢出"
               "（按项数计，仅供参考，闸未启用）。")
    out.append("定标数据采集：2026-12-07 至 12-13 每晚五格实测计时（grid_timing 落账），"
               "2026-12-14 出校准报告，Ben 拍板后才启用闸。")
    out.append("")
    # ---------- 温度计（第十二节试行③） ----------
    out.append("【温度计（第十二节试行③：单词定额微调）】")
    if last_adj:
        # 状态判定先认结构化标签与退出字样，再认「砍」：脚本自己的建议文案
        # 「退出砍、恢复 +2」含「砍」字，旧判定会把已退出砍的状态永久锁死
        # 在「砍」态（B09）
        note_s = (last_adj["note"] or "").strip()
        if "状态=正常" in note_s or any(k in note_s for k in ("退出砍", "解除砍", "恢复")):
            adj_state = "正常"
        elif "状态=砍" in note_s or "砍" in note_s:
            adj_state = "砍"
        else:
            adj_state = "正常"
        adj_info = (f"上次调额 {last_adj['day']}（调整后定额 {last_adj['value']:g}，"
                    f"状态 {adj_state}；账面｜metrics 温度计调额）")
    else:
        adj_state = "正常"
        adj_info = "上次调额：无记录（账面｜metrics 无「温度计调额」）"
    if th_rate is None:
        out.append("近 7 天正向裸答率：UNKNOWN（review_log 近 7 天无正向评分记录）。不调。")
    else:
        out.append(f"近 7 天正向裸答率 {th_rate * 100:.1f}%（实测｜vocab.db review_log："
                   f"裸答对 {th_bare}/{th_total}，样本 {th_total}）；真源定额 {quota_base}、刹车阀上限 {valve}。{adj_info}。")
        delta, why = 0, ""
        if th_total < THERMO_MIN_SAMPLE:
            why = f"样本 {th_total} < {THERMO_MIN_SAMPLE}，不调"
        else:
            if adj_state == "砍":
                if th_rate > 0.80:
                    delta, why = THERMO_STEP, "已砍状态下裸答率 >80%，退出砍、恢复 +2"
                else:
                    why = "已砍状态且裸答率未过 80% 退出线，维持砍后定额不调"
            elif th_rate < 0.75:
                delta, why = -THERMO_STEP, "裸答率 <75%，进砍 −2（先砍新学、加密回炉）"
            elif th_rate > 0.90:
                delta, why = THERMO_STEP, "裸答率 >90%，上浮 +2"
            else:
                why = "裸答率在 75%–90% 死区，不调"
            if delta != 0 and last_adj and days_between(last_adj["day"], t) < 7:
                delta, why = 0, f"本周已调过（{last_adj['day']}，每周最多一次），不调"
        if delta == 0:
            out.append(f"结论：不调。{why}。")
        elif valve == 0:
            out.append(f"结论：不调。{why}，但刹车阀为 0（负载爆仓停新词），温度计不破刹车总闸。")
        else:
            new_quota = max(0, min(THERMO_MAX, quota_base + delta))
            state_tag = "状态=砍" if delta < 0 else "状态=正常"
            out.append(f"结论：建议定额 {quota_base} → {new_quota}（{why}，调幅封顶 ±{THERMO_STEP}）；"
                       "当晚场按此更新 data/new_word_quota.json（并同步 .bak），落完记 metric「温度计调额」"
                       f"（value=新定额、note 写「{state_tag}｜<原因>」）才算调过。")
    out.append("")
    # 预计时长（估算，明示假设）
    est = (MIN_MINDMAP + MIN_PER_STUCK * n_deep + MIN_ROTATION
           + MIN_MIXED + MIN_COMPUTER
           + min(words_left * MIN_PER_WORD, MIN_WORDS_CAP))
    lo = int(est * 0.85 // 5 * 5)
    hi = int((est * 1.2 + 4) // 5 * 5)
    out.append(f"【预计时长】约 {lo}–{hi} 分钟（估算｜不作排课依据：只供 Ben 开场留时间参考，"
               f"已与排课闸脱钩；假设：默图 {MIN_MINDMAP}、卡点 {MIN_PER_STUCK}/个×{n_deep}、"
               f"轮换槽 {MIN_ROTATION}、混题 {MIN_MIXED}、计算机 {MIN_COMPUTER}、"
               f"单词 {MIN_PER_WORD}/个×{words_left} 个封顶 {MIN_WORDS_CAP}；不作砍内容依据）。")
    out.append("23:20 停笔硬闸；没做完的顺延。砍序：语文先砍、卡点深度不砍、英语只顺延、计算机只减量。")
    out.append("")
    out.append("【数据来源】learning.db: stuck_points / reviews / knowledge_points / metrics / attempts / sessions；"
               "vocab.db: words / today_picks / review_log。全部只读实测于 "
               + datetime.now(TZ).strftime("%Y-%m-%d %H:%M") + "。")
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # 脚本自身异常必须出声（本仓规矩：失败不许吞）
        print(f"[失败] opening_brief 自身异常: {e}", file=sys.stderr)
        sys.exit(2)
