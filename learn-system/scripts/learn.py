#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
learn.py — 个人学习系统唯一写入口（按 learn 插件契约在本机重建）

子命令: init / brief [--n N] / kp "标题" [--subject X] / log - / due [--n N] / snap / selfcheck / archive <kp_id> / unarchive <kp_id>
归档: 第七态「已归档」——KP 退出总数、到期队列、快照与仪表盘计数，但 attempts/reviews/mistakes
历史保留不删；归档前的状态记入 archive_log 表，unarchive 按记录恢复（无记录则恢复为需复习）。
环境变量: LEARN_DB（数据库路径）, LEARN_SNAP（快照路径）— 演练时必须指向临时目录。
排期引擎: FSRS-6（open-spaced-repetition/py-fsrs，装在本目录 .venv），目标记忆率 0.9，
已关闭分钟级 learning steps（知识点复习按天计），间隔封顶 14 天（与章节轮巡上限一致）。
KP 侧 FSRS 定位（Ben 2026-12-08 批准）：只记账＋出分诊信号，不单独排期——attempt 的
对错与 review 的过/不过都映射成评分喂卡（attempt: wrong→Again、right+提示→Hard、
right 无提示→Good；review: rating 直用，或 result+hint_level 映射: fail→Again、
pass+提示→Hard、pass 无提示→Good），卡的 stability/difficulty 随真实作答长；
到期队列成员仍由 next_due_at 与 KP 状态口径决定（due_rows），队列内按 FSRS 预测
保持率 R 升序分诊、无真实评分数据的排尾。review 事件可用 rating(1-4) 或旧的
result+hint_level（映射同上）。
退出码: 0 成功（含 [跳过] 幂等）; 1 失败，原因在 stderr 的 [失败] 行; [提示] 走 stderr 不影响退出码。
"""
import sys, os, json, sqlite3, hashlib, uuid, math, re
from pathlib import Path
from datetime import datetime, date, timedelta

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception as e:
    print(f"[失败] 无法加载 Asia/Shanghai 时区（请确认安装 tzdata）: {e}", file=sys.stderr)
    sys.exit(1)

BASE = Path(__file__).resolve().parent.parent

STATUSES = ["未学习", "已讲解", "理解待验证", "练习中", "已掌握", "需复习", "已归档"]
ARCHIVED = "已归档"
ACTIVE_STATUSES = [s for s in STATUSES if s != ARCHIVED]
# kp/mastery 事件与 upsert 只许写六态，不含已归档：归档是 Ben 拍板才许动的动作，
# 必须走 archive 子命令留痕（archive_log），事件路径直置已归档是旁路（2026-11-29 审计 K7）
EVENT_STATUSES = ACTIVE_STATUSES


def check_event_status(status):
    if status == ARCHIVED:
        fail("status 不许直接置「已归档」：归档请走 archive 子命令（要留 archive_log 痕迹）")
    if status not in STATUSES:
        fail(f"非法 status: {status}（必须取合法状态之一（六态；归档请走 archive 子命令））")
CATEGORIES = ["概念错误", "条件遗漏", "推理错误", "计算错误", "识别错误", "记忆错误", "表达错误", "审题错误"]
SEED_SUBJECTS = [("math", "高等数学"), ("english", "英语"), ("computer", "计算机"), ("chinese", "语文")]


def today() -> date:
    if TZ:
        return datetime.now(TZ).date()
    return date.today()


def now_str() -> str:
    if TZ:
        return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_fsrs():
    """加载 py-fsrs：先直接 import，失败则注入本目录 .venv 的 site-packages。"""
    try:
        import fsrs
        return fsrs
    except ImportError:
        pass
    lib = BASE / ".venv" / "lib"
    if lib.exists():
        for p in sorted(lib.glob("python*/site-packages")):
            sys.path.insert(0, str(p))
    import fsrs  # 仍失败则抛 ImportError，由调用方处理
    return fsrs


def make_scheduler():
    fsrs = load_fsrs()
    # 关闭分钟级 learning/relearning steps：知识点复习以天为粒度；
    # 间隔封顶 14 天与协议第十二节章节轮巡上限一致——KP 侧 FSRS 只记账＋出分诊
    # 信号（Ben 2026-12-08 批准），封顶保证它算出的间隔不出协议的圈。
    return fsrs.Scheduler(desired_retention=0.9, learning_steps=(), relearning_steps=(),
                          maximum_interval=14)


RATING_LABELS = {1: "Again（忘了）", 2: "Hard（费劲/带提示）", 3: "Good（无提示答对）", 4: "Easy（轻松）"}
RATING_WORDS = {"again": 1, "hard": 2, "good": 3, "easy": 4}


def apply_fsrs_review(conn, kp_id, rating, ts):
    """把一次评分喂给 KP 的 FSRS 卡并落库（review 与 attempt 共用的一条记账路，
    Ben 2026-12-08 批准 KP 侧 FSRS 只记账＋出分诊）：读 reviews 行的卡 →
    review_card → 写回 next_due_at/streak/last_result/last_reviewed_at/fsrs_card。
    返回 (due, result)。卡 JSON 损坏直接 fail，不许静默重置排期。"""
    result = "fail" if rating == 1 else "pass"
    try:
        fsrs = load_fsrs()
        scheduler = make_scheduler()
    except Exception as e:
        fail(f"FSRS 引擎不可用: {e}（检查 learn-system/.venv 里的 fsrs 包）")
    row = conn.execute("SELECT * FROM reviews WHERE kp_id = ?", (kp_id,)).fetchone()
    card = None
    if row and row["fsrs_card"]:
        try:
            card = fsrs.Card.from_json(row["fsrs_card"])
        except Exception:
            fail(f"KP {kp_id} 的 FSRS 卡数据损坏，解析失败——先人工检查 reviews.fsrs_card 再继续（不许静默重置排期）")
    if card is None:
        if row:
            hint(f"KP {kp_id} 的 reviews 行存在但 FSRS 卡为空，已按新卡重置排期——请人工核对该 KP 的复习史")
        card = fsrs.Card()
    card, _log = scheduler.review_card(card, fsrs.Rating(rating))
    due_dt = card.due
    if due_dt.tzinfo is not None:
        due = due_dt.astimezone(TZ).date().isoformat()
    else:
        due = due_dt.date().isoformat()
    card_json = card.to_json()
    if row:
        s_ok = row["streak_ok"] + 1 if result == "pass" else 0
        s_fail = row["streak_fail"] + 1 if result == "fail" else 0
        conn.execute("UPDATE reviews SET next_due_at=?, streak_ok=?, streak_fail=?, last_result=?, last_reviewed_at=?, fsrs_card=? WHERE kp_id=?",
                     (due, s_ok, s_fail, result, ts, card_json, kp_id))
    else:
        conn.execute("INSERT INTO reviews(kp_id, next_due_at, streak_ok, streak_fail, last_result, last_reviewed_at, fsrs_card) VALUES(?,?,?,?,?,?,?)",
                     (kp_id, due, 1 if result == "pass" else 0, 1 if result == "fail" else 0, result, ts, card_json))
    return due, result


def db_path() -> Path:
    p = os.environ.get("LEARN_DB")
    return Path(p) if p else BASE / "data" / "learning.db"


def snap_path() -> Path:
    p = os.environ.get("LEARN_SNAP")
    if p:
        return Path(p)
    # 只设 LEARN_DB 时，快照落到库同级的 snapshots/status.md
    return db_path().parent / "snapshots" / "status.md"


def fail(msg: str):
    print(f"[失败] {msg}", file=sys.stderr)
    sys.exit(1)


def hint(msg: str):
    print(f"[提示] {msg}", file=sys.stderr)


def connect_ro() -> sqlite3.Connection:
    """只读连接（不跑 DDL 迁移、不持写锁；2026-12-06 P2-4）。"""
    p = db_path()
    if not p.exists():
        fail("数据库不存在，先跑 learn.py init")
    uri = p.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def connect(must_exist: bool = True) -> sqlite3.Connection:
    p = db_path()
    if must_exist and not p.exists():
        fail("数据库不存在，先跑 learn.py init")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        fail(f"数据库目录建不了: {p.parent}（{e}）——检查 LEARN_DB 路径与权限")
    conn = sqlite3.connect(str(p), timeout=10.0)
    conn.row_factory = sqlite3.Row
    # 轻量迁移: reviews 表补 fsrs_card 列（FSRS 卡片状态 JSON）
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "reviews" in tables:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
        if "fsrs_card" not in cols:
            conn.execute("ALTER TABLE reviews ADD COLUMN fsrs_card TEXT DEFAULT ''")
            conn.commit()
    # 轻量迁移: attempts 补 method/method_ok/verdict（混题方法选择 + 当场判定合并，核心批）
    if "attempts" in tables:
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)")}
        if "method" not in acols:
            conn.execute("ALTER TABLE attempts ADD COLUMN method TEXT DEFAULT ''")
        if "method_ok" not in acols:
            conn.execute("ALTER TABLE attempts ADD COLUMN method_ok INTEGER")
        if "verdict" not in acols:
            conn.execute("ALTER TABLE attempts ADD COLUMN verdict TEXT DEFAULT ''")
        conn.commit()
    # 卡点池与指标表（第五轮审计新增：卡点与验腿指标要有数据实体）
    conn.executescript("""
CREATE TABLE IF NOT EXISTS stuck_points (
    id TEXT PRIMARY KEY,
    kp_id TEXT,
    subject TEXT,
    title TEXT,
    detail TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT,
    closed_at TEXT,
    recheck_at TEXT
);
CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    value REAL,
    note TEXT DEFAULT '',
    day TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS archive_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kp_id TEXT,
    prev_status TEXT,
    action TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS grid_timings (
    event_id TEXT PRIMARY KEY,
    day TEXT,
    grid TEXT,
    started_at TEXT,
    ended_at TEXT,
    minutes REAL,
    created_at TEXT
);
""")
    conn.commit()
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS subjects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS knowledge_points (
    kp_id TEXT PRIMARY KEY,
    title TEXT NOT NULL UNIQUE,
    subject TEXT NOT NULL,
    description TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT '未学习',
    evidence TEXT DEFAULT '',
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    subject TEXT,
    summary TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS attempts (
    event_id TEXT PRIMARY KEY,
    kp_id TEXT,
    question TEXT,
    answer TEXT,
    result TEXT,
    hint_level INTEGER DEFAULT 0,
    method TEXT DEFAULT '',
    method_ok INTEGER,
    verdict TEXT DEFAULT '',
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS mistakes (
    event_id TEXT PRIMARY KEY,
    kp_id TEXT,
    category TEXT,
    cause TEXT,
    correction TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS reviews (
    kp_id TEXT PRIMARY KEY,
    next_due_at TEXT,
    streak_ok INTEGER DEFAULT 0,
    streak_fail INTEGER DEFAULT 0,
    last_result TEXT,
    last_reviewed_at TEXT,
    fsrs_card TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS stuck_points (
    id TEXT PRIMARY KEY,
    kp_id TEXT,
    subject TEXT,
    title TEXT,
    detail TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT,
    closed_at TEXT,
    recheck_at TEXT
);
CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    value REAL,
    note TEXT DEFAULT '',
    day TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS archive_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kp_id TEXT,
    prev_status TEXT,
    action TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS grid_timings (
    event_id TEXT PRIMARY KEY,
    day TEXT,
    grid TEXT,
    started_at TEXT,
    ended_at TEXT,
    minutes REAL,
    created_at TEXT
);
"""


# 晚间场五格计时（grid_timing 事件，2026-12-04 Ben 批准的排课闸四步处理第 3 步）：
# grid 取值固定为下列代号；mindmap 是五格之前的默图（可选记、不计入五格齐全判定）。
GRID_CODES = ("mindmap", "grid1", "grid2", "grid3", "grid4", "grid5")
GRID_LABELS = {"mindmap": "默图", "grid1": "格1卡点拆解", "grid2": "格2轮换槽",
               "grid3": "格3混题", "grid4": "格4计算机", "grid5": "格5补单词账"}
EVENING_GRIDS = ("grid1", "grid2", "grid3", "grid4", "grid5")


def verify_writes(checks):
    """写入回读门（2026-12-01 定稿第一批）：提交后另开连接从盘上回读逐条核对，
    对不上立即非零退出报错——『命令没报错』不等于『写进去了』。
    checks: [(描述, SQL, 参数, {列名: 期望值})]；期望字典为空只验行存在。"""
    if not checks:
        return
    conn = connect_ro()
    try:
        for desc, sql, params, expect in checks:
            row = conn.execute(sql, params).fetchone()
            if row is None:
                fail(f"写入回读失败：{desc} 在库里读不到（写入未落盘）")
            for col, want in (expect or {}).items():
                got = row[col]
                if want is None:
                    ok = got is None
                elif isinstance(want, float) or isinstance(got, float):
                    ok = got is not None and abs(float(got) - float(want)) < 1e-9
                else:
                    ok = str(got) == str(want)
                if not ok:
                    fail(f"写入回读失败：{desc} 的 {col} 应为 {want!r}，库里是 {got!r}")
    finally:
        conn.close()
    print(f"[回读] {len(checks)} 项写入已从盘回读核对")


def make_kp_id(title: str) -> str:
    return "kp_" + hashlib.md5(title.encode("utf-8")).hexdigest()[:10]


def init_review(conn, kp_id):
    """给 KP 建 FSRS 复习排期行（没有才建）：新 KP 从建档第二天起进入到期队列，
    保证「建档即滚动」，不再出现有账本、无排期的半截通道。"""
    if conn.execute("SELECT 1 FROM reviews WHERE kp_id = ?", (kp_id,)).fetchone():
        return
    try:
        fsrs = load_fsrs()
    except Exception as e:
        fail(f"FSRS 引擎不可用，无法给 KP 建排期: {e}")
    card = fsrs.Card()
    due = (today() + timedelta(days=1)).isoformat()
    conn.execute(
        "INSERT INTO reviews(kp_id, next_due_at, streak_ok, streak_fail, last_result, last_reviewed_at, fsrs_card) VALUES(?,?,?,?,?,?,?)",
        (kp_id, due, 0, 0, "", None, card.to_json()),
    )


def cmd_init():
    conn = connect(must_exist=False)
    conn.executescript(SCHEMA)
    for sid, name in SEED_SUBJECTS:
        conn.execute("INSERT OR IGNORE INTO subjects(id, name) VALUES(?, ?)", (sid, name))
    conn.commit()
    # 回填：给还没有排期行的存量 KP 补建排期（修复「有账无滚动」）；已归档 KP 不回填，
    # 与 selfcheck 的排期口径保持一致（审计 K12：两边曾对已归档 KP 打架）
    missing = conn.execute(
        "SELECT k.kp_id FROM knowledge_points k LEFT JOIN reviews r ON r.kp_id = k.kp_id WHERE r.kp_id IS NULL AND k.status != ?",
        (ARCHIVED,),
    ).fetchall()
    for r in missing:
        init_review(conn, r["kp_id"])
    conn.commit()
    subjects = get_subjects(conn)
    conn.close()
    print(f"已初始化: {db_path()}")
    print("已注册学科: " + ", ".join(f"{sid}({name})" for sid, name in subjects.items()))
    if missing:
        print(f"已给 {len(missing)} 个存量 KP 补建复习排期")


def get_subjects(conn):
    return {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM subjects")}


def reset_review_due_on_activate(conn, kp_id, old_status, new_status):
    """预建「未学习」KP 首次转入已学状态时，把从未复习过的排期到期日重置为
    状态变更次日（2026-12-06 P1-6 ②：防预建树 KP 出生即陈年假逾期）。"""
    if old_status != "未学习" or new_status not in ("已讲解", "理解待验证", "练习中", "需复习", "已掌握"):
        return None
    row = conn.execute("SELECT last_reviewed_at FROM reviews WHERE kp_id = ?", (kp_id,)).fetchone()
    if not row or (row["last_reviewed_at"] and str(row["last_reviewed_at"]).strip()):
        return None
    due = (today() + timedelta(days=1)).isoformat()
    conn.execute("UPDATE reviews SET next_due_at = ? WHERE kp_id = ?", (due, kp_id))
    return (f"review_activate {kp_id}", "SELECT * FROM reviews WHERE kp_id = ?", (kp_id,), {"next_due_at": due})


def gate_override_path() -> Path:
    """留门放行审计日志路径：随 LEARN_DB 同目录隔离，每条记录 JSONL 留痕（核心批）。"""
    return db_path().parent / "gate_overrides.jsonl"


def log_gate_override(gate_name: str, kp_id: str, title: str, reason: str):
    """留门放行全程留痕：追加 JSONL 并立即回读核对，失败大声退出。"""
    p = gate_override_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": now_str(),
        "gate": gate_name,
        "kp_id": kp_id or "",
        "title": title or "",
        "reason": reason.strip(),
    }
    line = json.dumps(entry, ensure_ascii=False)
    with open(p, "a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())
    lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines or json.loads(lines[-1]) != entry:
        fail(f"留门放行留痕回读失败: {p}")
    print(f"[留痕] {gate_name} 已放行并留痕（{kp_id or title}：{reason.strip()}）")


def _record_override(pending_overrides, gate_name, kp_id, title, reason):
    """放行留痕的统一入口（2026-12-07 审计 B07）：log 事件处理中只收集待写项，
    由 cmd_log 在 commit + 回读全过后统一落盘——参数校验失败/SQL 报错/回读失败
    的事件不许在 gate_overrides.jsonl 留下幽灵放行记录。pending 为 None（cmd_kp
    等非 log 路径）时保持旧行为：立即写盘留痕。"""
    if pending_overrides is not None:
        pending_overrides.append((gate_name, kp_id, title, reason))
    else:
        log_gate_override(gate_name, kp_id, title, reason)


def has_block_checklist_for_kp(kp_title: str) -> bool:
    """检查是否存在覆盖该 KP 的块清单（焊死 未学习 -> 已讲解 跃迁门，核心批）。
    清单必须至少有 1 个条目（勾选行）：空清单不算覆盖（2026-12-06 dsh 终审 P1-1，
    原先 parse 只数未勾行、零条目清单被判「全部勾完」一路放行）。"""
    cl_dir = Path(os.environ.get("BLOCK_CHECKLIST_DIR") or (BASE / "data" / "block_checklists"))
    if not cl_dir.exists():
        return False
    for f in sorted(cl_dir.glob("*.md")):
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        has_date = False
        fkps = []
        items = 0
        for ln in text.splitlines():
            if ln.startswith("日期：") and len(ln[len("日期："):].strip()) == 10:
                has_date = True
            elif ln.startswith("KP："):
                fkps = [t.strip() for t in ln[len("KP："):].split("|") if t.strip()]
            elif ln.startswith("- [ ]") or ln.startswith("- [x]") or ln.startswith("- [X]"):
                items += 1
        if has_date and kp_title in fkps and items >= 1:
            return True
    return False


# 「已学态」：除未学习/已归档外的全部状态。从未学习进入任一已学态都要过清单门
# （2026-12-06 dsh 终审 P1-2：原先只焊 未学习->已讲解 一条边，写成「练习中」
# 即可绕门，一个词的差别把整道门废掉）。
LEARNED_STATUSES = {"已讲解", "理解待验证", "练习中", "已掌握", "需复习"}


def enforce_checklist_on_activate(kp_id: str, title: str, old_status: str, new_status: str, override_reason=None, pending_overrides=None):
    """未学习 -> 任一已学态 必须先有块清单覆盖；无清单默认拒绝，传 override_reason 留痕后放行。"""
    if old_status != "未学习" or new_status not in LEARNED_STATUSES:
        return
    if has_block_checklist_for_kp(title):
        return
    if isinstance(override_reason, str) and override_reason.strip():
        _record_override(pending_overrides, "checklist_activate", kp_id, title, override_reason)
        return
    fail(f"KP「{title}」尚无块清单覆盖，禁止从「未学习」转为「{new_status}」"
         f"（先跑 block_checklist.py pull 拉清单；若 Ben 亲自放行请传 override_reason 留痕）")


def enforce_evidence_on_mastered(kp_id: str, title: str, new_status: str, effective_evidence, override_reason=None, pending_overrides=None):
    """转入「已掌握」必须已有独立盲判回执（evidence 非空）——回执是全系统最硬的
    规矩（2026-12-06 dsh 终审 P1-2 配套）：无回执默认拒绝，override 留痕放行。"""
    if new_status != "已掌握":
        return
    if isinstance(effective_evidence, str) and effective_evidence.strip():
        return
    if isinstance(override_reason, str) and override_reason.strip():
        _record_override(pending_overrides, "mastered_no_evidence", kp_id, title, override_reason)
        return
    fail(f"KP「{title}」转入「已掌握」必须带独立盲判回执 evidence（现为空）"
         f"（先盲判落回执；若 Ben 亲自放行请传 override_reason 留痕）")


def validate_kp_title(title):
    """KP 标题字符门（2026-12-06 dsh 终审 P0-3）：换行/制表符会把快照行劈开、
    让 dashboard_export 计数对不上并连锁收尾对账永久红；「|」是块清单 KP 行的
    分隔符、会让该点永远无法被清单覆盖；标题里伪造「（kp_xxxx）」会被快照
    解析静默截断。一律在写入时拒绝，改名走 kp-rename 事件。
    2026-12-07 审计 B02/B16 收紧：伪后缀正则与 dashboard_export 对齐为 1 位
    hex 起（原 {6,} 放行 1–5 位短后缀、被快照解析在中途截断）；首尾空白直接
    拒绝（清单侧按 strip 后标题匹配，带空白标题永远过不了块清单门成死锁）。"""
    if not isinstance(title, str) or not title.strip():
        fail("KP 标题不能为空")
    if title != title.strip():
        fail(f"KP 标题首尾不许有空白字符（会与块清单匹配脱节）: {title!r}")
    for ch in ("\n", "\r", "\t", "|"):
        if ch in title:
            fail(f"KP 标题含非法字符 {ch!r}（换行/制表/竖线会破坏快照与清单格式）: {title!r}")
    if re.search(r"（kp_[0-9a-f]+(?:_[0-9a-f]+)?）", title):
        fail(f"KP 标题不许伪造 kp_id 后缀（会被快照解析截断）: {title!r}")
    return title


# 严格类型校验工具（2026-12-07 审计 B19）：JSON 数字/字符串不许靠 Python 弱类型
# 隐式混过——bool 是 int 子类（True 会被当 1 落库）、字符串数字会被 float()/int()
# 静默转换、非法日期会被切片截断。attempt/review/metric/grid_timing/session/
# stuck 各事件统一走这里，类型不对当场大声失败，不许静默放行非法值。
def parse_strict_int(val, field_name):
    if isinstance(val, bool) or not isinstance(val, int):
        fail(f"{field_name} 必须是整数，收到: {val!r}")
    return val


def parse_strict_float(val, field_name):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        fail(f"{field_name} 必须是数字，收到: {val!r}")
    f = float(val)
    if not math.isfinite(f):
        fail(f"{field_name} 必须是有限数字，收到: {val!r}")
    return f


def parse_ymd(val, field_name):
    if not isinstance(val, str):
        fail(f"{field_name} 必须是 YYYY-MM-DD 字符串，收到: {val!r}")
    try:
        d = date.fromisoformat(val)
        if d.isoformat() != val:
            raise ValueError
    except ValueError:
        fail(f"{field_name} 必须是 YYYY-MM-DD 格式的合法日期: {val!r}")
    return d


def require_str(val, field_name, allow_empty=False):
    if not isinstance(val, str):
        fail(f"{field_name} 必须是字符串，收到: {type(val).__name__}")
    if not allow_empty and not val.strip():
        fail(f"{field_name} 不能为空或纯空白")
    return val


def upsert_kp(conn, title, subject=None, description=None, status=None, evidence=None, checks_out=None, override_reason=None, pending_overrides=None):
    validate_kp_title(title)
    row = conn.execute("SELECT * FROM knowledge_points WHERE title = ?", (title,)).fetchone()
    ts = now_str()
    subjects = get_subjects(conn)
    if status is not None:
        check_event_status(status)
    if row:
        kp_id = row["kp_id"]
        old_status = row["status"]
        if old_status == ARCHIVED:
            # 归档冻结封口（2026-12-07 审计 B01）：已归档 KP 一律拒收 kp 更新，
            # 解除归档只走 unarchive 子命令（留 archive_log 痕迹）；旧版在此放行，
            # 「未学习 → 归档 → mastery/kp 改已讲解」可绕过块清单门且零留痕。
            fail(f"KP「{title}」（{kp_id}）已归档，冻结拒收 kp 更新（请先跑 learn.py unarchive {kp_id} 恢复）")
        if subject is not None:
            if subject not in subjects:
                fail(f"未注册的学科: {subject}（已注册: {', '.join(subjects)}）")
            if subject != row["subject"]:
                fail(f"标题已存在且学科不一致: 「{title}」记在 {row['subject']} 名下，不能改记到 {subject}")
        if status is not None:
            enforce_checklist_on_activate(kp_id, title, old_status, status, override_reason=override_reason, pending_overrides=pending_overrides)
            enforce_evidence_on_mastered(kp_id, title, status,
                                         evidence if evidence is not None else row["evidence"],
                                         override_reason=override_reason, pending_overrides=pending_overrides)
        fields, vals = [], []
        if description is not None:
            fields.append("description = ?"); vals.append(description)
        if status is not None:
            fields.append("status = ?"); vals.append(status)
        if evidence is not None:
            fields.append("evidence = ?"); vals.append(evidence)
        if fields:
            fields.append("updated_at = ?"); vals.append(ts)
            conn.execute(f"UPDATE knowledge_points SET {', '.join(fields)} WHERE kp_id = ?", vals + [kp_id])
        if status is not None:
            act_chk = reset_review_due_on_activate(conn, kp_id, old_status, status)
            if act_chk and checks_out is not None:
                checks_out.append(act_chk)
        return kp_id
    if not subject:
        fail("新建 KP 必须显式给 subject（不许默认记进高数；已注册: " + ", ".join(subjects) + "）")
    if subject not in subjects:
        fail(f"未注册的学科: {subject}（已注册: {', '.join(subjects)}）")
    kp_id = make_kp_id(title)
    if conn.execute("SELECT 1 FROM knowledge_points WHERE kp_id = ?", (kp_id,)).fetchone():
        # 标题 MD5 前 10 位撞上别的标题：加随机后缀，不许主键冲突裸崩（审计 K12）
        kp_id = kp_id + "_" + uuid.uuid4().hex[:6]
    if status in LEARNED_STATUSES:
        enforce_checklist_on_activate(kp_id, title, "未学习", status, override_reason=override_reason, pending_overrides=pending_overrides)
    enforce_evidence_on_mastered(kp_id, title, status, evidence, override_reason=override_reason, pending_overrides=pending_overrides)
    conn.execute(
        "INSERT INTO knowledge_points(kp_id, title, subject, description, status, evidence, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
        (kp_id, title, subject, description or "", status or "未学习", evidence or "", ts, ts),
    )
    init_review(conn, kp_id)
    return kp_id


def cmd_kp(args):
    title = None
    subject = None
    i = 0
    while i < len(args):
        if args[i] == "--subject" and i + 1 < len(args):
            subject = args[i + 1]; i += 2
        elif title is None:
            title = args[i]; i += 1
        else:
            i += 1
    if not title:
        fail('用法: learn.py kp "标题" --subject math|english|computer|chinese（新建必须给学科）')
    conn = connect()
    kp_id = upsert_kp(conn, title, subject=subject)
    conn.commit(); conn.close()
    verify_writes([(f"kp {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,), {"title": title})])
    print(kp_id)


def event_exists(conn, table, event_id):
    return conn.execute(f"SELECT 1 FROM {table} WHERE event_id = ?", (event_id,)).fetchone() is not None


_auto_id_seq = [0]


def gen_auto_id(conn, table, id_col, prefix):
    """无编号写入的自动编号（2026-12-03 Ben 拍板，盲检待裁「写账防重复」落地）：
    编号 = 写入事件的标识——时间戳（到微秒）＋递增序，不许用内容哈希
    （内容相同的两条合法记录会被哈希编号撞成一条、静默吞掉）。
    递增序进程内单调递增，落库前查存在性、撞了继续递增，
    主键冲突只会大声失败、不会静默丢记录。"""
    _auto_id_seq[0] += 1
    seq = _auto_id_seq[0]
    while True:
        cand = f"{prefix}{datetime.now(TZ).strftime('%Y%m%d%H%M%S%f')}_{seq:04d}"
        if conn.execute(f"SELECT 1 FROM {table} WHERE {id_col} = ?", (cand,)).fetchone() is None:
            return cand
        seq += 1


def require_kp(conn, kp_id):
    row = conn.execute("SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,)).fetchone()
    if not row:
        fail(f"kp_id 不存在: {kp_id}（先用 kp \"标题\" 建点，别猜 id）")
    return row


def handle_event(conn, ev, pending_overrides=None):
    etype = ev.get("event")
    ts = now_str()
    checks = []
    if pending_overrides is None:
        pending_overrides = []
    if etype == "kp":
        title = ev.get("title")
        if not title:
            fail("kp 事件缺 title")
        status = ev.get("status")
        if status is not None:
            check_event_status(status)
        kp_id = upsert_kp(conn, title, subject=ev.get("subject"),
                          description=ev.get("description"), status=status, evidence=ev.get("evidence"),
                          checks_out=checks, override_reason=ev.get("override_reason"),
                          pending_overrides=pending_overrides)
        expect = {"title": title}
        if ev.get("description") is not None:
            expect["description"] = ev["description"]
        if status is not None:
            expect["status"] = status
        if ev.get("evidence") is not None:
            expect["evidence"] = ev["evidence"]
        checks.append((f"kp {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,), expect))
        print(f"[ok] kp {kp_id} {title}")
    elif etype == "session":
        subj = require_str(ev.get("subject", ""), "session.subject", allow_empty=True)
        summary = require_str(ev.get("summary", ""), "session.summary", allow_empty=True)
        if subj and subj not in get_subjects(conn):
            fail(f"session 的 subject 未注册: {subj}（已注册: {', '.join(get_subjects(conn))}）")
        sid = ev.get("id")
        if sid and conn.execute("SELECT 1 FROM sessions WHERE id = ?", (sid,)).fetchone():
            # 与 attempts/mistakes 同口径：同 id 重发只跳过，不许静默覆写原会话总结（审计 K7）
            print(f"[跳过] 同 id 的 session 已存在: {sid}（不覆写原总结）")
            return
        sid = sid or gen_auto_id(conn, "sessions", "id", "s_")
        conn.execute("INSERT INTO sessions(id, subject, summary, created_at) VALUES(?,?,?,?)",
                     (sid, subj, summary, ts))
        checks.append((f"session {sid}", "SELECT * FROM sessions WHERE id = ?", (sid,),
                       {"subject": subj, "summary": summary}))
        print(f"[ok] session {sid}")
    elif etype == "attempt":
        eid = ev.get("event_id")
        if eid and event_exists(conn, "attempts", eid):
            print(f"[跳过] 同 event_id 已存在: {eid}")
            return
        kp_id = ev.get("kp_id")
        if kp_id:
            kp = require_kp(conn, kp_id)
            if kp["status"] == ARCHIVED:
                ovr = ev.get("override_reason")
                if isinstance(ovr, str) and ovr.strip():
                    _record_override(pending_overrides, "attempt_archived_kp", kp_id, kp["title"], ovr)
                else:
                    fail(f"KP「{kp['title']}」已归档，冻结拒收 attempt"
                         f"（先 unarchive 恢复；若 Ben 亲自放行请传 override_reason 留痕）")
            if kp["status"] == "未学习":
                ovr = ev.get("override_reason")
                if isinstance(ovr, str) and ovr.strip():
                    _record_override(pending_overrides, "attempt_unlearned_kp", kp_id, kp["title"], ovr)
                else:
                    fail(f"KP「{kp['title']}」当前仍为「未学习」，禁止直接记 attempt"
                         f"（先拉块清单并转为已讲解；若 Ben 亲自放行请传 override_reason 留痕）")
            init_review(conn, kp_id)
        if ev.get("result") not in ("right", "wrong"):
            fail("attempt 的 result 必须为 right / wrong")
        verdict = ev.get("verdict")
        if not isinstance(verdict, str) or not verdict.strip():
            fail("attempt 必须带非空当场判定 verdict（核心批：判定门合并进 attempt，不许抢跑无判定落账）")
        verdict_clean = verdict.strip()
        # hint_level 严格整数（B19）：bool 是 int 子类、True 旧版被 int() 静默转 1 落库
        hl = parse_strict_int(ev.get("hint_level", 0), "attempt.hint_level")
        if not (0 <= hl <= 3):
            # 负数等价于「无提示独立答对」、会污染掌握判定（2026-12-06 dsh 终审 P1-5）
            fail(f"attempt 的 hint_level 必须在 0–3 之间，收到: {hl}")
        question = require_str(ev.get("question", ""), "attempt.question", allow_empty=True)
        answer = require_str(ev.get("answer", ""), "attempt.answer", allow_empty=True)
        method = require_str(ev.get("method", ""), "attempt.method", allow_empty=True)
        method_ok = ev.get("method_ok")
        if method_ok is None:
            mo = None
        elif isinstance(method_ok, bool):
            mo = 1 if method_ok else 0
        elif isinstance(method_ok, int) and method_ok in (0, 1):
            mo = method_ok
        else:
            # 字符串 "false" 是真值、旧写法会记成 1（选对了），方法选择记录直接失真（审计 K8）
            fail("attempt 的 method_ok 只认 true/false 或 0/1")
        eid_final = eid or gen_auto_id(conn, "attempts", "event_id", "att_")
        conn.execute("INSERT INTO attempts(event_id, kp_id, question, answer, result, hint_level, method, method_ok, verdict, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (eid_final,
                      kp_id, question, answer, ev.get("result"),
                      hl, method, mo, verdict_clean, ts))
        checks.append((f"attempt {eid_final}", "SELECT * FROM attempts WHERE event_id = ?", (eid_final,),
                       {"result": ev.get("result"), "verdict": verdict_clean}))
        print(f"[ok] attempt 已记录（{eid_final}{'，自动编号' if not eid else ''}，判定：{verdict_clean}）")
        if kp_id:
            # KP 侧 FSRS 记账（Ben 2026-12-08 批准）：attempt 的对错就是真实回忆
            # 事件，映射成评分喂卡——wrong→Again(1)、right 且带提示→Hard(2)、
            # right 无提示→Good(3)，与 review 的 result+hint_level 映射同口径。
            # 只记账：不写 review_events（那是卡点复验的正式通道，见 stuck 关闭门）、
            # 不改 KP 状态（状态迁移仍归 review/mastery/stuck 流程）。
            fsrs_rating = 1 if ev.get("result") == "wrong" else (2 if hl > 0 else 3)
            due_a, _res_a = apply_fsrs_review(conn, kp_id, fsrs_rating, ts)
            checks.append((f"attempt_fsrs {kp_id}", "SELECT * FROM reviews WHERE kp_id = ?", (kp_id,),
                           {"last_reviewed_at": ts, "next_due_at": due_a}))
            print(f"[ok] FSRS 记账（{RATING_LABELS[fsrs_rating]}）；下次到期 {due_a}")
    elif etype == "mistake":
        eid = ev.get("event_id")
        if eid and event_exists(conn, "mistakes", eid):
            print(f"[跳过] 同 event_id 已存在: {eid}")
            return
        kp_id = ev.get("kp_id")
        if kp_id:
            require_kp(conn, kp_id)
        cat = ev.get("category", "")
        if cat not in CATEGORIES:
            hint(f"category 不在八类内: {cat}（brief 里会统计成未分类）")
        cause = require_str(ev.get("cause", ""), "mistake.cause", allow_empty=True)
        correction = require_str(ev.get("correction", ""), "mistake.correction", allow_empty=True)
        eid_final = eid or gen_auto_id(conn, "mistakes", "event_id", "mis_")
        conn.execute("INSERT INTO mistakes(event_id, kp_id, category, cause, correction, created_at) VALUES(?,?,?,?,?,?)",
                     (eid_final,
                      kp_id, cat, cause, correction, ts))
        checks.append((f"mistake {eid_final}", "SELECT * FROM mistakes WHERE event_id = ?", (eid_final,),
                       {"category": cat}))
        print(f"[ok] mistake 已记录（{eid_final}{'，自动编号' if not eid else ''}）")
    elif etype == "mistake-update":
        # 错题改分类的唯一正规路径（2026-12-05 Ben 批准补缺口）：mistake 事件只有
        # 新增、同 event_id 重发只跳过，原先没有改分类的口，复查裁定落不了账。
        # 只许改 category 一列，cause/correction 原样保留；目标行不存在大声失败，
        # 不许静默新建一条顶替。改完走同一套回读门核对。
        eid = ev.get("event_id")
        if not eid:
            fail("mistake-update 缺 event_id（要改哪条必须点名，不许猜）")
        row = conn.execute("SELECT * FROM mistakes WHERE event_id = ?", (eid,)).fetchone()
        if not row:
            fail(f"mistake-update 的 event_id 不存在: {eid}（先核对编号，不许新建顶替）")
        cat = ev.get("category")
        if cat is None:
            fail("mistake-update 缺 category")
        if cat not in CATEGORIES and cat != "未分类":
            fail(f"mistake-update 的 category 不在八类内也不是未分类: {cat}")
        old_cat = row["category"]
        conn.execute("UPDATE mistakes SET category = ? WHERE event_id = ?", (cat, eid))
        checks.append((f"mistake-update {eid}", "SELECT * FROM mistakes WHERE event_id = ?", (eid,),
                       {"category": cat}))
        print(f"[ok] mistake {eid} 分类 {old_cat or '(空)'} -> {cat}")
    elif etype == "review":
        kp_id = ev.get("kp_id")
        if not kp_id:
            fail("review 事件缺 kp_id")
        kp = require_kp(conn, kp_id)
        if kp["status"] == ARCHIVED:
            ovr = ev.get("override_reason")
            if isinstance(ovr, str) and ovr.strip():
                _record_override(pending_overrides, "review_archived_kp", kp_id, kp["title"], ovr)
            else:
                fail(f"KP「{kp['title']}」已归档，冻结拒收 review（归档后不许再推 FSRS 排期；"
                     f"先 unarchive 恢复；若 Ben 亲自放行请传 override_reason 留痕）")
        if kp["status"] == "未学习":
            # 与 attempt 同口径拦截（2026-12-07 审计 B15）：旧版只拦归档，未学习 KP
            # 可直接记 review 写 last_reviewed_at，之后真激活时排期重置被误跳过。
            ovr = ev.get("override_reason")
            if isinstance(ovr, str) and ovr.strip():
                _record_override(pending_overrides, "review_unlearned_kp", kp_id, kp["title"], ovr)
            else:
                fail(f"KP「{kp['title']}」当前仍为「未学习」，禁止直接记 review"
                     f"（先拉块清单并转为已讲解；若 Ben 亲自放行请传 override_reason 留痕）")
        # hint_level 严格整数（B19）：bool 不许被 int() 静默转成 1
        hl = parse_strict_int(ev.get("hint_level", 0), "review.hint_level")
        if not (0 <= hl <= 3):
            fail(f"review 的 hint_level 必须在 0–3 之间，收到: {hl}")
        # 评分: 优先用 rating(1-4 或 again/hard/good/easy)；缺省时由 result+hint_level 映射（兼容旧契约）
        rating = ev.get("rating")
        if rating is not None:
            if isinstance(rating, str):
                rating = RATING_WORDS.get(rating.strip().lower())
            if isinstance(rating, bool) or not isinstance(rating, int) or rating not in (1, 2, 3, 4):
                # true 会被 ==1 混过、3.0 会被 ==3 混过，都不许（审计 K8）
                fail("review 的 rating 必须为 1-4 的整数或 again/hard/good/easy")
        else:
            result0 = ev.get("result")
            if result0 not in ("pass", "fail"):
                fail("review 需提供 rating，或 result(pass/fail)+hint_level")
            rating = 1 if result0 == "fail" else (2 if hl > 0 else 3)
        result = "fail" if rating == 1 else "pass"
        # 短窗同内容双写防重（2026-12-06 P1-6 ③）：10 秒内同 KP、同 rating、同 hint_level
        # 的重复提交视作幂等重试跳过（不重复改 FSRS 排期、不重复记流水、不虚加 streak）；
        # 不同 rating（如 G24 同秒先评 3 再评 1）或传 force=true 照常放行。
        if not ev.get("force"):
            has_re = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_events'"
            ).fetchone()
            if has_re:
                prev_re = conn.execute(
                    "SELECT rating, hint_level, created_at FROM review_events "
                    "WHERE kp_id = ? ORDER BY id DESC LIMIT 1", (kp_id,)
                ).fetchone()
                if prev_re and prev_re["rating"] == rating and prev_re["hint_level"] == hl:
                    try:
                        prev_dt = datetime.strptime(prev_re["created_at"], "%Y-%m-%d %H:%M:%S")
                        cur_dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
                        if 0 <= (cur_dt - prev_dt).total_seconds() <= 10:
                            print(f"[跳过] review {kp_id} 10 秒内已有相同评分 {rating}，防重复提交（不重复改排期、不重复写流水）")
                            return []
                    except ValueError:
                        pass
        # FSRS 排期（记账路与 attempt 共用 apply_fsrs_review，口径见该函数）
        due, result = apply_fsrs_review(conn, kp_id, rating, ts)
        conn.execute("CREATE TABLE IF NOT EXISTS review_events (id INTEGER PRIMARY KEY AUTOINCREMENT, kp_id TEXT, rating INTEGER, result TEXT, hint_level INTEGER, created_at TEXT)")
        ins_cur = conn.execute("INSERT INTO review_events(kp_id, rating, result, hint_level, created_at) VALUES(?,?,?,?,?)",
                               (kp_id, rating, result, hl, ts))
        checks.append((f"review {kp_id}", "SELECT * FROM reviews WHERE kp_id = ?", (kp_id,),
                       {"next_due_at": due, "last_result": result}))
        # 回读按刚写入行的 id 精准核对，不许按秒级 created_at 查：同秒同 KP 连写
        # 两次时旧查法 fetchone 会取到第一条旧记录、把已落盘的第二次误判失败
        # （2026-12-04 外部审阅 P0-2，副本实跑复现）
        checks.append((f"review_event {kp_id}", "SELECT * FROM review_events WHERE id = ?",
                       (ins_cur.lastrowid,), {"rating": rating, "result": result}))
        if kp["status"] == "已掌握" and result == "fail":
            conn.execute("UPDATE knowledge_points SET status='需复习', updated_at=? WHERE kp_id=?", (ts, kp_id))
            checks.append((f"review_downgrade {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?",
                           (kp_id,), {"status": "需复习"}))
            print(f"[ok] review 已记录（{RATING_LABELS[rating]}，FSRS）；{kp['title']} 由已掌握自动降级为需复习；下次到期 {due}")
        else:
            print(f"[ok] review 已记录（{RATING_LABELS[rating]}，FSRS）；下次到期 {due}")
    elif etype == "mastery":
        kp_id = ev.get("kp_id")
        if not kp_id:
            fail("mastery 事件缺 kp_id")
        kp = require_kp(conn, kp_id)
        if kp["status"] == ARCHIVED:
            # 归档冻结封口（2026-12-07 审计 B01）：mastery 不许把已归档 KP 直接改回
            # 活跃态——旧版在此零检查，「归档 → mastery」可绕块清单门复活且不留痕。
            fail(f"KP「{kp['title']}」（{kp_id}）已归档，冻结拒收 mastery（请先跑 learn.py unarchive {kp_id} 恢复）")
        status = ev.get("status")
        check_event_status(status)
        enforce_checklist_on_activate(kp_id, kp["title"], kp["status"], status, override_reason=ev.get("override_reason"), pending_overrides=pending_overrides)
        enforce_evidence_on_mastered(kp_id, kp["title"], status,
                                     ev.get("evidence") if ev.get("evidence") is not None else kp["evidence"],
                                     override_reason=ev.get("override_reason"), pending_overrides=pending_overrides)
        # evidence 只在事件显式给出时才写：旧版无条件覆写成 ev.get("evidence","")，
        # 后续任一不带回执的状态变更都会把盲判回执静默清空（2026-12-06 dsh 终审 P0-2）
        if ev.get("evidence") is not None:
            conn.execute("UPDATE knowledge_points SET status=?, evidence=?, updated_at=? WHERE kp_id=?",
                         (status, ev["evidence"], ts, kp_id))
            expect_m = {"status": status, "evidence": ev["evidence"]}
        else:
            conn.execute("UPDATE knowledge_points SET status=?, updated_at=? WHERE kp_id=?",
                         (status, ts, kp_id))
            expect_m = {"status": status}
        checks.append((f"mastery {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,),
                       expect_m))
        act_chk = reset_review_due_on_activate(conn, kp_id, kp["status"], status)
        if act_chk:
            checks.append(act_chk)
        print(f"[ok] mastery {kp_id} -> {status}")
    elif etype == "stuck":
        title = require_str(ev.get("title"), "stuck.title").strip()
        subj = require_str(ev.get("subject"), "stuck.subject")
        if subj not in get_subjects(conn):
            fail(f"未注册的学科: {subj}（已注册: {', '.join(get_subjects(conn))}）")
        detail = require_str(ev.get("detail", ""), "stuck.detail", allow_empty=True)
        kp_id = ev.get("kp_id")
        if kp_id:
            require_kp(conn, kp_id)
        if not ev.get("id"):
            dup = conn.execute("SELECT id, status FROM stuck_points WHERE title=? AND status!='closed'",
                               (title,)).fetchone()
            if dup:
                print(f"[提示] 同名卡点已在池中（{dup['id']}，状态 {dup['status']}），未重复入池；更新请用 stuck-update")
                return
        sid = ev.get("id")
        if sid and conn.execute("SELECT 1 FROM stuck_points WHERE id = ?", (sid,)).fetchone():
            # 带显式 id 重发不许 REPLACE：会把已关闭/待复验卡点的 closed_at、recheck_at
            # 清空并打回 open，等于静默「复活」（审计 K6）；更新走 stuck-update
            print(f"[提示] 卡点 {sid} 已存在，未重复入池；更新请用 stuck-update")
            return
        sid = sid or gen_auto_id(conn, "stuck_points", "id", "stk_")
        conn.execute("INSERT INTO stuck_points(id, kp_id, subject, title, detail, status, created_at) VALUES(?,?,?,?,?,?,?)",
                     (sid, kp_id, subj, title, detail, "open", ts))
        checks.append((f"stuck {sid}", "SELECT * FROM stuck_points WHERE id = ?", (sid,),
                       {"title": title, "status": "open"}))
        print(f"[ok] stuck {sid} {title}（已入池）")
    elif etype == "stuck-update":
        sid = ev.get("id")
        if not sid:
            fail("stuck-update 事件缺 id")
        row = conn.execute("SELECT * FROM stuck_points WHERE id = ?", (sid,)).fetchone()
        if not row:
            fail(f"卡点不存在: {sid}")
        status = ev.get("status")
        if status not in ("open", "rechecking", "closed", "downgraded"):
            fail("stuck-update 的 status 必须为 open/rechecking/closed/downgraded")
        # 流转时清掉对侧残留字段，不许出现「已关闭还挂着复验日」这类自相矛盾的行（审计 K6）
        if status == "closed":
            if row["kp_id"]:
                has_re = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_events'"
                ).fetchone()
                passed_re = None
                if has_re:
                    # 通过复验必须是无提示独立通过（rating>=3）：带提示的 Hard 只算
                    # 费劲通过、不算独立复验（2026-12-07 审计 B15 必改项）。
                    passed_re = conn.execute(
                        "SELECT id, created_at FROM review_events WHERE kp_id = ? AND result = 'pass' "
                        "AND rating >= 3 AND created_at >= ? LIMIT 1",
                        (row["kp_id"], row["created_at"] or "")
                    ).fetchone()
                if not passed_re:
                    ovr = ev.get("override_reason")
                    if isinstance(ovr, str) and ovr.strip():
                        _record_override(pending_overrides, "stuck_close_no_review", row["kp_id"], row["title"], ovr)
                    else:
                        fail(f"卡点 {sid}（{row['kp_id']}）尚无入池后无提示通过（rating>=3）的 review_events 复验流水，禁止直接 closed"
                             f"（先跑 review 复验；若 Ben 亲自放行请传 override_reason 留痕）")
                else:
                    # 延迟口径只提示不拦（B15 保守档）：通过复验距入池不足 2 天时出声，
                    # 「rechecking 前置 + 延迟 ≥2 天」焊成硬门与否留 Ben 拍板。
                    try:
                        _sd = date.fromisoformat(str(row["created_at"])[:10])
                        _rd = date.fromisoformat(str(passed_re["created_at"])[:10])
                        if (_rd - _sd).days < 2:
                            hint(f"卡点 {sid} 的通过复验距入池不足 2 天（协议口径为延迟 ≥2 天复验），本次放行但请注意")
                    except (TypeError, ValueError):
                        pass
            else:
                # 无 KP 的卡点没有 review_events 可查：旧版整段跳过、直接放行
                # （2026-12-06 dsh 终审 P1-3）。一律走留门：关闭必须带 Ben 放行理由留痕。
                ovr = ev.get("override_reason")
                if isinstance(ovr, str) and ovr.strip():
                    _record_override(pending_overrides, "stuck_close_no_kp", None, row["title"], ovr)
                else:
                    fail(f"卡点 {sid} 未挂 KP、没有复验流水可核，禁止直接 closed"
                         f"（确认已当面复验通过后，传 override_reason 写明依据留痕放行）")
            closed_at, recheck_at = ts, None
        elif status == "open":
            closed_at, recheck_at = None, ev.get("recheck_at")
        elif status == "rechecking":
            closed_at, recheck_at = None, ev.get("recheck_at", row["recheck_at"])
        else:  # downgraded
            closed_at, recheck_at = row["closed_at"], ev.get("recheck_at", row["recheck_at"])
        if recheck_at is not None:
            try:
                _d = date.fromisoformat(str(recheck_at))
                if _d.isoformat() != str(recheck_at):
                    raise ValueError
            except ValueError:
                fail(f"recheck_at 必须是 YYYY-MM-DD 格式的日期: {recheck_at}")
        if status == "rechecking" and not recheck_at:
            fail("转 rechecking 必须带 recheck_at（学会后 2–3 天的复验日期）——没有日期的复验等于没有复验")
        conn.execute("UPDATE stuck_points SET status=?, closed_at=?, recheck_at=? WHERE id=?",
                     (status, closed_at, recheck_at, sid))
        checks.append((f"stuck-update {sid}", "SELECT * FROM stuck_points WHERE id = ?", (sid,),
                       {"status": status, "closed_at": closed_at, "recheck_at": recheck_at}))
        print(f"[ok] stuck {sid} -> {status}")
    elif etype == "metric":
        # name/value 严格类型（B19）：纯空白名、value=true 旧版都静默落库
        name = require_str(ev.get("name"), "metric.name").strip()
        # NaN/Infinity 入 sqlite 变 NULL、回读判失败但行已提交（2026-12-06 dsh 终审 P2-1），
        # parse_strict_float 已含有限性校验
        value = parse_strict_float(ev.get("value"), "metric.value")
        # day 可选（补账用，2026-12-06 dsh 终审 P2-3）：格式严格校验，且不许写未来
        # 日期；缺省记今天。显式传 "" 也要拒——不许用 or 把空串静默吞成今天（B19）。
        mday_raw = ev.get("day") if ev.get("day") is not None else today().isoformat()
        _md = parse_ymd(mday_raw, "metric.day")
        mday = _md.isoformat()
        if _md > today():
            fail(f"metric 的 day 不许写未来日期: {mday}")
        ins_cur = conn.execute("INSERT INTO metrics(name, value, note, day, created_at) VALUES(?,?,?,?,?)",
                               (name, value, ev.get("note", ""), mday, ts))
        # 回读按 id 精准核对（同 review_event，同秒同名连记会误判，审阅 P0-2）
        checks.append((f"metric {name}", "SELECT * FROM metrics WHERE id = ?", (ins_cur.lastrowid,),
                       {"value": value, "day": mday}))
        print(f"[ok] metric {name} = {value}")
    elif etype == "grid_timing":
        # 晚间场每格实测计时（2026-12-04 立，排课闸定标的数据采集通道）：
        # 换格当场落上一格一条；minutes 给了就用，没给且 started_at/ended_at
        # 齐全就按两时刻算；两样都没有直接报错——计时缺数不许靠收尾补编。
        grid = ev.get("grid")
        if grid not in GRID_CODES:
            fail(f"grid_timing 的 grid 必须是 {'/'.join(GRID_CODES)} 之一，收到: {grid}")
        eid = ev.get("event_id")
        if eid and event_exists(conn, "grid_timings", eid):
            print(f"[跳过] 同 event_id 已存在: {eid}")
            return
        started = ev.get("started_at") or ""
        ended = ev.get("ended_at") or ""
        minutes = ev.get("minutes")
        if minutes is None and started and ended:
            try:
                minutes = round((datetime.fromisoformat(ended)
                                 - datetime.fromisoformat(started)).total_seconds() / 60.0, 1)
            except Exception:
                fail(f"grid_timing 的 started_at/ended_at 不是合法时间: {started} / {ended}")
        if minutes is None:
            fail("grid_timing 缺 minutes（也没给齐 started_at/ended_at 可算）——计时缺数不许凭空补")
        # minutes 严格数字（B19）：字符串数字不许靠 float() 静默混过
        minutes = parse_strict_float(minutes, "grid_timing.minutes")
        if minutes < 0:
            fail("grid_timing 的 minutes 必须是有限的非负数字")
        # day 严格校验（B19）：旧版 (ev.get("day") or ts)[:10] 会把
        # "2026-12-06GARBAGE" 静默截断成合法日期落库、整数 day 直接裸 TypeError
        raw_day = ev.get("day")
        day = ts[:10] if raw_day is None else raw_day
        _gd = parse_ymd(day, "grid_timing.day")
        day = _gd.isoformat()
        if _gd > today() + timedelta(days=7):
            # 2099-01-01 这类日期照收会把计时记进没人会看的日子（dsh 终审 P2 附注）；
            # 但 day 是场景日期（记录周可提前/补记几天内），放宽到未来 7 天为止，
            # 超出按日期写错处理。metric 的 day 是实测落账日，仍严格不许未来。
            fail(f"grid_timing 的 day 离今天超过 7 天，多半是日期写错: {day}")
        eid_final = eid or gen_auto_id(conn, "grid_timings", "event_id", "gt_")
        conn.execute("INSERT INTO grid_timings(event_id, day, grid, started_at, ended_at, minutes, created_at)"
                     " VALUES(?,?,?,?,?,?,?)",
                     (eid_final, day, grid, started, ended, minutes, ts))
        checks.append((f"grid_timing {eid_final}",
                       "SELECT * FROM grid_timings WHERE event_id = ?", (eid_final,),
                       {"grid": grid, "day": day, "minutes": minutes}))
        print(f"[ok] grid_timing {eid_final} {GRID_LABELS[grid]} {day} {minutes:g} 分钟")
    elif etype == "kp-rename":
        # 改名的唯一正规路径（2026-12-06 dsh 终审 P0-3 配套）：upsert 按标题匹配，
        # 标题写错原本只能新建一个点、错点永久累积。改名留 updated_at 痕迹，
        # 新标题同样过字符门，且不许与已有标题撞车。
        kp_id = ev.get("kp_id")
        if not kp_id:
            fail("kp-rename 事件缺 kp_id")
        kp = require_kp(conn, kp_id)
        if kp["status"] == ARCHIVED:
            # 归档冻结封口（2026-12-07 审计 B01）：已归档 KP 拒收改名，先 unarchive
            fail(f"KP「{kp['title']}」（{kp_id}）已归档，冻结拒收改名（请先跑 learn.py unarchive {kp_id} 恢复）")
        new_title = validate_kp_title(ev.get("title"))
        clash = conn.execute("SELECT kp_id FROM knowledge_points WHERE title = ? AND kp_id != ?",
                             (new_title, kp_id)).fetchone()
        if clash:
            fail(f"新标题「{new_title}」已被 {clash['kp_id']} 占用，不许改名撞车（先处理那个点）")
        conn.execute("UPDATE knowledge_points SET title = ?, updated_at = ? WHERE kp_id = ?",
                     (new_title, ts, kp_id))
        checks.append((f"kp-rename {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,),
                       {"title": new_title}))
        print(f"[ok] kp {kp_id} 改名「{kp['title']}」->「{new_title}」")
    else:
        fail(f"未知 event 类型: {etype}（合法: kp/kp-rename/session/attempt/mistake/mistake-update/review/mastery/stuck/stuck-update/metric/grid_timing）")
    return checks


def _reject_json_constant(x):
    # json.loads 默认接受 NaN/Infinity/-Infinity（非标准 JSON），float('nan')
    # 入 sqlite 变 NULL 造成半写坏账（2026-12-06 dsh 终审 P2-1）——解析期就拒。
    raise ValueError(f"非法数值常量: {x}")


def cmd_log(args):
    if not args or args[0] != "-":
        fail("写库只走 stdin: 用 echo '{...}' | python3 learn.py log -")
    raw = sys.stdin.read().strip()
    if not raw:
        fail("stdin 为空，没有收到 JSON")
    try:
        ev = json.loads(raw, parse_constant=_reject_json_constant)
    except Exception as e:
        fail(f"JSON 解析失败: {e}")
    if not isinstance(ev, dict):
        # 合法 JSON 但不是对象时旧版直接 AttributeError 裸 traceback（dsh 终审 P2-2）
        fail(f"事件必须是单个 JSON 对象，收到: {type(ev).__name__}")
    conn = connect()
    # 放行留痕延后落盘（B07）：handle_event 只收集 pending_overrides，全部校验
    # 通过、commit 成功且回读核对无误后才统一写入 gate_overrides.jsonl
    pending_overrides = []
    checks = handle_event(conn, ev, pending_overrides) or []
    conn.commit(); conn.close()
    verify_writes(checks)
    for gname, kpid, ttl, rsn in pending_overrides:
        log_gate_override(gname, kpid, ttl, rsn)


def parse_n(args, default=5):
    n = default
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--n" and i + 1 < len(args):
            try:
                n = int(args[i + 1])
            except ValueError:
                fail(f"--n 必须是整数: {args[i + 1]}")
            i += 2
        elif a.isdigit():
            n = int(a); i += 1
        else:
            i += 1
    if n < 1:
        fail(f"--n 必须为正整数: {n}")
    return n


def _card_retrievability(scheduler, fsrs, card_json):
    """卡有真实评分数据（stability/last_review 已落）时返回当前预测保持率 R；
    新卡或卡数据不可读返回 None（分诊排序里视为「无数据」排尾）。"""
    if not card_json:
        return None
    try:
        card = fsrs.Card.from_json(card_json)
    except Exception:
        return None
    if card.stability is None or card.last_review is None:
        return None
    return scheduler.get_card_retrievability(card)


def due_rows(conn, limit=None):
    t = today().isoformat()
    q = ("SELECT r.*, k.title, k.subject, k.status FROM reviews r "
         "JOIN knowledge_points k ON k.kp_id = r.kp_id "
         "WHERE r.next_due_at <= ? AND k.status IN ('已讲解','理解待验证','练习中','需复习','已掌握') "
         "ORDER BY r.next_due_at ASC")
    rows = conn.execute(q, (t,)).fetchall()
    # 分诊排序（Ben 2026-12-08 批准）：队列成员口径不变（到期日＋状态，仍由上面
    # 的查询决定），队列内先按 FSRS 预测保持率 R 升序——快忘透的排前；还没有
    # 真实评分数据的 KP 排尾、组内仍按到期日升序（与旧序一致）。R 只是排序
    # 信号，不决定谁进队列。fsrs 不可用时退回纯到期日序并出声，不许静默降级。
    try:
        fsrs = load_fsrs()
        scheduler = make_scheduler()
    except Exception as e:
        hint(f"due 分诊排序退回到期日序：FSRS 不可用（{e}）")
        return rows[:limit] if limit else rows

    def _triage_key(r):
        R = _card_retrievability(scheduler, fsrs, r["fsrs_card"])
        if R is None:
            return (1, 0.0, r["next_due_at"])
        return (0, R, r["next_due_at"])

    rows = sorted(rows, key=_triage_key)
    return rows[:limit] if limit else rows


def cmd_due(args):
    n = parse_n(args, default=5)
    conn = connect_ro()
    rows = due_rows(conn, limit=n)
    if not rows:
        print("今天没有到期复习。")
    else:
        print(f"到期复习（今天及以前，共显示 {len(rows)} 条）:")
        for r in rows:
            print(f"- [{r['subject']}] {r['title']}（{r['status']}）到期 {r['next_due_at']}，连续成功 {r['streak_ok']} / 失败 {r['streak_fail']}，kp_id={r['kp_id']}")
    conn.close()


def cmd_brief(args):
    n = parse_n(args, default=5)
    conn = connect_ro()
    kp_count = conn.execute("SELECT COUNT(*) c FROM knowledge_points WHERE status != ?", (ARCHIVED,)).fetchone()["c"]
    archived_count = conn.execute("SELECT COUNT(*) c FROM knowledge_points WHERE status = ?", (ARCHIVED,)).fetchone()["c"]
    sess_count = conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
    # 空库判据补齐（2026-12-07 审计 B12）：只有卡点/指标/错题/作答而还没建 KP 时
    # 旧版误报「数据库为空」，把已有数据全部隐藏；四表全为 0 才算真空库。
    other_count = (
        conn.execute("SELECT COUNT(*) c FROM stuck_points").fetchone()["c"]
        + conn.execute("SELECT COUNT(*) c FROM metrics").fetchone()["c"]
        + conn.execute("SELECT COUNT(*) c FROM mistakes").fetchone()["c"]
        + conn.execute("SELECT COUNT(*) c FROM attempts").fetchone()["c"]
    )
    if kp_count == 0 and sess_count == 0 and archived_count == 0 and other_count == 0:
        print("数据库为空：尚无知识点与学习记录。先确认学科与目标再建档，不要编历史。")
        conn.close()
        return
    subjects = get_subjects(conn)
    print(f"== 学习进度 brief（{today().isoformat()}）==")
    print(f"知识点总数: {kp_count}")
    for st in ACTIVE_STATUSES:
        c = conn.execute("SELECT COUNT(*) c FROM knowledge_points WHERE status = ?", (st,)).fetchone()["c"]
        if c:
            print(f"  {st}: {c}")
    if archived_count:
        print(f"  已归档: {archived_count}（不计入总数）")
    print("按学科:")
    for sid, name in subjects.items():
        rows = conn.execute("SELECT status, COUNT(*) c FROM knowledge_points WHERE subject = ? AND status != ? GROUP BY status", (sid, ARCHIVED)).fetchall()
        if rows:
            print(f"  {name}: " + "，".join(f"{r['status']} {r['c']}" for r in rows))
    rows = due_rows(conn, limit=n)
    print(f"到期复习（前 {n} 条）:")
    if rows:
        for r in rows:
            print(f"  - {r['title']}（到期 {r['next_due_at']}）")
    else:
        print("  无")
    mrows = conn.execute("SELECT category, COUNT(*) c FROM mistakes GROUP BY category").fetchall()
    if mrows:
        # 映射后二次聚合（O01）：库里两种非八类原始值（如 "" 与「粗心」）旧版各打
        # 一行「未分类: 1」，brief 与仪表盘出现重复未分类项；先归一再计数。
        agg = {}
        for r in mrows:
            cat = r["category"] if r["category"] in CATEGORIES else "未分类"
            agg[cat] = agg.get(cat, 0) + r["c"]
        print("错题分类统计:")
        for cat, cnt in sorted(agg.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  {cat}: {cnt}")
    srows = conn.execute("SELECT id, title, status, created_at, recheck_at FROM stuck_points WHERE status IN ('open','rechecking')").fetchall()
    def _age_days(created):
        # created_at 任一行是 NULL/异格式时只跳过该行，不许整个 brief 崩（审计 K12）
        try:
            return (today() - date.fromisoformat(str(created)[:10])).days
        except (TypeError, ValueError):
            return None
    old_stuck = sum(1 for r in srows if r["status"] == "open" and (_age_days(r["created_at"]) or 0) >= 10)
    print(f"卡点池: 未销 {len(srows)}（其中 open 躺超 10 天 {old_stuck}）")
    overdue = [r for r in srows if r["status"] == "rechecking" and (not r["recheck_at"] or r["recheck_at"] < today().isoformat())]
    if overdue:
        print("复验逾期（rechecking 未按期复验）:")
        for r in overdue:
            print(f"  - {r['title']}（{r['id']}，复验日 {r['recheck_at'] or '未落日期'}）")
    met = conn.execute("SELECT name, value, day FROM metrics WHERE id IN (SELECT MAX(id) FROM metrics GROUP BY name) ORDER BY name").fetchall()
    if met:
        print("近期指标（每项最新一条）:")
        for r in met:
            print(f"  {r['name']}: {r['value']}（{r['day']}）")
    last = conn.execute("SELECT * FROM sessions ORDER BY created_at DESC LIMIT 1").fetchone()
    if last:
        print(f"最近一次会话: [{last['subject']}] {last['summary']}")
    conn.close()


def build_snapshot(conn) -> str:
    subjects = get_subjects(conn)
    lines = [f"# 学习状态快照", "", f"生成日期: {today().isoformat()}（与库不一致时以库为准，跑 snap 重建）", ""]
    total = conn.execute("SELECT COUNT(*) c FROM knowledge_points WHERE status != ?", (ARCHIVED,)).fetchone()["c"]
    lines.append(f"知识点总数: {total}")
    counts = []
    for st in ACTIVE_STATUSES:
        c = conn.execute("SELECT COUNT(*) c FROM knowledge_points WHERE status = ?", (st,)).fetchone()["c"]
        counts.append(f"{st} {c}")
    lines.append("状态计数: " + " / ".join(counts))
    lines.append("")
    for sid, name in subjects.items():
        kps = conn.execute("SELECT * FROM knowledge_points WHERE subject = ? AND status != ? ORDER BY status, title", (sid, ARCHIVED)).fetchall()
        if not kps:
            continue
        lines.append(f"## {name}")
        for k in kps:
            rv = conn.execute("SELECT * FROM reviews WHERE kp_id = ?", (k["kp_id"],)).fetchone()
            due = f"，下次复习 {rv['next_due_at']}" if rv else ""
            lines.append(f"- [{k['status']}] {k['title']}（{k['kp_id']}）{due}")
            if k["evidence"]:
                lines.append(f"  证据: {k['evidence']}")
        lines.append("")
    rows = due_rows(conn)
    lines.append("## 已到期复习")
    if rows:
        for r in rows:
            lines.append(f"- {r['title']}（到期 {r['next_due_at']}）")
    else:
        lines.append("- 无")
    lines.append("")
    archived = conn.execute("SELECT * FROM knowledge_points WHERE status = ? ORDER BY title", (ARCHIVED,)).fetchall()
    if archived:
        lines.append("## 已归档（不计入总数）")
        for k in archived:
            lines.append(f"- {k['title']}（{k['kp_id']}，已归档）")
        lines.append("")
    return "\n".join(lines)


def cmd_snap():
    conn = connect_ro()
    text = build_snapshot(conn)
    sp = snap_path()
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(text, encoding="utf-8")
    conn.close()
    print(f"快照已生成: {sp}")


def cmd_selfcheck():
    problems = []
    p = db_path()
    if not p.exists():
        fail("数据库不存在，先跑 learn.py init")
    conn = connect_ro()
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    need = {"subjects", "knowledge_points", "sessions", "attempts", "mistakes", "reviews", "stuck_points", "metrics"}
    missing = need - tables
    if missing:
        # 缺表先退出（2026-12-07 审计 B19）：0 字节残库旧版只记 problems 不返回，
        # 下一行立刻查不存在的表、裸 OperationalError Traceback 收尾。
        print(f"[失败] selfcheck: 缺表: {', '.join(sorted(missing))}（跑 learn.py init 建表）", file=sys.stderr)
        conn.close()
        sys.exit(1)
    bad = conn.execute("SELECT title, status FROM knowledge_points WHERE status NOT IN (%s)" %
                       ",".join("?" * len(STATUSES)), STATUSES).fetchall()
    for r in bad:
        problems.append(f"非法 status: {r['title']} -> {r['status']}")
    orphan = conn.execute("SELECT r.kp_id FROM reviews r LEFT JOIN knowledge_points k ON k.kp_id = r.kp_id WHERE k.kp_id IS NULL").fetchall()
    for r in orphan:
        problems.append(f"复习记录指向不存在的 kp_id: {r['kp_id']}")
    norev = conn.execute("SELECT k.title FROM knowledge_points k LEFT JOIN reviews r ON r.kp_id = k.kp_id WHERE r.kp_id IS NULL AND k.status != ?", (ARCHIVED,)).fetchall()
    for r in norev:
        problems.append(f"KP 没有复习排期行: {r['title']}（跑 init 回填）")
    try:
        fsrs_mod = load_fsrs()
        for r in conn.execute("SELECT kp_id, fsrs_card FROM reviews WHERE fsrs_card != ''").fetchall():
            try:
                fsrs_mod.Card.from_json(r["fsrs_card"])
            except Exception:
                problems.append(f"FSRS 卡数据损坏: {r['kp_id']}")
    except Exception as e:
        problems.append(f"FSRS 引擎不可用: {e}")
    sp = snap_path()
    if not sp.exists():
        problems.append("快照不存在（跑 snap 生成）")
    else:
        snap_text = sp.read_text(encoding="utf-8", errors="replace")
        total = conn.execute("SELECT COUNT(*) c FROM knowledge_points WHERE status != ?", (ARCHIVED,)).fetchone()["c"]
        if f"知识点总数: {total}" not in snap_text:
            problems.append("库/快照不一致（总数；跑 snap 重建）")
        counts = []
        for st in ACTIVE_STATUSES:
            c = conn.execute("SELECT COUNT(*) c FROM knowledge_points WHERE status = ?", (st,)).fetchone()["c"]
            counts.append(f"{st} {c}")
        if ("状态计数: " + " / ".join(counts)) not in snap_text:
            problems.append("库/快照不一致（状态计数；跑 snap 重建）")
    conn.close()
    if problems:
        for x in problems:
            print(f"[失败] selfcheck: {x}", file=sys.stderr)
        sys.exit(1)
    print("selfcheck 通过: 表齐全，status 合法，库/快照一致。")


def cmd_archive(args, unarchive=False):
    if not args:
        fail("用法: learn.py archive <kp_id> / learn.py unarchive <kp_id>")
    kp_id = args[0]
    conn = connect()
    kp = require_kp(conn, kp_id)
    ts = now_str()
    if not unarchive:
        if kp["status"] == ARCHIVED:
            print(f"[跳过] {kp_id} {kp['title']} 已经是已归档")
            conn.close()
            return
        log_cur = conn.execute("INSERT INTO archive_log(kp_id, prev_status, action, created_at) VALUES(?,?,?,?)",
                               (kp_id, kp["status"], "archive", ts))
        conn.execute("UPDATE knowledge_points SET status=?, updated_at=? WHERE kp_id=?", (ARCHIVED, ts, kp_id))
        conn.commit(); conn.close()
        # 回读按 id 精准核对（同秒归档/取消归档连写会误判，审阅 P0-2）
        verify_writes([(f"archive {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,), {"status": ARCHIVED}),
                       (f"archive_log {kp_id}", "SELECT * FROM archive_log WHERE id = ?", (log_cur.lastrowid,), {"action": "archive"})])
        print(f"[ok] 已归档 {kp_id} {kp['title']}（原状态 {kp['status']}；历史 attempts/reviews/mistakes 保留；不再计入总数与到期队列）")
    else:
        if kp["status"] != ARCHIVED:
            print(f"[跳过] {kp_id} {kp['title']} 当前状态是 {kp['status']}，不在归档中")
            conn.close()
            return
        row = conn.execute("SELECT prev_status FROM archive_log WHERE kp_id = ? AND action = 'archive' ORDER BY id DESC LIMIT 1", (kp_id,)).fetchone()
        prev = row["prev_status"] if row and row["prev_status"] in ACTIVE_STATUSES else "需复习"
        log_cur = conn.execute("INSERT INTO archive_log(kp_id, prev_status, action, created_at) VALUES(?,?,?,?)",
                               (kp_id, ARCHIVED, "unarchive", ts))
        conn.execute("UPDATE knowledge_points SET status=?, updated_at=? WHERE kp_id=?", (prev, ts, kp_id))
        # 恢复活跃态时补建排期行（O03）：归档前若 reviews 行缺失，旧版恢复后
        # selfcheck 报「KP 没有复习排期行」；init_review 有才跳过、无则补建。
        init_review(conn, kp_id)
        conn.commit(); conn.close()
        verify_writes([(f"unarchive {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,), {"status": prev}),
                       (f"archive_log {kp_id}", "SELECT * FROM archive_log WHERE id = ?", (log_cur.lastrowid,), {"action": "unarchive"})])
        print(f"[ok] 已取消归档 {kp_id} {kp['title']} -> {prev}")


def main():
    if len(sys.argv) < 2:
        fail("用法: learn.py init|brief|kp|log|due|snap|selfcheck|archive|unarchive")
    cmd, args = sys.argv[1], sys.argv[2:]
    try:
        if cmd == "init":
            cmd_init()
        elif cmd == "brief":
            cmd_brief(args)
        elif cmd == "kp":
            cmd_kp(args)
        elif cmd == "log":
            cmd_log(args)
        elif cmd == "due":
            cmd_due(args)
        elif cmd == "snap":
            cmd_snap()
        elif cmd == "selfcheck":
            cmd_selfcheck()
        elif cmd == "archive":
            cmd_archive(args)
        elif cmd == "unarchive":
            cmd_archive(args, unarchive=True)
        else:
            fail(f"未知子命令: {cmd}")
    except sqlite3.OperationalError as e:
        # 残库（0 字节/未 init）读命令裸 Traceback 兜底（2026-12-07 审计 B19）：
        # 缺表一律转成干净 [失败] 并指路 init，其余 OperationalError 原样抛。
        if "no such table" in str(e):
            fail(f"数据库缺表或未初始化（{e}）——先跑 learn.py init")
        raise


if __name__ == "__main__":
    main()
