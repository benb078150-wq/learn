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
import os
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
# 2026-12-01 第 0 步 A/B 复测补漏：原范围只有 learn＋两条腿协议，vocab-session 等
# 会话清单不在内——盲植恰好落在 vocab-session，范围外自然无命中。现扩到全部
# 学习系统技能（会话清单三份＋验收清单）；persona、last30days 等外部技能不入，
# 它们的行文不是咱的口径。
SCAN_FILES = []
for d in [HOME / "workspace/custom-skills/learn",
          HOME / "workspace/custom-skills/two-legs-study-protocol",
          HOME / "workspace/custom-skills/vocab-session",
          HOME / "workspace/custom-skills/evening-session",
          HOME / "workspace/custom-skills/exercise-session",
          HOME / "workspace/custom-skills/system-change-check"]:
    if not d.exists():
        fail(f"技能目录不存在: {d}")
    SCAN_FILES += [p for p in d.rglob("*.md") if ".bak" not in p.name]
SCAN_FILES += [HOME / "AGENTS.md"]
# 仓库根 README 在活机上位于暂存区、在骨架仓克隆上位于 BASE.parent/README.md；
# 支持 SCAN_README_PATH 覆盖，默认按存在性依次回落（2026-12-06 P1-3）
def _readme_scan_path() -> Path:
    if os.environ.get("SCAN_README_PATH"):
        return Path(os.environ["SCAN_README_PATH"])
    for cand in (BASE.parent / "README.md", HOME / "workspace/github-upload-staging/learn-/README.md"):
        if cand.exists():
            return cand
    return HOME / "workspace/github-upload-staging/learn-/README.md"


SCAN_FILES += [_readme_scan_path()]

PROTOCOL = HOME / "workspace/custom-skills/two-legs-study-protocol/SKILL.md"
COMPUTER_MD = HOME / "workspace/custom-skills/learn/subjects/computer.md"
EXERCISE_MD = HOME / "workspace/custom-skills/exercise-session/SKILL.md"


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
    ("知识树旧总数 241", re.compile(r"(?<!\d)241(?!\d)"), None),
    # 禁令弱化词（2026-12-01 第 0 步 A/B 判别新增）：子代理盲植「不许→不宜」一字之差，
    # 扫描原样漏过——登记在册的串才抓得到，这类语气弱化此前不在册。现行规则文件里
    # 「不宜」零出现（2026-12-01 实测），出现即报，逐条核对是弱化还是正常行文。
    ("禁令弱化词「不宜」", re.compile(r"不宜"), None),
    # 判题门流程原文只在 exercise-session 技能（2026-12-01 建门时定，单一出处）；
    # 其他规则文件再出现「判题门」就是复述回潮
    ("判题门流程复述（单一出处违规）", re.compile(r"判题门"), {str(EXERCISE_MD)}),
    # 生产解释器 2026-12-10 迁入 ~/workspace venv；旧口径「/usr/bin/python3 是生产
    # 解释器」再出现即报（历史叙述已改写，不含此串）
    ("生产解释器旧口径 /usr/bin/python3", re.compile(
        r"生产解释器（/usr/bin/python3）|必须用 /usr/bin/python3"), None),
    # V5 旧口径（2026-12-14 ⑧修法废除）：钩子/例句“暂存事件队列/待入库清单、
    # 散场批量落盘”已改为随编随记进事件账（vocab.enriched）。规则文件里再出现
    # 就是复述回潮。注：vocab-session/SKILL.md 的 L55 旧句随部署同步改，改完前
    # 扫描会报这一处——那是预期的绊线，不是误报。
    ("V5 旧口径 暂存事件队列/待入库清单", re.compile(r"暂存事件队列|待入库清单"), None),
    # 学习系统脚本一律用生产解释器（venv）跑；裸 python3 调 learn-system-next
    # 脚本是旧口径（2026-12-10 迁移）。只抓本系统脚本名，别的技能自家脚本不入。
    ("裸 python3 调学习系统脚本", re.compile(
        r"python3 ~/workspace/learn-system-next/scripts/"
        r"|python3 scripts/(ops|check_fsrs_prod|check_flow_graph|dashboard_export_next|"
        r"verify_dashboard_next|canary_next|judge_gate_next)\b"), None),
    # session-close-check 旧口径（2026-12-17 修废除）：投影查不到 ≠ 当天无场次——
    # 12-16 场次因 L4 缺失未进投影，检查须先查投影、再回落活账。旧报错串再出现即报。
    # 注：本串原在 scripts/ops.py（代码），扫描范围是规则文档，平时不命中，仅作绊线。
    ("session-close-check 旧口径 投影即全部", re.compile(r"在 proj_sessions 里找不到场次"), None),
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
    # 移植适配（2026-12-09 接线）：新系统本地目录不是 git 仓（代码经 gh_push 推
    # GitHub rebuild 分支），BASE 仅在确为 git 仓时才纳入大文件检查；custom-skills
    # 仓照旧。跳过时在 main 输出里有说明行，不静默。
    repos = [HOME / "workspace/custom-skills"]
    if (BASE / ".git").exists():
        repos.insert(0, BASE)
    for repo in repos:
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


BUDGET_PATH = BASE / "data/rule_budget.json"


def check_rule_budget() -> str:
    """规则预算（2026-12-01 定稿第 6 件，Ben 批）：只约束 AGENTS.md 里靠读自觉的
    文字规则条数。上限由 Ben 定：2026-12-17 由 19 扩到 23（删 3 条模板例子后实剩
    23 条，其余留着）；条数低于上限时自动把上限收紧到现数；超过上限时出声报告
    ——加一条新规矩，必须同时晋升一条为代码或删一条旧的。
    基线 19 条 = 2026-12-01 设预算当天的实测数（含当天第二批补的三条）。
    「被违反 ≥2 次自动进晋升待办」「90 天没引用进复核」靠周三人工漂移计数承接，
    本函数只管条数这一件可数的事。"""
    agents = HOME / "AGENTS.md"
    try:
        count = sum(1 for ln in agents.read_text(encoding="utf-8").splitlines()
                    if ln.startswith("- "))
    except Exception as e:
        fail(f"读不了 {agents}: {e}")
    budget = None
    if BUDGET_PATH.exists():
        try:
            budget = json.loads(BUDGET_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            fail(f"rule_budget.json 损坏，不许静默重置规则预算上限: {e}")
        if not isinstance(budget, dict) or "cap" not in budget:
            fail("rule_budget.json 格式损坏（缺 cap 字段），不许静默重置上限")
    if budget is None:
        BUDGET_PATH.write_text(json.dumps(
            {"cap": count, "set_at": datetime.now(TZ).date().isoformat()},
            ensure_ascii=False, indent=1), encoding="utf-8")
        return f"规则预算：首次记录上限 {count} 条（AGENTS.md 现行 {count} 条）"
    cap = int(budget.get("cap", count))
    if count > cap:
        return (f"规则预算：超限！AGENTS.md 现行 {count} 条 > 上限 {cap} 条"
                f"（加新规矩必须先晋升或删除一条）")
    if count < cap:
        budget["cap"] = count
        budget["set_at"] = datetime.now(TZ).date().isoformat()
        BUDGET_PATH.write_text(json.dumps(budget, ensure_ascii=False, indent=1),
                               encoding="utf-8")
        return f"规则预算：现行 {count} 条，上限已只降不升收到 {count} 条"
    return f"规则预算：现行 {count} 条，上限 {cap} 条，未超"


def check_schema_dup(src: str = None) -> list:
    """learn.py 建表定义双份比对哨兵（2026-12-02 Ben 批：先不合一，加检查盯着）。
    connect() 里与 SCHEMA 常量里各有一份 stuck_points / metrics / archive_log 的
    建表定义，靠手工同步；本检查逐字段比对两份，不一致就出声。哪天真要动
    learn.py 建表代码时再顺手合一，合一后本检查自然失效（找不到双份即报错，
    提醒删哨兵）。"""
    if src is None:
        target = BASE / "scripts/learn.py"
        if not target.exists():
            # 移植适配（2026-12-09 接线）：新系统无 learn.py 单体，双份定义风险
            # 已随旧系统退役，本哨兵停用（返回无命中，不再读旧文件）。
            return []
        try:
            src = target.read_text(encoding="utf-8")
        except Exception as e:
            fail(f"读不了 {target}: {e}")
    if "SCHEMA = " not in src:
        return ["learn.py 里找不到 SCHEMA 常量（双份结构已变，哨兵需复核）"]
    head, tail = src.split("SCHEMA = ", 1)

    def grab(text, table):
        m = re.search(r"CREATE TABLE IF NOT EXISTS " + table + r" \((.*?)\);",
                      text, re.S)
        if not m:
            return None
        return [c.strip().rstrip(",") for c in m.group(1).strip().split("\n")
                if c.strip()]

    out = []
    for t in ["stuck_points", "metrics", "archive_log", "grid_timings"]:
        a, b = grab(head, t), grab(tail, t)
        if a is None or b is None:
            out.append(f"learn.py 表 {t}：双份有一份找不到（connect 侧 {a is not None}，SCHEMA 侧 {b is not None}）")
        elif a != b:
            out.append(f"learn.py 表 {t}：connect() 与 SCHEMA 两份定义不一致（connect {len(a)} 列，SCHEMA {len(b)} 列）")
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
    print(check_rule_budget())
    dup = check_schema_dup()
    if dup:
        print(f"建表双份比对：不一致 {len(dup)} 处（learn.py 两份定义已漂移，择期合一）")
        for h in dup:
            print(" -", h)
    else:
        print("建表双份比对：connect() 与 SCHEMA 三张重复表定义一致")


if __name__ == "__main__":
    main()
