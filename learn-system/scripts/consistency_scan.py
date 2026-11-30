#!/usr/bin/env python3
"""口径一致性扫描（2026-11-30 建，第 5 点候选 A 落地）。

借软件工程 CI 的做法：定期 grep 系统文件里的旧口径关键词，发现一处报告一处，
只报告、不自动改（改不改由人裁）。直治复盘根因三（同一规则多处复述、改一处漏四处）。

用法：.venv/bin/python scripts/consistency_scan.py
输出：每条命中一行「文件:行号: 命中的旧口径 — 行内容」；无命中打印「口径扫描：无命中」。
退出码恒 0（命中不是脚本失败）；脚本自身出错才走 fail() 退出 1（失败必须出声）。
"""
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent  # learn-system/
HOME = Path.home()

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
    # 知识树总数现行 248；旧数 241 出现在规则文件里即报
    ("知识树旧总数 241", re.compile(r"241"), None),
]

CANONICAL_PRIORITY = "计算机＞英语＞数学＞语文"

# 行内带这些词的是在记录「某旧口径已废除」，属于历史注记、不是现行口径，跳过免得每周误报
HISTORY_MARKERS = ("废除", "作废", "已删")


def main():
    hits = []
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
    if hits:
        print(f"口径扫描：命中 {len(hits)} 处（只报告不自动改，逐条核对后再裁）")
        for h in hits:
            print(" -", h)
    else:
        print("口径扫描：无命中")


if __name__ == "__main__":
    main()
