#!/usr/bin/env python3
"""把 learn 账本 + 单词账本导出成一份仪表盘快照 JSON（复习空间同步用）。

只读：调用 learn.py brief / vocab.py stats / vocab.py today，并解析
data/snapshots/status.md 的知识点清单。不写任何账本。
输出：data/dashboard.json（同时打印到 stdout）。
"""
import json
import re
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")
TODAY = datetime.now(TZ).date()

TARGET = {
    "total": 320,
    "baseline_total": 247,
    "subjects": [
        {"name": "高等数学", "baseline": 65, "target": 80},
        {"name": "英语", "baseline": 59, "target": 76, "target_note": "保75冲78"},
        {"name": "计算机", "baseline": 60, "target": 86},
        {"name": "语文", "baseline": 63, "target": 78},
    ],
}

CALENDAR = [
    {"name": "一模", "date": "2026-11-27", "note": "11-27/28 两天"},
    {"name": "元旦假期", "date": "2027-01-01", "note": "01-01 至 01-03"},
    {"name": "二模", "date": "2027-01-13", "note": "01-13/14 两天"},
    {"name": "春节假期", "date": "2027-01-29", "note": "01-29 至 02-13，层3 清仓段"},
    {"name": "三模", "date": "2027-02-22", "note": "02-22/23 两天"},
    {"name": "专升本正考", "date": "2027-03-27", "note": "03-27/28，以官方通知为准"},
]


def run(args):
    out = subprocess.run(
        [str(BASE / ".venv/bin/python")] + args,
        capture_output=True, text=True, cwd=str(BASE),
    )
    return out.stdout or ""


def parse_kps():
    snap = (BASE / "data/snapshots/status.md").read_text(encoding="utf-8")
    kps = []
    subject = None
    for line in snap.splitlines():
        m = re.match(r"##\s+(.+)", line)
        if m:
            subject = m.group(1).strip()
            continue
        m = re.match(r"-\s+\[(.+?)\]\s+(.+?)（kp_[0-9a-f]+）(?:，下次复习\s+(\S+))?", line)
        if m and subject and m.group(1) != "已归档":
            kps.append({
                "subject": subject,
                "status": m.group(1),
                "title": m.group(2),
                # 未学习的 KP 建账时被自动排了次日到期，那不是真欠账；
                # 导出时不给到期日，免得仪表盘一片假红（Ben 2026-11-23 定）
                "next_review": (m.group(3) or "") if m.group(1) != "未学习" else "",
            })
    return kps


def parse_brief(text):
    info = {"stuck_open": 0, "stuck_old": 0, "mistakes": []}
    # brief 的卡点行文案会变（现行： 「卡点池: 未销 6（其中 open 躺超 10 天 0）」），
    # 两个数字分开抓，文案微调不再整行失配、静默归零。
    m = re.search(r"卡点池: 未销 (\d+)", text)
    if m:
        info["stuck_open"] = int(m.group(1))
    m = re.search(r"躺超 10 天 (\d+)", text)
    if m:
        info["stuck_old"] = int(m.group(1))
    in_mistakes = False
    for line in text.splitlines():
        if line.startswith("错题分类统计"):
            in_mistakes = True
            continue
        if in_mistakes:
            mm = re.match(r"\s+(.+): (\d+)", line)
            if mm:
                info["mistakes"].append({"category": mm.group(1), "count": int(mm.group(2))})
            elif line.strip():
                in_mistakes = False
    return info


def parse_vocab_stats(text):
    tiers = []
    total = {}
    m = re.search(r"总词数 (\d+)，已开始学 (\d+)，未学 (\d+)，今日到期 (\d+)", text)
    if m:
        total = {"total": int(m.group(1)), "learned": int(m.group(2)),
                 "unlearned": int(m.group(3)), "due_today": int(m.group(4))}
    for line in text.splitlines():
        m = re.match(r"(.+?)：共 (\d+)，已学 (\d+)，未学 (\d+)", line)
        if m:
            tiers.append({"name": m.group(1), "total": int(m.group(2)),
                          "learned": int(m.group(3)), "unlearned": int(m.group(4))})
    return total, tiers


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
    today_raw = run(["scripts/vocab.py", "today"])
    try:
        vtoday = json.loads(today_raw)
    except Exception:
        vtoday = {}
    due_raw = run(["scripts/learn.py", "due", "--n", "500"])
    kp_due_count = len([ln for ln in due_raw.splitlines()
                        if ln.strip().startswith("-") and "（未学习）" not in ln])

    by_subject = {}
    for kp in kps:
        by_subject.setdefault(kp["subject"], []).append(kp)
    status_counts = {}
    for kp in kps:
        status_counts[kp["status"]] = status_counts.get(kp["status"], 0) + 1

    calendar = []
    for item in CALENDAR:
        d = date.fromisoformat(item["date"])
        calendar.append({**item, "days_left": (d - TODAY).days})

    snapshot = {
        "generated_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
        "target": TARGET,
        "calendar": calendar,
        "kp": {
            "total": len(kps),
            "status_counts": status_counts,
            "due_count": kp_due_count,
            "by_subject": by_subject,
        },
        "vocab": {
            **vtotal,
            "tiers": vtiers,
            "new_quota_today": vtoday.get("valve_cap", 14),
            "load_count": vtoday.get("load_count", 0),
            "rev_due": len(vtoday.get("rev_due", [])),
            "rev_new": len(vtoday.get("rev_new", [])),
        },
        "stuck": {"open": binfo["stuck_open"], "old_over_10d": binfo["stuck_old"]},
        "mistakes": binfo["mistakes"],
        "today_tasks": [
            {"name": "单词到期复习", "detail": f"{vtotal.get('due_today', 0)} 个到期（含反向卡），先清这个"},
            {"name": "单词新词", "detail": f"今日额度 {vtoday.get('valve_cap', 14)} 个，按真题层顺序抽（层1优先）"},
            {"name": "知识点到期回炉", "detail": f"{kp_due_count} 个知识点到期" if kp_due_count else "今天没有到期知识点"},
            {"name": "晚间场", "detail": "顺序：开场报时长 + 目录抽问 → 卡点拆解 → 轮换槽（到期回炉 + 当晚的周定额） → 混题 → 计算机 → 补单词账"},
            {"name": "午睡", "detail": "13:00 眯 15 分钟，趴下前先定闹钟"},
        ],
        "weekly": [
            {"name": "英语定额", "detail": "翻译 2 小段 + 选词填空 2 组 + 限时阅读 1 篇 + 七选五 1 篇 + 语法线至少过 1 条（词性判断优先）"},
            {"name": "计算机定额", "detail": "2 套题量，其中 1 套专练操作题+多选"},
            {"name": "语文", "detail": "作文一段 + 应用文 1 个文种 + 基础盘滚动"},
            {"name": "高数证明骨架", "detail": "每周 1 次（拉格朗日 + 单调性证不等式 + 泰勒两点展开，三条轮换；泰勒低权重，隔轮一次）"},
            {"name": "延迟回测 + 盲测", "detail": "回测上周做对的 3–5 题；盲测名额 1 个（练习中满 7 天的最老 KP）"},
            {"name": "每周验腿", "detail": "当周最后一场收尾：冷测通过率、延迟回测、卡点余量、基础盘进度、定额完成情况"},
            {"name": "每月两件", "detail": "单词冷测 1 次 + 大作文整篇限时 1 次；半月复盘查日期，超四周没做排进下一周"},
        ],
        "governance": [
            {"name": "半月复盘", "detail": "下一次 2026-12-04 晚，Muse 拉数据出调整单，Ben 拍板才改"},
            {"name": "大纲盯守", "detail": "每天早晨自动查省考试院，2027 大纲一出自动对账"},
            {"name": "备份", "detail": "每周三中午自动备份账本 + 导出离线单词包"},
            {"name": "断档盯守", "detail": "48 小时无学习动静询问一次；满 3 天自动省电模式"},
        ],
    }
    out = BASE / "data/dashboard.json"
    out.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps({"ok": True, "kp_total": len(kps), "path": str(out)}))


if __name__ == "__main__":
    sys.exit(main())
