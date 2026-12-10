#!/usr/bin/env python3
"""生产解释器 FSRS 评分能力自查（防丢线，2026-12-10 Ben 批）。

背景：2026-12-10 上午发现协调员用 venv 解释器验出 FSRS 全绿，但当时生产
调用的解释器 /usr/bin/python3 根本没装 py-fsrs，review_card 当场抛错。同日
13:40 复发：上午装进系统站点的 py-fsrs 中午就被 VM 替换清掉，单测 13 项失败。
根治（2026-12-10，Ben 授权“你看着来”）：生产解释器迁入 ~/workspace 的 venv
（/home/hatch/workspace/venvs/learn-prod/bin/python，fsrs==6.3.3+tzdata 装在
venv 里，VM 替换不丢）；系统解释器 /usr/bin/python3 不再是生产解释器。
本脚本每天跑一次，只自查、不评分、不写账本、不碰数据库。跑本脚本必须用生产
解释器（venv），拿系统解释器跑、绿了也白验。

检查（走生产路径原样）：
  1. core.fsrs_adapter.HAS_PY_FSRS 必须为 True；
  2. 新卡评 Good(3) 后 stability≈2.3065、difficulty≈2.1181（2026-12-10
     生产解释器实测锚点，容差 ±0.01）。

退出码：0=通过（打印 PASS+实测值）；1=失败（打印 FAIL+原因）。失败必须出声，
不许吞成 0。只报，不自行重装库。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

# 锚点：2026-12-10 生产解释器（fsrs==6.3.3）实测；venv 迁入当日重验一致。
EXPECTED_GOOD_STABILITY = 2.3065
EXPECTED_GOOD_DIFFICULTY = 2.1181
TOLERANCE = 0.01


def check_fsrs(adapter) -> tuple[bool, str]:
    """对给定的 fsrs_adapter 做两项检查，返回 (通过与否, 说明)。"""
    if not getattr(adapter, "HAS_PY_FSRS", False):
        return False, "HAS_PY_FSRS=False：生产解释器里没有 py-fsrs，评分会被拒"
    try:
        new_json, _due = adapter.review_card(adapter.new_card_json(), 3)
    except RuntimeError as exc:
        return False, f"review_card 抛错：{exc}"
    data = json.loads(new_json)
    stability = data.get("stability")
    difficulty = data.get("difficulty")
    if stability is None or difficulty is None:
        return False, "评完卡没有 stability/difficulty，不是真 FSRS 卡"
    if (
        abs(float(stability) - EXPECTED_GOOD_STABILITY) > TOLERANCE
        or abs(float(difficulty) - EXPECTED_GOOD_DIFFICULTY) > TOLERANCE
    ):
        return (
            False,
            f"锚点对不上：新卡 Good 后 S={stability} D={difficulty}，"
            f"期望 S≈{EXPECTED_GOOD_STABILITY} D≈{EXPECTED_GOOD_DIFFICULTY}",
        )
    return True, f"新卡 Good 后 S={stability} D={difficulty}，与锚点一致"


def main() -> int:
    from core import fsrs_adapter  # noqa: E402

    ok, detail = check_fsrs(fsrs_adapter)
    print(("PASS " if ok else "FAIL ") + detail)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
