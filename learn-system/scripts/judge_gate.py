#!/usr/bin/env python3
"""判题门（2026-12-01 建，Ben 裁定「用代码卡试试」）。

治的事故：2026-12-01 Muse 判海纳第 8 题，只看题面（条件带积分等式）
就贴「积分中值定理找等值点」的标签，没真走题、没对台账——实际 Ben 的
F 构造直接收尾，压根不用积分中值定理。判错后 Ben 定：判题先走题、
再对台账，判断要用历年真题台账与出题规律的见识（MEMORY「判题毛病纠正」条）。

本脚本是那条规矩的代码门：Ben 问哪些题该写时，Muse 先把判题记录
（JSON）喂进来过门，四项齐全才许开口给结论。流程原文在
custom-skills/exercise-session/SKILL.md「判题门」节（单一出处）。

必填四项（缺一不可，空串/纯空白也算缺）：
  problem      题目简述
  worked_path  实际走通的关键步——门在哪、怎么收尾，不许只写方法名
  ledger_check 台账对账——引用的真题年份/题号/分值
  verdict      一句话结论（该做/不该做）

用法：.venv/bin/python scripts/judge_gate.py <记录.json>
      或 cat 记录.json | .venv/bin/python scripts/judge_gate.py
退出码：四项齐全 0；缺项 1（逐项点名缺什么）；输入读不到/JSON 坏 2。
不联网、不写数据库，只读这一份记录。
"""
import json
import sys

REQUIRED = ["problem", "worked_path", "ledger_check", "verdict"]


def fail(msg, code=2):
    print(f"[失败] judge_gate: {msg}", file=sys.stderr)
    sys.exit(code)


def main():
    if len(sys.argv) > 2:
        fail(f"参数过多：只要一个记录文件路径，收到 {sys.argv[1:]}")
    if len(sys.argv) == 2 and sys.argv[1] != "-":
        try:
            raw = open(sys.argv[1], encoding="utf-8").read()
        except OSError as e:
            fail(f"读不到记录文件 {sys.argv[1]}: {e}")
    else:
        raw = sys.stdin.read()
    if not raw.strip():
        fail("输入为空：没有收到判题记录 JSON")
    try:
        rec = json.loads(raw)
    except json.JSONDecodeError as e:
        fail(f"JSON 解析失败: {e}")
    if not isinstance(rec, dict):
        fail(f"记录必须是 JSON 对象，收到 {type(rec).__name__}")

    missing = [k for k in REQUIRED
               if not isinstance(rec.get(k), str) or not rec[k].strip()]
    if missing:
        print(f"[未通过] 判题记录缺 {len(missing)} 项：{', '.join(missing)}"
              f"——四项（{', '.join(REQUIRED)}）齐全才许给结论",
              file=sys.stderr)
        return 1
    print("[通过] 判题记录四项齐全：problem / worked_path / ledger_check / verdict")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(f"[失败] judge_gate 自身异常: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
