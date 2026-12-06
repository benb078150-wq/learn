#!/usr/bin/env python3
"""周定额单一出处·最小版（2026-12-03 Ben 拍板，盲检待裁 R3 落地）。

真源：data/weekly_quota.json（带 effective_date）。协议第二节、相关任务书
（biweekly-plan-review、daily-todo-refresh）里的定额段是「生成段」——夹在
<!-- weekly-quota:begin --> 与 <!-- weekly-quota:end --> 标记之间，由本脚本
从 JSON 生成，勿手改；改定额先改 JSON 再跑本脚本。
Notion「每周要做」页读不了 JSON：本脚本把它的定额段产出为待同步文本
data/weekly_quota_notion.md，Notion 本身仍走既有同步路更新，不新开通道。

失败纪律：JSON 读不出来（损坏/缺字段）→ 大声报错，把 .bak 的上一版回退
写回 JSON 并非零退出，绝不读空、绝不拿空定额生成。每次成功同步后把
当前 JSON 存为 .bak。目标文件缺标记 → 大声报错列出该文件，不许静默跳过。

用法:
  quota_sync.py            生成全部目标（协议＋任务书＋Notion 待同步文本）
  quota_sync.py --check    只核对：各处生成段与 JSON 渲染是否一致（退出码 0/1）
环境变量（回归演练用，默认走活路径）:
  QUOTA_PROTOCOL_PATH / QUOTA_CRON_FILES（os.pathsep 分隔）/ QUOTA_NOTION_OUT
"""
import json
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
JSON_PATH = BASE / "data" / "weekly_quota.json"
BAK_PATH = BASE / "data" / "weekly_quota.json.bak"
BEGIN = "<!-- weekly-quota:begin -->"
END = "<!-- weekly-quota:end -->"


class QuotaError(Exception):
    pass


def _targets() -> dict:
    home = Path.home()
    proto = os.environ.get(
        "QUOTA_PROTOCOL_PATH",
        str(home / "workspace/custom-skills/two-legs-study-protocol/SKILL.md"))
    crons_env = os.environ.get("QUOTA_CRON_FILES")
    if crons_env:
        crons = [p for p in crons_env.split(os.pathsep) if p]
    else:
        cdir = home / "workspace/goals/goal/crons"
        crons = [str(cdir / "hourly/biweekly-plan-review__interval@336h.md"),
                 str(cdir / "daily/daily-todo-refresh__daily@07:18:08.md")]
    notion = os.environ.get("QUOTA_NOTION_OUT",
                            str(BASE / "data" / "weekly_quota_notion.md"))
    return {"protocol": Path(proto), "crons": [Path(p) for p in crons],
            "notion": Path(notion)}


def _validate_quota(data):
    """结构校验（2026-12-07 审计 B18）：只验「字段在不在」不够—— quotas
    必须是 非空 list、每条必须含非空字符串 label/items/per，否则 load 成功
    后 render_block 会在下游抛 KeyError、绕过 .bak 回退。主文件与 .bak
    回退分支共用同一把尺。"""
    if not isinstance(data, dict) or not isinstance(data.get("effective_date"), str) \
            or not data["effective_date"].strip():
        raise ValueError("缺 effective_date 字段")
    quotas = data.get("quotas")
    if not isinstance(quotas, list) or not quotas:
        raise ValueError("quotas 必须是非空列表")
    for idx, item in enumerate(quotas):
        if not isinstance(item, dict):
            raise ValueError(f"quotas[{idx}] 必须是对象")
        for k in ("label", "items", "per"):
            if not isinstance(item.get(k), str) or not item[k].strip():
                raise ValueError(f"quotas[{idx}] 缺有效字段 {k}")
    return data


def load_quota() -> dict:
    """读真源。读失败：回退 .bak 上一版并抛 QuotaError（不许读空）。"""
    try:
        data = json.loads(JSON_PATH.read_text(encoding="utf-8"))
        return _validate_quota(data)
    except Exception as e:
        restored = False
        if BAK_PATH.exists():
            try:
                bak = _validate_quota(json.loads(BAK_PATH.read_text(encoding="utf-8")))
                JSON_PATH.write_text(
                    json.dumps(bak, ensure_ascii=False, indent=1),
                    encoding="utf-8")
                restored = True
            except Exception:
                restored = False
        raise QuotaError(
            f"weekly_quota.json 读取失败: {e}；"
            + ("已回退 .bak 上一版" if restored else ".bak 也不可用，未回退"))


def render_block(q: dict) -> str:
    """生成段正文（不含标记行本身）。协议与任务书共用同一渲染，保证同文。"""
    lines = [f"（周定额表 · 由 weekly_quota.json 生成，勿手改；改定额先改 JSON、"
             f"再跑 quota_sync.py。生效日期：{q['effective_date']}）"]
    for item in q["quotas"]:
        lines.append(f"- {item['label']}：{item['items']}（每{item['per']}）")
    if q.get("spread"):
        lines.append(f"- 摊分：{q['spread']}")
    return "\n".join(lines)


def render_notion(q: dict) -> str:
    lines = [f"周定额（由 weekly_quota.json 生成，勿手改；生效日期：{q['effective_date']}）", ""]
    for item in q["quotas"]:
        lines.append(f"- {item['label']}：{item['items']}（每{item['per']}）")
    if q.get("spread"):
        lines.append(f"- 摊分：{q['spread']}")
    return "\n".join(lines) + "\n"


def _extract_block(text: str):
    """返回标记之间的正文；无标记返回 None。"""
    i = text.find(BEGIN)
    j = text.find(END)
    if i < 0 or j < 0 or j <= i:
        return None
    return text[i + len(BEGIN):j].strip("\n")


def _replace_block(text: str, block: str) -> str:
    i = text.find(BEGIN)
    j = text.find(END)
    return text[:i + len(BEGIN)] + "\n" + block + "\n" + text[j:]


def collect_mismatches() -> list:
    """只读核对：各目标的生成段与 JSON 渲染不一致的清单（空 = 全一致）。
    closing_check 第 8 类检查复用本函数。目标不存在/无标记也算不一致。"""
    q = load_quota()
    block = render_block(q)
    t = _targets()
    out = []
    for path in [t["protocol"], *t["crons"]]:
        if not path.exists():
            out.append(f"{path.name}: 文件不存在")
            continue
        cur = _extract_block(path.read_text(encoding="utf-8"))
        if cur is None:
            out.append(f"{path.name}: 缺 weekly-quota 生成段标记")
        elif cur != block:
            out.append(f"{path.name}: 定额段与真源不一致")
    if not t["notion"].exists():
        out.append(f"{t['notion'].name}: Notion 待同步文本不存在")
    elif t["notion"].read_text(encoding="utf-8") != render_notion(q):
        out.append(f"{t['notion'].name}: Notion 待同步文本与真源不一致")
    return out


def cmd_sync() -> int:
    try:
        q = load_quota()
    except QuotaError as e:
        print(f"[失败] {e}", file=sys.stderr)
        return 1
    block = render_block(q)
    t = _targets()
    errors = []
    for path in [t["protocol"], *t["crons"]]:
        if not path.exists():
            errors.append(f"{path}: 文件不存在")
            continue
        text = path.read_text(encoding="utf-8")
        if _extract_block(text) is None:
            errors.append(f"{path}: 缺 weekly-quota 生成段标记，先人工放标记再同步")
            continue
        new = _replace_block(text, block)
        if new != text:
            path.write_text(new, encoding="utf-8")
            if _extract_block(path.read_text(encoding="utf-8")) != block:
                errors.append(f"{path}: 写入回读不一致")
            else:
                print(f"[ok] 已生成定额段: {path}")
        else:
            print(f"[ok] 定额段已是最新: {path}")
    notion_text = render_notion(q)
    if not t["notion"].exists() or t["notion"].read_text(encoding="utf-8") != notion_text:
        t["notion"].write_text(notion_text, encoding="utf-8")
        print(f"[ok] Notion 待同步文本已产出: {t['notion']}（Notion 页由既有同步路带走）")
    else:
        print(f"[ok] Notion 待同步文本已是最新: {t['notion']}")
    if errors:
        for e in errors:
            print(f"[失败] {e}", file=sys.stderr)
        return 1
    BAK_PATH.write_text(json.dumps(q, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"[ok] 真源备份已更新: {BAK_PATH.name}（effective_date {q['effective_date']}）")
    return 0


def cmd_check() -> int:
    try:
        mism = collect_mismatches()
    except QuotaError as e:
        print(f"[失败] {e}", file=sys.stderr)
        return 1
    if mism:
        for m in mism:
            print(f"[不一致] {m}")
        return 1
    print("[ok] 周定额三处与真源 weekly_quota.json 一致")
    return 0


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--check"]:
            sys.exit(cmd_check())
        if len(sys.argv) == 1:
            sys.exit(cmd_sync())
        print(__doc__)
        sys.exit(2)
    except SystemExit:
        raise
    except Exception as e:
        print(f"[失败] quota_sync 自身异常: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
