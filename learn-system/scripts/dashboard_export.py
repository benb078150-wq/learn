#!/usr/bin/env python3
"""把 learn 账本 + 单词账本导出成一份仪表盘快照 JSON（复习空间同步用）。

数据来源：learn.py brief / vocab.py stats / vocab.py today --peek / learn.py due，
并解析 data/snapshots/status.md 的知识点清单；一模成绩直读 learning.db 的
metrics 表（只读连接，不写账本）。导出前会先跑 learn.py snap
重刷快照文件（派生文件）；不写任何账本表。
失败口径（2026-11-29 审计 K1）：任一子命令失败、或任一关键数字解析不到，
整个导出报错退出（退出码 1、原因打到 stderr），不许把失败吞成 0 或默认值
——2026-11-28 卡点池假 0 就是静默吞失败吞出来的。
输出：data/dashboard.json（同时打印到 stdout）。
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")
TODAY = datetime.now(TZ).date()


def _atomic_write_text(path: Path, text: str):
    """原子写（同目录临时文件 + fsync + os.replace；与 canary/closing_check 同口径，
    2026-12-06 dsh 终审 P2-e：dashboard.json 旧版 write_text 直写，写一半崩掉会留下
    半份 JSON 让下一轮同步读到坏快照）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)

# 247 估算基线已作废删除（2026-12-06 P2-3），现行成绩基线以 mock_exam（metrics 实测）为准
TARGET = {
    "total": 320,
    "subjects": [
        {"name": "高等数学", "target": 80},
        {"name": "英语", "target": 76, "target_note": "保75冲78"},
        {"name": "计算机", "target": 86},
        {"name": "语文", "target": 78},
    ],
}

CALENDAR = [
    {"name": "一模", "date": "2026-11-27", "note": "11-27/28 两天"},
    {"name": "元旦假期", "date": "2027-01-01", "note": "01-01 至 01-03"},
    {"name": "建档立卡申请截止", "date": "2027-01-04", "note": "官方通知：01-04 前向生源高校申请（只涉及建档立卡考生）"},
    {"name": "二模", "date": "2027-01-13", "note": "01-13/14 两天"},
    {"name": "春节假期", "date": "2027-01-29", "note": "01-29 至 02-13，层3 清仓段"},
    {"name": "校荐生学校报送", "date": "2027-02-18", "note": "02-18/19 学校报送校荐生名单；校荐资格＝综合素质测评同年级同专业前 60%"},
    {"name": "自荐生报名截止", "date": "2027-02-22", "note": "02-22 前报名；专业测试 02-25 至 03-03"},
    {"name": "三模", "date": "2027-02-22", "note": "02-22/23 两天"},
    {"name": "全省统一报名", "date": "2027-03-09", "note": "03-09 至 03-11 在 zsb.sdzk.cn 填报并缴费"},
    {"name": "专升本正考", "date": "2027-03-27", "note": "03-27/28，官方通知已确认；准考证打印时间尚未公布"},
]

# 2027 版大纲对账结论（2026-11-30 逐条对比 2026 版，报告存 goals/goal/files/2027大纲对比报告-2026-11-30.md）。
# 这里是展示副本，原文出处是报告文件；报告更新时同步改这里。
SYLLABUS_2027 = {
    "title": "2027 版大纲（2026-11-30 发布）",
    "summary": "四科题型与分值结构不变；实质变化集中在语文篇目、高数 2 处升级、计算机 3 处，英语零变化。知识树已按新大纲调整完（2026-11-30 落账）。",
    "items": [
        {"name": "英语", "detail": "零实质变化。写作第 4 条仍是「格式恰当」（不是「格式正确」），书信口径继续。"},
        {"name": "语文", "detail": "正文要求零变化；文言篇目删 5 增 5、总数仍 25。删：邹忌讽齐王纳谏、秋水、鸿门宴、张中丞传后叙、小翠。增：庖丁解牛、屈原列传（节选）、苏武传（节选）、兰亭集序、师说。"},
        {"name": "高等数学（一）", "detail": "反常积分由「理解概念」升为「会求值」；数项级数新增「会求级数的和」。按大纲层级练：动手算。"},
        {"name": "计算机", "detail": "算法点名枚举、贪心、分治并升为「掌握」；隐私保护与虚假信息辨别升为「掌握」；新一代信息技术新增人工智能在自然语言处理、计算机视觉的应用（了解）。考试环境不变：Windows 10 + Office 2016。"},
        {"name": "还没定的", "detail": "计算机多选给分两版大纲都没写，仍未核实；准考证打印时间未公布（另文公布），每天自动盯着，公布了就报。"},
    ],
}


def fail(msg):
    print(f"[失败] dashboard_export: {msg}", file=sys.stderr)
    sys.exit(1)


def run(args):
    out = subprocess.run(
        [sys.executable] + args,
        capture_output=True, text=True, cwd=str(BASE),
    )
    if out.returncode != 0:
        # 子命令失败必须大声失败：此前只取 stdout、不查退出码、丢 stderr，
        # brief/stats/today 挂掉时解析结果全是 0/空，仪表盘看起来一切正常（审计 K1）
        err = (out.stderr or "").strip().splitlines()
        fail(f"子命令 {' '.join(args)} 退出码 {out.returncode}: {err[-1] if err else '无 stderr'}")
    return out.stdout or ""


# 一模成绩 metric 名与 TARGET 科目名的对照（metric 落账口径用短名，
# TARGET 用全名）。分数本身一律从 metrics 现读，不许在本文件写死——
# 写死就会和账本脱节（AGENTS.md「数字不写死」）；缺任何一条按没取到
# 报错，不许拿 0 或旧基线顶上（R3/K1 口径）。
MOCK_EXAM_METRICS = {
    "total": "一模成绩-总分",
    "subjects": {
        "高等数学": "一模成绩-数学",
        "英语": "一模成绩-英语",
        "计算机": "一模成绩-计算机",
        "语文": "一模成绩-语文",
    },
}


def learn_db_path() -> Path:
    p = os.environ.get("LEARN_DB")
    return Path(p) if p else BASE / "data" / "learning.db"


def snap_path() -> Path:
    p = os.environ.get("LEARN_SNAP")
    if p:
        return Path(p)
    return learn_db_path().parent / "snapshots" / "status.md"


def dashboard_out_path() -> Path:
    p = os.environ.get("DASHBOARD_OUT")
    if p:
        return Path(p)
    if os.environ.get("LEARN_DB"):
        return learn_db_path().parent / "dashboard.json"
    return BASE / "data" / "dashboard.json"


def read_mock_exam():
    """从 learning.db metrics 读一模成绩，拼成目标账旁边的成绩段。

    只带总分、总差距和四科分数（科目名→分数）：目标分页面从 target
    段按科目名对齐现算（与总览 hero 的差距算法同路），不在这里重复
    携带——core 段有 8000 字节上限（dashboard_parts，2026-12-06 由 6000 上调），
    成绩段必须精简，否则整段切不开、每小时同步会断。"""
    db = learn_db_path()
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
        try:
            rows = {name: value for name, value in con.execute(
                "SELECT name, value FROM metrics WHERE name LIKE '一模成绩-%' ORDER BY id ASC")}
        finally:
            con.close()
    except sqlite3.Error as e:
        fail(f"learning.db metrics 读不到一模成绩：{e}")
    if not rows:
        # 空库/尚未录入一模成绩时走显式空值分支，不崩（P1-5）；缺项半截仍报错
        return None
    wanted = [MOCK_EXAM_METRICS["total"], *MOCK_EXAM_METRICS["subjects"].values()]
    missing = [n for n in wanted if n not in rows]
    if missing:
        fail(f"metrics 里缺一模成绩条目 {missing}，成绩段没取全，导出中止（不许拿 0 顶替）")

    def num(name):
        v = rows[name]
        return int(v) if float(v).is_integer() else v

    total = num(MOCK_EXAM_METRICS["total"])
    scores = {subj_name: num(metric_name)
              for subj_name, metric_name in MOCK_EXAM_METRICS["subjects"].items()}
    return {
        "name": "一模",
        "total": total,
        "gap": TARGET["total"] - total,
        "scores": scores,
    }


def next_review_date() -> str:
    """下一次半月复盘日期：锚点 2026-12-04 19:30 起每 336 小时一轮
    （与 biweekly-plan-review 任务书一致）。写死日期 12-05 即过期，
    故每次导出现算（2026-12-03 盲检 B5 修）。"""
    anchor = datetime(2026, 12, 4, 19, 30, tzinfo=TZ)
    nxt = anchor
    now = datetime.now(TZ)
    while nxt <= now:
        nxt += timedelta(hours=336)
    return nxt.strftime("%Y-%m-%d")


def parse_kps():
    snap = snap_path().read_text(encoding="utf-8")
    m_tot = re.search(r"^知识点总数:\s*(\d+)\s*$", snap, re.M)
    if not m_tot:
        fail("status.md 里找不到「知识点总数: N」头行，快照格式可能变了，先人工核对")
    expected_total = int(m_tot.group(1))
    kps = []
    subject = None
    for line in snap.splitlines():
        m = re.match(r"##\s+(.+)", line)
        if m:
            subject = m.group(1).strip()
            continue
        # 兼容 learn.py MD5 碰撞随机后缀 kp_<hex>_<hex>（2026-12-06 P1-5 修）。
        # 行尾锚定＋标题贪婪＋真 kp_id 至少 10 位 hex（2026-12-07 审计 B02）：
        # 标题里若含 1–5 位 hex 的伪后缀（如「矩阵（kp_a1）乘法」），旧非贪婪
        # 正则会在伪后缀处提前截断、把后半段标题与复习日静默丢掉且 rc=0；
        # 锚定行尾后只认行尾那个真正的 kp_id。
        m = re.match(r"-\s+\[(.+?)\]\s+(.+)（kp_[0-9a-f]{10}(?:_[0-9a-f]{6})?）(?:，下次复习\s+(\S+))?$", line)
        if m and subject and m.group(1) != "已归档":
            kps.append({
                "subject": subject,
                "status": m.group(1),
                "title": m.group(2),
                # 未学习的 KP 建账时被自动排了次日到期，那不是真欠账；
                # 导出时不给到期日，免得仪表盘一片假红（Ben 2026-11-23 定）
                "next_review": (m.group(3) or "") if m.group(1) != "未学习" else "",
            })
    if len(kps) != expected_total:
        fail(f"status.md 解析出 {len(kps)} 个 KP，与头部「知识点总数: {expected_total}」不一致，导出中止（不许静默漏导）")
    if not kps and expected_total > 0:
        fail("status.md 里解析不到任何 KP，快照格式可能变了，先人工核对")
    return kps


def parse_brief(text):
    info = {"stuck_open": 0, "stuck_old": 0, "mistakes": []}
    if text.strip().startswith("数据库为空："):
        # 空库分支（2026-12-07 审计 B12）：brief 在真空库上只输出一行
        # 「数据库为空：」，没有卡点行。只读复核账本确为空（KP/卡点/错题
        # 全 0）才返回零值结构；库非空却报空 = brief 输出与账本对不上，
        # 照旧大声报错，不许拿零值顶替。
        db = learn_db_path()
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
            try:
                n_db = (con.execute("SELECT COUNT(*) FROM knowledge_points").fetchone()[0]
                        + con.execute("SELECT COUNT(*) FROM stuck_points").fetchone()[0]
                        + con.execute("SELECT COUNT(*) FROM mistakes").fetchone()[0])
            finally:
                con.close()
        except sqlite3.Error as e:
            fail(f"校验空库时读 learning.db 失败: {e}")
        if n_db > 0:
            fail("brief 报「数据库为空」但 learning.db 里有 KP/卡点/错题，brief 输出与账本对不上，先人工核对")
        return info
    # brief 的卡点行文案会变（现行： 「卡点池: 未销 6（其中 open 躺超 10 天 0）」），
    # 两个数字分开抓；但抓不到就是 brief 文案又变了或输出不全，必须报错，
    # 不许静默归零（2026-11-28 假 0 事故的教训，审计 K1）。
    m = re.search(r"卡点池: 未销 (\d+)", text)
    if not m:
        fail("brief 里解析不到「卡点池: 未销 N」，brief 文案可能变了，先人工核对")
    info["stuck_open"] = int(m.group(1))
    m = re.search(r"躺超 10 天 (\d+)", text)
    if not m:
        fail("brief 里解析不到「躺超 10 天 N」，brief 文案可能变了，先人工核对")
    info["stuck_old"] = int(m.group(1))
    in_mistakes = False
    seen_mistakes_header = False
    for line in text.splitlines():
        if line.startswith("错题分类统计"):
            in_mistakes = True
            seen_mistakes_header = True
            continue
        if in_mistakes:
            mm = re.match(r"\s+(.+): (\d+)", line)
            if mm:
                info["mistakes"].append({"category": mm.group(1), "count": int(mm.group(2))})
            elif line.strip():
                in_mistakes = False
    if not seen_mistakes_header:
        # 区分「库里真 0 条错题」与「有错题但 brief 格式变了」（2026-12-06 P1-5 修）
        db = learn_db_path()
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10.0)
            try:
                n_mis = con.execute("SELECT COUNT(*) FROM mistakes").fetchone()[0]
            finally:
                con.close()
        except sqlite3.Error as e:
            fail(f"校验 mistakes 空表时读库失败: {e}")
        if n_mis > 0:
            fail("brief 里找不到「错题分类统计」区，brief 文案可能变了，先人工核对")
    return info


def parse_vocab_stats(text):
    tiers = []
    total = {}
    # stats 的「今日到期」是正向+反向合计（2026-11-29 起带拆分），与仪表盘
    # 「含反向卡」的文案口径一致；解析不到就报错，不许拿空 dict 顶上（审计 K1）
    m = re.search(r"总词数 (\d+)，已开始学 (\d+)，未学 (\d+)，今日到期 (\d+)（正向 (\d+)、反向 (\d+)）", text)
    if not m:
        fail("vocab stats 里解析不到总词数/今日到期行，stats 文案可能变了，先人工核对")
    total = {"total": int(m.group(1)), "learned": int(m.group(2)),
             "unlearned": int(m.group(3)), "due_today": int(m.group(4)),
             "due_fwd": int(m.group(5)), "due_rev": int(m.group(6))}
    for line in text.splitlines():
        m = re.match(r"(.+?)：共 (\d+)，已学 (\d+)，未学 (\d+)", line)
        if m:
            tiers.append({"name": m.group(1), "total": int(m.group(2)),
                          "learned": int(m.group(3)), "unlearned": int(m.group(4))})
    if not tiers:
        fail("vocab stats 里解析不到任何分层行，stats 文案可能变了，先人工核对")
    if sum(t["total"] for t in tiers) != total["total"]:
        # 分层合计对不上总词数 = 有分层行没抓到（文案变体），数字不全等于没取到，报错
        fail(f"vocab stats 分层合计 {sum(t['total'] for t in tiers)} 与总词数 {total['total']} 对不上，stats 文案可能变了，先人工核对")
    return total, tiers


def load_weekly_items():
    """从唯一真源 data/weekly_quota.json 动态读取周定额（2026-12-06 P2-3），不再在脚本里硬编码副本。"""
    p = BASE / "data" / "weekly_quota.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        quotas = data.get("quotas")
        if not isinstance(quotas, list) or not quotas:
            raise ValueError("缺 quotas 列表")
    except Exception as e:
        fail(f"weekly_quota.json 读取失败，无法生成 weekly 段：{e}")
    out = [{"name": item["label"], "detail": item["items"]} for item in quotas]
    out.append({"name": "每周验腿", "detail": "当周最后一场收尾：冷测通过率、延迟回测、卡点余量、基础盘进度、定额完成情况"})
    out.append({"name": "每月两件", "detail": "单词冷测 1 次 + 大作文整篇限时 1 次；半月复盘查日期，超四周没做排进下一周"})
    return out


def main():
    # 先用活账本重刷 status.md：KP 明细（状态 + 下次复习日）读的是这份快照，
    # 它只在 learn.py snapshot 时才更新；不先重刷，导出会把旧状态当新数据推给空间
    # （2026-11-28 实测：账本 11-28 已动，快照还停在 11-26，空间里 KP 日期全旧）。
    # status.md 是派生文件、不是账本，重刷不写任何账本表。
    run(["scripts/learn.py", "snap"])
    brief = run(["scripts/learn.py", "brief"])
    kps = parse_kps()
    binfo = parse_brief(brief)
    vtotal, vtiers = parse_vocab_stats(run(["scripts/vocab.py", "stats"]))
    # 必须用 --peek（只读）：直接调 today 会锁当日名单并置 introduced，
    # 每小时同步等于每天偷偷引入 14 个新词，还会让 closing_check 在没学习的日子
    # 误报 vocab_picks_ungraded（2026-12-03 盲检 B1/B1-a，副本复现）。
    today_raw = run(["scripts/vocab.py", "today", "--peek"])
    try:
        vtoday = json.loads(today_raw)
    except Exception:
        fail("vocab today 的输出不是合法 JSON，导出中止（不许回落默认额度假装正常）")
    if "valve_cap" not in vtoday:
        fail("vocab today 的输出缺 valve_cap 字段，导出中止")
    for key in ("load_count", "rev_due", "rev_new", "quota_base"):
        if key not in vtoday:
            # 旧写法 .get(key, 0/[]) 把「字段没了」吞成 0，仪表盘看着正常其实没数；
            # today 的输出契约里这些字段必有，缺了就是没取到，报错（R3，2026-12-01）
            fail(f"vocab today 的输出缺 {key} 字段，导出中止（不许拿 0 顶替没取到）")
    eff_new_quota = max(0, min(vtoday["quota_base"], vtoday["valve_cap"]))
    due_raw = run(["scripts/learn.py", "due", "--n", "500"])
    if "到期复习" not in due_raw:
        fail("learn due 的输出里找不到「到期复习」标题，due 文案可能变了，先人工核对")
    # learn.py due 已在 SQL 层排除未学习态（due_rows 的 status 白名单），
    # 不再靠行文里的「（未学习）」字样过滤——标题含该字样的 KP 会被误伤（O08）
    kp_due_count = len([ln for ln in due_raw.splitlines()
                        if ln.strip().startswith("-")])

    # 快照瘦身（Ben 2026-12-03 定）：by_subject 每条不再重复写 subject
    # （分组键就是科目名，页面按键分组、只读 title 与有值的 next_review），
    # next_review 为空时整个字段不写。原样全量约 31KB，卡在同步通道的
    # 体积临界点上时过时不过；瘦身后约 22KB。页面显示一字不变。
    by_subject = {}
    for kp in kps:
        item = {"status": kp["status"], "title": kp["title"]}
        if kp["next_review"]:
            item["next_review"] = kp["next_review"]
        by_subject.setdefault(kp["subject"], []).append(item)
    status_counts = {}
    for kp in kps:
        status_counts[kp["status"]] = status_counts.get(kp["status"], 0) + 1

    calendar = []
    for item in CALENDAR:
        d = date.fromisoformat(item["date"])
        calendar.append({**item, "days_left": (d - TODAY).days})

    snapshot = {
        "generated_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "target": TARGET,
        "mock_exam": read_mock_exam(),
        "calendar": calendar,
        "syllabus_2027": SYLLABUS_2027,
        "kp": {
            "total": len(kps),
            "status_counts": status_counts,
            "due_count": kp_due_count,
            "by_subject": by_subject,
        },
        "vocab": {
            **vtotal,
            "tiers": vtiers,
            "new_quota_today": eff_new_quota,
            "load_count": vtoday["load_count"],
            "rev_due": len(vtoday["rev_due"]),
            "rev_new": len(vtoday["rev_new"]),
        },
        "stuck": {"open": binfo["stuck_open"], "old_over_10d": binfo["stuck_old"]},
        "mistakes": binfo["mistakes"],
        "today_tasks": [
            {"name": "单词到期复习", "detail": f"{vtotal['due_today']} 个到期（含反向卡），先清这个"},
            {"name": "单词新词", "detail": f"今日额度 {eff_new_quota} 个，按真题层顺序抽（层1优先）"},
            {"name": "知识点到期回炉", "detail": f"{kp_due_count} 个知识点到期" if kp_due_count else "今天没有到期知识点"},
            {"name": "晚间场", "detail": "顺序：开场报时长 + 目录抽问 → 卡点拆解 → 轮换槽（到期回炉 + 当晚的周定额） → 混题 → 计算机 → 补单词账"},
            {"name": "午睡", "detail": "13:00 眯 15 分钟，趴下前先定闹钟"},
        ],
        "weekly": load_weekly_items(),
        "governance": [
            {"name": "半月复盘", "detail": f"下一次 {next_review_date()} 晚，Muse 拉数据出调整单，Ben 拍板才改"},
            {"name": "大纲盯守", "detail": "2027 大纲已发布并对账完（2026-11-30）；准考证打印时间 2027-02-21 前每周三盯一次、之后恢复每日，公布了就报"},
            {"name": "备份", "detail": "每周三中午自动备份账本 + 导出离线单词包"},
            {"name": "断档盯守", "detail": "48 小时无学习动静询问一次；满 3 天自动省电模式"},
        ],
    }
    out = dashboard_out_path()
    _atomic_write_text(out, json.dumps(snapshot, ensure_ascii=False, indent=1))
    print(json.dumps({"ok": True, "kp_total": len(kps), "path": str(out)}))


if __name__ == "__main__":
    sys.exit(main())
