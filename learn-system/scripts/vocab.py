#!/usr/bin/env python3
"""单词 FSRS 系统：海纳词表 + ECDICT 释义 + py-fsrs 排复习。

用法（用 learn-system/.venv/bin/python 运行）:
  vocab.py build <wordlist.txt>   建库（去重、配释义）
  vocab.py stats                  总量/新词/到期统计
  vocab.py today [new_count]      今日队列：到期复习 + 新词（只给词，不给义）
                                 新词日定额不写在代码里：不带参数时读
                                 data/new_word_quota.json（唯一真源，温度计调额
                                 只改那个文件）；带参数为临时显式覆盖
  vocab.py today --peek          只读版今日队列：算同样的到期/刹车阀/新词额度，
                                 但不锁名单、不置 introduced（供 dashboard_export 等
                                 只读调用；直接调 today 会写库，见 2026-12-03 盲检 B1）
  vocab.py reveal <word>          查某词释义（回忆后揭晓用）
  vocab.py grade <word> <1-4>     评分：1忘了 2模糊 3想起 4秒答，FSRS 排下次
                                 评 1 例外：到期日落回当天（Ben 2026-12-08 裁定
                                 当天回炉），FSRS 参数计算本身不改
  vocab.py grade-rev <word> <1-4> 反向卡（中→英）评分，命令是连字符 grade-rev
  vocab.py relearn [--date 日期]  只读：列某日「最后一次评分=1」的词（正/反分开），
                                 散场前回炉复抽用，默认今天
  vocab.py nails                  只读：钉子户名单——按 (词,方向) 看跨天累计，
                                 最近毕业点（连续两次评 3）之后评 1 ≥3 次的卡，
                                 开场置顶处置用（与 relearn 的当日名单别混）
  vocab.py enrich                 从 stdin 读 JSON（单对象或数组）给词配例句与记忆钩子；
                                  不在背词现场跑，收尾时批量跑一次、带超时（2026-12-01 定）
  vocab.py export-week [path]     导出本周数据
  vocab.py migrate                迁移旧库结构
注：grade / grade-rev 每次评分同时往 review_log 表落一行流水（2026-11-28 加，
    列按 fsrs-optimizer 规格），攒够量后做个人参数拟合。
"""
import csv
import json
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    TZ = ZoneInfo("Asia/Shanghai")
except Exception as e:
    # 与 learn.py 同口径：缺 tzdata 时给人话报错，不许裸 traceback（2026-12-06 dsh 终审 P2-c）
    print(f"[失败] 时区数据不可用（Asia/Shanghai）: {e}——先装 tzdata 再跑", file=sys.stderr)
    sys.exit(1)


def today_local() -> date:
    """与 learn.py 同一口径：所有「今天/到期日」按 Asia/Shanghai 算，不用本机 UTC。"""
    return datetime.now(TZ).date()

BASE = Path(__file__).resolve().parent.parent
ECDICT = BASE / "data" / "dict" / "ecdict.csv"


def db_path() -> Path:
    """词库路径唯一出口（与 learn.py 的 LEARN_DB 同款逃生口）：环境变量
    VOCAB_DB 指向临时库时，演练/回归不碰真实词库与 review_log 流水
    （2026-12-04 外部审阅 P1-2，此前路径写死、隔离物理不可执行）。
    全部 sqlite3.connect 只许走这里，不许再写死路径。"""
    p = os.environ.get("VOCAB_DB")
    return Path(p) if p else BASE / "data" / "vocab.db"


QUOTA_PATH = BASE / "data" / "new_word_quota.json"
QUOTA_BAK_PATH = BASE / "data" / "new_word_quota.json.bak"


def _read_quota_file(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not data.get("effective_date"):
        raise ValueError("缺 effective_date 字段")
    n = data.get("new_words_per_day")
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        raise ValueError("new_words_per_day 必须是非负整数")
    return data


def load_new_word_quota() -> int:
    """新词日定额唯一出处：data/new_word_quota.json（2026-12-05 立）。
    温度计调额（协议第十二节③）时只改那个文件的 new_words_per_day 与
    effective_date（并记 learn 的 metric「温度计调额」、另存一份 .bak），
    不许再改代码里的数——事故根源：2026-12-03 温度计裁定 14→12、12-05 晨
    metric 已落账，但 today 的定额写死 14、工具不读裁定，当天照发 14 个。
    读坏时按 quota_sync 同款纪律：回退 .bak 上一版写回并报错非零退出，
    绝不回落某个默认数假装正常。"""
    try:
        return _read_quota_file(QUOTA_PATH)["new_words_per_day"]
    except Exception as e:
        restored = None
        if QUOTA_BAK_PATH.exists():
            try:
                bak = _read_quota_file(QUOTA_BAK_PATH)
                QUOTA_PATH.write_text(
                    json.dumps(bak, ensure_ascii=False, indent=1),
                    encoding="utf-8")
                restored = bak["new_words_per_day"]
            except Exception:
                restored = None
        if restored is not None:
            fail(f"新词定额配置 {QUOTA_PATH.name} 损坏（{e}），已从 .bak 回退"
                 f"上一版（定额 {restored}）写回；本次退出，重跑即可")
        fail(f"新词定额配置 {QUOTA_PATH.name} 读不出来（{e}）且无可用 .bak，"
             f"不许回落默认定额假装正常")
sys.path.insert(0, str(BASE / ".venv" / "lib"))
_venv_lib = BASE / ".venv" / "lib"
if _venv_lib.exists():
    # 与 learn.py 同款兜底：fsrs 实际装在 lib/python*/site-packages 里，
    # 只插 .venv/lib 一层时用系统 python3 跑必然 ImportError（2026-11-29 审计 K12）
    for _p in sorted(_venv_lib.glob("python*/site-packages")):
        sys.path.insert(0, str(_p))
from fsrs import Card, Rating, Scheduler  # noqa: E402

SCHED = Scheduler(desired_retention=0.9, learning_steps=(), relearning_steps=())


def fail(msg):
    """失败统一出口（2026-11-29 对齐 learn.py 口径）：打印 [失败] 并以退出码 1 结束。
    此前 grade/grade-rev/enrich 失败只打印一行就 return、退出码 0，上层误判成功、
    评分静默丢失（2026-11-25 已出过一次同型事故），不许再这样。"""
    print(f"[失败] {msg}", file=sys.stderr)
    sys.exit(1)


def _verify_grade(word, card_col, due_col, card_json, due, direction, rating, review_ms):
    """写入回读门（2026-12-01 定稿第一批）：评分提交后另开连接从盘回读，
    核对卡片 JSON、到期日与 review_log 流水；对不上立即非零退出报错，
    不许再出现『命令说记上了、库里没有』的静默丢失。"""
    con = sqlite3.connect(db_path(), timeout=10.0)
    row = con.execute(f"SELECT {card_col}, {due_col} FROM words WHERE word=?", (word,)).fetchone()
    if not row:
        con.close()
        fail(f"回读失败：{word} 评分后在库里读不到（写入未落盘）")
    if row[0] != card_json or row[1] != due:
        con.close()
        fail(f"回读失败：{word} 的卡片/到期日与刚写入的不一致（库里到期 {row[1]}，应为 {due}）")
    log = con.execute(
        "SELECT review_rating, review_time FROM review_log WHERE word=? AND direction=? "
        "ORDER BY id DESC LIMIT 1", (word, direction)).fetchone()
    con.close()
    if not log or log[0] != rating or log[1] != review_ms:
        fail(f"回读失败：{word} 的评分流水没落盘")
    print("[回读] 评分已从盘回读核对")


def _verify_today(today, new, rev_new):
    """today 回读门：名单落盘与引入标记提交后回读核对（K10 死锁的正面防线）。"""
    con = sqlite3.connect(db_path(), timeout=10.0)
    bad = []
    for w in new:
        r = con.execute("SELECT introduced FROM words WHERE word=?", (w,)).fetchone()
        p = con.execute("SELECT 1 FROM today_picks WHERE date=? AND word=? AND kind='new'",
                        (today, w)).fetchone()
        if not r or r[0] != 1 or not p:
            bad.append(w)
    for w in rev_new:
        r = con.execute("SELECT rev_introduced FROM words WHERE word=?", (w,)).fetchone()
        p = con.execute("SELECT 1 FROM today_picks WHERE date=? AND word=? AND kind='rev_new'",
                        (today, w)).fetchone()
        if not r or r[0] != 1 or not p:
            bad.append(w)
    con.close()
    if bad:
        fail(f"today 回读失败：这些词的引入没落盘: {bad}")
    if new or rev_new:
        print("[回读] today 名单与引入标记已从盘回读核对", file=sys.stderr)


def clean_meaning(raw: str) -> str:
    if not raw:
        return ""
    parts = [p.strip() for p in raw.replace("\\n", "\n").split("\n") if p.strip()]
    text = "；".join(parts[:2])
    return text[:80]


def load_ecdict():
    if not ECDICT.exists():
        fail(f"词典缺失: {ECDICT}——把 ECDICT 的 ecdict.csv 放到 data/dict/ 再跑（见该目录 README）")
    d = {}
    with open(ECDICT, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            w = (row.get("word") or "").strip().lower()
            if w and w not in d:
                try:
                    frq = int(row.get("frq") or 0)
                except Exception:
                    frq = 0
                d[w] = (row.get("phonetic") or "", clean_meaning(row.get("translation") or ""), frq)
    return d


def tier_of(frq) -> int:
    """旧兜底公式：按 ECDICT 词频分档（≤1000 / 1001–2000 / 2001–4500 / 其余或无词频）。
    仅 tiers.csv 里没有的词才用；现行层号含义以 tiers.csv 为准（2026-11-20 真题重排，1–7 层）。"""
    if frq and frq <= 1000:
        return 1
    if frq and frq <= 2000:
        return 2
    if frq and frq <= 4500:
        return 3
    return 4


def load_tier_map():
    """现行分层表（data/tiers.csv）：2026-11-20 按 2021–2026 六年真题年份覆盖重排
    （1=出现≥3年，2=2年，3=1年，4–7=未在真题原卷出现、按原 ECDICT 词频 A1/A2/B/C 顺序兜底）。
    分层结果是数据，以这张表为准；表里没有的词才走 tier_of 公式。"""
    p = BASE / "data" / "tiers.csv"
    m = {}
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "," in line:
                w, t = line.rsplit(",", 1)
                try:
                    m[w.strip()] = int(t)
                except Exception:
                    pass
    return m


def fallback_lookup(word, d):
    if word in d:
        return d[word]
    for suf in ("ing", "ed", "es", "s", "d"):
        if word.endswith(suf) and word[: -len(suf)] in d:
            return d[word[: -len(suf)]]
    if word.endswith("ies") and word[:-3] + "y" in d:
        return d[word[:-3] + "y"]
    return None


# 词库三表唯一定义（2026-12-06 重装路径修复）：init 与 build 共用，不许再各写一份
VOCAB_SCHEMA = [
    # words 带齐全部 12 列（含反向卡与例句/钩子列），避免新机 build 后未跑 migrate 即崩（2026-12-06 P1-3）
    ("CREATE TABLE IF NOT EXISTS words (word TEXT PRIMARY KEY, phonetic TEXT, "
     "meaning TEXT, fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, "
     "example TEXT, hook TEXT, rev_card TEXT, rev_introduced INTEGER DEFAULT 0, "
     "rev_due TEXT, tier INTEGER DEFAULT 4)"),
    ("CREATE TABLE IF NOT EXISTS review_log ("
     "id INTEGER PRIMARY KEY AUTOINCREMENT, "
     "card_id INTEGER, word TEXT, direction TEXT, "
     "review_time INTEGER, review_rating INTEGER, "
     "review_state INTEGER, review_duration INTEGER)"),
    ("CREATE TABLE IF NOT EXISTS today_picks "
     "(date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))"),
]


def init_vocab_db(con):
    for ddl in VOCAB_SCHEMA:
        con.execute(ddl)


def cmd_init():
    """建词库空表（重装路径，2026-12-06 dsh 终审第四节）：全新机器跑完 install.sh
    后若没人建词库，stats/today 直接撞「no such table」裸 traceback——init 先建齐三表。"""
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, timeout=10.0)
    init_vocab_db(con)
    con.commit()
    con.close()
    print(f"词库已初始化: {p}（words/review_log/today_picks 三表就绪，接着 build <词表> 导入）")


def require_words_table(con):
    """读词库命令的前置门：表没建时给人话下一步，不许裸 traceback（重装路径修复）。"""
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='words'").fetchone()
    if row is None:
        fail("词库还没建：先跑 vocab.py init 建表，再 build <词表> 导入"
             "（或从 learn-data 私有仓恢复 data/vocab.db）")


def connect_existing(readonly=False):
    """连已存在的词库（审计 B13）：文件不存在先 fail，绝不让 sqlite3.connect
    偷偷建 0 字节空文件——空文件会骗过 closing_check 的 exists 检查、把缺库
    故障静默吞掉。只读命令走 mode=ro，顺带防写。报错文案保留「[失败]」「init」
    两要素（G59 断言靠它）。"""
    p = db_path()
    if not p.exists():
        fail("词库不存在：先跑 vocab.py init 建表，再 build <词表> 导入"
             "（或从 learn-data 私有仓恢复 data/vocab.db）")
    if readonly:
        uri = p.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=10.0)
    else:
        con = sqlite3.connect(p, timeout=10.0)
    require_words_table(con)
    return con


def cmd_build(path):
    try:
        lines = [l.strip().lower() for l in open(path, encoding="utf-8") if l.strip()]
    except OSError as e:
        fail(f"词表文件读不了: {e}")
    words = list(dict.fromkeys(lines))
    d = load_ecdict()
    # VOCAB_DB 指向不存在的父目录时先建目录再连（审计 B19：此前 build 不建目录、
    # 与 init 口径不一致，连接直接报 unable to open database file）
    db_path().parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path(), timeout=10.0)
    init_vocab_db(con)
    tier_map = load_tier_map()
    used_ids = set()
    for fc_s, rc_s in con.execute("SELECT fsrs_card, rev_card FROM words").fetchall():
        for raw in (fc_s, rc_s):
            if raw:
                try:
                    cid = json.loads(raw).get("card_id")
                    if isinstance(cid, int):
                        used_ids.add(cid)
                except Exception:
                    pass
    next_id = max(used_ids, default=0)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if now_ms > next_id:
        next_id = now_ms

    def _new_unique_card_json():
        nonlocal next_id
        c = Card()
        if c.card_id in used_ids or c.card_id <= next_id:
            next_id += 1
            c.card_id = next_id
        else:
            next_id = c.card_id
        used_ids.add(c.card_id)
        return c.to_json()

    missing = []
    for w in words:
        hit = fallback_lookup(w, d)
        if hit:
            phon, mean, frq = hit
        else:
            phon, mean, frq = "", "", 0
            missing.append(w)
        con.execute(
            "INSERT INTO words (word, phonetic, meaning, fsrs_card, introduced, due, "
            "example, hook, rev_card, rev_introduced, rev_due, tier) "
            "VALUES (?,?,?,?,0,NULL,NULL,NULL,?,0,NULL,?) "
            # 已有词只许更新 tier：旧版 INSERT OR IGNORE 让 tiers.csv 改层永不生效、
            # 改分层只能手改库（2026-12-06 dsh 终审 P2-4）；FSRS 卡与学习状态不许被 build 覆盖
            "ON CONFLICT(word) DO UPDATE SET tier=excluded.tier",
            (w, phon, mean, _new_unique_card_json(), _new_unique_card_json(), tier_map.get(w, tier_of(frq))),
        )
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM words").fetchone()[0]
    print(f"总行数 {len(lines)}，去重后 {len(words)}，入库 {total}")
    print(f"配上释义 {len(words) - len(missing)}，缺失 {len(missing)}: {missing}")


def cmd_migrate():
    con = connect_existing(readonly=False)
    cols = [r[1] for r in con.execute("PRAGMA table_info(words)")]
    for col, ddl in [
        ("example", "ALTER TABLE words ADD COLUMN example TEXT"),
        ("hook", "ALTER TABLE words ADD COLUMN hook TEXT"),
        ("rev_card", "ALTER TABLE words ADD COLUMN rev_card TEXT"),
        ("rev_introduced", "ALTER TABLE words ADD COLUMN rev_introduced INTEGER DEFAULT 0"),
        ("rev_due", "ALTER TABLE words ADD COLUMN rev_due TEXT"),
    ]:
        if col not in cols:
            con.execute(ddl)
    if "tier" not in cols:
        # tier 以前是外部一次性脚本加进活库的，建库/迁移代码里没有——补上，
        # 并按 ECDICT 词频回填，保证 build+migrate 重建路径完整可用。
        con.execute("ALTER TABLE words ADD COLUMN tier INTEGER DEFAULT 4")
        d = load_ecdict()
        tier_map = load_tier_map()
        for (w,) in con.execute("SELECT word FROM words").fetchall():
            hit = fallback_lookup(w, d)
            frq = hit[2] if hit else 0
            con.execute("UPDATE words SET tier=? WHERE word=?",
                        (tier_map.get(w, tier_of(frq)), w))
    # 逐词生成唯一反向卡且与正向/已有反向 card_id 零碰撞（2026-12-06 P0-2 病根修：
    # 旧版单次 Card().to_json() 批量 UPDATE 会令全部新迁反向卡共用同一个 card_id；
    # 已有非空 rev_card 的存量行一行不动）
    null_rev_words = [r[0] for r in con.execute(
        "SELECT word FROM words WHERE rev_card IS NULL ORDER BY word").fetchall()]
    if null_rev_words:
        used_ids = set()
        for fc_s, rc_s in con.execute("SELECT fsrs_card, rev_card FROM words").fetchall():
            for raw in (fc_s, rc_s):
                if raw:
                    try:
                        cid = json.loads(raw).get("card_id")
                        if isinstance(cid, int):
                            used_ids.add(cid)
                    except Exception:
                        pass
        next_id = max(used_ids, default=0)
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        if now_ms > next_id:
            next_id = now_ms
        for w in null_rev_words:
            c = Card()
            if c.card_id in used_ids or c.card_id <= next_id:
                next_id += 1
                c.card_id = next_id
            else:
                next_id = c.card_id
            used_ids.add(c.card_id)
            con.execute("UPDATE words SET rev_card=? WHERE word=? AND rev_card IS NULL",
                        (c.to_json(), w))
    # 旧库可能只有 words 表：补齐 review_log/today_picks，否则 migrate 完跑 stats
    # 立刻因缺 today_picks 报错（审计 B13；三表定义以 VOCAB_SCHEMA 为唯一出处）
    con.execute(VOCAB_SCHEMA[1])
    con.execute(VOCAB_SCHEMA[2])
    con.commit()
    print("迁移完成")


def cmd_enrich():
    """给词配例句/钩子。stdin 收单个 JSON 对象或对象数组（2026-12-01 起支持数组：
    enrich 已挪出背词现场，收尾时把全场错词一次性批量入库，不再逐词起进程）。
    每词只更新这次给了的字段，全部写完回读核对；任一词不在库里整批报错。"""
    try:
        data = json.load(sys.stdin)
    except Exception as e:
        fail(f"enrich 的 stdin 不是合法 JSON: {e}")
    items = data if isinstance(data, list) else [data]
    if not items:
        fail("enrich 收到空数组，没有要存的词")
    con = connect_existing(readonly=False)
    # 写入前先全量校验并按词合并出「最终期望值」，再统一落盘、按最终值回读
    # （审计 B03：旧版边写边 commit、同批同词重复时回读拿中间值比对必然失败，
    # 形成「报错但已写盘」的撕裂；数字字段被 SQLite 隐式转文本同样撕裂；
    # 纯空白串还能静默擦掉已有钩子。审计 B19：word 非字符串时旧版裸 AttributeError）
    expected = {}  # word -> {col: final_str_value}
    order = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("word"), str) or not item["word"].strip():
            con.close()
            fail("enrich 每条都要有非空字符串 word 字段")
        w = item["word"].strip().lower()
        fields = {}
        for k in ("example", "hook"):
            if k in item and item[k] is not None:
                if not isinstance(item[k], str):
                    con.close()
                    fail(f"enrich 的 {k} 必须是字符串（{w} 收到 {type(item[k]).__name__}）")
                val = item[k].strip()
                if val:
                    fields[k] = val
        if not fields:
            con.close()
            fail(f"enrich 至少要给非空 example 或 hook 一个字段（{w}）")
        sets = ", ".join(f"{k}=?" for k in fields)
        cur = con.execute(f"UPDATE words SET {sets} WHERE word=?", (*fields.values(), w))
        if cur.rowcount == 0:
            con.close()
            fail(f"词库里没有 {item['word']}，例句和钩子没存上（整批未提交）")
        expected.setdefault(w, {}).update(fields)
        if w not in order:
            order.append(w)
    con.commit()
    con.close()
    # 回读门：提交后另开连接从盘回读逐词核对（与 _verify_grade 同口径；
    # 复用原连接等于在自己的事务视图里自证，2026-12-04 外部审阅 P1-6）。
    # 按合并后的最终值核对，同批同词重复以最后一条为准、不再误报失败。
    con = sqlite3.connect(db_path(), timeout=10.0)
    for word in order:
        fields = expected[word]
        cols = ", ".join(fields.keys())
        row = con.execute(f"SELECT {cols} FROM words WHERE word=?", (word,)).fetchone()
        if row is None or any(row[i] != v for i, v in enumerate(fields.values())):
            con.close()
            fail(f"enrich 回读失败：{word} 的例句/钩子与刚写入的不一致")
    con.close()
    for word in order:
        print(f"已给 {word} 配上例句和钩子")
    if len(order) > 1:
        print(f"[回读] 批量 enrich {len(order)} 词已从盘回读核对")


def _parse_rating(rating):
    """评分统一校验（2026-11-28）：必须是 1–4 的整数，否则返回 None。"""
    try:
        r = int(rating)
    except (TypeError, ValueError):
        return None
    return r if r in (1, 2, 3, 4) else None


def cmd_stats():
    con = connect_existing(readonly=True)
    total = con.execute("SELECT COUNT(*) FROM words").fetchone()[0]
    intro = con.execute("SELECT COUNT(*) FROM words WHERE introduced=1").fetchone()[0]
    today = today_local().isoformat()
    # 到期口径与 today 命令对齐（2026-12-06 dsh 终审 P2-5）：今天刚引入的新词
    # 还在本场名单里、不算「到期复习」——旧版 stats 把它们也数进去，仪表盘的
    # 今日到期每天假高约一个新词定额。today_picks 表与 words 同在 build 时建。
    due = con.execute(
        "SELECT COUNT(*) FROM words WHERE introduced=1 AND due<=? "
        "AND word NOT IN (SELECT word FROM today_picks WHERE date=? AND kind='new')",
        (today, today)
    ).fetchone()[0]
    rev_due = con.execute(
        "SELECT COUNT(*) FROM words WHERE rev_introduced=1 AND rev_due<=? "
        "AND word NOT IN (SELECT word FROM today_picks WHERE date=? AND kind='rev_new')",
        (today, today)
    ).fetchone()[0]
    # 今日到期 = 正向 + 反向合计（2026-11-29 审计 K1 口径对齐：此前只数正向，
    # 仪表盘文案却写「含反向卡」，数字少计、标签与口径不符）
    print(f"总词数 {total}，已开始学 {intro}，未学 {total - intro}，今日到期 {due + rev_due}（正向 {due}、反向 {rev_due}）")
    for t, name in ((1, "真题层1（≥3年）"), (2, "真题层2（2年）"), (3, "真题层3（1年）"),
                    (4, "未现层·原A1"), (5, "未现层·原A2"), (6, "未现层·原B"), (7, "未现层·原C")):
        tt = con.execute("SELECT COUNT(*) FROM words WHERE tier=?", (t,)).fetchone()[0]
        ti = con.execute(
            "SELECT COUNT(*) FROM words WHERE tier=? AND introduced=1", (t,)).fetchone()[0]
        print(f"{name}：共 {tt}，已学 {ti}，未学 {tt - ti}")


def cmd_today(new_count=None, peek=False):
    import random
    if new_count is None:
        # 定额走配置唯一真源（data/new_word_quota.json）；命令行显式传参
        # 才是临时覆盖。刹车阀仍在下面按负载压这个定额，两层分开。
        new_count = load_new_word_quota()
    # peek 只读模式（2026-12-03 盲检 B1 修）：SQLite 层 mode=ro 打开，
    # 任何写操作都会直接报错、绝无静默落盘；以下分支一律不 INSERT/UPDATE。
    # 连接统一走 connect_existing（审计 B13）：缺库先 fail、不建 0 字节文件，
    # URI 改用 Path.as_uri() 拼，免手拼 file: 在特殊路径下出错。
    con = connect_existing(readonly=peek)
    today = today_local().isoformat()
    # 先查当日已锁定名单（2026-12-06 P0-4 修）：同日二次调用 today 时，
    # 当日抽出的 new / rev_new 在 words 里已置 introduced=1, due=today，
    # 必须从 due_reviews / rev_due 及 load_total 中排除，防同词双现与负载虚增；
    # 且已评分的新词（due > today）从返回列表中过滤，不许在二调里复活成新词。
    # today_picks 表可能不存在（新库）：peek 下不建表，视作无已存名单。
    has_picks = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='today_picks'"
    ).fetchone() is not None
    if not peek:
        con.execute("CREATE TABLE IF NOT EXISTS today_picks "
                    "(date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))")
    saved_new = [r[0] for r in con.execute(
        "SELECT word FROM today_picks WHERE date=? AND kind='new'", (today,))] if has_picks else []
    saved_rev = [r[0] for r in con.execute(
        "SELECT word FROM today_picks WHERE date=? AND kind='rev_new'", (today,))] if has_picks else []
    saved_new_set = set(saved_new)
    saved_rev_set = set(saved_rev)

    due = [r[0] for r in con.execute(
        "SELECT word FROM words WHERE introduced=1 AND due<=? ORDER BY due", (today,))
        if r[0] not in saved_new_set]
    rev_due = [r[0] for r in con.execute(
        "SELECT word FROM words WHERE rev_introduced=1 AND rev_due<=?", (today,))
        if r[0] not in saved_rev_set]
    # 新词刹车（两条腿协议第四节，第五轮审计修订）：负载按正向到期+反向到期合计，
    # 旧版只数正向、低估真实负载约四成。刹车只防真爆仓（如病后积压）：
    # 总负载 ≤140 正常给真源定额（data/new_word_quota.json，不许写死数字——
    # 2026-12-06 dsh 审阅实证：旧版首档写死 14，定额调到 12 时靠 min() 侥幸没咬人，
    # 但日后温度计上浮定额会被这道写死上限静默吃掉），141–180 降到 8，>180 停新词先清账。
    # （稳态总负载约 85–140，阈值按马斯克框架的 FSRS 模拟标定。）
    load_total = len(due) + len(rev_due)
    valve = new_count if load_total <= 140 else (8 if load_total <= 180 else 0)
    if new_count < 0:
        # 负数会让切片 window[:-5] 反而吐出一大批新词、刹车阀被绕过（审计 K9）
        fail(f"today 的新词数不能是负数: {new_count}")
    eff_new = max(0, min(new_count, valve))
    # 当日名单落盘（2026-12-01 修复）：旧版 today 只抽不存，名单每次调用重抽，
    # 且 grade 的引入门控（审计 K10）要求 introduced=1、只有 grade 自己会置 1，
    # 新词永远评不上分。改为：抽到的名单存 today_picks 并当场置 introduced，
    # 同一天重复调用 today 返回同一份名单中尚未评分的剩余词。
    if saved_new:
        marks = ",".join("?" * len(saved_new))
        ungraded_new = {r[0] for r in con.execute(
            f"SELECT word FROM words WHERE word IN ({marks}) AND due<=?",
            (*saved_new, today))}
        new = [w for w in saved_new if w in ungraded_new]
    else:
        pool = [r[0] for r in con.execute(
            "SELECT word FROM words WHERE introduced=0 ORDER BY tier")]
        window = pool[:60]
        random.shuffle(window)
        new = window[:eff_new]
        if not peek:
            # 非 peek 才落盘：抽到的名单存 today_picks 并当场置 introduced。
            for w in new:
                con.execute("INSERT OR IGNORE INTO today_picks VALUES (?,?, 'new')",
                            (today, w))
                con.execute("UPDATE words SET introduced=1, due=? "
                            "WHERE word=? AND introduced=0", (today, w))
    # 反向卡限流：只给真题层1（真题出现 ≥3 年）词开，每天新开 ≤10 张（第五轮审计由 6 放宽）
    if saved_rev:
        marks = ",".join("?" * len(saved_rev))
        ungraded_rev = {r[0] for r in con.execute(
            f"SELECT word FROM words WHERE word IN ({marks}) AND rev_due<=?",
            (*saved_rev, today))}
        rev_new = [w for w in saved_rev if w in ungraded_rev]
    else:
        # 当日刚抽出的新词不许同次进反向池（审计 B14）：上面的新词分支刚把它们
        # 置 introduced=1，不排除就会被本查询捞中——正向还没学过就拉去反向拼写，
        # 且与 --peek（不落盘置位、池里天然没有它们）口径自相矛盾。
        today_new_set = saved_new_set | set(new)
        rev_pool = [r[0] for r in con.execute(
            "SELECT word FROM words WHERE introduced=1 AND rev_introduced=0 AND tier=1")
            if r[0] not in today_new_set]
        random.shuffle(rev_pool)
        rev_new = rev_pool[:10]
        if not peek:
            for w in rev_new:
                con.execute("INSERT OR IGNORE INTO today_picks VALUES (?,?, 'rev_new')",
                            (today, w))
                con.execute("UPDATE words SET rev_introduced=1, rev_due=? "
                            "WHERE word=? AND rev_introduced=0", (today, w))
    if not peek:
        con.commit()
        con.close()
        _verify_today(today, new, rev_new)
    else:
        # peek 不写盘，回读门无物可验（它的职责是核对写入落盘）；
        # 只读本身由 mode=ro 连接兜底，写操作会在此之前直接报错。
        con.close()
    random.shuffle(due)
    random.shuffle(rev_due)
    print(json.dumps({"due_reviews": due, "new_words": new,
                      "rev_due": rev_due, "rev_new": rev_new,
                      "valve_cap": valve, "quota_base": new_count,
                      "due_count": len(due),
                      "load_count": load_total}, ensure_ascii=False))


def cmd_reveal(word):
    con = connect_existing(readonly=True)
    row = con.execute("SELECT phonetic, meaning, example, hook FROM words WHERE word=?",
                      (word.lower(),)).fetchone()
    if row:
        print(f"{word} /{row[0]}/ {row[1]}")
        if row[2]:
            print(f"例句: {row[2]}")
        if row[3]:
            print(f"钩子: {row[3]}")
    else:
        print("词库里没有这个词")


def _ensure_revlog(con):
    """评分流水表（2026-11-28 加）：每次评分落一行，列按 fsrs-optimizer 的
    revlog 规格存，将来做个人参数拟合直接可用。review_state 存 py-fsrs 的
    State 整数（1=Learning 2=Review 3=Relearning，评分前状态）。"""
    con.execute(
        "CREATE TABLE IF NOT EXISTS review_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "card_id INTEGER, word TEXT, direction TEXT, "
        "review_time INTEGER, review_rating INTEGER, "
        "review_state INTEGER, review_duration INTEGER)")


def _log_review(con, rlog, word, direction, prev_state):
    _ensure_revlog(con)
    con.execute(
        "INSERT INTO review_log (card_id, word, direction, review_time,"
        " review_rating, review_state, review_duration)"
        " VALUES (?,?,?,?,?,?,?)",
        (rlog.card_id, word, direction,
         int(rlog.review_datetime.timestamp() * 1000),
         int(rlog.rating), int(prev_state),
         getattr(rlog, "review_duration", None)))


def _is_recent_dup_grade(con, word, direction, rating, window_ms=10000) -> bool:
    """短窗同内容双写防重（2026-12-06 P1-6 ③）：10 秒内同词、同方向、同评分
    的重复调用视作幂等重试跳过，避免 FSRS 稳定性二次跳变与 review_log 重复落行。"""
    has_log = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_log'"
    ).fetchone()
    if not has_log:
        return False
    row = con.execute(
        "SELECT review_rating, review_time FROM review_log "
        "WHERE word=? AND direction=? ORDER BY id DESC LIMIT 1",
        (word, direction),
    ).fetchone()
    if not row or row[0] != rating:
        return False
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    return 0 <= (now_ms - int(row[1])) <= window_ms


def cmd_grade_rev(word, rating):
    rating = _parse_rating(rating)
    if rating is None:
        fail("评分必须是 1–4 的整数")
    con = connect_existing(readonly=False)
    row = con.execute("SELECT rev_card, rev_introduced FROM words WHERE word=?",
                      (word.lower(),)).fetchone()
    if not row:
        fail(f"词库里没有 {word}，反向评分没记上")
    if not row[0]:
        fail(f"{word} 还没有反向卡，先走 today 引入再评分")
    if not row[1]:
        # 反向卡对每个词都预建了，只判卡非空会绕过 today 的引入门控
        #（只给真题层1、每天 ≤10 张），未引入直接报错（审计 K10）
        fail(f"{word} 的反向卡还没引入，先走 today 引入再评分")
    if _is_recent_dup_grade(con, word.lower(), "rev", rating):
        con.close()
        print(f"[跳过] {word}（反向）10 秒内已有相同评分 {rating}，防重复提交（不重复改排期、不重复写流水）")
        return
    try:
        card = Card.from_json(row[0])
    except Exception:
        con.close()
        fail(f"{word} 的 FSRS 卡数据损坏，解析失败——请人工检查 vocab.db 再继续（不许静默重置排期）")
    prev_state = card.state
    card, rlog = SCHED.review_card(card, Rating(rating))
    if rating == 1:
        # 当天回炉（Ben 2026-12-08 裁定）：本调度器 relearning_steps 为空，
        # 评 1 的 FSRS 到期会落到次日或更晚，散场前抽不回来。只把到期时刻
        # 拉回评分当下（due 列与卡 JSON 同步落回当天），stability/difficulty
        # 已由 review_card 按原样算完、一个不动；排期计算用 last_review、
        # 不用 due 推间隔，故此覆盖不扰动后续 FSRS 数学。
        card.due = rlog.review_datetime
    due = card.due.astimezone(TZ).date().isoformat()
    card_json = card.to_json()
    con.execute("UPDATE words SET rev_card=?, rev_introduced=1, rev_due=? WHERE word=?",
                (card_json, due, word.lower()))
    _log_review(con, rlog, word.lower(), "rev", prev_state)
    con.commit()
    con.close()
    _verify_grade(word.lower(), "rev_card", "rev_due", card_json, due, "rev",
                  rating, int(rlog.review_datetime.timestamp() * 1000))
    print(f"{word}（反向）评分{rating}，下次复习 {due}")


def cmd_grade(word, rating):
    rating = _parse_rating(rating)
    if rating is None:
        fail("评分必须是 1–4 的整数")
    con = connect_existing(readonly=False)
    row = con.execute("SELECT fsrs_card, introduced FROM words WHERE word=?",
                      (word.lower(),)).fetchone()
    if not row:
        fail(f"词库里没有 {word}，评分没记上")
    if not row[0]:
        fail(f"{word} 还没有正向卡，先走 today 引入再评分")
    if not row[1]:
        # 正向卡对每个词都预建了，只判卡非空会绕过 today 的分层顺序与刹车阀（审计 K10）
        fail(f"{word} 还没引入，先走 today 引入再评分")
    if _is_recent_dup_grade(con, word.lower(), "fwd", rating):
        con.close()
        print(f"[跳过] {word} 10 秒内已有相同评分 {rating}，防重复提交（不重复改排期、不重复写流水）")
        return
    try:
        card = Card.from_json(row[0])
    except Exception:
        con.close()
        fail(f"{word} 的 FSRS 卡数据损坏，解析失败——请人工检查 vocab.db 再继续（不许静默重置排期）")
    prev_state = card.state
    card, rlog = SCHED.review_card(card, Rating(rating))
    if rating == 1:
        # 当天回炉（Ben 2026-12-08 裁定）：同 cmd_grade_rev 的处理——
        # 只把到期时刻拉回评分当下，FSRS 参数计算不动。
        card.due = rlog.review_datetime
    due = card.due.astimezone(TZ).date().isoformat()
    card_json = card.to_json()
    con.execute("UPDATE words SET fsrs_card=?, introduced=1, due=? WHERE word=?",
                (card_json, due, word.lower()))
    _log_review(con, rlog, word.lower(), "fwd", prev_state)
    con.commit()
    con.close()
    _verify_grade(word.lower(), "fsrs_card", "due", card_json, due, "fwd",
                  rating, int(rlog.review_datetime.timestamp() * 1000))
    print(f"{word} 评分{rating}，下次复习 {due}")


def cmd_relearn(date_arg=None):
    """只读：列出某日回炉名单——该日每个词每个方向「最后一次评分=1」的词，
    正向/反向分开（散场前回炉复抽用，口径原文见两条腿协议第四节）。
    以最后一次为准的理由：回炉后改评 3 的词不该再留在名单里，
    先评 3 后又评 1 的词则必须留在名单里。日期按 Asia/Shanghai 切日，
    与 review_log 的 review_time（epoch 毫秒）换算对齐。"""
    if date_arg is None:
        target = today_local()
    else:
        try:
            target = datetime.strptime(date_arg, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            fail(f"relearn 的日期要写成 YYYY-MM-DD 真实日期: {date_arg}")
    con = connect_existing(readonly=True)
    has_log = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_log'"
    ).fetchone()
    if not has_log:
        con.close()
        fail("review_log 表不存在：这个词库还没有评分流水，先跑过 grade 再查 relearn")
    start = datetime.combine(target, datetime.min.time(), TZ)
    end = start + timedelta(days=1)
    rows = con.execute(
        "SELECT word, direction, review_rating FROM review_log "
        "WHERE review_time>=? AND review_time<? ORDER BY review_time, id",
        (int(start.timestamp() * 1000), int(end.timestamp() * 1000))).fetchall()
    con.close()
    last = {}
    for w, d, r in rows:
        last[(w, d)] = r
    fwd = sorted(w for (w, d), r in last.items() if d == "fwd" and r == 1)
    rev = sorted(w for (w, d), r in last.items() if d == "rev" and r == 1)
    print(f"{target.isoformat()} 回炉名单（当日最后一次评分=1，共 {len(fwd) + len(rev)} 个）")
    print(f"正向（{len(fwd)}）：{'、'.join(fwd) if fwd else '（无）'}")
    print(f"反向（{len(rev)}）：{'、'.join(rev) if rev else '（无）'}")


def cmd_nails():
    """只读：钉子户名单——跨天累计反复评 1 的卡（口径原文见两条腿协议第四节）。
    按 (词, 方向) 逐卡看评分历史：以最近一次「连续两次评 3」为毕业点，
    只统计毕业点之后那一段的评 1 次数（从未毕业的统计全部历史），≥3 次上名单。
    评 2 是带线索答对、不算裸答，凑不成连续两次评 3，中途评 2 或评 1 都断连胜。
    与 relearn 划界：relearn 只看某一天的最后一次评分（当日回炉），
    nails 看的是跨天累计的当前段（反复失败的处置名单）。"""
    con = connect_existing(readonly=True)
    has_log = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_log'"
    ).fetchone()
    if not has_log:
        con.close()
        fail("review_log 表不存在：这个词库还没有评分流水，先跑过 grade 再查 nails")
    rows = con.execute(
        "SELECT word, direction, review_rating, review_time FROM review_log "
        "ORDER BY review_time, id").fetchall()
    con.close()
    cards = {}
    for w, d, r, t in rows:
        cards.setdefault((w, d), []).append((r, t))
    nails = []
    for (w, d), hist in cards.items():
        grad = -1
        for i in range(1, len(hist)):
            if hist[i][0] == 3 and hist[i - 1][0] == 3:
                grad = i
        ones = [t for r, t in hist[grad + 1:] if r == 1]
        if len(ones) >= 3:
            last1 = datetime.fromtimestamp(max(ones) / 1000, TZ).date().isoformat()
            nails.append((w, d, len(ones), last1))
    nails.sort(key=lambda x: (-x[2], x[0], x[1]))
    print(f"钉子户名单（最近毕业点后评 1 ≥3 次，共 {len(nails)} 张）")
    if not nails:
        print("（无）")
    for w, d, c, last1 in nails:
        print(f"- {w}（{'正向' if d == 'fwd' else '反向'}）评 1 ×{c}，最近一次 {last1}")


def cmd_export_week(path=None):
    """导出未来 7 天到期词（正向+反向）为一份纸面可用的离线清单：
    Muse 不可用时照着它自学，不让单词账挂零（降级预案用）。"""
    con = connect_existing(readonly=True)
    t = today_local()
    horizon = (t + timedelta(days=7)).isoformat()
    fwd = con.execute(
        "SELECT word, meaning, due FROM words WHERE introduced=1 AND due<=? ORDER BY due",
        (horizon,)).fetchall()
    rev = con.execute(
        "SELECT word, meaning, rev_due FROM words WHERE rev_introduced=1 AND rev_due<=? ORDER BY rev_due",
        (horizon,)).fetchall()
    lines = [f"# 离线单词包（{t.isoformat()} 导出，覆盖未来 7 天到期词）", "",
             f"正向到期 {len(fwd)} 个（先遮住释义自己想，想不出来再看）：", ""]
    for w, m, d in fwd:
        lines.append(f"- {w}（到期 {d}）：{m}")
    lines += ["", f"反向到期 {len(rev)} 个（看中文说英文，再对答案）：", ""]
    for w, m, d in rev:
        lines.append(f"- {m} → {w}（到期 {d}）")
    text = "\n".join(lines) + "\n"
    if path:
        Path(path).write_text(text, encoding="utf-8")
        print(f"已导出 {len(fwd) + len(rev)} 个词到 {path}")
    else:
        print(text)


USAGE = ("用法: vocab.py init | build <wordlist.txt> | stats | today [新词数] | reveal <word> | "
         "grade <word> <1-4> | grade-rev <word> <1-4> | relearn [--date YYYY-MM-DD] | "
         "nails | enrich | export-week [路径] | migrate")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        fail(USAGE)
    cmd = sys.argv[1]
    try:
        if cmd == "init":
            cmd_init()
        elif cmd == "build":
            cmd_build(sys.argv[2])
        elif cmd == "stats":
            cmd_stats()
        elif cmd == "today":
            n = None
            peek = False
            for a in sys.argv[2:]:
                if a == "--peek":
                    peek = True
                else:
                    try:
                        n = int(a)
                    except ValueError:
                        fail(f"today 的新词数必须是整数: {a}")
            cmd_today(n, peek)
        elif cmd == "reveal":
            cmd_reveal(sys.argv[2])
        elif cmd == "grade":
            cmd_grade(sys.argv[2], sys.argv[3])
        elif cmd == "grade-rev":
            cmd_grade_rev(sys.argv[2], sys.argv[3])
        elif cmd == "relearn":
            d = None
            args = sys.argv[2:]
            i = 0
            while i < len(args):
                if args[i] == "--date":
                    if i + 1 >= len(args):
                        fail("relearn --date 后要跟 YYYY-MM-DD")
                    d = args[i + 1]
                    i += 2
                else:
                    fail(f"relearn 不认识的参数: {args[i]}（用法: relearn [--date YYYY-MM-DD]）")
            cmd_relearn(d)
        elif cmd == "nails":
            if len(sys.argv) > 2:
                fail(f"nails 不带参数（用法: vocab.py nails），多了: {' '.join(sys.argv[2:])}")
            cmd_nails()
        elif cmd == "migrate":
            cmd_migrate()
        elif cmd == "enrich":
            cmd_enrich()
        elif cmd == "export-week":
            cmd_export_week(sys.argv[2] if len(sys.argv) > 2 else None)
        else:
            fail(f"未知子命令: {cmd}。{USAGE}")
    except IndexError:
        fail(f"参数不够。{USAGE}")
    except sqlite3.Error as e:
        # 库文件不存在/打不开时旧版裸 traceback（重装路径修复）：给人话下一步
        fail(f"词库打开失败: {e}——先跑 vocab.py init 建库，或从 learn-data 恢复 data/vocab.db")
