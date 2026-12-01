#!/usr/bin/env python3
"""把 learn 账本 + 单词账本导出成一份仪表盘快照 JSON（复习空间同步用）。

数据来源：learn.py brief / vocab.py stats / vocab.py today / learn.py due，
并解析 data/snapshots/status.md 的知识点清单。导出前会先跑 learn.py snap
重刷快照文件（派生文件）；不写任何账本表。
失败口径（2026-11-29 审计 K1）：任一子命令失败、或任一关键数字解析不到，
整个导出报错退出（退出码 1、原因打到 stderr），不许把失败吞成 0 或默认值
——2026-11-28 卡点池假 0 就是静默吞失败吞出来的。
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


def fail(msg):
    print(f"[失败] dashboard_export: {msg}", file=sys.stderr)
    sys.exit(1)


def run(args):
    out = subprocess.run(
        [str(BASE / ".venv/bin/python")] + args,
        capture_output=True, text=True, cwd=str(BASE),
    )
    if out.returncode != 0:
        # 子命令失败必须大声失败：此前只取 stdout、不查退出码、丢 stderr，
        # brief/stats/today 挂掉时解析结果全是 0/空，仪表盘看起来一切正常（审计 K1）
        err = (out.stderr or "").strip().splitlines()
        fail(f"子命令 {' '.join(args)} 退出码 {out.returncode}: {err[-1] if err else '无 stderr'}")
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
    if not kps:
        # N/A 口径（2026-12-01 定稿第一批）：账本里有两百多个 KP，快照解析出 0 个
        # 只可能是 status.md 格式变了或快照损坏——这是「没取到」不是「真零」，
        # 必须报错，不许把 0 推给仪表盘装正常（R3 空值判别）
        fail("status.md 里解析不到任何 KP，快照格式可能变了，先人工核对")
    return kps


def parse_brief(text):
    info = {"stuck_open": 0, "stuck_old": 0, "mistakes": []}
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
        # 错题区标题抓不到 = brief 文案变了；空列表会让仪表盘显示「没错题」，
        # 那是没取到、不是真零，报错（R3 空值判别，2026-12-01）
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
        fail("vocab today 的输出不是合法 JSON，导出中止（不许回落默认额度假装正常）")
    if "valve_cap" not in vtoday:
        fail("vocab today 的输出缺 valve_cap 字段，导出中止")
    for key in ("load_count", "rev_due", "rev_new"):
        if key not in vtoday:
            # 旧写法 .get(key, 0/[]) 把「字段没了」吞成 0，仪表盘看着正常其实没数；
            # today 的输出契约里这三个字段必有，缺了就是没取到，报错（R3，2026-12-01）
            fail(f"vocab today 的输出缺 {key} 字段，导出中止（不许拿 0 顶替没取到）")
    due_raw = run(["scripts/learn.py", "due", "--n", "500"])
    if "到期复习" not in due_raw:
        fail("learn due 的输出里找不到「到期复习」标题，due 文案可能变了，先人工核对")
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
            "new_quota_today": vtoday["valve_cap"],
            "load_count": vtoday["load_count"],
            "rev_due": len(vtoday["rev_due"]),
            "rev_new": len(vtoday["rev_new"]),
        },
        "stuck": {"open": binfo["stuck_open"], "old_over_10d": binfo["stuck_old"]},
        "mistakes": binfo["mistakes"],
        "today_tasks": [
            {"name": "单词到期复习", "detail": f"{vtotal['due_today']} 个到期（含反向卡），先清这个"},
            {"name": "单词新词", "detail": f"今日额度 {vtoday['valve_cap']} 个，按真题层顺序抽（层1优先）"},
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
