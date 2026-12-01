#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
learn.py — 个人学习系统唯一写入口（按 learn 插件契约在本机重建）

子命令: init / brief [--n N] / kp "标题" [--subject X] / log - / due [--n N] / snap / selfcheck / archive <kp_id> / unarchive <kp_id>
归档: 第七态「已归档」——KP 退出总数、到期队列、快照与仪表盘计数，但 attempts/reviews/mistakes
历史保留不删；归档前的状态记入 archive_log 表，unarchive 按记录恢复（无记录则恢复为需复习）。
环境变量: LEARN_DB（数据库路径）, LEARN_SNAP（快照路径）— 演练时必须指向临时目录。
排期引擎: FSRS-6（open-spaced-repetition/py-fsrs，装在本目录 .venv），目标记忆率 0.9，
已关闭分钟级 learning steps（知识点复习按天计）。review 事件可用 rating(1-4) 或旧的
result+hint_level（自动映射: fail→Again, pass+提示→Hard, pass 无提示→Good）。
退出码: 0 成功（含 [跳过] 幂等）; 1 失败，原因在 stderr 的 [失败] 行; [提示] 走 stderr 不影响退出码。
"""
import sys, os, json, sqlite3, hashlib, uuid
from pathlib import Path
from datetime import datetime, date, timedelta

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    TZ = None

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
    # 关闭分钟级 learning/relearning steps：知识点复习以天为粒度
    return fsrs.Scheduler(desired_retention=0.9, learning_steps=(), relearning_steps=())


RATING_LABELS = {1: "Again（忘了）", 2: "Hard（费劲/带提示）", 3: "Good（无提示答对）", 4: "Easy（轻松）"}
RATING_WORDS = {"again": 1, "hard": 2, "good": 3, "easy": 4}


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


def connect(must_exist: bool = True) -> sqlite3.Connection:
    p = db_path()
    if must_exist and not p.exists():
        fail("数据库不存在，先跑 learn.py init")
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    # 轻量迁移: reviews 表补 fsrs_card 列（FSRS 卡片状态 JSON）
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "reviews" in tables:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(reviews)")}
        if "fsrs_card" not in cols:
            conn.execute("ALTER TABLE reviews ADD COLUMN fsrs_card TEXT DEFAULT ''")
            conn.commit()
    # 轻量迁移: attempts 补 method/method_ok（混题方法选择记录，第五轮审计新增）
    if "attempts" in tables:
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(attempts)")}
        if "method" not in acols:
            conn.execute("ALTER TABLE attempts ADD COLUMN method TEXT DEFAULT ''")
        if "method_ok" not in acols:
            conn.execute("ALTER TABLE attempts ADD COLUMN method_ok INTEGER")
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
    last_reviewed_at TEXT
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
"""


def verify_writes(checks):
    """写入回读门（2026-12-01 定稿第一批）：提交后另开连接从盘上回读逐条核对，
    对不上立即非零退出报错——『命令没报错』不等于『写进去了』。
    checks: [(描述, SQL, 参数, {列名: 期望值})]；期望字典为空只验行存在。"""
    if not checks:
        return
    conn = connect()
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


def upsert_kp(conn, title, subject=None, description=None, status=None, evidence=None):
    row = conn.execute("SELECT * FROM knowledge_points WHERE title = ?", (title,)).fetchone()
    ts = now_str()
    subjects = get_subjects(conn)
    if status is not None:
        check_event_status(status)
    if row:
        kp_id = row["kp_id"]
        if subject is not None:
            if subject not in subjects:
                fail(f"未注册的学科: {subject}（已注册: {', '.join(subjects)}）")
            if subject != row["subject"]:
                fail(f"标题已存在且学科不一致: 「{title}」记在 {row['subject']} 名下，不能改记到 {subject}")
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
        return kp_id
    if not subject:
        fail("新建 KP 必须显式给 subject（不许默认记进高数；已注册: " + ", ".join(subjects) + "）")
    if subject not in subjects:
        fail(f"未注册的学科: {subject}（已注册: {', '.join(subjects)}）")
    kp_id = make_kp_id(title)
    if conn.execute("SELECT 1 FROM knowledge_points WHERE kp_id = ?", (kp_id,)).fetchone():
        # 标题 MD5 前 10 位撞上别的标题：加随机后缀，不许主键冲突裸崩（审计 K12）
        kp_id = kp_id + "_" + uuid.uuid4().hex[:6]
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


def require_kp(conn, kp_id):
    row = conn.execute("SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,)).fetchone()
    if not row:
        fail(f"kp_id 不存在: {kp_id}（先用 kp \"标题\" 建点，别猜 id）")
    return row


def handle_event(conn, ev):
    etype = ev.get("event")
    ts = now_str()
    checks = []
    if etype == "kp":
        title = ev.get("title")
        if not title:
            fail("kp 事件缺 title")
        status = ev.get("status")
        if status is not None:
            check_event_status(status)
        kp_id = upsert_kp(conn, title, subject=ev.get("subject"),
                          description=ev.get("description"), status=status, evidence=ev.get("evidence"))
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
        subj = ev.get("subject", "")
        if subj and subj not in get_subjects(conn):
            fail(f"session 的 subject 未注册: {subj}（已注册: {', '.join(get_subjects(conn))}）")
        sid = ev.get("id")
        if sid and conn.execute("SELECT 1 FROM sessions WHERE id = ?", (sid,)).fetchone():
            # 与 attempts/mistakes 同口径：同 id 重发只跳过，不许静默覆写原会话总结（审计 K7）
            print(f"[跳过] 同 id 的 session 已存在: {sid}（不覆写原总结）")
            return
        sid = sid or ("s_" + datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:4])
        conn.execute("INSERT INTO sessions(id, subject, summary, created_at) VALUES(?,?,?,?)",
                     (sid, subj, ev.get("summary", ""), ts))
        checks.append((f"session {sid}", "SELECT * FROM sessions WHERE id = ?", (sid,),
                       {"subject": subj, "summary": ev.get("summary", "")}))
        print(f"[ok] session {sid}")
    elif etype == "attempt":
        eid = ev.get("event_id")
        if eid and event_exists(conn, "attempts", eid):
            print(f"[跳过] 同 event_id 已存在: {eid}")
            return
        kp_id = ev.get("kp_id")
        if kp_id:
            require_kp(conn, kp_id)
            init_review(conn, kp_id)
        if ev.get("result") not in ("right", "wrong"):
            fail("attempt 的 result 必须为 right / wrong")
        try:
            hl = int(ev.get("hint_level", 0))
        except (TypeError, ValueError):
            fail("attempt 的 hint_level 必须是整数")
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
        eid_final = eid or ("att_" + hashlib.md5((ts + str(ev.get('question',''))).encode()).hexdigest()[:10] + uuid.uuid4().hex[:6])
        conn.execute("INSERT INTO attempts(event_id, kp_id, question, answer, result, hint_level, method, method_ok, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                     (eid_final,
                      kp_id, ev.get("question", ""), ev.get("answer", ""), ev.get("result"),
                      hl, ev.get("method", ""), mo, ts))
        checks.append((f"attempt {eid_final}", "SELECT * FROM attempts WHERE event_id = ?", (eid_final,),
                       {"result": ev.get("result")}))
        print("[ok] attempt 已记录")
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
        eid_final = eid or ("mis_" + hashlib.md5((ts + str(ev.get('cause',''))).encode()).hexdigest()[:10] + uuid.uuid4().hex[:6])
        conn.execute("INSERT INTO mistakes(event_id, kp_id, category, cause, correction, created_at) VALUES(?,?,?,?,?,?)",
                     (eid_final,
                      kp_id, cat, ev.get("cause", ""), ev.get("correction", ""), ts))
        checks.append((f"mistake {eid_final}", "SELECT * FROM mistakes WHERE event_id = ?", (eid_final,),
                       {"category": cat}))
        print("[ok] mistake 已记录")
    elif etype == "review":
        kp_id = ev.get("kp_id")
        if not kp_id:
            fail("review 事件缺 kp_id")
        kp = require_kp(conn, kp_id)
        try:
            hl = int(ev.get("hint_level", 0))
        except (TypeError, ValueError):
            fail("review 的 hint_level 必须是整数")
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
        # FSRS 排期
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
        if TZ and due_dt.tzinfo is not None:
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
        conn.execute("CREATE TABLE IF NOT EXISTS review_events (id INTEGER PRIMARY KEY AUTOINCREMENT, kp_id TEXT, rating INTEGER, result TEXT, hint_level INTEGER, created_at TEXT)")
        conn.execute("INSERT INTO review_events(kp_id, rating, result, hint_level, created_at) VALUES(?,?,?,?,?)",
                     (kp_id, rating, result, hl, ts))
        checks.append((f"review {kp_id}", "SELECT * FROM reviews WHERE kp_id = ?", (kp_id,),
                       {"next_due_at": due, "last_result": result}))
        checks.append((f"review_event {kp_id}", "SELECT * FROM review_events WHERE kp_id = ? AND created_at = ?",
                       (kp_id, ts), {"rating": rating, "result": result}))
        if kp["status"] == "已掌握" and result == "fail":
            conn.execute("UPDATE knowledge_points SET status='需复习', updated_at=? WHERE kp_id=?", (ts, kp_id))
            print(f"[ok] review 已记录（{RATING_LABELS[rating]}，FSRS）；{kp['title']} 由已掌握自动降级为需复习；下次到期 {due}")
        else:
            print(f"[ok] review 已记录（{RATING_LABELS[rating]}，FSRS）；下次到期 {due}")
    elif etype == "mastery":
        kp_id = ev.get("kp_id")
        if not kp_id:
            fail("mastery 事件缺 kp_id")
        require_kp(conn, kp_id)
        status = ev.get("status")
        check_event_status(status)
        conn.execute("UPDATE knowledge_points SET status=?, evidence=?, updated_at=? WHERE kp_id=?",
                     (status, ev.get("evidence", ""), ts, kp_id))
        checks.append((f"mastery {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,),
                       {"status": status, "evidence": ev.get("evidence", "")}))
        print(f"[ok] mastery {kp_id} -> {status}")
    elif etype == "stuck":
        title = ev.get("title")
        if not title:
            fail("stuck 事件缺 title")
        subj = ev.get("subject")
        if not subj:
            fail("stuck 事件缺 subject")
        if subj not in get_subjects(conn):
            fail(f"未注册的学科: {subj}（已注册: {', '.join(get_subjects(conn))}）")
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
        sid = sid or ("stk_" + hashlib.md5((ts + title).encode("utf-8")).hexdigest()[:10] + uuid.uuid4().hex[:6])
        conn.execute("INSERT INTO stuck_points(id, kp_id, subject, title, detail, status, created_at) VALUES(?,?,?,?,?,?,?)",
                     (sid, kp_id, subj, title, ev.get("detail", ""), "open", ts))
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
        name = ev.get("name")
        if not name:
            fail("metric 事件缺 name")
        try:
            value = float(ev.get("value"))
        except Exception:
            fail("metric 事件的 value 必须是数字")
        conn.execute("INSERT INTO metrics(name, value, note, day, created_at) VALUES(?,?,?,?,?)",
                     (name, value, ev.get("note", ""), today().isoformat(), ts))
        checks.append((f"metric {name}", "SELECT * FROM metrics WHERE name = ? AND created_at = ?", (name, ts),
                       {"value": value, "day": today().isoformat()}))
        print(f"[ok] metric {name} = {value}")
    else:
        fail(f"未知 event 类型: {etype}（合法: kp/session/attempt/mistake/review/mastery/stuck/stuck-update/metric）")
    return checks


def cmd_log(args):
    if not args or args[0] != "-":
        fail("写库只走 stdin: 用 echo '{...}' | python3 learn.py log -")
    raw = sys.stdin.read().strip()
    if not raw:
        fail("stdin 为空，没有收到 JSON")
    try:
        ev = json.loads(raw)
    except Exception as e:
        fail(f"JSON 解析失败: {e}")
    conn = connect()
    checks = handle_event(conn, ev) or []
    conn.commit(); conn.close()
    verify_writes(checks)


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


def due_rows(conn, limit=None):
    t = today().isoformat()
    q = ("SELECT r.*, k.title, k.subject, k.status FROM reviews r "
         "JOIN knowledge_points k ON k.kp_id = r.kp_id "
         "WHERE r.next_due_at <= ? AND k.status IN ('已讲解','理解待验证','练习中','需复习','已掌握') "
         "ORDER BY r.next_due_at ASC")
    rows = conn.execute(q, (t,)).fetchall()
    return rows[:limit] if limit else rows


def cmd_due(args):
    n = parse_n(args, default=5)
    conn = connect()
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
    conn = connect()
    kp_count = conn.execute("SELECT COUNT(*) c FROM knowledge_points WHERE status != ?", (ARCHIVED,)).fetchone()["c"]
    archived_count = conn.execute("SELECT COUNT(*) c FROM knowledge_points WHERE status = ?", (ARCHIVED,)).fetchone()["c"]
    sess_count = conn.execute("SELECT COUNT(*) c FROM sessions").fetchone()["c"]
    if kp_count == 0 and sess_count == 0 and archived_count == 0:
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
    mrows = conn.execute("SELECT category, COUNT(*) c FROM mistakes GROUP BY category ORDER BY c DESC").fetchall()
    if mrows:
        print("错题分类统计:")
        for r in mrows:
            cat = r["category"] if r["category"] in CATEGORIES else "未分类"
            print(f"  {cat}: {r['c']}")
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
    conn = connect()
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
    conn = connect()
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    need = {"subjects", "knowledge_points", "sessions", "attempts", "mistakes", "reviews", "stuck_points", "metrics"}
    missing = need - tables
    if missing:
        problems.append(f"缺表: {', '.join(sorted(missing))}")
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
        conn.execute("INSERT INTO archive_log(kp_id, prev_status, action, created_at) VALUES(?,?,?,?)",
                     (kp_id, kp["status"], "archive", ts))
        conn.execute("UPDATE knowledge_points SET status=?, updated_at=? WHERE kp_id=?", (ARCHIVED, ts, kp_id))
        conn.commit(); conn.close()
        verify_writes([(f"archive {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,), {"status": ARCHIVED}),
                       (f"archive_log {kp_id}", "SELECT * FROM archive_log WHERE kp_id = ? AND created_at = ?", (kp_id, ts), {"action": "archive"})])
        print(f"[ok] 已归档 {kp_id} {kp['title']}（原状态 {kp['status']}；历史 attempts/reviews/mistakes 保留；不再计入总数与到期队列）")
    else:
        if kp["status"] != ARCHIVED:
            print(f"[跳过] {kp_id} {kp['title']} 当前状态是 {kp['status']}，不在归档中")
            conn.close()
            return
        row = conn.execute("SELECT prev_status FROM archive_log WHERE kp_id = ? AND action = 'archive' ORDER BY id DESC LIMIT 1", (kp_id,)).fetchone()
        prev = row["prev_status"] if row and row["prev_status"] in ACTIVE_STATUSES else "需复习"
        conn.execute("INSERT INTO archive_log(kp_id, prev_status, action, created_at) VALUES(?,?,?,?)",
                     (kp_id, ARCHIVED, "unarchive", ts))
        conn.execute("UPDATE knowledge_points SET status=?, updated_at=? WHERE kp_id=?", (prev, ts, kp_id))
        conn.commit(); conn.close()
        verify_writes([(f"unarchive {kp_id}", "SELECT * FROM knowledge_points WHERE kp_id = ?", (kp_id,), {"status": prev}),
                       (f"archive_log {kp_id}", "SELECT * FROM archive_log WHERE kp_id = ? AND created_at = ?", (kp_id, ts), {"action": "unarchive"})])
        print(f"[ok] 已取消归档 {kp_id} {kp['title']} -> {prev}")


def main():
    if len(sys.argv) < 2:
        fail("用法: learn.py init|brief|kp|log|due|snap|selfcheck|archive|unarchive")
    cmd, args = sys.argv[1], sys.argv[2:]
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


if __name__ == "__main__":
    main()
