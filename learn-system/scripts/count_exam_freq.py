#!/usr/bin/env python3
"""真题原卷词频重数脚本（2026-12-01 入口收紧后重建，定稿第二批）。

为什么重建：2026-11-20 的一次性计数脚本已佚失，且当年出过「拿解析卷顶原卷」
的事故（AGENTS.md 硬规矩：真题类统计必须以原卷为准）。本脚本把入口钉死：
- 只读真题存档里六年官方原卷的转写 paper.txt（2021–2026 英语），目录写死，
  一模、解析卷、答案册一律不收；预期文件缺任何一份立即非零退出。
- 运行第一行先打印对象声明（数的是哪些文件、词表来自哪），声明与计数同行出现，
  日后任何人引用这份数，先看见它数的是什么。
- 默认只写预览文件并与现行 exam_freq_original.csv 对账打印差异；
  加 --write 才覆写现行文件（覆写后回读校验行数）。

用法:
  count_exam_freq.py            预览＋对账（不覆写现行 CSV）
  count_exam_freq.py --write    覆写 data/exam_freq_original.csv
输出 CSV 格式与现行一致: word,years_covered,total_count,years(分号分隔)
"""
import csv
import os
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
# 入口写死为真题存档原卷目录；环境变量只供回归测试指向假目录验「缺卷即拒」，日常运行不设
ARCHIVE = Path(os.environ.get("EXAM_ARCHIVE_DIR",
                              str(Path.home() / "workspace/goals/goal/files/真题存档")))
YEARS = [2021, 2022, 2023, 2024, 2025, 2026]
WORDLIST = BASE / "data" / "tiers.csv"
CURRENT = BASE / "data" / "exam_freq_original.csv"
PREVIEW = BASE / "data" / "exam_freq_original.preview.csv"


def fail(msg):
    print(f"[失败] count_exam_freq: {msg}", file=sys.stderr)
    sys.exit(1)


def load_papers() -> dict:
    papers = {}
    for y in YEARS:
        p = ARCHIVE / f"{y}-英语" / "paper.txt"
        if not p.exists():
            fail(f"原卷转写缺失: {p}（预期六年官方原卷，缺一份就不许数）")
        text = p.read_text(encoding="utf-8")
        # 绊线：路径由本脚本按「{年}-英语/paper.txt」构造、文件名恒为 paper.txt，
        # 旧版查 p.name 里的「解析」永远不成立（2026-12-06 dsh 终审附注点名）。
        # 改查整条路径：哪天存档目录改名或混入解析卷目录，这道绊线才会响。
        if "解析" in str(p) or "答案" in str(p):
            fail(f"入口收紧违规: {p} 不是原卷")
        papers[y] = text.lower()
    return papers


def load_words() -> list:
    if not WORDLIST.exists():
        fail(f"词表不存在: {WORDLIST}")
    words = []
    with open(WORDLIST, encoding="utf-8") as f:
        for row in csv.reader(f):
            if row and row[0].strip():
                words.append(row[0].strip().lower())
    if not words:
        fail("词表读出 0 个词")
    return words


def count_word(word: str, text: str) -> int:
    # 首尾独立单引号放行（O06）：先去掉不夹在字母间的引号（'word' 的引语引号），
    # 保留 don't 类缩写内撇号；否则被引号包住的词会被词界正则误杀、永远数不到。
    text = re.sub(r"(?<![a-z])'|'(?![a-z])", " ", text)
    # 词界匹配：两侧不能是字母/撇号（don't 一类按整词在文本里出现才算）
    pat = re.compile(r"(?<![a-z'])" + re.escape(word) + r"(?![a-z'])")
    return len(pat.findall(text))


def main():
    write = "--write" in sys.argv
    papers = load_papers()
    words = load_words()
    # 对象声明：永远的第一行输出（R1 的代码化——先声明数的是什么，再给数）
    print(f"[对象声明] 原卷转写 {len(papers)} 份: "
          + ", ".join(f"{y}-英语/paper.txt" for y in YEARS)
          + f"（目录 {ARCHIVE}，只收官方原卷、一模与解析不收）；"
          + f"词表 {WORDLIST.name} 共 {len(words)} 词")
    rows = []
    for w in words:
        years_hit, total = [], 0
        for y in YEARS:
            n = count_word(w, papers[y])
            if n:
                years_hit.append(y)
                total += n
        rows.append((w, len(years_hit), total, ";".join(str(y) for y in years_hit)))
    out_path = CURRENT if write else PREVIEW
    with open(out_path, "w", encoding="utf-8", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["word", "years_covered", "total_count", "years"])
        wr.writerows(rows)
    back = out_path.read_text(encoding="utf-8").splitlines()
    if len(back) != len(words) + 1:
        fail(f"写入回读失败: {out_path} 应有 {len(words) + 1} 行，实有 {len(back)} 行")
    print(f"[ok] 已写 {out_path}（{len(rows)} 词，回读行数核对通过）")
    # 与现行 CSV 对账（预览模式）：共有词的 years_covered 一致率
    if not write and CURRENT.exists():
        cur = {}
        with open(CURRENT, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                cur[row["word"]] = int(row["years_covered"])
        shared = [(w, yc) for (w, yc, _t, _ys) in rows if w in cur]
        agree = sum(1 for w, yc in shared if cur[w] == yc)
        diff = [(w, cur[w], yc) for (w, yc) in shared if cur[w] != yc]
        print(f"[对账] 与现行 CSV 共有词 {len(shared)} 个，years_covered 一致 {agree} 个"
              f"（{agree / max(len(shared), 1):.1%}），不一致 {len(diff)} 个")
        for w, old, new in diff[:15]:
            print(f"  - {w}: 现行 {old} 年 vs 本次 {new} 年")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        print(f"[失败] count_exam_freq 自身异常: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
