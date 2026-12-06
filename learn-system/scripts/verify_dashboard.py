#!/usr/bin/env python3
"""机械核对复习空间的实时快照与本地导出是否一致。

根因（2026-12-03 盲检定位）：dashboard-sync 的第 5 步核对一直靠执行者
肉眼读 getDashboard 输出再与 dashboard.json 对数。执行者多次读错——
把「计算机目标分 86」当成计算机 KP 条数、把「已讲解总数 30」当成高数
条数、再拿 249 减出语文 110，错数还报「核对一致」（02:28、20:28 两轮
均如此；01:28、03:28、10:28 轮亦有计算机/语文互窜的错数）。空间里的
数据本身一直是对的（22:28 实测 getDashboard 与本地导出逐项一致），错
在核对方式：人眼对数不可靠。

用法：
  .venv/bin/python scripts/verify_dashboard.py <getDashboard 输出存成的 JSON 文件>
文件格式：getDashboard 动作返回的 JSON（顶层含 snapshot，或直接就是 snapshot）。
比对项：generated_at、kp.total、kp.status_counts、kp.due_count、四科 by_subject 条数与明细、mock_exam（一模成绩段，2026-12-05 加入：空间存的快照若还没带上这段，就是同步没跟上，必须报出来，不许肉眼放行）；vocab/stuck/weekly/target/mistakes 五段全字段比对（O08 扩展：due_count、by_subject 明细与 mistakes 段原先不在核对内）。
任一项对不上 → 报错并退出码 1（不许报通过）；全对 → 打印 [核对] 通过并退出 0。
"""
import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent


def fail(msg):
    print(f"[失败] verify_dashboard: {msg}", file=sys.stderr)
    return 1


def main(argv) -> int:
    if len(argv) != 2:
        print("用法: verify_dashboard.py <getDashboard 输出 JSON 文件>", file=sys.stderr)
        return 2
    local_path = Path(os.environ.get("DASHBOARD_LOCAL") or (BASE / "data" / "dashboard.json"))
    if not local_path.exists():
        return fail(f"本地 {local_path} 不存在，先跑 dashboard_export.py")
    try:
        local = json.loads(local_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return fail(f"本地 dashboard.json 读不进来：{e}")
    try:
        live_raw = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        return fail(f"getDashboard 输出文件读不进来：{e}")
    live = live_raw.get("snapshot", live_raw) if isinstance(live_raw, dict) else live_raw
    if not isinstance(live, dict) or "kp" not in live:
        return fail("getDashboard 输出里找不到 snapshot.kp，文件格式不对")

    errors = []
    if live.get("generated_at") != local.get("generated_at"):
        errors.append(f"generated_at 对不上：空间 {live.get('generated_at')} vs 本地 {local.get('generated_at')}")
    lkp, vkp = local.get("kp", {}), live.get("kp", {})
    if vkp.get("total") != lkp.get("total"):
        errors.append(f"kp.total 对不上：空间 {vkp.get('total')} vs 本地 {lkp.get('total')}")
    if vkp.get("status_counts") != lkp.get("status_counts"):
        errors.append(f"status_counts 对不上：空间 {vkp.get('status_counts')} vs 本地 {lkp.get('status_counts')}")
    if vkp.get("due_count") != lkp.get("due_count"):
        errors.append(f"kp.due_count 对不上：空间 {vkp.get('due_count')} vs 本地 {lkp.get('due_count')}")
    lsub = {s: len(rows) for s, rows in (lkp.get("by_subject") or {}).items()}
    vsub = {s: len(rows) for s, rows in (vkp.get("by_subject") or {}).items()}
    if vsub != lsub:
        errors.append(f"分科条数对不上：空间 {vsub} vs 本地 {lsub}")
    if (vkp.get("by_subject") or {}) != (lkp.get("by_subject") or {}):
        errors.append("kp.by_subject 明细对不上：空间与本地导出的 KP 明细（标题/状态/下次复习）不一致")
    lm, vm = local.get("mock_exam"), live.get("mock_exam")
    if lm != vm:
        errors.append(f"mock_exam 对不上：空间 {vm} vs 本地 {lm}")
    # 核心批扩展核对：vocab / stuck / weekly / target 全字段防静默漂移
    # O08 扩展：mistakes 段同口径全字段比对
    for sec in ("vocab", "stuck", "weekly", "target", "mistakes"):
        if live.get(sec) != local.get(sec):
            errors.append(f"{sec} 段对不上：空间与本地导出不一致")
    if errors:
        for e in errors:
            print(f"[失败] {e}", file=sys.stderr)
        return 1
    print(f"[核对] getDashboard 与本地导出一致：generated_at {local.get('generated_at')}，"
          f"KP {lkp.get('total')}，分科 {lsub}，状态 {lkp.get('status_counts')}，"
          f"vocab/stuck/weekly/target/mistakes 全齐")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
