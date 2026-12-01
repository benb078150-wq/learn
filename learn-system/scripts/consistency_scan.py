#!/usr/bin/env python3
"""口径一致性扫描（2026-11-30 建，第 5 点候选 A 落地）。

借软件工程 CI 的做法：定期 grep 系统文件里的旧口径关键词，发现一处报告一处，
只报告、不自动改（改不改由人裁）。直治复盘根因三（同一规则多处复述、改一处漏四处）。

2026-12-01 晋升（定稿第一批）：①漂移计数脚本化——每次跑把命中总数与分规则数
落进 data/drift_log.json 并与上次对比打印增减，不再靠周三整理时人工数；
②MEMORY 无来源条目检查——顶层条目里没有年份标记的单列报告（写入来源必填的
事后 lint，报告口径，不阻塞）。

用法：.venv/bin/python scripts/consistency_scan.py
输出：每条命中一行「文件:行号: 命中的旧口径 — 行内容」；无命中打印「口径扫描：无命中」；
末尾打印漂移计数（本次 N、上次 M、增减）与 MEMORY 疑似无来源条目数。
退出码恒 0（命中不是脚本失败）；脚本自身出错才走 fail() 退出 1（失败必须出声）。
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent  # learn-system/
HOME = Path.home()
TZ = ZoneInfo("Asia/Shanghai")
DRIFT_LOG = BASE / "data" / "drift_log.json"
MEMORY_MD = HOME / "MEMORY.md"

# 扫描范围：规则类活文件。排除 .bak、审计/存档类历史文件（那里出现旧口径是记录，不是口径）。
SCAN_FILES = []
for d in [HOME / "workspace/custom-skills/learn",
          HOME / "workspace/custom-skills/two-legs-study-protocol"]:
    SCAN_FILES += [p for p in d.rglob("*.md") if ".bak" not in p.name]
SCAN_FILES += [HOME / "AGENTS.md"]

PROTOCOL = HOME / "workspace/custom-skills/two-legs-study-protocol/SKILL.md"
COMPUTER_MD = HOME / "workspace/custom-skills/learn/subjects/computer.md"


def fail(msg):
    print(f"[失败] consistency_scan: {msg}", file=sys.stderr)
    sys.exit(1)


# 每条规则：(名称, 正则, 允许出现的文件集合 or None=处处不许)
RULES = [
    # 背词旧流程只许在协议第四节原文与计算机概念点自己的规矩里出现；
    # learn 技能其他文件再出现就是复述回潮（单一出处，2026-11-30 定）
    ("背词旧流程表述（单一出处违规）", re.compile(r"第三次才揭晓|第三次揭晓"),
     {str(PROTOCOL), str(COMPUTER_MD)}),
    # 复习优先级现行口径：计算机＞英语＞数学＞语文；任何别的四科排序串出现即报
    ("非现行四科优先级排序", re.compile(
        r"(计算机|英语|数学|语文)[＞>](计算机|英语|数学|语文)[＞>]"
        r"(计算机|英语|数学|语文)[＞>](计算机|英语|数学|语文)"),
     None),  # 现行串在下方单独放行
    # 冷测 150 词门槛已废除（第五轮审计改：已学过 40 即可抽）
    ("冷测旧门槛 150", re.compile(r"冷测[^。\n]{0,20}150|150[^。\n]{0,10}冷测"), None),
    # 知识树总数现行 249（2026-11-30 晚时点，以 learn.py brief 实测为准）；旧数 241 出现在规则文件里即报
    ("知识树旧总数 241", re.compile(r"241"), None),
]

CANONICAL_PRIORITY = "计算机＞英语＞数学＞语文"

# 行内带这些词的是在记录「某旧口径已废除」，属于历史注记、不是现行口径，跳过免得每周误报
HISTORY_MARKERS = ("废除", "作废", "已删")


def record_drift(total: int, by_rule: dict) -> str:
    """漂移计数落盘＋与上次对比（2026-12-01 脚本化，此前靠周三人工数）。"""
    history = []
    if DRIFT_LOG.exists():
        try:
            history = json.loads(DRIFT_LOG.read_text(encoding="utf-8"))
            if not isinstance(history, list):
                history = []
        except Exception as e:
            fail(f"drift_log.json 损坏: {e}")
    prev = history[-1]["total"] if history else None
    history.append({
        "ts": datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "total": total,
        "by_rule": by_rule,
    })
    DRIFT_LOG.write_text(json.dumps(history, ensure_ascii=False, indent=1), encoding="utf-8")
    back = json.loads(DRIFT_LOG.read_text(encoding="utf-8"))
    if back != history:
        fail("drift_log.json 写入回读不一致")
    if prev is None:
        return f"漂移计数：本次 {total} 处（首次记录，无上次可比）"
    delta = total - prev
    sign = f"+{delta}" if delta > 0 else str(delta)
    return f"漂移计数：本次 {total} 处，上次 {prev} 处，增减 {sign}"


LARGE_FILE_LIMIT = 1048576
LARGE_FILE_WHITELIST = {"data/dict/ecdict.csv"}  # 基线存量，D2 不重写历史，只堵新增
# D2 之前就装入的技能素材目录（last30days 演示素材，2026-11-26 随技能装入）：
# 按存量放行，目录内再新增大文件仍会报（只放行下列已登记的 5 个文件）
LARGE_FILE_WHITELIST_FILES = {
    "last30days/assets/aging-portrait.jpeg",
    "last30days/assets/claude-code-rap.mp3",
    "last30days/assets/dog-as-human.png",
    "last30days/assets/dog-original.jpeg",
    "last30days/assets/swimmom-mockup.jpeg",
}


def check_large_files() -> list:
    """两仓已跟踪大文件检查（D2 的本机执行形态，2026-12-01）：
    本机 git 钩子被运行环境隔离、从不执行，pre-commit 拦不住；
    改由本扫描兜底报告新增大文件（存量 ecdict.csv 白名单放行）。"""
    import subprocess
    out = []
    for repo in [BASE, HOME / "workspace/custom-skills"]:
        try:
            files = subprocess.run(["git", "-C", str(repo), "ls-files"],
                                   capture_output=True, text=True, timeout=30)
            if files.returncode != 0:
                fail(f"git ls-files 失败于 {repo}: {files.stderr.strip()[:100]}")
            for rel in files.stdout.splitlines():
                if rel in LARGE_FILE_WHITELIST or rel in LARGE_FILE_WHITELIST_FILES:
                    continue
                p = repo / rel
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                if size > LARGE_FILE_LIMIT:
                    out.append(f"{repo.name}/{rel}: {size} 字节（>1MB，未登记的大文件）")
        except Exception as e:
            fail(f"大文件检查异常于 {repo}: {e}")
    return out


def check_memory_sources() -> list:
    """MEMORY 顶层条目无年份标记 = 疑似无来源（报告口径，2026-12-01）。"""
    try:
        lines = MEMORY_MD.read_text(encoding="utf-8").splitlines()
    except Exception as e:
        fail(f"读不了 {MEMORY_MD}: {e}")
    out = []
    for i, line in enumerate(lines, 1):
        if line.startswith("- ") and not re.search(r"20\d{2}", line):
            out.append(f"{MEMORY_MD}:{i}: {line.strip()[:80]}")
    return out


def main():
    hits = []
    by_rule = {}
    for path in SCAN_FILES:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except Exception as e:
            fail(f"读不了 {path}: {e}")
        for i, line in enumerate(lines, 1):
            if any(m in line for m in HISTORY_MARKERS):
                continue
            for name, pat, allowed in RULES:
                if not pat.search(line):
                    continue
                if name.startswith("非现行") and CANONICAL_PRIORITY in line:
                    continue  # 现行口径本身，放行
                if allowed is not None and str(path) in allowed:
                    continue
                hits.append(f"{path}:{i}: [{name}] {line.strip()[:100]}")
                by_rule[name] = by_rule.get(name, 0) + 1
    if hits:
        print(f"口径扫描：命中 {len(hits)} 处（只报告不自动改，逐条核对后再裁）")
        for h in hits:
            print(" -", h)
    else:
        print("口径扫描：无命中")
    print(record_drift(len(hits), by_rule))
    nosrc = check_memory_sources()
    print(f"MEMORY 无来源检查：顶层条目中无年份标记 {len(nosrc)} 条（疑似无来源，逐条补时点或确认豁免）")
    for h in nosrc:
        print(" -", h)
    big = check_large_files()
    print(f"大文件存量检查：两仓未登记的 >1MB 已跟踪文件 {len(big)} 个（已登记存量除外）")
    for h in big:
        print(" -", h)


if __name__ == "__main__":
    main()
