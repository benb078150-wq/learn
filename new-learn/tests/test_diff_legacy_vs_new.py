"""Batch 3 (Disease 2 Step 2) tests for `scripts/diff_legacy_vs_new.py` true subprocess diff.

Verifies:
1. Unpacking a legacy `.tar.gz` backup archive into a read-only sandbox + copying DBs via SQLite backup +
   running BOTH real legacy subprocesses and real new `ops.py` subprocesses produces PASS on all comparable
   items, SKIPPED on explicitly incomparable items, and zero modification to source DBs.
2. Genuine behavioral divergence between legacy subprocess output and new `ops.py` fails loudly (`FAIL`, exit 1).
3. Incomparable runtime conditions (mismatched quota_base, FSRS fallback order, missing py-fsrs/tzdata) are
   explicitly marked `SKIPPED` (with exit 2 on `ENV_INCOMPLETE`), NEVER forced to PASS.
4. Archive path traversal (`../escape.py`) is physically rejected before extraction.
5. Extracting the real historical legacy scripts from git ref `a313916~1` works cleanly without touching source DBs.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.clock import TZ_SHANGHAI, today_ymd
from core.fsrs_adapter import retrievability
from scripts.diff_legacy_vs_new import (
    _rmtree_force,
    main as diff_main,
    run_diff,
    stage_legacy_readonly,
)

# Realistic standalone legacy CLI replicas matching exact stdout/stderr formats of archived vocab.py & learn.py
# (runs identically on both Windows and Linux without requiring external py-fsrs/tzdata in unit test fixtures)
LEGACY_VOCAB_PY = '''#!/usr/bin/env python3
import json, os, sqlite3, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

TZ = timezone(timedelta(hours=8))
BASE = Path(__file__).resolve().parent.parent
DB = Path(os.environ["VOCAB_DB"])
CFG_QUOTA = int(os.environ.get("TEST_LEGACY_QUOTA", "12"))
OMIT_NAIL = os.environ.get("TEST_OMIT_NAIL", "")
SIMULATE_MISSING_FSRS = os.environ.get("TEST_MISSING_FSRS", "") == "1"

if SIMULATE_MISSING_FSRS:
    print("ModuleNotFoundError: No module named 'fsrs'", file=sys.stderr)
    sys.exit(1)

con = sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True)
cmd = sys.argv[1]
today = datetime.now(TZ).date().isoformat()

if cmd == "today":
    saved_new = {r[0] for r in con.execute("SELECT word FROM today_picks WHERE date=? AND kind='new'", (today,))}
    saved_rev = {r[0] for r in con.execute("SELECT word FROM today_picks WHERE date=? AND kind='rev_new'", (today,))}
    due = [r[0] for r in con.execute("SELECT word FROM words WHERE introduced=1 AND due<=? ORDER BY due", (today,)) if r[0] not in saved_new]
    rev_due = [r[0] for r in con.execute("SELECT word FROM words WHERE rev_introduced=1 AND rev_due<=?", (today,)) if r[0] not in saved_rev]
    load = len(due) + len(rev_due)
    valve = CFG_QUOTA if load <= 140 else (8 if load <= 180 else 0)
    print(json.dumps({
        "due_reviews": due, "new_words": [], "rev_due": rev_due, "rev_new": [],
        "valve_cap": valve, "quota_base": CFG_QUOTA, "due_count": len(due), "load_count": load,
    }, ensure_ascii=False))
elif cmd == "nails":
    rows = con.execute("SELECT word, direction, review_rating, review_time FROM review_log ORDER BY review_time, id").fetchall()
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
        if len(ones) >= 3 and w != OMIT_NAIL:
            last1 = datetime.fromtimestamp(max(ones) / 1000, TZ).date().isoformat()
            nails.append((w, d, len(ones), last1))
    nails.sort(key=lambda x: (-x[2], x[0], x[1]))
    print(f"钉子户名单（最近毕业点后评 1 ≥3 次，共 {len(nails)} 张）")
    for w, d, c, last1 in nails:
        print(f"- {w}（{'正向' if d == 'fwd' else '反向'}）评 1 ×{c}，最近一次 {last1}")
elif cmd == "relearn":
    target = sys.argv[3] if len(sys.argv) >= 4 and sys.argv[2] == "--date" else today
    rows = con.execute("SELECT word, direction, review_rating, review_time FROM review_log ORDER BY review_time, id").fetchall()
    last = {}
    for w, d, r, t in rows:
        ev_day = datetime.fromtimestamp(t / 1000, TZ).date().isoformat()
        if ev_day == target:
            last[(w, d)] = r
    fwd = sorted(w for (w, d), r in last.items() if d == "fwd" and r == 1)
    rev = sorted(w for (w, d), r in last.items() if d == "rev" and r == 1)
    print(f"{target} 回炉名单（当日最后一次评分=1，共 {len(fwd) + len(rev)} 个）")
    print(f"正向（{len(fwd)}）：{'、'.join(fwd) if fwd else '（无）'}")
    print(f"反向（{len(rev)}）：{'、'.join(rev) if rev else '（无）'}")
con.close()
'''

LEGACY_LEARN_PY = '''#!/usr/bin/env python3
import json, math, os, sqlite3, sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

TZ = timezone(timedelta(hours=8))
DB = Path(os.environ["LEARN_DB"])
SIMULATE_FSRS_FALLBACK = os.environ.get("TEST_LEARN_FSRS_FALLBACK", "") == "1"

con = sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True)
con.row_factory = sqlite3.Row
cmd = sys.argv[1]
now = datetime.now(TZ)
today = now.date().isoformat()

def _card_r(card_json):
    if not card_json:
        return None
    try:
        d = json.loads(card_json)
    except Exception:
        return None
    s = d.get("stability")
    lr = d.get("last_review")
    if not s or not lr:
        return None
    dt = datetime.fromisoformat(str(lr).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    t = max(0, (now - dt.astimezone(TZ)).days)
    # FSRS-6 default (w20 = 0.1542). The 19/81, -0.5 pair is FSRS-4.5/5, NOT FSRS-6.
    return math.pow(1.0 + (0.9 ** (-1.0 / 0.1542) - 1.0) * (t / float(s)), -0.1542)

if cmd == "due":
    rows = con.execute(
        "SELECT r.*, k.title, k.subject, k.status FROM reviews r "
        "JOIN knowledge_points k ON k.kp_id = r.kp_id "
        "WHERE r.next_due_at <= ? AND k.status IN ('已讲解','理解待验证','练习中','需复习','已掌握') "
        "ORDER BY r.next_due_at ASC, r.kp_id ASC",
        (today,),
    ).fetchall()
    if SIMULATE_FSRS_FALLBACK:
        print("[提示] due 分诊排序退回到期日序：FSRS 不可用（stub）", file=sys.stderr)
    else:
        def _tkey(r):
            rv = _card_r(r["fsrs_card"])
            if rv is None:
                return (1, 0.0, r["next_due_at"], r["kp_id"])
            return (0, rv, r["next_due_at"], r["kp_id"])
        rows = sorted(rows, key=_tkey)
    if not rows:
        print("今天没有到期复习。")
    else:
        print(f"到期复习（今天及以前，共显示 {len(rows)} 条）:")
        for r in rows:
            print(f"- [{r['subject']}] {r['title']}（{r['status']}）到期 {r['next_due_at']}，连续成功 {r['streak_ok']} / 失败 {r['streak_fail']}，kp_id={r['kp_id']}")
elif cmd == "brief":
    kp_count = con.execute("SELECT COUNT(*) FROM knowledge_points WHERE status != '已归档'").fetchone()[0]
    stuck_open = con.execute("SELECT COUNT(*) FROM stuck_points WHERE status IN ('open','rechecking')").fetchone()[0]
    print(f"== 学习进度 brief（{today}）==")
    print(f"知识点总数: {kp_count}")
    print(f"卡点池: 未销 {stuck_open}（其中 open 躺超 10 天 0）")
con.close()
'''


def _live_new_quota_base() -> int:
    """新系统当前新词基线定额（与 ops.py _quota_base 同源：config/ops_settings.json）。

    2026-12-18 双周复盘 Ben 定阶梯 16→20→24→26，定额是活配置不是常量；
    读实测值，不写死，否则下次阶梯步进又红。
    """
    cfg_path = PACKAGE_ROOT / "config" / "ops_settings.json"
    try:
        return int(json.loads(cfg_path.read_text(encoding="utf-8"))["daily_new_quota"])
    except (OSError, ValueError, KeyError):
        return 12


def _build_fixture_dbs(base_dir: Path, today_str: str) -> tuple[Path, Path]:
    base_dir.mkdir(parents=True, exist_ok=True)
    l_db = base_dir / "learning.db"
    v_db = base_dir / "vocab.db"
    day_ts = int(datetime.fromisoformat(f"{today_str}T10:00:00+08:00").timestamp() * 1000)

    lc = sqlite3.connect(l_db)
    lc.executescript(
        """
        CREATE TABLE subjects (id TEXT PRIMARY KEY, name TEXT);
        CREATE TABLE knowledge_points (kp_id TEXT PRIMARY KEY, title TEXT, subject TEXT, description TEXT, status TEXT, evidence TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE reviews (kp_id TEXT PRIMARY KEY, next_due_at TEXT, streak_ok INTEGER, streak_fail INTEGER, last_result TEXT, last_reviewed_at TEXT, fsrs_card TEXT);
        CREATE TABLE review_events (id INTEGER PRIMARY KEY, kp_id TEXT, rating INTEGER, result TEXT, hint_level INTEGER, created_at TEXT);
        CREATE TABLE attempts (event_id TEXT PRIMARY KEY, kp_id TEXT, question TEXT, answer TEXT, result TEXT, hint_level INTEGER, created_at TEXT, method TEXT, method_ok INTEGER, verdict TEXT);
        CREATE TABLE mistakes (event_id TEXT PRIMARY KEY, kp_id TEXT, category TEXT, cause TEXT, correction TEXT, created_at TEXT);
        CREATE TABLE stuck_points (id TEXT PRIMARY KEY, kp_id TEXT, subject TEXT, title TEXT, detail TEXT, status TEXT, created_at TEXT, closed_at TEXT, recheck_at TEXT);
        CREATE TABLE sessions (id TEXT PRIMARY KEY, subject TEXT, summary TEXT, created_at TEXT);
        CREATE TABLE metrics (id INTEGER PRIMARY KEY, name TEXT, value REAL, note TEXT, day TEXT, created_at TEXT);
        CREATE TABLE archive_log (id INTEGER PRIMARY KEY, kp_id TEXT, prev_status TEXT, action TEXT, created_at TEXT);
        CREATE TABLE grid_timings (event_id TEXT PRIMARY KEY, day TEXT, grid TEXT, started_at TEXT, ended_at TEXT, minutes REAL, created_at TEXT);
        """
    )
    lc.execute("INSERT INTO subjects VALUES ('math','高等数学')")
    lc.execute("INSERT INTO knowledge_points VALUES ('kp_1','洛必达','math','','练习中','','2026-12-01','2026-12-09')")
    lc.execute("INSERT INTO knowledge_points VALUES ('kp_2','中值定理','math','','已讲解','','2026-12-01','2026-12-09')")
    lc.execute("INSERT INTO knowledge_points VALUES ('kp_rev_a','分部积分','math','','练习中','','2026-12-01','2026-12-09')")
    lc.execute("INSERT INTO knowledge_points VALUES ('kp_rev_b','定积分','math','','练习中','','2026-12-01','2026-12-09')")
    lc.execute("INSERT INTO knowledge_points VALUES ('kp_arch','旧点','math','','已归档','','2026-12-01','2026-12-09')")
    # Two reviewed KPs with fractional-hour gap inside the same integer elapsed_days bucket (tests FSRS-6 int days!)
    # Include full py-fsrs Card schema fields so legacy learn.py's Card.from_json() parses them cleanly.
    from datetime import timedelta as _td
    now_ref = datetime.now(TZ_SHANGHAI)
    due_ref = f"{today_str}T00:00:00+08:00"
    card_a = json.dumps({
        "card_id": 1,
        "state": 2,
        "step": None,
        "stability": 1.5,
        "difficulty": 5.0,
        "due": due_ref,
        "last_review": (now_ref - _td(days=1, hours=20)).isoformat(),
    })
    card_b = json.dumps({
        "card_id": 2,
        "state": 2,
        "step": None,
        "stability": 1.3,
        "difficulty": 5.0,
        "due": due_ref,
        "last_review": (now_ref - _td(days=1, hours=2)).isoformat(),
    })
    lc.execute("INSERT INTO reviews VALUES ('kp_1', ?, 1, 0, 'right', NULL, '')", (today_str,))
    lc.execute("INSERT INTO reviews VALUES ('kp_2', '2026-12-08', 0, 0, NULL, NULL, '')")
    lc.execute("INSERT INTO reviews VALUES ('kp_rev_a', ?, 1, 0, 'right', ?, ?)", (today_str, (now_ref - _td(days=1, hours=20)).isoformat(), card_a))
    lc.execute("INSERT INTO reviews VALUES ('kp_rev_b', ?, 1, 0, 'right', ?, ?)", (today_str, (now_ref - _td(days=1, hours=2)).isoformat(), card_b))
    lc.execute("INSERT INTO reviews VALUES ('kp_arch', '2026-12-01', 0, 0, NULL, NULL, '')")
    lc.execute("INSERT INTO stuck_points VALUES ('stk_1','kp_1','math','分部相消','','open','2026-12-07',NULL,NULL)")
    lc.execute("INSERT INTO stuck_points VALUES ('stk_2','kp_2','math','已关','','closed','2026-12-01','2026-12-05',NULL)")
    lc.commit()
    lc.close()

    vc = sqlite3.connect(v_db)
    vc.executescript(
        """
        CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, fsrs_card TEXT, introduced INTEGER, due TEXT, example TEXT, hook TEXT, rev_card TEXT, rev_introduced INTEGER, rev_due TEXT, tier INTEGER);
        CREATE TABLE review_log (id INTEGER PRIMARY KEY, card_id INTEGER, word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, review_duration INTEGER);
        CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT);
        """
    )
    vc.execute("INSERT INTO words VALUES ('until','/ʌnˈtɪl/','直到','{}',1,?,'ex','hk','{}',1,?,1)", (today_str, today_str))
    vc.execute("INSERT INTO words VALUES ('warm','/wɔːm/','温暖的','{}',1,?,'ex','hk','{}',0,NULL,2)", (today_str,))
    vc.execute("INSERT INTO words VALUES ('future','/ˈfjuːtʃə/','未来','{}',0,NULL,'','', '{}',0,NULL,1)")
    # 3x rating=1 for until:fwd -> nail + today's relearn!
    for idx in range(3):
        vc.execute(
            "INSERT INTO review_log VALUES (?, 101, 'until', 'fwd', ?, 1, 2, NULL)",
            (idx + 1, day_ts - (2 - idx) * 60000),
        )
    vc.commit()
    vc.close()
    return l_db, v_db


def _pack_tar_gz(archive_path: Path) -> None:
    with tarfile.open(archive_path, "w:gz") as tf:
        for rel, content in (
            ("learn-system/scripts/vocab.py", LEGACY_VOCAB_PY),
            ("learn-system/scripts/learn.py", LEGACY_LEARN_PY),
        ):
            raw = content.encode("utf-8")
            ti = tarfile.TarInfo(name=rel)
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))


def _pack_zip(archive_path: Path) -> None:
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("learn-system/scripts/vocab.py", LEGACY_VOCAB_PY)
        zf.writestr("learn-system/scripts/learn.py", LEGACY_LEARN_PY)


class TestDiffLegacyVsNew(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test_diff_leg_"))
        self.today = today_ymd()
        self.l_db, self.v_db = _build_fixture_dbs(self.tmp / "src_dbs", self.today)
        self.tar_path = self.tmp / "legacy_backup.tar.gz"
        _pack_tar_gz(self.tar_path)
        self._saved_env = {k: os.environ.get(k) for k in ("TEST_LEGACY_QUOTA", "TEST_OMIT_NAIL", "TEST_MISSING_FSRS", "TEST_LEARN_FSRS_FALLBACK")}

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        _rmtree_force(self.tmp)

    def test_archive_unpack_readonly_and_true_subprocess_diff_pass(self) -> None:
        # 定额对齐：legacy 副本默认 12（历史值），新系统读 config/ops_settings.json
        # 的活定额（2026-12-18 Ben 定 16，阶梯往 26 走）。diff 脚本在定额不同时
        # 按设计标 SKIPPED（不硬比凑绿），所以真比阀逻辑前，先把两边输入对齐
        # 到同一个定额；定额不同→SKIPPED 的分支由
        # test_incomparable_quota_and_missing_fsrs_marked_skipped_never_forced_pass
        # 单独覆盖。setUp/tearDown 会恢复 TEST_LEGACY_QUOTA。
        os.environ["TEST_LEGACY_QUOTA"] = str(_live_new_quota_base())
        work_dir = self.tmp / "work_pass"
        rep = run_diff(
            learning_db=self.l_db,
            vocab_db=self.v_db,
            legacy_archive=self.tar_path,
            day=self.today,
            work_dir=work_dir,
        )
        self.assertEqual(rep["overall"], "PASS", json.dumps(rep, ensure_ascii=False, indent=2))
        self.assertEqual(rep["counts"]["FAIL"], 0)
        self.assertGreaterEqual(rep["counts"]["PASS"], 10)
        by_name = {c["name"]: c for c in rep["checks"]}

        # Comparable items all PASS
        for key in (
            "vocab_due_fwd_set",
            "vocab_due_rev_set",
            "vocab_load_count",
            "vocab_brake_valve_cap",
            "vocab_nails_set",
            "vocab_relearn_set",
            "kp_due_set",
            "kp_due_triage_order",
            "kp_active_count",
            "stuck_open_count",
            "source_dbs_untouched",
        ):
            self.assertEqual(by_name[key]["status"], "PASS", f"{key} expected PASS, got {by_name[key]}")

        # Explicitly incomparable items MUST stay SKIPPED (never forced PASS!)
        for skipped_key in (
            "vocab_today_random_draw_order",
            "legacy_closing_check_vs_new_l5",
            "new_system_exclusive_mechanisms",
        ):
            self.assertEqual(by_name[skipped_key]["status"], "SKIPPED")
            self.assertTrue(bool(by_name[skipped_key]["reason"]))

        # Verify unpacked legacy script was locked read-only
        staged_vocab = work_dir / "legacy_ro" / "learn-system" / "scripts" / "vocab.py"
        self.assertTrue(staged_vocab.exists())
        self.assertFalse(bool(os.stat(staged_vocab).st_mode & stat.S_IWRITE))

    def test_true_diff_detects_real_mismatch_as_fail_and_exit_1(self) -> None:
        zip_path = self.tmp / "legacy_backup.zip"
        _pack_zip(zip_path)
        os.environ["TEST_OMIT_NAIL"] = "until"

        out_json = self.tmp / "diff_fail.json"
        rc = diff_main([
            "--learning-db", str(self.l_db),
            "--vocab-db", str(self.v_db),
            "--legacy-archive", str(zip_path),
            "--day", self.today,
            "--out-json", str(out_json),
        ])
        self.assertEqual(rc, 1)
        rep = json.loads(out_json.read_text(encoding="utf-8"))
        by_name = {c["name"]: c for c in rep["checks"]}
        self.assertEqual(rep["overall"], "FAIL")
        self.assertEqual(by_name["vocab_nails_set"]["status"], "FAIL")
        self.assertEqual(by_name["source_dbs_untouched"]["status"], "PASS")

    def test_incomparable_quota_and_missing_fsrs_marked_skipped_never_forced_pass(self) -> None:
        # 1) Mismatched quota_base + FSRS fallback order -> SKIPPED (not FAIL, not forced PASS)
        os.environ["TEST_LEGACY_QUOTA"] = "14"
        os.environ["TEST_LEARN_FSRS_FALLBACK"] = "1"
        rep1 = run_diff(
            learning_db=self.l_db,
            vocab_db=self.v_db,
            legacy_archive=self.tar_path,
            day=self.today,
        )
        by1 = {c["name"]: c for c in rep1["checks"]}
        self.assertEqual(rep1["overall"], "PASS")
        self.assertEqual(by1["vocab_brake_valve_cap"]["status"], "SKIPPED")
        self.assertEqual(by1["kp_due_triage_order"]["status"], "SKIPPED")

        # 2) Missing py-fsrs in legacy python -> ENV_INCOMPLETE + exit 2 (never fake PASS!)
        os.environ["TEST_MISSING_FSRS"] = "1"
        rc = diff_main([
            "--learning-db", str(self.l_db),
            "--vocab-db", str(self.v_db),
            "--legacy-archive", str(self.tar_path),
            "--day", self.today,
        ])
        self.assertEqual(rc, 2)

    def test_fsrs6_retrievability_formula_and_integer_elapsed_days(self) -> None:
        """Verify core.fsrs_adapter.retrievability matches py-fsrs 6.3.3.

        FSRS-6 default: R = (1 + factor*t/S)^(-w20), factor = 0.9^(-1/w20) - 1,
        w20 = 0.1542, t = integer elapsed days. (The 19/81, -0.5 pair is
        FSRS-4.5/5, NOT FSRS-6 -- 2026-12-10 correction.)
        """
        from datetime import timedelta as _td
        now = datetime(2026, 12, 10, 12, 0, tzinfo=TZ_SHANGHAI)
        w20 = 0.1542
        factor = 0.9 ** (-1.0 / w20) - 1.0

        # 1) t == S => R == 0.9 (defining identity, holds for FSRS-6 by construction)
        card_eq = json.dumps({"stability": 5.0, "last_review": (now - _td(days=5)).isoformat()})
        self.assertAlmostEqual(retrievability(card_eq, now), 0.9, places=6)

        # 2) Same-day fractional hours (< 24h) => integer elapsed_days == 0 => R == 1.0
        card_0d = json.dumps({"stability": 2.0, "last_review": (now - _td(hours=23, minutes=59)).isoformat()})
        self.assertEqual(retrievability(card_0d, now), 1.0)

        # 3) Integer day flooring matches py-fsrs: 1d+20h (S=1.5) vs 1d+2h (S=1.3) both have t=1,
        #    so S=1.3 MUST have lower R than S=1.5 (under old fractional-day v4 formula, order inverted!)
        card_a = json.dumps({"stability": 1.5, "last_review": (now - _td(days=1, hours=20)).isoformat()})
        card_b = json.dumps({"stability": 1.3, "last_review": (now - _td(days=1, hours=2)).isoformat()})
        r_a = retrievability(card_a, now)
        r_b = retrievability(card_b, now)
        self.assertAlmostEqual(r_a, (1.0 + factor * (1 / 1.5)) ** (-w20), places=6)
        self.assertAlmostEqual(r_b, (1.0 + factor * (1 / 1.3)) ** (-w20), places=6)
        self.assertLess(r_b, r_a)

        # 4) Spot-check against the library's own numbers: R(5, 10) == 0.940344 (py-fsrs 6.3.3)
        card_spot = json.dumps({"stability": 10.0, "last_review": (now - _td(days=5)).isoformat()})
        self.assertAlmostEqual(retrievability(card_spot, now), 0.940344, places=6)

    def test_path_traversal_archive_rejected(self) -> None:
        evil_tar = self.tmp / "evil.tar.gz"
        with tarfile.open(evil_tar, "w:gz") as tf:
            raw = b"print('boom')"
            ti = tarfile.TarInfo(name="../escape.py")
            ti.size = len(raw)
            tf.addfile(ti, io.BytesIO(raw))
        with self.assertRaises(ValueError):
            stage_legacy_readonly(self.tmp / "evil_out", legacy_archive=evil_tar)

    def test_git_archive_extraction_of_real_archived_legacy_scripts(self) -> None:
        """Smoke-test real git archive extraction of historical commit a313916~1 (zero source mutation)."""
        repo_root = PACKAGE_ROOT.parent
        if not (repo_root / ".git").exists():
            self.skipTest("git repo not available")
        rep = run_diff(
            learning_db=self.l_db,
            vocab_db=self.v_db,
            legacy_git_repo=repo_root,
            legacy_git_ref="a313916~1",
            day=self.today,
        )
        by_name = {c["name"]: c for c in rep["checks"]}
        # On Linux with tzdata+py-fsrs this is PASS; on Windows without tzdata/py-fsrs it is honest ENV_INCOMPLETE
        self.assertIn(rep["overall"], ("PASS", "ENV_INCOMPLETE"))
        self.assertEqual(rep["counts"]["FAIL"], 0)
        self.assertEqual(by_name["source_dbs_untouched"]["status"], "PASS")


if __name__ == "__main__":
    unittest.main()
