#!/usr/bin/env python3
"""把新系统投影账本导出成仪表盘快照 JSON 并切段（复习空间同步用，Step 6 接线 2026-12-09）。

与旧 learn-system/scripts/dashboard_export.py + dashboard_parts.py 同 schema、
同切段口径移植：顶层键与旧 dashboard.json 逐键一致（generated_at / target /
mock_exam / calendar / syllabus_2027 / kp / vocab / stuck / mistakes /
today_tasks / weekly / governance）；数据改从 data/projections.db 只读现算，
静态展示段（TARGET / CALENDAR / SYLLABUS_2027）为展示副本，与旧导出保持一致；
周定额读新系统自有 config/weekly_quota.json（唯一真源，2026-12-09 自旧系统转入）。
切段：core 段 + kp_<科目>#i 段，每段紧凑 JSON ≤8000 字节，产出
data/dashboard_parts/manifest.json 与 p0.json、p1.json…（与旧 dashboard_parts 同格式）。
失败口径与旧版一致：任一关键数字取不到，整份导出报错退出（退出码 1），
不许把失败吞成 0 或默认值。
输出：data/dashboard.json（同时打印摘要到 stdout）。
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
TODAY = datetime.now(TZ).date()
LIMIT = 8000  # 每段紧凑 JSON 字节上限（与旧 dashboard_parts 一致，2026-12-06 上调口径）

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

# 2027 版大纲对账结论展示副本（原文出处：goals/goal/files/2027大纲对比报告-2026-11-30.md），与旧导出一致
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

MOCK_EXAM_METRICS = {
    "total": "一模成绩-总分",
    "subjects": {
        "高等数学": "一模成绩-数学",
        "英语": "一模成绩-英语",
        "计算机": "一模成绩-计算机",
        "语文": "一模成绩-语文",
    },
}

TIER_NAMES = {1: "真题层1（≥3年）", 2: "真题层2（2年）", 3: "真题层3（1年）",
              4: "未现层·原A1", 5: "未现层·原A2", 6: "未现层·原B", 7: "未现层·原C"}
KP_DUE_STATUSES = ("已讲解", "理解待验证", "练习中", "需复习", "已掌握")


def fail(msg):
    print(f"[失败] dashboard_export_next: {msg}", file=sys.stderr)
    sys.exit(1)


def _atomic_write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def next_review_date() -> str:
    """下一次半月复盘日期：锚点 2026-12-04 19:30 起每 336 小时一轮（与旧导出同口径）。"""
    anchor = datetime(2026, 12, 4, 19, 30, tzinfo=TZ)
    nxt = anchor
    now = datetime.now(TZ)
    while nxt <= now:
        nxt += timedelta(hours=336)
    return nxt.strftime("%Y-%m-%d")


def main() -> int:
    proj = BASE / "data" / "projections.db"
    if not proj.exists():
        fail(f"投影库不存在：{proj}")
    con = sqlite3.connect(proj.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    con.row_factory = sqlite3.Row
    try:
        # --- mock_exam（proj_metrics 现读，缺项报错，与旧口径一致） ---
        rows = {r["name"]: r["value"] for r in con.execute(
            "SELECT name, value FROM proj_metrics WHERE name LIKE '一模成绩-%'")}
        if not rows:
            mock_exam = None
        else:
            wanted = [MOCK_EXAM_METRICS["total"], *MOCK_EXAM_METRICS["subjects"].values()]
            missing = [n for n in wanted if n not in rows]
            if missing:
                fail(f"proj_metrics 里缺一模成绩条目 {missing}，成绩段没取全，导出中止（不许拿 0 顶替）")

            def num(name):
                v = rows[name]
                return int(v) if float(v).is_integer() else v

            total_score = num(MOCK_EXAM_METRICS["total"])
            mock_exam = {
                "name": "一模",
                "total": total_score,
                "gap": TARGET["total"] - total_score,
                "scores": {s: num(m) for s, m in MOCK_EXAM_METRICS["subjects"].items()},
            }

        # --- KP 段（活跃 KP，排除已归档；未学习不给 next_review，与旧口径一致） ---
        # proj_kps.subject 存英文代码，导出映射回中文科目名（空间页面与旧快照口径）；
        # 科内排序与旧 status.md 快照一致：(status, title) 字典序（learn.py snap 口径）。
        SUBJECT_NAMES = {"math": "高等数学", "english": "英语", "computer": "计算机", "chinese": "语文"}
        SUBJECT_ORDER = ["高等数学", "英语", "计算机", "语文"]
        kp_rows = con.execute(
            "SELECT k.kp_id, k.subject, k.status, k.title, r.next_due_at FROM proj_kps k "
            "LEFT JOIN proj_reviews r ON r.kp_id = k.kp_id WHERE k.status != '已归档'").fetchall()
        grouped: dict[str, list] = {}
        status_counts: dict[str, int] = {}
        for r in kp_rows:
            subj = SUBJECT_NAMES.get(r["subject"], r["subject"])
            item = {"status": r["status"], "title": r["title"]}
            if r["status"] != "未学习" and r["next_due_at"]:
                item["next_review"] = str(r["next_due_at"])[:10]
            grouped.setdefault(subj, []).append(item)
            status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
        by_subject: dict[str, list] = {}
        for subj in SUBJECT_ORDER + [s for s in grouped if s not in SUBJECT_ORDER]:
            if subj in grouped:
                by_subject[subj] = sorted(grouped[subj], key=lambda it: (it["status"], it["title"]))
        ph = ",".join("?" for _ in KP_DUE_STATUSES)
        kp_due_count = con.execute(
            f"SELECT COUNT(*) FROM proj_reviews r JOIN proj_kps k ON k.kp_id = r.kp_id "
            f"WHERE r.next_due_at <= ? AND k.status IN ({ph})",
            (TODAY.isoformat(), *KP_DUE_STATUSES)).fetchone()[0]

        # --- vocab 段 ---
        v_total = con.execute("SELECT COUNT(*) FROM proj_vocab").fetchone()[0]
        v_learned = con.execute("SELECT COUNT(*) FROM proj_vocab WHERE introduced=1").fetchone()[0]
        day = TODAY.isoformat()
        # 到期口径与旧 vocab.py stats/today 一致（演练对账已验）：排除当日已锁定的
        # new / rev_new 名单——反向新卡今日被评 1 会把 rev_due 拉回今天，
        # 但它们是新卡名单、不算「反向到期复习」（实测差额恰为当日 rev_new 张数）。
        _sn = {r[0] for r in con.execute("SELECT word FROM proj_today_picks WHERE date=? AND kind='new'", (day,))}
        _sr = {r[0] for r in con.execute("SELECT word FROM proj_today_picks WHERE date=? AND kind='rev_new'", (day,))}
        due_fwd = sum(1 for r in con.execute(
            "SELECT word FROM proj_vocab WHERE introduced=1 AND due<=?", (day,)) if r[0] not in _sn)
        due_rev = sum(1 for r in con.execute(
            "SELECT word FROM proj_vocab WHERE rev_introduced=1 AND rev_due<=?", (day,)) if r[0] not in _sr)
        tiers = []
        for t in range(1, 8):
            tt = con.execute("SELECT COUNT(*) FROM proj_vocab WHERE tier=?", (t,)).fetchone()[0]
            tl = con.execute("SELECT COUNT(*) FROM proj_vocab WHERE tier=? AND introduced=1", (t,)).fetchone()[0]
            tiers.append({"name": TIER_NAMES[t], "total": tt, "learned": tl, "unlearned": tt - tl})
        if sum(t["total"] for t in tiers) != v_total:
            fail(f"分层合计 {sum(t['total'] for t in tiers)} 与总词数 {v_total} 对不上，导出中止")
        rev_new_count = con.execute(
            "SELECT COUNT(*) FROM proj_vocab WHERE introduced=1 AND rev_introduced=0 AND tier=1").fetchone()[0]
        rev_new_count = max(0, rev_new_count - len(_sr))
        load_count = due_fwd + due_rev

        # 刹车阀（与 vocab_flow.brake_valve_cap 同口径）+ 新词定额（新系统自有配置）
        sys.path.insert(0, str(BASE))
        from flows.vocab_flow import brake_valve_cap
        ops_cfg = json.loads((BASE / "config" / "ops_settings.json").read_text(encoding="utf-8"))
        quota_base = int(ops_cfg["daily_new_quota"])
        eff_new_quota = brake_valve_cap(load_count, quota_base)

        # --- stuck / mistakes ---
        stuck_open = con.execute(
            "SELECT COUNT(*) FROM proj_stuck WHERE status IN ('open','rechecking')").fetchone()[0]
        # 「open 躺超 10 天」与旧 learn.py brief 同口径：仅 status='open'（不含 rechecking）
        # 且 created_at 距今 >= 10 天
        stuck_old = sum(1 for r in con.execute(
            "SELECT created_at FROM proj_stuck WHERE status='open'")
            if (TODAY - date.fromisoformat(str(r[0])[:10])).days >= 10)
        mistakes = [{"category": r["category"], "count": r["n"]} for r in con.execute(
            "SELECT category, COUNT(*) n FROM proj_mistakes GROUP BY category ORDER BY n DESC, category")]
    finally:
        con.close()

    # --- weekly（新系统自有 config/weekly_quota.json 唯一真源） ---
    wq_path = BASE / "config" / "weekly_quota.json"
    try:
        wq = json.loads(wq_path.read_text(encoding="utf-8"))
        quotas = wq.get("quotas")
        if not isinstance(quotas, list) or not quotas:
            raise ValueError("缺 quotas 列表")
    except Exception as e:
        fail(f"weekly_quota.json 读取失败，无法生成 weekly 段：{e}")
    weekly = [{"name": item["label"], "detail": item["items"]} for item in quotas]
    weekly.append({"name": "每周验腿", "detail": "当周最后一场收尾：冷测通过率、延迟回测、卡点余量、基础盘进度、定额完成情况"})
    weekly.append({"name": "每月两件", "detail": "单词冷测 1 次 + 大作文整篇限时 1 次；半月复盘查日期，超四周没做排进下一周"})

    calendar = []
    for item in CALENDAR:
        d = date.fromisoformat(item["date"])
        calendar.append({**item, "days_left": (d - TODAY).days})

    snapshot = {
        "generated_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "target": TARGET,
        "mock_exam": mock_exam,
        "calendar": calendar,
        "syllabus_2027": SYLLABUS_2027,
        "kp": {
            "total": len(kp_rows),
            "status_counts": status_counts,
            "due_count": kp_due_count,
            "by_subject": by_subject,
        },
        "vocab": {
            "total": v_total,
            "learned": v_learned,
            "unlearned": v_total - v_learned,
            "due_today": load_count,
            "due_fwd": due_fwd,
            "due_rev": due_rev,
            "tiers": tiers,
            "new_quota_today": eff_new_quota,
            "load_count": load_count,
            "rev_due": due_rev,
            # 2026-12-14 ⑨修法：反向新卡展示与阀同帽 min(10, 阀给定额, 池数)，
            # 与 V2 实际可锁数一致。
            "rev_new": min(10, eff_new_quota, rev_new_count),
        },
        "stuck": {"open": stuck_open, "old_over_10d": stuck_old},
        "mistakes": mistakes,
        "today_tasks": [
            {"name": "单词到期复习", "detail": f"{load_count} 个到期（含反向卡），先清这个"},
            {"name": "单词新词", "detail": f"今日额度 {eff_new_quota} 个，按真题层顺序抽（层1优先）"},
            {"name": "知识点到期回炉", "detail": f"{kp_due_count} 个知识点到期" if kp_due_count else "今天没有到期知识点"},
            {"name": "晚间场", "detail": "顺序：开场报时长 + 目录抽问 → 卡点拆解 → 轮换槽（到期回炉 + 当晚的周定额） → 混题 → 计算机 → 补单词账"},
            {"name": "午睡", "detail": "13:00 眯 15 分钟，趴下前先定闹钟"},
        ],
        "weekly": weekly,
        "governance": [
            {"name": "半月复盘", "detail": f"下一次 {next_review_date()} 晚，Muse 拉数据出调整单，Ben 拍板才改"},
            {"name": "大纲盯守", "detail": "2027 大纲已发布并对账完（2026-11-30）；准考证打印时间 2027-02-21 前每周三盯一次、之后恢复每日，公布了就报"},
            {"name": "备份", "detail": "每周三中午自动备份账本 + 导出离线单词包"},
            {"name": "断档盯守", "detail": "48 小时无学习动静询问一次；满 3 天自动省电模式"},
        ],
    }
    out = BASE / "data" / "dashboard.json"
    _atomic_write_text(out, json.dumps(snapshot, ensure_ascii=False, indent=1))

    # --- 切段（旧 dashboard_parts 同口径：core + kp_<科目>#i，每段 ≤8000 紧凑字节） ---
    def compact_bytes(obj) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def chunk_rows(rows):
        chunks, cur = [], []
        for row in rows:
            if compact_bytes([row]) > LIMIT:
                raise ValueError(f"单行 KP 紧凑体积超过 {LIMIT} 字节上限，无法切段：{row!r:.100}")
            if cur and compact_bytes(cur + [row]) > LIMIT:
                chunks.append(cur)
                cur = []
            cur.append(row)
        if cur:
            chunks.append(cur)
        return chunks

    core = {k: v for k, v in snapshot.items() if k != "kp"}
    core["kp"] = {k: v for k, v in snapshot["kp"].items() if k != "by_subject"}
    if compact_bytes(core) > LIMIT:
        fail(f"core 段 {compact_bytes(core)} 字节超过上限 {LIMIT}，需再拆 core")
    parts = [("core", core)]
    for subject, rows in by_subject.items():
        for i, chunk in enumerate(chunk_rows(rows)):
            parts.append((f"kp_{subject}#{i}", chunk))
    out_dir = BASE / "data" / "dashboard_parts"
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.json"):
        old.unlink()
    manifest = {"sync_id": snapshot["generated_at"], "parts": []}
    for idx, (name, data) in enumerate(parts):
        fname = f"p{idx}.json"
        (out_dir / fname).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        manifest["parts"].append({"part": name, "file": fname, "bytes": compact_bytes(data)})
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    print(json.dumps({"ok": True, "kp_total": len(kp_rows), "path": str(out),
                      "parts": len(parts), "sync_id": snapshot["generated_at"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
