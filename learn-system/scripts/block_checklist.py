#!/usr/bin/env python3
"""块清单脚本（2026-12-01 Ben 定，源于当晚「你咋也不教全」+「你忘了拉单子怎么办」）。

【规则原文 · 唯一出处】开讲范围先列全：给 Ben 讲任何新块之前，先按课件
目录与真题台账把这个块的子项与考法列全再开讲，台账里考过、课件范围内
的子项一个不漏，不许边讲边漏。后续所有章节、所有科目同此办理。
（2026-12-01 Ben 指出「你咋也不教全」后定，当晚他又补「后面的课程也是，
你根据真题补一下」；当晚实例：进制转换漏了八进制、小数转换，操作系统
漏了四特征，信息编码整块没排。2026-12-01 晚 Ben 裁定：本条原文由
AGENTS.md 挪到本脚本，AGENTS.md 不再留条，执行靠下面的代码门卡。）

干一件事：给 Ben 开讲一个新块之前，先按真题台账把这一块考过的子项
全拉出来，落成一张带勾选框的清单文件，讲完对着勾。清单文件就是
closing_check.py 的 block_checklist 检查项读取据，忘拉或勾不全
（且没有顺延声明）收尾对账会报缺项、不放行。

清单有两个来源，按 KP 分：
（一）台账来源（默认）：~/workspace/goals/goal/files/真题逐题台账-<科目>.md，
按 KP 标题精确匹配行，子项＝台账题面/考点描述，考法＝年份+题型+分值聚合。
（二）知识点来源（台账零行兜底，2026-12-03 晚 Ben 拍板断死循环，盲检 B3
落地）：某 KP 在台账里零行——2027 新大纲新增篇目这类天生没真题的、以及
以后大纲里有但没真题的任何 KP——不许拒绝、不许报错，改按知识点本身
建单：条目来自该 KP 的内容结构（文言篇目用通用格：实词、虚词、重点
翻译句、主旨、通假与特殊句式；其他科目用 KP 描述里已有的结构段派生；
调用方可用 --items 显式给条目，以备好的内容清单为准）。清单文件头
必须标明来源「无真题台账行，清单来自大纲与课堂内容」。此兜底是通用
规则：任何科目、任何原因的零行一律如此，不许写成某科目专用。
仍要大声失败的只剩真错误：台账文件本身读不到、KP 标题在知识树里也
查无此条（标题写错了）。closing_check 认两种来源的清单同为正式覆盖。

清单文件存 data/block_checklists/<日期>-<块名>.md，格式（closing_check 按此解析）：
  # 块清单 · <块名>
  日期：YYYY-MM-DD
  科目：<subject>
  KP：标题A | 标题B
  来源：真题逐题台账-<科目>.md（脚本实测拉取）
        或 来源：无真题台账行，清单来自大纲与课堂内容（按知识点本身建单）
  顺延：剩余项顺延至 YYYY-MM-DD（可选，有此行且日期合法时未勾项不阻塞）
  - [ ] KP标题｜子项（2021 填空 2分；2022 单选 1分）
  - [x] ...

用法:
  block_checklist.py pull <subject> <块名> <KP标题> [KP标题...] [--date YYYY-MM-DD] [--items 条目1|条目2|...]
    --items 只配单个 KP（给台账零行 KP 显式定条目；台账有行的 KP 给了会被拒）
  block_checklist.py verify <清单文件>   查勾选状态，全勾或有顺延声明退出 0
subject: computer / math / english / chinese
"""
import os
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")


def out_dir() -> Path:
    """清单目录：遵循 BLOCK_CHECKLIST_DIR（与 learn.py/closing_check.py/
    opening_brief.py 同口径，B17）；未设时用默认 data/block_checklists。"""
    return Path(os.environ.get("BLOCK_CHECKLIST_DIR") or (BASE / "data" / "block_checklists"))
def _default_ledger_dir() -> Path:
    if os.environ.get("BLOCK_CHECKLIST_LEDGER_DIR"):
        return Path(os.environ["BLOCK_CHECKLIST_LEDGER_DIR"])
    # 兼容活机（~/workspace/learn-system）与骨架仓克隆（learn/learn-system）两种布局（2026-12-06 P1-3）
    cand1 = BASE.parent / "goals" / "goal" / "files"
    cand2 = Path.home() / "workspace" / "goals" / "goal" / "files"
    return cand1 if cand1.exists() else cand2


LEDGER_DIR = _default_ledger_dir()
DB_PATH = BASE / "data" / "learning.db"
# 文言篇目零行兜底的通用格（2026-12-03 方案原文）
WENYAN_GRID = ["实词", "虚词", "重点翻译句", "主旨", "通假与特殊句式"]
SUBJECT_LEDGER = {
    "computer": "真题逐题台账-计算机.md",
    "math": "真题逐题台账-高数.md",
    "english": "真题逐题台账-英语.md",
    "chinese": "真题逐题台账-语文.md",
}
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_ymd(s):
    """严格校验 YYYY-MM-DD 真实日历日期：合法返回 date 对象，非法返回 None。
    只对格式不够——2026-02-31、9999-99-99 这类假日期写进顺延行后，
    closing_check/opening_brief 的字符串比较永远判不出逾期，门被永久
    绕过（B04）。"""
    if not isinstance(s, str) or not DATE_RE.match(s):
        return None
    try:
        d = date.fromisoformat(s)
    except ValueError:
        return None
    return d if d.isoformat() == s else None


def fail(msg: str) -> int:
    print(f"[失败] {msg}", file=sys.stderr)
    return 1


def ledger_rows(subject: str):
    """读台账，返回 [(kp_title, topic, year, qtype, score)]。台账读不到大声失败。"""
    path = LEDGER_DIR / SUBJECT_LEDGER[subject]
    if not path.exists():
        raise FileNotFoundError(f"台账不存在: {path}")
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.split("|")]
        # ['', 年, 题号, 题型, 分值, 题面/考点, KP, 分析, 层级, '']
        if len(cells) < 9 or not cells[1].isdigit():
            continue
        rows.append((cells[6], cells[5], cells[1], cells[3], cells[4]))
    if not rows:
        raise ValueError(f"台账解析出 0 行: {path}")
    return rows


def learn_db_path() -> Path:
    p = os.environ.get("LEARN_DB")
    return Path(p) if p else DB_PATH


def kp_description(title: str):
    """按标题从 learning.db 只读查 KP 描述；库不在或查无此标题返回 None。"""
    db = learn_db_path()
    if not db.exists():
        return None
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT description FROM knowledge_points WHERE title = ?",
            (title,)).fetchone()
    finally:
        con.close()
    return row[0] if row else None


def fallback_items(subject: str, title: str, desc) -> list:
    """台账零行 KP 的清单条目（通用兜底，见文件头规则）：
    文言篇目用通用格；其余科目从 KP 描述的结构段标题派生（取「标题：内容」
    形式的段首，跳过日期/裁定类元信息段）；描述无结构可用时给一条整体项。"""
    if subject == "chinese" and title.startswith("文言篇目"):
        return list(WENYAN_GRID)
    items = []
    if desc:
        for seg in re.split(r"[。；;]\s*", desc):
            m = re.match(r"^([^：:]{2,20})[：:]", seg.strip())
            if not m:
                continue
            head = m.group(1).strip()
            if re.search(r"\d{4}-\d{2}|Ben|Muse|来源|状态", head):
                continue
            if head not in items:
                items.append(head)
            if len(items) >= 8:
                break
    return items or ["KP 内容整体（按大纲条目与课堂内容）"]


def cmd_pull(args: list) -> int:
    date = datetime.now(TZ).date().isoformat()
    items_arg = None
    rest = []
    i = 0
    while i < len(args):
        if args[i] == "--date":
            if i + 1 >= len(args) or parse_ymd(args[i + 1]) is None:
                return fail("--date 后要跟合法的 YYYY-MM-DD 真实日期")
            date = args[i + 1]
            i += 2
        elif args[i] == "--items":
            if i + 1 >= len(args):
                return fail("--items 后要跟 条目1|条目2|...")
            items_arg = args[i + 1]
            i += 2
        else:
            rest.append(args[i])
            i += 1
    if len(rest) < 3:
        return fail("用法: block_checklist.py pull <subject> <块名> <KP标题> [KP标题...] [--date YYYY-MM-DD] [--items 条目1|条目2|...]")
    subject, block, kp_titles = rest[0], rest[1], rest[2:]
    if subject not in SUBJECT_LEDGER:
        return fail(f"subject 必须是 {'/'.join(SUBJECT_LEDGER)} 之一")
    explicit_items = None
    if items_arg is not None:
        if len(kp_titles) != 1:
            return fail("--items 只许配单个 KP 使用")
        explicit_items = [s.strip() for s in items_arg.split("|") if s.strip()]
        if not explicit_items:
            return fail("--items 内容为空")
    try:
        rows = ledger_rows(subject)
    except Exception as e:
        return fail(f"读台账失败: {e}")
    by_kp = {}   # kp -> [(子项, 考法注记或 None)]
    src_kp = {}  # kp -> 'ledger' | 'kp'
    for kp in kp_titles:
        matched = [r for r in rows if r[0] == kp]
        if matched:
            if explicit_items is not None:
                return fail(f"KP「{kp}」台账有行，走台账来源，不许用 --items 覆盖")
            # 子项按题面/考点描述聚合，考法注记拼年份+题型+分值
            subs = {}
            for _kp, topic, year, qtype, score in matched:
                subs.setdefault(topic, []).append(f"{year} {qtype} {score}分")
            by_kp[kp] = [(t, "；".join(n)) for t, n in subs.items()]
            src_kp[kp] = "ledger"
        else:
            # 台账零行兜底（2026-12-03 Ben 拍板）：不拒绝，改按知识点本身建单。
            desc = kp_description(kp)
            if desc is None:
                return fail(f"KP「{kp}」台账零行、知识树里也查无此标题——先核标题，不许生成清单")
            its = explicit_items if explicit_items is not None \
                else fallback_items(subject, kp, desc)
            by_kp[kp] = [(t, None) for t in its]
            src_kp[kp] = "kp"
    ledger_kps = [k for k in kp_titles if src_kp[k] == "ledger"]
    zero_kps = [k for k in kp_titles if src_kp[k] == "kp"]
    if not zero_kps:
        src_line = f"来源：{SUBJECT_LEDGER[subject]}（脚本实测拉取）"
    elif not ledger_kps:
        src_line = "来源：无真题台账行，清单来自大纲与课堂内容（按知识点本身建单）"
    else:
        src_line = (f"来源：{SUBJECT_LEDGER[subject]}（脚本实测拉取）；"
                    f"其中 {'、'.join(zero_kps)} 台账零行，条目来自大纲与课堂内容")
    lines = [f"# 块清单 · {block}",
             f"日期：{date}",
             f"科目：{subject}",
             "KP：" + " | ".join(kp_titles),
             src_line,
             ""]
    n_items = 0
    for kp in kp_titles:
        for topic, notes in by_kp[kp]:
            lines.append(f"- [ ] {kp}｜{topic}" + (f"（{notes}）" if notes else ""))
            n_items += 1
    od = out_dir()
    od.mkdir(parents=True, exist_ok=True)
    safe_block = re.sub(r"[\\/:*?\"<>|]", "_", block)
    out = od / f"{date}-{safe_block}.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    back = out.read_text(encoding="utf-8")
    if back.count("- [ ]") != n_items or f"日期：{date}" not in back or src_line not in back:
        return fail(f"清单写入回读不一致: {out}")
    print(f"[ok] 清单已拉: {out}（{len(kp_titles)} 个 KP、{n_items} 个子项）")
    if zero_kps:
        print(f"[零行兜底] {'、'.join(zero_kps)} 台账零行，已按知识点本身建单（来源行已标明）")
    print(f"[回读] 清单文件已从盘回读核对（{n_items} 项待勾）")
    return 0


DEFER_CHOICES = {
    "clear": "当场清完",
    "split": "拆小块重拉清单",
    "drop": "明确放弃或降级移出本轮",
}


def parse_checklist_full(path: Path) -> dict:
    """完整解析块清单，含 B9 顺延到期日、连续顺延次数与三选一裁定（核心批）。"""
    text = path.read_text(encoding="utf-8")
    fdate, kps, unchecked, has_defer, source = None, [], 0, False, None
    total_items = 0
    defer_until, defer_count, defer_choice = None, 0, None
    for line in text.splitlines():
        if line.startswith("日期："):
            fdate = line[len("日期："):].strip()
        elif line.startswith("KP："):
            kps = [t.strip() for t in line[len("KP："):].split("|") if t.strip()]
        elif line.startswith("来源："):
            source = "kp" if "无真题台账行" in line else "ledger"
        elif line.startswith("顺延："):
            m = re.search(r"(\d{4}-\d{2}-\d{2})", line)
            if m and parse_ymd(m.group(1)) is not None:
                # 顺延日期必须是真实日历日期：手工改成 9999-99-99 这类假日期
                # 的顺延行不认（B04），按无顺延声明处理、让收尾门照常拦。
                has_defer = True
                defer_until = m.group(1)
                cm = re.search(r"第\s*(\d+)\s*次", line)
                defer_count = int(cm.group(1)) if cm else max(defer_count, 1)
        elif line.startswith("顺延次数："):
            try:
                defer_count = max(defer_count, int(line[len("顺延次数："):].strip()))
            except ValueError:
                pass
        elif line.startswith("三选一裁定："):
            val = line[len("三选一裁定："):].strip()
            if val:
                defer_choice = val
        elif line.startswith("- [ ]"):
            unchecked += 1
            total_items += 1
        elif line.startswith("- [x]") or line.startswith("- [X]"):
            total_items += 1
    return {
        "date": fdate, "kps": kps, "unchecked": unchecked,
        "total": total_items,
        "has_defer": has_defer, "defer_until": defer_until,
        "defer_count": defer_count, "defer_choice": defer_choice,
        "source": source,
    }


def parse_checklist(path: Path):
    """返回 (date, kp_titles, unchecked_count, has_defer, source)。
    source: 'ledger'（台账拉取）/ 'kp'（台账零行、按知识点本身建单）/
    None（旧清单无来源行）。closing_check 复用此解析，两种来源都算正式覆盖。"""
    info = parse_checklist_full(path)
    return info["date"], info["kps"], info["unchecked"], info["has_defer"], info["source"]


def _atomic_write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def cmd_defer(args: list) -> int:
    """B9 顺延语义：顺延记录到期日与次数，连续第 3 次触发三选一（不许无限顺延）。"""
    choice = None
    rest = []
    i = 0
    while i < len(args):
        if args[i] == "--choice":
            if i + 1 >= len(args) or args[i + 1] not in DEFER_CHOICES:
                return fail(f"--choice 必须是 {'/'.join(DEFER_CHOICES)} 之一")
            choice = args[i + 1]
            i += 2
        else:
            rest.append(args[i])
            i += 1
    if len(rest) != 2:
        return fail("用法: block_checklist.py defer <清单文件> <YYYY-MM-DD> [--choice clear|split|drop]")
    until_d = parse_ymd(rest[1])
    if until_d is None:
        return fail(f"顺延日期必须是合法的 YYYY-MM-DD 真实日期: {rest[1]}")
    max_until = datetime.now(TZ).date() + timedelta(days=30)
    if until_d > max_until:
        return fail(f"顺延日期不能超过今天起 30 天（收到 {rest[1]}，上限 {max_until.isoformat()}）")
    # 不禁止过去日期：逾期清单补记顺延、三选一裁定落盘都要往回写（G44 口径）。
    path, until_day = Path(rest[0]), rest[1]
    if not path.exists():
        return fail(f"清单文件不存在: {path}")
    info = parse_checklist_full(path)
    if info["unchecked"] == 0:
        print(f"[跳过] 清单 {path.name} 已全部勾完，无需顺延")
        return 0
    next_count = info["defer_count"] + 1
    if next_count >= 3 and not choice:
        print(f"[顺延三次 · 三选一] 清单 {path.name} 已连续顺延第 {next_count} 次，禁止继续无上限顺延！", file=sys.stderr)
        print("请 Ben 在以下三项中明确择一后重跑（加 --choice <clear|split|drop>）：", file=sys.stderr)
        for k, v in DEFER_CHOICES.items():
            print(f"  - {k}: {v}", file=sys.stderr)
        return 1
    lines = path.read_text(encoding="utf-8").splitlines()
    new_defer_line = f"顺延：剩余项顺延至 {until_day}（第 {next_count} 次）"
    out_lines = []
    replaced_defer = False
    replaced_choice = False
    for ln in lines:
        if ln.startswith("顺延："):
            out_lines.append(new_defer_line)
            replaced_defer = True
        elif ln.startswith("顺延次数："):
            continue
        elif ln.startswith("三选一裁定："):
            if choice:
                out_lines.append(f"三选一裁定：{choice}（{DEFER_CHOICES[choice]}）")
                replaced_choice = True
            else:
                out_lines.append(ln)
        else:
            out_lines.append(ln)
    if not replaced_defer:
        # 插在头部元信息后、空行前
        idx = next((j for j, l in enumerate(out_lines) if l == ""), len(out_lines))
        out_lines.insert(idx, new_defer_line)
    if choice and not replaced_choice:
        idx = next((j for j, l in enumerate(out_lines) if l == ""), len(out_lines))
        out_lines.insert(idx, f"三选一裁定：{choice}（{DEFER_CHOICES[choice]}）")
    _atomic_write_text(path, "\n".join(out_lines) + "\n")
    back = parse_checklist_full(path)
    if back["defer_until"] != until_day or back["defer_count"] != next_count:
        return fail(f"顺延写入回读不一致: {path}")
    if choice and not back["defer_choice"]:
        return fail(f"三选一裁定写入回读不一致: {path}")
    extra = f"，三选一裁定={choice}（{DEFER_CHOICES[choice]}）" if choice else ""
    print(f"[ok] 清单 {path.name} 已顺延至 {until_day}（第 {next_count} 次{extra}）")
    return 0


def cmd_verify(args: list) -> int:
    if len(args) != 1:
        return fail("用法: block_checklist.py verify <清单文件>")
    path = Path(args[0])
    if not path.exists():
        return fail(f"清单文件不存在: {path}")
    info = parse_checklist_full(path)
    print(f"清单 {path.name}：日期 {info['date']}，KP {len(info['kps'])} 个，条目 {info['total']} 项，未勾 {info['unchecked']} 项，"
          f"顺延声明 {'有（至 ' + str(info['defer_until']) + '，第 ' + str(info['defer_count']) + ' 次）' if info['has_defer'] else '无'}，"
          f"来源 {info['source'] or '未标'}")
    if info["total"] == 0:
        # 空清单旧版只数未勾行、0 项被判「全部勾完」（2026-12-06 dsh 终审 P1-1）
        print("[未过] 空清单：一个条目都没有，不算清单（先用 pull 按台账/知识点拉出条目）", file=sys.stderr)
        return 1
    if info["unchecked"] == 0:
        print("[通过] 全部勾完")
        return 0
    if info["has_defer"]:
        if info["defer_count"] >= 3 and not info["defer_choice"]:
            print(f"[未过] 已连续顺延 {info['defer_count']} 次且未落三选一裁定", file=sys.stderr)
            return 1
        print("[通过] 未勾项有顺延声明")
        return 0
    print(f"[未过] 还有 {info['unchecked']} 项没勾且无顺延声明", file=sys.stderr)
    return 1


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return fail("用法: block_checklist.py pull|verify|defer ...")
    if args[0] == "pull":
        return cmd_pull(args[1:])
    if args[0] == "verify":
        return cmd_verify(args[1:])
    if args[0] == "defer":
        return cmd_defer(args[1:])
    return fail(f"未知子命令: {args[0]}")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(f"[失败] block_checklist 自身异常: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
