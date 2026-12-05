#!/usr/bin/env python3
"""判定门（2026-12-02 晚 Ben 定，治「抢跑」）：Ben 答完一项，Muse 必须
先给判定再出下一题；判定不落盘不算数。本脚本是判定记录的唯一落盘口：
每判一项当场 hit 一条，写 data/verdict_log/<日期>.jsonl 并回读核对。
收尾对账 closing_check 第 6 类按「当天 attempt 数 vs 判定记录数」对账，
少一条拦收尾——没判定就往下走，收工时必然露馅。

事故出处：2026-12-02 晚计算机第三块，Ben 答「菱形对应选择」答对了，
Muse 没给判定就跳进下一格，Ben 当场指出「你还没说我对还是错呢」
「这个和少流程一样严重」。此前同族：2026-12-01 背词 young 抢答。
流程原文（先判定行→落盘→才许下一题）只在 exercise-session 技能
「判定门」一节，本脚本只管落盘与计数，不复述流程。

用法:
  verdict_gate.py hit "<项>" <right|wrong> [备注]
  verdict_gate.py count [YYYY-MM-DD]
失败必须出声：写入回读不一致非零退出，不许静默装正常。
"""
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")
LOG_DIR = BASE / "data" / "verdict_log"


def today_str() -> str:
    return datetime.now(TZ).date().isoformat()


def log_path(day: str) -> Path:
    return LOG_DIR / f"{day}.jsonl"


def read_entries(day: str) -> list:
    """严格读：任一坏行即退出 2（count/审计口径，坏行必须大声）。"""
    p = log_path(day)
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            print(f"[失败] 判定记录有坏行（{p.name}）: {line[:80]}", file=sys.stderr)
            sys.exit(2)
    return out


def read_entries_tolerant(day: str) -> tuple:
    """容忍读（只供 hit 的写入回读）：跳过坏行、只报警告不退出，
    核对本次写入是否落盘。旧版 hit 复用严格读，一行坏行会让此后每次
    hit 都失败（本次写入明明已落盘）——坏行是数据质量问题，应由
    count 审计时大声，不该堵住当场判定（2026-12-03 盲检 B10 修）。"""
    p = log_path(day)
    if not p.exists():
        return [], 0
    out, n_bad = [], 0
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            n_bad += 1
    return out, n_bad


def cmd_hit(item: str, verdict: str, note: str) -> int:
    if verdict not in ("right", "wrong"):
        print(f"[失败] 判定只能是 right 或 wrong，收到: {verdict}", file=sys.stderr)
        return 1
    day = today_str()
    now = datetime.now(TZ)
    entry = {"ts": now.strftime("%Y-%m-%d %H:%M:%S"), "item": item,
             "verdict": verdict, "note": note}
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    p = log_path(day)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    entries, n_bad = read_entries_tolerant(day)
    if not entries or entries[-1] != entry:
        print("[失败] 判定写入回读不一致", file=sys.stderr)
        return 2
    if n_bad:
        print(f"[警告] 判定记录有 {n_bad} 行坏行（不影响本次落盘），请人工检查 {p.name}，count 仍会因此报错",
              file=sys.stderr)
    print(f"[回读] 判定已落盘: {item} → {verdict}（{day} 第 {len(entries)} 条）")
    return 0


def cmd_count(day: str) -> int:
    entries = read_entries(day)
    print(f"{day} 判定记录 {len(entries)} 条")
    for e in entries:
        print(f"  {e.get('ts', '')} {e.get('item', '')} → {e.get('verdict', '')}")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print("用法: verdict_gate.py hit \"<项>\" <right|wrong> [备注] | count [YYYY-MM-DD]",
              file=sys.stderr)
        return 1
    if args[0] == "hit":
        if len(args) < 3:
            print("用法: verdict_gate.py hit \"<项>\" <right|wrong> [备注]", file=sys.stderr)
            return 1
        return cmd_hit(args[1], args[2], args[3] if len(args) > 3 else "")
    if args[0] == "count":
        day = args[1] if len(args) > 1 else today_str()
        try:
            datetime.fromisoformat(day)
        except ValueError:
            print(f"[失败] 日期格式不对: {day}", file=sys.stderr)
            return 1
        return cmd_count(day)
    print(f"[失败] 未知子命令: {args[0]}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(f"[失败] verdict_gate 自身异常: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
