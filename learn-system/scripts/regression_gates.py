#!/usr/bin/env python3
"""门控回归测试（2026-12-01，定稿第二批「事故变回归用例集」第一版）。

把出过事的门控做成固定用例：改完系统跑一遍，全过才算没改坏。
全部用例在真实系统的临时副本上跑（scripts+data 拷贝、.venv 软链），不碰活账本。
每条用例对应一类已发生事故，注释里标了出处。

用法: .venv/bin/python scripts/regression_gates.py [--update-baseline]
退出码: 全过 0；任一不过 1（逐条打印 PASS/FAIL 与证据行）。

用例与事故的对位（2026-12-01 事故标注，goals/goal/hidden_files/事故标注-2026-12-01.md）：
G1/G2↔S8 评分静默丢失、G3/G4↔S13 门控死锁、G5↔S12 enrich 吞失败、
G6↔S15/S16 复验零落账、G7↔S1 解析卷顶原卷、G8↔S9 假 0、
G11↔2026-12-01 判题事故（只看题面贴标签、没走题没对台账）、
G12↔2026-12-01 晚教不全事故（进制漏八进制/小数、四特征与编码没排，
Ben 当场指出「你咋也不教全」后立块清单门）、
G13↔2026-12-02 晚抢跑事故（答完没给判定就跳下一格，Ben 指出
「还没说我对还是错呢」「和少流程一样严重」后立判定门）。
24 件事故里能拦 5 件、能报警 3 件都在本用例集或对账/扫描覆盖内；
其余 16 件是行为层事故（读题/读引用/会话执行），没有代码判据，
只在标注报告里作人工清单，不许假装自动化。G11 是行为层里挤出来的一道
窄门：只卡判题记录四项齐全，内容真伪仍靠人，同样不许假装全自动。

双门槛（定稿第二批第 6 件）：绝对线＝本轮全过；相对线＝基线里的用例
一个不许少（少了就是基线跌幅，按失败计）。基线存 data/regression_baseline.json，
只能用 --update-baseline 显式更新（= 一次评审），平时跑不许偷偷放宽。
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
RESULTS = []


def gate(name, ok, evidence=""):
    RESULTS.append((name, ok, evidence))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {evidence}" if evidence else ""))


def shanghai_today() -> str:
    """今天的日期一律按 Asia/Shanghai 算（与 learn.py / closing_check 同口径）。
    2026-12-04 00:0x 实证：本机系统时区是 UTC，北京凌晨 0–8 点系统日期比上海
    日期小一天，G9/G12/G13/G17 曾用 date.today() 取系统日期造场景，与被测
    脚本的上海日期岔开、集体误报 FAIL（G9 还会假过）。取日期只许走这里。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def run(py, args, cwd, inp=None, env_extra=None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    r = subprocess.run([str(py)] + args, cwd=str(cwd), input=inp,
                       capture_output=True, text=True, env=env, timeout=300)
    return r.returncode, r.stdout, r.stderr


def _bootstrap_missing_dbs(tmp: Path, py: Path):
    """P3-1 回归自举兜底（2026-12-06）：骨架仓不含活库，若临时副本缺 learning.db
    或 vocab.db，自动构造最小合规夹具供全套门控运行；活机两库俱在时不触发。"""
    ldb = tmp / "data/learning.db"
    vdb = tmp / "data/vocab.db"
    if not ldb.exists():
        rc, _o, err = run(py, ["scripts/learn.py", "init"], tmp)
        if rc != 0:
            raise RuntimeError(f"自举 learning.db 失败: {err}")
        for title, subj in [
            ("极限的定义", "math"),
            ("中值定理与证明", "math"),
            ("文言篇目：师说", "chinese"),
            ("文言篇目：兰亭集序", "chinese"),
            ("词性判断与句子成分", "english"),
            ("非谓语动词", "english"),
            ("进制转换", "computer"),
        ]:
            rc, _o, err = run(py, ["scripts/learn.py", "kp", title, "--subject", subj], tmp)
            if rc != 0:
                raise RuntimeError(f"自举 KP 失败 ({title}): {err}")
        for mn, val in [
            ("一模成绩-总分", 260), ("一模成绩-数学", 71), ("一模成绩-英语", 55),
            ("一模成绩-计算机", 66), ("一模成绩-语文", 68),
        ]:
            run(py, ["scripts/learn.py", "log", "-"], tmp,
                inp=json.dumps({"event": "metric", "name": mn, "value": val}, ensure_ascii=False))
        run(py, ["scripts/learn.py", "log", "-"], tmp,
            inp=json.dumps({"event": "mistake", "category": "概念错误",
                            "cause": "自举夹具", "correction": "自举夹具"}, ensure_ascii=False))
    if not vdb.exists():
        snippet = (
            "import sqlite3, json\n"
            "from datetime import datetime, timedelta\n"
            "from zoneinfo import ZoneInfo\n"
            "from fsrs import Card\n"
            "t = datetime.now(ZoneInfo('Asia/Shanghai')).date()\n"
            "y = (t - timedelta(days=1)).isoformat()\n"
            "con = sqlite3.connect('data/vocab.db')\n"
            "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
            "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
            "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 4)')\n"
            "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "card_id INTEGER, word TEXT, direction TEXT, review_time INTEGER, "
            "review_rating INTEGER, review_state INTEGER, review_duration INTEGER)')\n"
            "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, "
            "PRIMARY KEY(date, word, kind))')\n"
            "base = 1790000000000\n"
            "for i in range(220):\n"
            "    fc = json.loads(Card().to_json()); fc['card_id'] = base + i * 2\n"
            "    rc = json.loads(Card().to_json()); rc['card_id'] = base + i * 2 + 1\n"
            "    intro = 1 if i < 30 else 0\n"
            "    due = y if intro else None\n"
            "    tier = 1 if i < 100 else (2 if i < 160 else 3)\n"
            "    con.execute('INSERT INTO words VALUES (?,?,?,?,?,?,?,?,?,?,?,?)', "
            "(f'w{i:03d}', '', f'义{i}', json.dumps(fc), intro, due, '', '', json.dumps(rc), 0, None, tier))\n"
            "con.commit(); con.close()\n"
        )
        rc, _o, err = run(py, ["-c", snippet], tmp)
        if rc != 0:
            raise RuntimeError(f"自举 vocab.db 失败: {err}")


def make_copy() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="learn-regression-"))
    shutil.copytree(BASE / "scripts", tmp / "scripts")
    (tmp / "data").mkdir()
    for f in ["learning.db", "vocab.db", "tiers.csv", "exam_freq_original.csv",
              "new_word_quota.json", "new_word_quota.json.bak",
              "weekly_quota.json", "weekly_quota.json.bak"]:
        src = BASE / "data" / f
        if src.exists():
            shutil.copy2(src, tmp / "data" / f)
    os.symlink(BASE / ".venv", tmp / ".venv")
    _bootstrap_missing_dbs(tmp, tmp / ".venv/bin/python")
    return tmp


def main():
    tmp = make_copy()
    py = tmp / ".venv/bin/python"
    print(f"副本: {tmp}（活账本不动）")
    try:
        # G1 写入回读门·正向（治「命令说记上了、库里没有」类事故）
        rc, out, _ = run(py, ["scripts/learn.py", "log", "-"], tmp,
                         inp='{"event":"metric","name":"regression_gate","value":1}')
        row = None
        if rc == 0:
            c = sqlite3.connect(tmp / "data/learning.db")
            row = c.execute("SELECT value FROM metrics WHERE name='regression_gate'").fetchone()
            c.close()
        gate("G1 learn 写入回读门·正向", rc == 0 and "[回读]" in out and row is not None,
             f"rc={rc}, row={row}")

        # G2 写入回读门·负向（期望对不上必须非零退出，不许静默）
        snippet = ("import sys; sys.path.insert(0, 'scripts'); from learn import verify_writes; "
                   "verify_writes([('x', 'SELECT * FROM metrics WHERE name=?', ('regression_gate',), {'value': 999.0})])")
        rc, _o, err = run(py, ["-c", snippet], tmp,
                          env_extra={"LEARN_DB": str(tmp / "data/learning.db")})
        gate("G2 learn 写入回读门·负向", rc == 1 and "回读失败" in err, f"rc={rc}")

        # G3 K10 引入门控（未引入的词不许评分——2026-12-01 门控死锁事故的另一面）
        c = sqlite3.connect(tmp / "data/vocab.db")
        unintro = c.execute("SELECT word FROM words WHERE introduced=0 LIMIT 1").fetchone()[0]
        intro = c.execute("SELECT word FROM words WHERE introduced=1 LIMIT 1").fetchone()[0]
        c.close()
        rc, _o, err = run(py, ["scripts/vocab.py", "grade", unintro, "3"], tmp)
        gate("G3 vocab 未引入词评分被拒", rc != 0 and "还没引入" in err, f"word={unintro}, rc={rc}")

        # G4 vocab 评分正向＋回读＋流水（治 2026-11-25 评分静默丢失）
        rc, out, _ = run(py, ["scripts/vocab.py", "grade", intro, "3"], tmp)
        n = 0
        if rc == 0:
            c = sqlite3.connect(tmp / "data/vocab.db")
            n = c.execute("SELECT COUNT(*) FROM review_log WHERE word=? AND direction='fwd'",
                          (intro,)).fetchone()[0]
            c.close()
        gate("G4 vocab 评分回读＋流水", rc == 0 and "[回读]" in out and n > 0, f"word={intro}, log rows={n}")

        # G5 enrich 批量原子性（缺词整批不许提交，砍尾巴第 3 件的配套门）
        c = sqlite3.connect(tmp / "data/vocab.db")
        before = c.execute("SELECT hook FROM words WHERE word=?", (intro,)).fetchone()[0]
        c.close()
        batch = json.dumps([{"word": intro, "hook": "回归测试钩子"},
                            {"word": "nosuchword_xyz", "hook": "y"}])
        rc, _o, _e = run(py, ["scripts/vocab.py", "enrich"], tmp, inp=batch)
        c = sqlite3.connect(tmp / "data/vocab.db")
        after = c.execute("SELECT hook FROM words WHERE word=?", (intro,)).fetchone()[0]
        c.close()
        gate("G5 enrich 批量原子性", rc != 0 and after == before, f"rc={rc}, hook 未变={after == before}")

        # G6 收尾对账检出复验逾期（治十天零落账/逾期无人知的潜伏型事故）
        c = sqlite3.connect(tmp / "data/learning.db")
        c.execute("INSERT INTO stuck_points(id, kp_id, subject, title, detail, status, created_at, recheck_at) "
                  "VALUES('stk_regression', NULL, 'math', '回归测试逾期卡点', '', 'rechecking', '2026-11-01', '2026-11-20')")
        c.commit(); c.close()
        rc, out, _ = run(py, ["scripts/closing_check.py"], tmp)
        gate("G6 收尾对账检出逾期", rc == 1 and "recheck_overdue" in out, f"rc={rc}")

        # G7 词频入口收紧（治拿解析卷顶原卷）：缺卷必须拒、正常跑首行必是对象声明
        fake = tmp / "fake_archive"
        fake.mkdir()
        rc, _o, err = run(py, ["scripts/count_exam_freq.py"], tmp,
                          env_extra={"EXAM_ARCHIVE_DIR": str(fake)})
        rc2, out2, _ = run(py, ["scripts/count_exam_freq.py"], tmp)
        first = out2.splitlines()[0] if out2.splitlines() else ""
        gate("G7 词频只收原卷＋对象声明", rc != 0 and rc2 == 0 and first.startswith("[对象声明]"),
             f"缺卷 rc={rc}, 正常 rc={rc2}")

        # G8 仪表盘导出 N/A 口径（治 2026-11-28 卡点池假 0）：副本全链路导出成功且 KP 数对账
        # 期望总数从副本库现算（非归档 KP 数），不许写死 249——KP 一增一归档就变红
        # （2026-12-03 盲检 B5 修）。
        rc, out, _ = run(py, ["scripts/dashboard_export.py"], tmp)
        total = None
        if rc == 0:
            total = json.loads((tmp / "data/dashboard.json").read_text(encoding="utf-8"))["kp"]["total"]
        c = sqlite3.connect(tmp / "data/learning.db")
        expected = c.execute("SELECT COUNT(*) FROM knowledge_points WHERE status != '已归档'").fetchone()[0]
        c.close()
        gate("G8 仪表盘导出对账", rc == 0 and total == expected,
             f"rc={rc}, kp_total={total}, 期望={expected}")

        # G14 仪表盘导出只读（2026-12-03 盲检 B1 修：导出曾调 vocab.py today，
        # 每小时同步偷偷引入 14 个新词）：副本里导出前后 today_picks 与已引入词数
        # 必须分毫不差；再删掉当日名单重导一次，也必须一个词都不引入。
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI
        sh_today = _dt.now(_ZI("Asia/Shanghai")).date().isoformat()

        def _vocab_counts():
            cc = sqlite3.connect(tmp / "data/vocab.db")
            p = cc.execute("SELECT COUNT(*) FROM today_picks WHERE date=?", (sh_today,)).fetchone()[0]
            i = cc.execute("SELECT COUNT(*) FROM words WHERE introduced=1").fetchone()[0]
            cc.close()
            return p, i
        p0, i0 = _vocab_counts()
        rc_e1, _oe1, _ee1 = run(py, ["scripts/dashboard_export.py"], tmp)
        p1, i1 = _vocab_counts()
        cc = sqlite3.connect(tmp / "data/vocab.db")
        cc.execute("DELETE FROM today_picks WHERE date=?", (sh_today,))
        cc.commit()
        cc.close()
        i2_pre = _vocab_counts()[1]
        rc_e2, _oe2, _ee2 = run(py, ["scripts/dashboard_export.py"], tmp)
        p2, i2 = _vocab_counts()
        gate("G14 仪表盘导出不写单词账", rc_e1 == 0 and (p1, i1) == (p0, i0)
             and rc_e2 == 0 and p2 == 0 and i2 == i2_pre,
             f"有名单导出 picks {p0}→{p1}、引入 {i0}→{i1}；删名单后重导 picks={p2}、引入 {i2_pre}→{i2}")

        # G9 新词刹车阀（门控登记第 3 位，盘点第二版点名未验）：负载 >180 时新词必须为 0
        c = sqlite3.connect(tmp / "data/vocab.db")
        today_str = shanghai_today()
        c.execute("DELETE FROM today_picks WHERE date=?", (today_str,))
        c.execute("UPDATE words SET introduced=1, due=? WHERE rowid IN "
                  "(SELECT rowid FROM words LIMIT 200)", (today_str,))
        c.commit(); c.close()
        rc, _o, _e = run(py, ["scripts/vocab.py", "today"], tmp)
        c = sqlite3.connect(tmp / "data/vocab.db")
        n_new = c.execute("SELECT COUNT(*) FROM today_picks WHERE date=? AND kind='new'",
                          (today_str,)).fetchone()[0]
        c.close()
        gate("G9 新词刹车阀 >180 停新词", rc == 0 and n_new == 0, f"rc={rc}, 新词数={n_new}")

        # G10 转 rechecking 必带 recheck_at（门控登记第 4 位，盘点第二版点名未验）：
        # 不带日期必须被拒、带日期必须放行并落盘
        c = sqlite3.connect(tmp / "data/learning.db")
        c.execute("INSERT INTO stuck_points(id, kp_id, subject, title, detail, status, created_at, recheck_at) "
                  "VALUES('stk_gate10', NULL, 'math', '回归测试门控卡点', '', 'open', '2026-12-01', NULL)")
        c.commit(); c.close()
        rc1, _o, err1 = run(py, ["scripts/learn.py", "log", "-"], tmp,
                            inp='{"event":"stuck-update","id":"stk_gate10","status":"rechecking"}')
        rc2, _o, _e = run(py, ["scripts/learn.py", "log", "-"], tmp,
                          inp='{"event":"stuck-update","id":"stk_gate10","status":"rechecking","recheck_at":"2026-12-04"}')
        row = None
        if rc2 == 0:
            c = sqlite3.connect(tmp / "data/learning.db")
            row = c.execute("SELECT status, recheck_at FROM stuck_points WHERE id='stk_gate10'").fetchone()
            c.close()
        gate("G10 rechecking 必带复验日期", rc1 != 0 and "必须带 recheck_at" in err1
             and rc2 == 0 and row == ("rechecking", "2026-12-04"),
             f"无日期 rc={rc1}, 带日期 rc={rc2}, row={row}")

        # G11 判题门（2026-12-01 海纳第 8 题判错：只看题面贴「积分中值」标签、
        # 没走题没对台账）：四项齐全才放行、缺 ledger_check 必须拒。
        # 本门只卡记录完整性，走题与对账的内容真伪仍靠人，不许假装全自动。
        rec = {"problem": "回归测试判题记录", "worked_path": "实际走通的关键步",
               "ledger_check": "台账对账占位", "verdict": "该做"}
        p_ok = tmp / "judge_ok.json"
        p_ok.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        rc1, out1, _e = run(py, ["scripts/judge_gate.py", str(p_ok)], tmp)
        del rec["ledger_check"]
        p_bad = tmp / "judge_bad.json"
        p_bad.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        rc2, _o, err2 = run(py, ["scripts/judge_gate.py", str(p_bad)], tmp)
        gate("G11 判题门四项校验", rc1 == 0 and "[通过]" in out1
             and rc2 != 0 and "ledger_check" in err2,
             f"齐全 rc={rc1}, 缺项 rc={rc2}")

        # G12 块清单门（2026-12-01 晚「教不全/忘拉单子」事故）：今天首次 attempt 的 KP
        # 无当天块清单，收尾对账必须报 block_checklist 缺项；补上覆盖全部新教 KP
        # 且勾全的清单后，该检查项必须消失。本门只卡清单在不在、勾没勾全，
        # 讲没讲到位仍靠人，不许假装全自动。
        today_str = shanghai_today()
        c = sqlite3.connect(tmp / "data/learning.db")
        fresh = c.execute("SELECT kp_id FROM knowledge_points k WHERE NOT EXISTS "
                          "(SELECT 1 FROM attempts a WHERE a.kp_id = k.kp_id) LIMIT 1").fetchone()
        if fresh is None:
            gate("G12 块清单门拦缺/放行勾全", False, "副本里找不到零 attempt 的 KP，造不出新教场景")
            raise SystemExit(1)
        c.execute("INSERT INTO attempts(event_id, kp_id, question, answer, result, hint_level, "
                  "created_at, method, method_ok) VALUES('att_gate12', ?, '回归测试', '', 'right', "
                  "0, ?, '', NULL)", (fresh[0], today_str + " 12:00:00"))
        c.commit(); c.close()
        rc1, out1, _e = run(py, ["scripts/closing_check.py"], tmp)
        cl_dir = tmp / "data/block_checklists"
        cl_dir.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(tmp / "data/learning.db")
        req = [r[0] for r in c.execute(
            "SELECT title FROM knowledge_points WHERE kp_id IN "
            "(SELECT kp_id FROM attempts GROUP BY kp_id "
            "HAVING MIN(substr(created_at, 1, 10)) = ?)", (today_str,))]
        c.close()
        (cl_dir / f"{today_str}-回归清单.md").write_text(
            "# 块清单 · 回归\n日期：" + today_str + "\n科目：computer\nKP："
            + " | ".join(req) + "\n\n- [x] 占位已勾\n", encoding="utf-8")
        rc2, out2, _e = run(py, ["scripts/closing_check.py"], tmp)
        gate("G12 块清单门拦缺/放行勾全", rc1 == 1 and "block_checklist" in out1
             and "block_checklist" not in out2,
             f"缺清单 rc={rc1}, 补清单后 block_checklist 消失={'block_checklist' not in out2}")

        # G13 判定门（核心批合并进 attempts.verdict，1:1 绑定每条 attempt）：
        # G12 直插的 attempt 无 verdict，收尾对账必须报 verdict_gap；补齐当场判定 verdict 后
        # verdict_gap 必须消失。
        c = sqlite3.connect(tmp / "data/learning.db")
        n_att = c.execute("SELECT COUNT(*) FROM attempts WHERE substr(created_at, 1, 10) = ?",
                          (today_str,)).fetchone()[0]
        c.close()
        rc1, out1, _e = run(py, ["scripts/closing_check.py"], tmp)
        c = sqlite3.connect(tmp / "data/learning.db")
        c.execute("UPDATE attempts SET verdict = '对（回归补齐判定）' "
                  "WHERE substr(created_at, 1, 10) = ? AND COALESCE(TRIM(verdict), '') = ''",
                  (today_str,))
        c.commit(); c.close()
        rc2, out2, _e = run(py, ["scripts/closing_check.py"], tmp)
        gate("G13 判定门拦缺/补齐放行", n_att > 0 and "verdict_gap" in out1
             and "verdict_gap" not in out2,
             f"attempt={n_att}, 缺判定检出={'verdict_gap' in out1}, "
             f"补齐后消失={'verdict_gap' not in out2}")

        # G15 判定门退场验收（核心批：verdict_gate.py 已删并合进 attempt.verdict）：
        # 确认 verdict_gate.py 已删除，attempt 缺 verdict / 空白 verdict 均被 learn.py 拒收。
        vg_gone15 = not (tmp / "scripts/verdict_gate.py").exists()
        rc_nv15a, _onv15a, env15a = run(py, ["scripts/learn.py", "log", "-"], tmp,
                                        inp=json.dumps({"event": "attempt", "question": "无判定", "result": "right"}))
        rc_nv15b, _onv15b, env15b = run(py, ["scripts/learn.py", "log", "-"], tmp,
                                        inp=json.dumps({"event": "attempt", "question": "空判定", "result": "right", "verdict": "   "}))
        gate("G15 verdict_gate已退场＋无判定attempt被拒",
             vg_gone15 and rc_nv15a != 0 and "verdict" in env15a
             and rc_nv15b != 0 and "verdict" in env15b,
             f"已删={vg_gone15}, 缺verdict rc={rc_nv15a}, 空verdict rc={rc_nv15b}")

        # G16 owe 上限跨天累计（2026-12-03 盲检 B8 修：旧版只数当日 owe，
        # 昨天未到期的不计数，跨天可超「同时最多 2 条」）：副本里先埋一条昨天未到期
        # 的 owe，再记一条当日的（第 2 条应放行），第三条不同缺项必须被拒，
        # 同名缺项续记例外放行。
        from datetime import datetime as _dt2, timedelta as _td2
        from zoneinfo import ZoneInfo as _ZI2
        _now = _dt2.now(_ZI2("Asia/Shanghai"))
        _yday = (_now - _td2(days=1)).date().isoformat()
        _exp = (_now + _td2(hours=24)).isoformat()
        (tmp / "data/owe.json").write_text(json.dumps(
            [{"day": _yday, "check": "回归测试缺项甲", "reason": "session_not_held",
              "note": "G16 种子", "created_at": _now.strftime("%Y-%m-%d %H:%M:%S"),
              "expires_at": _exp}], ensure_ascii=False, indent=1), encoding="utf-8")
        rc_o1, _oo1, _eo1 = run(py, ["scripts/closing_check.py", "owe",
                                     "回归测试缺项乙", "session_not_held", "G16"], tmp)
        rc_o2, _oo2, eo2 = run(py, ["scripts/closing_check.py", "owe",
                                    "回归测试缺项丙", "session_not_held", "G16"], tmp)
        rc_o3, _oo3, _eo3 = run(py, ["scripts/closing_check.py", "owe",
                                     "回归测试缺项乙", "session_not_held", "G16续记"], tmp)
        gate("G16 owe 上限跨天累计", rc_o1 == 0 and rc_o2 != 0 and "已达上限" in eo2
             and rc_o3 == 0,
             f"第2条 rc={rc_o1}, 第3条 rc={rc_o2}, 同名续记 rc={rc_o3}")

        # G17 块清单台账零行兜底（2026-12-03 晚 Ben 拍板断死循环，盲检 B3 落地）：
        # 旧版 pull 对台账零行 KP 直接拒绝，closing_check 对这类 KP 永远报
        # block_checklist_missing，只能拿 owe 顶（庖丁解牛实证）。现改零行按
        # 知识点本身建单、closing_check 认其为正式覆盖。本门验通用性：副本里
        # 造假台账（只含一行无关 KP），实测两个零行 KP——语文文言篇目（通用格）
        # 与非语文 KP（描述结构派生）——都必须能建单且补单后缺项消失；
        # 标题在知识树里也查无此条的仍须大声失败（核标题的门不许拆）。
        today17 = shanghai_today()
        fake_led = tmp / "fake_ledgers"
        fake_led.mkdir()
        for _fn17 in ("真题逐题台账-语文.md", "真题逐题台账-英语.md"):
            (fake_led / _fn17).write_text(
                "| 年 | 题号 | 题型 | 分值 | 题面/考点 | KP | 分析 | 层级 |\n"
                "| 2099 | 1 | 填空 | 1 | 占位题面 | 占位KP标题 | 占位 | 层1 |\n",
                encoding="utf-8")
        env17 = {"BLOCK_CHECKLIST_LEDGER_DIR": str(fake_led)}
        c = sqlite3.connect(tmp / "data/learning.db")
        wy17 = c.execute(
            "SELECT k.title FROM knowledge_points k WHERE k.subject='chinese' "
            "AND k.title LIKE '文言篇目：%' AND k.status != '已归档' AND NOT EXISTS "
            "(SELECT 1 FROM attempts a WHERE a.kp_id = k.kp_id) LIMIT 1").fetchone()
        en17 = c.execute(
            "SELECT k.title FROM knowledge_points k WHERE k.subject='english' "
            "AND k.status != '已归档' AND NOT EXISTS "
            "(SELECT 1 FROM attempts a WHERE a.kp_id = k.kp_id) LIMIT 1").fetchone()
        ok17_setup = wy17 is not None and en17 is not None
        if ok17_setup:
            for _t17 in (wy17[0], en17[0]):
                _kid17 = c.execute("SELECT kp_id FROM knowledge_points WHERE title=?",
                                   (_t17,)).fetchone()[0]
                c.execute("INSERT INTO attempts(event_id, kp_id, question, answer, result, "
                          "hint_level, created_at, method, method_ok) VALUES(?, ?, '回归测试', "
                          "'', 'right', 0, ?, '', NULL)",
                          (f"att_gate17_{_kid17}", _kid17, today17 + " 12:30:00"))
            c.commit()
        c.close()
        _rcm, out_miss17, _e = run(py, ["scripts/closing_check.py"], tmp)
        miss_seen17 = "block_checklist_missing" in out_miss17
        if ok17_setup:
            rc_p1, _op1, _e = run(py, ["scripts/block_checklist.py", "pull", "chinese",
                                       "回归零行语文", wy17[0], "--date", today17],
                                  tmp, env_extra=env17)
            rc_p2, _op2, _e = run(py, ["scripts/block_checklist.py", "pull", "english",
                                       "回归零行英语", en17[0], "--date", today17],
                                  tmp, env_extra=env17)
            rc_bad, _ob, _e = run(py, ["scripts/block_checklist.py", "pull", "english",
                                       "回归零行坏标题", "不存在的KP标题xyz",
                                       "--date", today17], tmp, env_extra=env17)
        else:
            rc_p1 = rc_p2 = rc_bad = -1
        # 其余今天新教 KP 用一张清单勾全覆盖；两个零行清单把条目勾上
        # （模拟讲完对勾），再跑对账：block_checklist_missing 必须消失。
        src_ok17 = False
        if ok17_setup:
            c = sqlite3.connect(tmp / "data/learning.db")
            req17 = [r[0] for r in c.execute(
                "SELECT title FROM knowledge_points WHERE kp_id IN "
                "(SELECT kp_id FROM attempts GROUP BY kp_id "
                "HAVING MIN(substr(created_at, 1, 10)) = ?)", (today17,))]
            c.close()
            rest17 = [t for t in req17 if t not in (wy17[0], en17[0])]
            cl17 = tmp / "data/block_checklists"
            cl17.mkdir(parents=True, exist_ok=True)
            if rest17:
                (cl17 / f"{today17}-回归其余覆盖.md").write_text(
                    "# 块清单 · 回归其余\n日期：" + today17 + "\n科目：computer\nKP："
                    + " | ".join(rest17) + "\n来源：真题逐题台账（回归占位）\n\n- [x] 占位已勾\n",
                    encoding="utf-8")
            src_ok17 = True
            for _fn17 in (f"{today17}-回归零行语文.md", f"{today17}-回归零行英语.md"):
                _f17 = cl17 / _fn17
                if not _f17.exists():
                    src_ok17 = False
                    break
                _txt17 = _f17.read_text(encoding="utf-8")
                if "无真题台账行，清单来自大纲与课堂内容" not in _txt17 or "- [ ]" not in _txt17:
                    src_ok17 = False
                _f17.write_text(_txt17.replace("- [ ]", "- [x]"), encoding="utf-8")
        _rcf, out_fin17, _e = run(py, ["scripts/closing_check.py"], tmp)
        gate("G17 块清单台账零行兜底", ok17_setup and miss_seen17 and rc_p1 == 0
             and rc_p2 == 0 and rc_bad != 0 and src_ok17
             and "block_checklist_missing" not in out_fin17,
             f"造场景={ok17_setup}, 缺项先检出={miss_seen17}, 文言 pull rc={rc_p1}, "
             f"英语 pull rc={rc_p2}, 坏标题 rc={rc_bad}, 来源行与条目={src_ok17}, "
             f"补单后缺项消失={'block_checklist_missing' not in out_fin17}")

        # G18 写账防重复（2026-12-03 Ben 拍板，盲检待裁落地）：无编号写入由系统
        # 自动编号（时间戳＋递增序，不许用内容哈希——同内容合法记录会被撞掉）：
        # 内容不同的两条不丢、同内容连写两条都在（不拦截不吞），且收尾对账
        # 必须把同日同内容标 [疑似重复] 只警告。
        c = sqlite3.connect(tmp / "data/learning.db")
        r18 = c.execute("SELECT kp_id FROM knowledge_points WHERE status NOT IN ('未学习', '已归档') LIMIT 1").fetchone()
        if r18 is None:
            r18 = c.execute("SELECT kp_id FROM knowledge_points WHERE status != '已归档' LIMIT 1").fetchone()
            c.execute("UPDATE knowledge_points SET status='已讲解' WHERE kp_id=?", (r18[0],))
            c.commit()
        kp18 = r18[0]
        c.close()

        def _att18(q):
            return json.dumps({"event": "attempt", "kp_id": kp18, "question": q,
                               "answer": "x", "result": "right", "verdict": "对"}, ensure_ascii=False)
        rc_a, _oa, _ea = run(py, ["scripts/learn.py", "log", "-"], tmp, inp=_att18("回归防重复甲"))
        rc_b, _ob, _eb = run(py, ["scripts/learn.py", "log", "-"], tmp, inp=_att18("回归防重复乙"))
        rc_c, _oc, _ec = run(py, ["scripts/learn.py", "log", "-"], tmp, inp=_att18("回归防重复甲"))
        c = sqlite3.connect(tmp / "data/learning.db")
        rows18 = c.execute("SELECT event_id FROM attempts WHERE question LIKE '回归防重复%'").fetchall()
        c.close()
        ids18 = [r[0] for r in rows18]
        auto_ok18 = (len(rows18) == 3 and len(set(ids18)) == 3
                     and all(i.startswith("att_") and i.rsplit("_", 1)[-1].isdigit() for i in ids18))
        _rcc, out_cc18, _e = run(py, ["scripts/closing_check.py"], tmp)
        gate("G18 无编号自动编号不丢＋疑似重复警告",
             rc_a == 0 and rc_b == 0 and rc_c == 0 and auto_ok18 and "疑似重复" in out_cc18,
             f"三写 rc={rc_a}/{rc_b}/{rc_c}, 落库 {len(rows18)} 条编号各异={auto_ok18}, "
             f"对账标疑似重复={'疑似重复' in out_cc18}")

        # G19 开场排课闸（2026-12-04 Ben 批准四步处理后改口径）：闸未启用、
        # 只报不拦——opening_brief 必须全摆候选清单＋「若按 60% 试算」标注行、
        # 章节轮巡（封顶）、温度计三件，且不许再出现「正式清单/溢出池」截断
        # 口径；脚本本身 rc=0（只读不许崩）。
        rc_ob, out_ob, _e = run(py, ["scripts/opening_brief.py"], tmp)
        gate("G19 开场排课闸三件齐全", rc_ob == 0 and "只报不拦" in out_ob
             and "若按 60% 试算" in out_ob and "正式清单" not in out_ob
             and "溢出池" not in out_ob and "章节轮巡" in out_ob and "温度计" in out_ob,
             f"rc={rc_ob}, 只报不拦={'只报不拦' in out_ob}, 试算行={'若按 60% 试算' in out_ob}, "
             f"无正式清单={'正式清单' not in out_ob}, 无溢出池={'溢出池' not in out_ob}, "
             f"轮巡={'章节轮巡' in out_ob}, 温度计={'温度计' in out_ob}")

        # G20 周定额单一出处（2026-12-03 Ben 拍板，盲检待裁 R3 最小版）：
        # quota_sync 从 JSON 生成标记段、--check 能核对、篡改后 --check 与
        # closing_check 都必须报不一致、JSON 损坏时大声失败并回退 .bak 上一版。
        wq_path20 = tmp / "data/weekly_quota.json"
        wqb_path20 = tmp / "data/weekly_quota.json.bak"
        wq_orig20 = wq_path20.read_bytes() if wq_path20.exists() else None
        wqb_orig20 = wqb_path20.read_bytes() if wqb_path20.exists() else None
        qdir = tmp / "quota_fixtures"
        qdir.mkdir()
        proto20 = qdir / "proto.md"
        cron20 = qdir / "cron.md"
        notion20 = qdir / "notion.md"
        _marker = "<!-- weekly-quota:begin -->\n（待生成）\n<!-- weekly-quota:end -->\n"
        proto20.write_text("# 协议占位\n" + _marker, encoding="utf-8")
        cron20.write_text("# 任务书占位\n" + _marker, encoding="utf-8")
        wq_path20.write_text(json.dumps(
            {"effective_date": "2026-12-03",
             "quotas": [{"subject": "english", "label": "英语题量",
                         "items": "翻译 2 小段", "per": "周"}],
             "spread": "摊到 3 个晚间场"}, ensure_ascii=False), encoding="utf-8")
        env20 = {"QUOTA_PROTOCOL_PATH": str(proto20),
                 "QUOTA_CRON_FILES": str(cron20),
                 "QUOTA_NOTION_OUT": str(notion20)}
        rc_s, _os, _es = run(py, ["scripts/quota_sync.py"], tmp, env_extra=env20)
        rc_k, _ok, _ek = run(py, ["scripts/quota_sync.py", "--check"], tmp, env_extra=env20)
        proto20.write_text(proto20.read_text(encoding="utf-8").replace("翻译 2 小段", "翻译 9 小段"),
                           encoding="utf-8")
        rc_k2, _ok2, _ek2 = run(py, ["scripts/quota_sync.py", "--check"], tmp, env_extra=env20)
        _rcc2, out_cc20, _e = run(py, ["scripts/closing_check.py"], tmp, env_extra=env20)
        rc_s2, _os2, _es2 = run(py, ["scripts/quota_sync.py"], tmp, env_extra=env20)
        wq_path20.write_text("{broken json", encoding="utf-8")
        rc_bk, _obk, _ebk = run(py, ["scripts/quota_sync.py", "--check"], tmp, env_extra=env20)
        restored20 = False
        try:
            restored20 = json.loads(wq_path20.read_text(
                encoding="utf-8")).get("effective_date") == "2026-12-03"
        except Exception:
            restored20 = False
        # 复原 weekly_quota.json 避免假夹具污染后续用例（P3-1）
        if wq_orig20 is not None:
            wq_path20.write_bytes(wq_orig20)
        elif wq_path20.exists():
            wq_path20.unlink()
        if wqb_orig20 is not None:
            wqb_path20.write_bytes(wqb_orig20)
        elif wqb_path20.exists():
            wqb_path20.unlink()
        gate("G20 周定额生成/核对/篡改检出/损坏回退",
             rc_s == 0 and rc_k == 0 and rc_k2 != 0
             and "weekly_quota_mismatch" in out_cc20 and rc_s2 == 0
             and rc_bk != 0 and restored20,
             f"生成 rc={rc_s}, 核对 rc={rc_k}, 篡改后核对 rc={rc_k2}, "
             f"对账检出={'weekly_quota_mismatch' in out_cc20}, 复原 rc={rc_s2}, "
             f"损坏时 rc={rc_bk} 且回退={restored20}")

        # G21 金丝雀补盯两项（2026-12-03 Ben 拍板，盲检待裁 B7）：weekly-backup
        # 与 daily-closing-check 必须已登记且能留戳，容忍按周期 1.5 倍
        # （36h / 252h），名单总数仍是 6（其余任务一律不加），未登记任务留戳被拒。
        rc_s1, _o, _e = run(py, ["scripts/canary.py", "stamp", "weekly-backup-learn-db"], tmp)
        rc_s2, _o, _e = run(py, ["scripts/canary.py", "stamp", "daily-closing-check"], tmp)
        rc_s3, _o, _e = run(py, ["scripts/canary.py", "stamp", "no-such-job-xyz"], tmp)
        snippet21 = ("import sys; sys.path.insert(0, 'scripts'); import canary; "
                     "print(canary.EXPECTED['daily-closing-check'], "
                     "canary.EXPECTED['weekly-backup-learn-db'], len(canary.EXPECTED))")
        _rcv, out_v21, _e = run(py, ["-c", snippet21], tmp)
        gate("G21 金丝雀补盯两项＋容忍1.5倍＋不扩围",
             rc_s1 == 0 and rc_s2 == 0 and rc_s3 != 0 and "36 252 6" in out_v21,
             f"备份留戳 rc={rc_s1}, 对账留戳 rc={rc_s2}, 未登记 rc={rc_s3}, "
             f"EXPECTED={out_v21.strip()}")

        # G22 五格计时通道（2026-12-04 Ben 批准排课闸四步处理第 3 步）：
        # grid_timing 事件两路落账（minutes 直给／started_at+ended_at 推算）、
        # 缺数报错；closing_check 对记录周日期查齐：有活动缺格报
        # grid_timing_gap、五格记齐后缺项消失。场景日期固定 2026-12-07
        # （记录周首日），与实跑日期无关；活动行用夹具直插（session 无 day
        # 字段、created_at 只能直写），计时一律走 learn.py log 正路。
        day22 = "2026-12-07"
        c = sqlite3.connect(tmp / "data/learning.db")
        c.execute("INSERT INTO sessions(id, subject, summary, created_at) VALUES(?,?,?,?)",
                  ("ses-g22", "math", "G22 场景", f"{day22} 19:00:00"))
        c.commit(); c.close()

        def _gt22(payload):
            payload = dict(payload, event="grid_timing", day=day22)
            return run(py, ["scripts/learn.py", "log", "-"], tmp,
                       inp=json.dumps(payload, ensure_ascii=False))
        rc_t1, out_t1, _e = _gt22({"grid": "grid1", "minutes": 25})
        rc_t2, out_t2, _e = _gt22({"grid": "grid2", "started_at": f"{day22} 19:30:00",
                                   "ended_at": f"{day22} 19:52:00"})
        rc_t3, _o, _e = _gt22({"grid": "grid3"})
        _rcc, out_cc22a, _e = run(py, ["scripts/closing_check.py", day22], tmp)
        rc_t4, _o, _e = _gt22({"grid": "grid3", "minutes": 15})
        rc_t5, _o, _e = _gt22({"grid": "grid4", "minutes": 25})
        rc_t6, _o, _e = _gt22({"grid": "grid5", "minutes": 40})
        _rcc, out_cc22b, _e = run(py, ["scripts/closing_check.py", day22], tmp)
        c = sqlite3.connect(tmp / "data/learning.db")
        rows22 = c.execute("SELECT grid, minutes FROM grid_timings WHERE day = ?",
                           (day22,)).fetchall()
        c.close()
        mins22 = {g: m for g, m in rows22}
        gate("G22 五格计时落账＋对账缺格检查",
             rc_t1 == 0 and "[回读]" in out_t1 and rc_t2 == 0 and rc_t3 != 0
             and len(rows22) == 5 and mins22.get("grid2") == 22.0
             and "grid_timing_gap" in out_cc22a and "缺 3 格" in out_cc22a
             and "grid_timing_gap" not in out_cc22b,
             f"直给 rc={rc_t1}, 推算 rc={rc_t2}, 缺数 rc={rc_t3}, 落账 {len(rows22)} 行, "
             f"grid2 推算={mins22.get('grid2')}, 缺格时报缺项={'grid_timing_gap' in out_cc22a}, "
             f"记齐后缺项消失={'grid_timing_gap' not in out_cc22b}")

        # G23 晚场四条改法（Ben 2026-12-04 20:31 批准，2026-12-05 起执行）：
        # opening_brief 在固定场景日 2026-12-10 必须：①格 2/章节轮巡标注
        # 「学校已讲范围内」；②open 超 7 天卡点标「超期，今晚格1必排」；
        # ③同日到期复验 ≥2 个标「需错开：一场一个」；④昨日（12-09）有
        # 学习活动、无默图记录时报「默图欠账：昨日未做，今晚排在五格之前
        # 先补」。夹具直插卡点与昨日 session；场景日的默图记录先清干净
        # （副本是活账拷贝，防真实记录干扰场景判定）。
        day23 = "2026-12-10"
        c = sqlite3.connect(tmp / "data/learning.db")
        c.execute("DELETE FROM attempts WHERE substr(created_at,1,10) = '2026-12-09' "
                  "AND question LIKE '默图%'")
        c.execute("DELETE FROM grid_timings WHERE day = '2026-12-09' AND grid = 'mindmap'")
        c.execute("INSERT INTO stuck_points(id, kp_id, subject, title, detail, status, created_at, recheck_at) "
                  "VALUES('stk_g23_overdue', NULL, 'math', '回归测试超期卡点', '', 'open', '2026-11-25 10:00:00', NULL)")
        c.execute("INSERT INTO stuck_points(id, kp_id, subject, title, detail, status, created_at, recheck_at) "
                  "VALUES('stk_g23_r1', NULL, 'math', '回归测试复验甲', '', 'rechecking', '2026-12-01 10:00:00', '2026-12-10')")
        c.execute("INSERT INTO stuck_points(id, kp_id, subject, title, detail, status, created_at, recheck_at) "
                  "VALUES('stk_g23_r2', NULL, 'computer', '回归测试复验乙', '', 'rechecking', '2026-12-01 10:00:00', '2026-12-10')")
        c.execute("INSERT INTO sessions(id, subject, summary, created_at) "
                  "VALUES('ses-g23', 'math', 'G23 场景', '2026-12-09 20:00:00')")
        c.commit(); c.close()
        rc_ob23, out_ob23, _e = run(py, ["scripts/opening_brief.py", day23], tmp)
        gate("G23 晚场四条改法开场标注",
             rc_ob23 == 0 and "学校已讲范围内" in out_ob23
             and "超期，今晚格1必排" in out_ob23 and "回归测试超期卡点" in out_ob23
             and "需错开：一场一个" in out_ob23
             and "默图欠账：昨日未做，今晚排在五格之前先补" in out_ob23,
             f"rc={rc_ob23}, 学校已讲范围内={'学校已讲范围内' in out_ob23}, "
             f"超期必排={'超期，今晚格1必排' in out_ob23}, "
             f"错开={'需错开：一场一个' in out_ob23}, "
             f"默图欠账={'默图欠账' in out_ob23}")

        # G24 回读门按行 id 精准核对（2026-12-04 外部审阅 P0-2）：同秒内对同一
        # KP 连写两次 review（rating 不同），旧版按秒级 created_at 回读会
        # fetchone 到第一条旧记录、把已落盘的第二次误判失败（退出码 1）。
        # 场景靠连打成对调用凑同秒：打到一对 created_at 相同的为止（上限
        # 10 对），断言这一对两次都 rc=0 且两行 rating 与写入一致。
        c = sqlite3.connect(tmp / "data/learning.db")
        kp24 = c.execute("SELECT kp_id FROM knowledge_points WHERE status != '已归档' LIMIT 1").fetchone()[0]
        c.close()
        pair24 = None
        for _try in range(10):
            rc_a, _oa, _ea = run(py, ["scripts/learn.py", "log", "-"], tmp,
                                 inp=json.dumps({"event": "review", "kp_id": kp24, "rating": 3}))
            rc_b, _ob, _eb = run(py, ["scripts/learn.py", "log", "-"], tmp,
                                 inp=json.dumps({"event": "review", "kp_id": kp24, "rating": 1}))
            c = sqlite3.connect(tmp / "data/learning.db")
            rows24 = c.execute("SELECT rating, created_at FROM review_events WHERE kp_id = ? "
                               "ORDER BY id DESC LIMIT 2", (kp24,)).fetchall()
            c.close()
            if len(rows24) == 2 and rows24[0][1] == rows24[1][1]:
                pair24 = (rc_a, rc_b, rows24)
                break
        ok24 = (pair24 is not None and pair24[0] == 0 and pair24[1] == 0
                and [r[0] for r in pair24[2]] == [1, 3])
        gate("G24 同秒同 KP 连写两次 review 均成功",
             ok24,
             f"kp={kp24}, 同秒对={'凑到' if pair24 else '未凑到'}, "
             f"rc=({pair24[0]},{pair24[1]})" if pair24 else "10 对内未凑到同秒对")

        # G25 新词定额单一出处（2026-12-05 对齐事故：温度计裁定 14→12 已记
        # metric，vocab.py today 的定额却写死 14、当天照发 14）：定额必须读
        # data/new_word_quota.json，改配置即改实发数；配置损坏回退 .bak 写回
        # 并非零退出；配置与 .bak 双坏必须大声失败、不许回落默认数。
        # 场景在副本里把负载钉死为 20（≤140，阀值 14 不压定额），只看定额层。
        q25 = tmp / "data/new_word_quota.json"
        q25b = tmp / "data/new_word_quota.json.bak"
        q25_orig = q25.read_bytes() if q25.exists() else None
        q25b_orig = q25b.read_bytes() if q25b.exists() else None
        today25 = shanghai_today()
        yday25 = (date.fromisoformat(today25) - timedelta(days=1)).isoformat()

        def _g25_reset():
            c = sqlite3.connect(tmp / "data/vocab.db")
            c.execute("DELETE FROM today_picks WHERE date=?", (today25,))
            c.execute("UPDATE words SET introduced=0, rev_introduced=0")
            c.execute("UPDATE words SET introduced=1, due=? WHERE rowid IN "
                      "(SELECT rowid FROM words LIMIT 20)", (yday25,))
            c.commit(); c.close()

        def _g25_new_count():
            c = sqlite3.connect(tmp / "data/vocab.db")
            n = c.execute("SELECT COUNT(*) FROM today_picks WHERE date=? AND kind='new'",
                          (today25,)).fetchone()[0]
            c.close()
            return n

        q25.write_text(json.dumps({"effective_date": today25, "new_words_per_day": 5}),
                       encoding="utf-8")
        q25b.write_text(json.dumps({"effective_date": today25, "new_words_per_day": 5}),
                        encoding="utf-8")
        _g25_reset()
        rc_q1, out_q1, _eq1 = run(py, ["scripts/vocab.py", "today"], tmp)
        n_q1 = _g25_new_count()
        qb1 = None
        try:
            qb1 = json.loads(out_q1).get("quota_base")
        except Exception:
            qb1 = None
        # 损坏回退：主配置写坏、.bak 是 7 → 首跑非零退出且配置被写回 7，
        # 清名单后重跑应按 7 实发。
        q25.write_text("{broken json", encoding="utf-8")
        q25b.write_text(json.dumps({"effective_date": today25, "new_words_per_day": 7}),
                        encoding="utf-8")
        rc_q2, _oq2, _eq2 = run(py, ["scripts/vocab.py", "today"], tmp)
        restored25 = None
        try:
            restored25 = json.loads(q25.read_text(encoding="utf-8")).get("new_words_per_day")
        except Exception:
            restored25 = None
        _g25_reset()
        rc_q3, _oq3, _eq3 = run(py, ["scripts/vocab.py", "today"], tmp)
        n_q3 = _g25_new_count()
        # 双坏：主配置与 .bak 都坏 → 必须非零退出，不许回落默认定额。
        q25.write_text("{broken json", encoding="utf-8")
        q25b.write_text("{also broken", encoding="utf-8")
        rc_q4, _oq4, _eq4 = run(py, ["scripts/vocab.py", "today"], tmp)
        # 复原 new_word_quota.json 及 .bak，避免双坏夹具污染后续用例（P3-1）
        if q25_orig is not None:
            q25.write_bytes(q25_orig)
        if q25b_orig is not None:
            q25b.write_bytes(q25b_orig)
        gate("G25 新词定额读配置＋损坏回退＋双坏大声失败",
             rc_q1 == 0 and n_q1 == 5 and qb1 == 5
             and rc_q2 != 0 and restored25 == 7
             and rc_q3 == 0 and n_q3 == 7
             and rc_q4 != 0,
             f"配置5实发={n_q1}（rc={rc_q1}, quota_base={qb1}），"
             f"损坏首跑 rc={rc_q2} 回退写回={restored25}，重跑实发={n_q3}（rc={rc_q3}），"
             f"双坏 rc={rc_q4}")

        # G26 错题改分类路径（2026-12-05 Ben 批准补缺口）：mistake 事件只有新增、
        # 同 event_id 重发只跳过，复查裁定的改分类一直落不了账。新路径
        # mistake-update 必须：改得动（回读新分类）、不存在的编号大声失败、
        # 非法分类大声失败、且只动 category 一列（cause/correction 原样）。
        rc_m1, _om1, _em1 = run(py, ["scripts/learn.py", "log", "-"], tmp,
                                inp=json.dumps({"event": "mistake", "event_id": "mis-g26",
                                                "category": "概念错误", "cause": "G26 场景错因",
                                                "correction": "G26 场景改法"}))
        rc_m2, _om2, _em2 = run(py, ["scripts/learn.py", "log", "-"], tmp,
                                inp=json.dumps({"event": "mistake-update", "event_id": "mis-g26",
                                                "category": "条件遗漏"}))
        c = sqlite3.connect(tmp / "data/learning.db")
        row26 = c.execute("SELECT category, cause, correction FROM mistakes WHERE event_id = 'mis-g26'").fetchone()
        c.close()
        rc_m3, _om3, _em3 = run(py, ["scripts/learn.py", "log", "-"], tmp,
                                inp=json.dumps({"event": "mistake-update", "event_id": "mis-g26-not-exist",
                                                "category": "条件遗漏"}))
        rc_m4, _om4, _em4 = run(py, ["scripts/learn.py", "log", "-"], tmp,
                                inp=json.dumps({"event": "mistake-update", "event_id": "mis-g26",
                                                "category": "瞎编的类"}))
        gate("G26 错题改分类路径＋不存在/非法分类大声失败",
             rc_m1 == 0 and rc_m2 == 0 and row26 is not None
             and row26[0] == "条件遗漏" and row26[1] == "G26 场景错因" and row26[2] == "G26 场景改法"
             and rc_m3 != 0 and rc_m4 != 0,
             f"新增 rc={rc_m1}，改分类 rc={rc_m2} 回读={row26}, "
             f"不存在编号 rc={rc_m3}，非法分类 rc={rc_m4}")

        # G27 owe 跨天同名续记不超上限（2026-12-06 P0-1 修：旧版 cmd_owe 去重只认
        # 当日 day==today，先攒满 2 条活 owe 后跨天续记昨日同名缺项会写出第 3 条活 owe，
        # 顶破 OWE_MAX_ACTIVE=2 并锁死对账）：预置 2 条昨日未到期活 owe（recheck_overdue
        # 与乙），今日续记同名 recheck_overdue 必须成功，续记后活 owe 总数仍为 2（不超过
        # 上限）、旧的昨日同名条目已被替换为今日条目，且跑 closing_check 正常覆盖不报超限。
        _now27 = _dt2.now(_ZI2("Asia/Shanghai"))
        _today27 = _now27.date().isoformat()
        _yday27 = (_now27 - _td2(days=1)).date().isoformat()
        _exp27 = (_now27 + _td2(hours=24)).isoformat()
        (tmp / "data/owe.json").write_text(json.dumps([
            {"day": _yday27, "check": "recheck_overdue", "reason": "session_not_held",
             "note": "G27 昨日同名种子", "created_at": _now27.strftime("%Y-%m-%d %H:%M:%S"),
             "expires_at": _exp27},
            {"day": _yday27, "check": "回归测试缺项乙", "reason": "session_not_held",
             "note": "G27 昨日异名种子", "created_at": _now27.strftime("%Y-%m-%d %H:%M:%S"),
             "expires_at": _exp27},
        ], ensure_ascii=False, indent=1), encoding="utf-8")
        _owes_pre27 = json.loads((tmp / "data/owe.json").read_text(encoding="utf-8"))
        _live_pre27 = [o for o in _owes_pre27
                       if _dt2.fromisoformat(o["expires_at"]) > _now27]
        rc_r27, _or27, _er27 = run(py, ["scripts/closing_check.py", "owe",
                                        "recheck_overdue", "session_not_held", "G27跨天续记"], tmp)
        _now27_post = _dt2.now(_ZI2("Asia/Shanghai"))
        _owes_post27 = json.loads((tmp / "data/owe.json").read_text(encoding="utf-8"))
        _live_post27 = [o for o in _owes_post27
                        if _dt2.fromisoformat(o["expires_at"]) > _now27_post]
        _days_same27 = [o["day"] for o in _live_post27 if o.get("check") == "recheck_overdue"]
        _rc_cc27, out_cc27, err_cc27 = run(py, ["scripts/closing_check.py"], tmp)
        gate("G27 owe 跨天同名续记不超上限",
             len(_live_pre27) == 2 and rc_r27 == 0 and len(_live_post27) <= 2
             and len(_live_post27) == 2 and _days_same27 == [_today27]
             and "超过上限" not in err_cc27 and "[owe 覆盖] recheck_overdue" in out_cc27,
             f"续记前活 owe={len(_live_pre27)}，续记 rc={rc_r27}，续记后活 owe={len(_live_post27)} "
             f"(同名日期={_days_same27})，对账无超限={'超过上限' not in err_cc27}")

        # G28 环境变量库隔离（2026-12-06 第 0 批 P3-2）：LEARN_DB / VOCAB_DB / LEARN_SNAP
        # 指向独立隔离目录时，opening_brief / closing_check / block_checklist /
        # dashboard_export 必须全部只读隔离库与隔离快照，绝不混读默认 data/*.db、
        # 也不覆写默认 data/dashboard.json。
        iso28 = tmp / "iso_g28"
        iso28.mkdir()
        iso_ldb = iso28 / "learning.db"
        iso_vdb = iso28 / "vocab.db"
        iso_snap = iso28 / "snapshots" / "status.md"
        env28 = {
            "LEARN_DB": str(iso_ldb),
            "VOCAB_DB": str(iso_vdb),
            "LEARN_SNAP": str(iso_snap),
            "BLOCK_CHECKLIST_LEDGER_DIR": str(fake_led),
        }
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env28)
        run(py, ["scripts/learn.py", "kp", "G28隔离哨兵KP", "--subject", "english"], tmp, env_extra=env28)
        for _mn28, _mv28 in [("一模成绩-总分", 399), ("一模成绩-数学", 99), ("一模成绩-英语", 100),
                             ("一模成绩-计算机", 100), ("一模成绩-语文", 100)]:
            run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env28,
                inp=json.dumps({"event": "metric", "name": _mn28, "value": _mv28}, ensure_ascii=False))
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env28,
            inp=json.dumps({"event": "mistake", "category": "概念错误",
                            "cause": "G28", "correction": "G28"}, ensure_ascii=False))
        c28 = sqlite3.connect(iso_ldb)
        c28.execute("INSERT INTO stuck_points(id, kp_id, subject, title, detail, status, created_at, recheck_at) "
                    "VALUES('stk_g28_iso', NULL, 'english', 'G28隔离逾期卡点', '', 'rechecking', '2026-11-01', '2026-11-10')")
        c28.commit(); c28.close()
        v28_snip = (
            "import sqlite3\n"
            "from fsrs import Card\n"
            f"con = sqlite3.connect(r'{iso_vdb}')\n"
            "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
            "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
            "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 1)')\n"
            "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, "
            "word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, "
            "review_duration INTEGER)')\n"
            "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))')\n"
            "for i in range(5):\n"
            "    con.execute('INSERT INTO words VALUES (?,?,?,?,0,NULL,\"\",\"\",?,0,NULL,1)', "
            "(f'iso_w{i}', '', '义', Card().to_json(), Card().to_json()))\n"
            "con.commit(); con.close()\n"
        )
        run(py, ["-c", v28_snip], tmp)
        # 记录默认 data/dashboard.json 导出前内容，断言隔离导出不覆盖它
        def_dash_p = tmp / "data/dashboard.json"
        def_dash_pre = def_dash_p.read_text(encoding="utf-8") if def_dash_p.exists() else None
        rc_ob28, out_ob28, _ = run(py, ["scripts/opening_brief.py"], tmp, env_extra=env28)
        rc_cc28, out_cc28, _ = run(py, ["scripts/closing_check.py"], tmp, env_extra=env28)
        rc_bc28, _obc28, _ = run(py, ["scripts/block_checklist.py", "pull", "english",
                                      "G28隔离零行", "G28隔离哨兵KP", "--date", shanghai_today()],
                                 tmp, env_extra=env28)
        rc_de28, _ode28, _ = run(py, ["scripts/dashboard_export.py"], tmp, env_extra=env28)
        iso_dash_p = iso28 / "dashboard.json"
        iso_dash = json.loads(iso_dash_p.read_text(encoding="utf-8")) if iso_dash_p.exists() else {}
        def_dash_post = def_dash_p.read_text(encoding="utf-8") if def_dash_p.exists() else None
        gate("G28 环境变量库隔离（LEARN_DB/VOCAB_DB）",
             rc_ob28 == 0 and "G28隔离逾期卡点" in out_ob28
             and "G28隔离逾期卡点" in out_cc28
             and rc_bc28 == 0
             and rc_de28 == 0
             and iso_dash.get("kp", {}).get("total") == 1
             and iso_dash.get("mock_exam", {}).get("total") == 399
             and iso_dash.get("vocab", {}).get("total") == 5
             and def_dash_post == def_dash_pre,
             f"ob rc={rc_ob28}, cc见隔离卡点={'G28隔离逾期卡点' in out_cc28}, "
             f"bc rc={rc_bc28}, de rc={rc_de28}, iso_kp={iso_dash.get('kp', {}).get('total')}, "
             f"iso_mock={iso_dash.get('mock_exam', {}).get('total')}, "
             f"iso_vocab={iso_dash.get('vocab', {}).get('total')}, 默认dashboard未动={def_dash_post == def_dash_pre}")

        # G29 vocab.py migrate 逐词唯一反向 card_id（2026-12-06 第 1 批 P0-2 病根）：
        # 在独立隔离库（VOCAB_DB）构造 50 词：其中 5 词已有非空 rev_card（存量不动），
        # 45 词 rev_card 为 NULL。跑 vocab.py migrate 后：5 词原 rev_card 零变动，
        # 50 张反向卡 distinct card_id == 50，且与 50 张正向卡 card_id 交集为 0。
        v29_db = tmp / "iso_g29_vocab.db"
        v29_setup = (
            "import sqlite3, json\n"
            "from fsrs import Card\n"
            f"con = sqlite3.connect(r'{v29_db}')\n"
            "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
            "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, tier INTEGER DEFAULT 1)')\n"
            "base = 1795000000000\n"
            "for i in range(50):\n"
            "    fc = json.loads(Card().to_json()); fc['card_id'] = base + i\n"
            "    con.execute('INSERT INTO words VALUES (?,?,?,?,0,NULL,1)', (f'mword{i:02d}', '', '义', json.dumps(fc)))\n"
            "con.execute('ALTER TABLE words ADD COLUMN rev_card TEXT')\n"
            "for i in range(5):\n"
            "    rc = json.loads(Card().to_json()); rc['card_id'] = base + 9000 + i\n"
            "    con.execute('UPDATE words SET rev_card=? WHERE word=?', (json.dumps(rc), f'mword{i:02d}'))\n"
            "con.commit(); con.close()\n"
        )
        run(py, ["-c", v29_setup], tmp)
        c29_pre = sqlite3.connect(v29_db)
        keep5_pre = dict(c29_pre.execute(
            "SELECT word, rev_card FROM words WHERE rev_card IS NOT NULL ORDER BY word").fetchall())
        c29_pre.close()
        rc_m29, _om29, _em29 = run(py, ["scripts/vocab.py", "migrate"], tmp,
                                   env_extra={"VOCAB_DB": str(v29_db)})
        c29_post = sqlite3.connect(v29_db)
        rows29 = c29_post.execute("SELECT word, fsrs_card, rev_card FROM words ORDER BY word").fetchall()
        c29_post.close()
        keep5_post = {w: rc for w, _fc, rc in rows29 if w in keep5_pre}
        fwd29 = {json.loads(fc)["card_id"] for _w, fc, _rc in rows29}
        rev29 = [json.loads(rc)["card_id"] for _w, _fc, rc in rows29 if rc]
        gate("G29 vocab migrate 逐词唯一反向 card_id＋存量不动",
             rc_m29 == 0 and len(rev29) == 50 and len(set(rev29)) == 50
             and len(fwd29 & set(rev29)) == 0 and keep5_post == keep5_pre,
             f"rc={rc_m29}, rev_distinct={len(set(rev29))}/50, 正反交集={len(fwd29 & set(rev29))}, "
             f"存量5词未动={keep5_post == keep5_pre}")

        # G30 vocab.py today 同日二次调用不重影、已评词不复活、不虚增负载（2026-12-06 第 1 批 P0-4）：
        # 在独立隔离库（VOCAB_DB）放 130 个到期词 + 50 个未学层1词：
        # 1) 首次调 today：load=130, valve=12（2026-12-06 晚改：刹车一档 valve=请求定额
        #    本身、不再写死 14——旧断言 valve==14 是把写死值焊进门里，随 P1-4 修复同步改）, new=12, rev_new=10, 重叠=0；
        # 2) 未评分二次调 today：load 仍 130, valve 仍 12, new 仍 12, rev_new 仍 10, 重叠=0；
        # 3) 中间评完 3 个新词、2 个到期词、2 个反向新词，再调 today：
        #    已评的 3 个新词不复活（new 剩 9）、已评的 2 个反向新词不复活（rev_new 剩 8）、
        #    已评的 2 个到期词消失（due=128, load=128）、重叠仍=0；
        # 4) 把剩余新词全评完再调 today：new=[]（不重抽第二批新词）。
        v30_db = tmp / "iso_g30_vocab.db"
        env30 = {"VOCAB_DB": str(v30_db)}
        yday30 = (date.fromisoformat(shanghai_today()) - timedelta(days=1)).isoformat()
        v30_setup = (
            "import sqlite3, json\n"
            "from fsrs import Card\n"
            f"con = sqlite3.connect(r'{v30_db}')\n"
            "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
            "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
            "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 1)')\n"
            "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, "
            "word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, "
            "review_duration INTEGER)')\n"
            "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))')\n"
            "base = 1796000000000\n"
            "for i in range(180):\n"
            "    fc = json.loads(Card().to_json()); fc['card_id'] = base + i * 2\n"
            "    rc = json.loads(Card().to_json()); rc['card_id'] = base + i * 2 + 1\n"
            "    intro = 1 if i < 130 else 0\n"
            f"    due = '{yday30}' if intro else None\n"
            "    con.execute('INSERT INTO words VALUES (?,?,?,?,?,?,?,?,?,?,?,1)', "
            "(f't30w{i:03d}', '', '义', json.dumps(fc), intro, due, '', '', json.dumps(rc), 0, None))\n"
            "con.commit(); con.close()\n"
        )
        run(py, ["-c", v30_setup], tmp)
        # 强制使用定额 12（与新词配置文件隔离）
        rc_t1, out_t1, _ = run(py, ["scripts/vocab.py", "today", "12"], tmp, env_extra=env30)
        j30_1 = json.loads(out_t1) if rc_t1 == 0 else {}
        rc_t2, out_t2, _ = run(py, ["scripts/vocab.py", "today", "12"], tmp, env_extra=env30)
        j30_2 = json.loads(out_t2) if rc_t2 == 0 else {}
        ov2_fwd = len(set(j30_2.get("due_reviews", [])) & set(j30_2.get("new_words", [])))
        ov2_rev = len(set(j30_2.get("rev_due", [])) & set(j30_2.get("rev_new", [])))
        # 中间评 3 个新词、2 个到期词、2 个反向新词
        graded_new = j30_1.get("new_words", [])[:3]
        graded_due = j30_1.get("due_reviews", [])[:2]
        graded_rev = j30_1.get("rev_new", [])[:2]
        for w in graded_new + graded_due:
            run(py, ["scripts/vocab.py", "grade", w, "3"], tmp, env_extra=env30)
        for w in graded_rev:
            run(py, ["scripts/vocab.py", "grade-rev", w, "3"], tmp, env_extra=env30)
        rc_t3, out_t3, _ = run(py, ["scripts/vocab.py", "today", "12"], tmp, env_extra=env30)
        j30_3 = json.loads(out_t3) if rc_t3 == 0 else {}
        ov3_fwd = len(set(j30_3.get("due_reviews", [])) & set(j30_3.get("new_words", [])))
        ov3_rev = len(set(j30_3.get("rev_due", [])) & set(j30_3.get("rev_new", [])))
        no_resurrect_new = not (set(graded_new) & set(j30_3.get("new_words", []))) and not (set(graded_new) & set(j30_3.get("due_reviews", [])))
        no_resurrect_rev = not (set(graded_rev) & set(j30_3.get("rev_new", []))) and not (set(graded_rev) & set(j30_3.get("rev_due", [])))
        # 把剩余 9 个新词全评完，再调 today：new_words 应为空且不重抽
        for w in j30_3.get("new_words", []):
            run(py, ["scripts/vocab.py", "grade", w, "3"], tmp, env_extra=env30)
        rc_t4, out_t4, _ = run(py, ["scripts/vocab.py", "today", "12"], tmp, env_extra=env30)
        j30_4 = json.loads(out_t4) if rc_t4 == 0 else {}
        gate("G30 vocab today 同日二调不重影＋已评词不复活＋全清不重抽",
             rc_t1 == 0 and rc_t2 == 0 and rc_t3 == 0 and rc_t4 == 0
             and j30_1.get("load_count") == 130 and j30_1.get("valve_cap") == 12
             and j30_2.get("load_count") == 130 and j30_2.get("valve_cap") == 12
             and len(j30_2.get("new_words", [])) == 12 and ov2_fwd == 0 and ov2_rev == 0
             and j30_3.get("load_count") == 128 and len(j30_3.get("new_words", [])) == 9
             and len(j30_3.get("rev_new", [])) == 8 and ov3_fwd == 0 and ov3_rev == 0
             and no_resurrect_new and no_resurrect_rev
             and len(j30_4.get("new_words", [])) == 0,
             f"1调load={j30_1.get('load_count')}/v={j30_1.get('valve_cap')}, "
             f"2调load={j30_2.get('load_count')}/v={j30_2.get('valve_cap')}/ov={ov2_fwd}+{ov2_rev}, "
             f"评后3调load={j30_3.get('load_count')}/new={len(j30_3.get('new_words', []))}/rev_new={len(j30_3.get('rev_new', []))}/不复活={no_resurrect_new and no_resurrect_rev}, "
             f"全清4调new={len(j30_4.get('new_words', []))}")

        # G31 canary_stamps.json 损坏大声报错不吞空（2026-12-06 第 2 批 P1-4，不动 EXPECTED 名单）
        st31 = tmp / "data/canary_stamps.json"
        st31_orig = st31.read_bytes() if st31.exists() else None
        bad_raw31 = '{"dashboard-sync": "2026-12-06T01:00:00+08:00", BROKEN'
        st31.write_text(bad_raw31, encoding="utf-8")
        rc_cs31, _ocs31, ecs31 = run(py, ["scripts/canary.py", "stamp", "daily-todo-refresh"], tmp)
        rc_cc31, _occ31, ecc31 = run(py, ["scripts/canary.py", "check"], tmp)
        preserved31 = st31.read_text(encoding="utf-8") == bad_raw31
        if st31_orig is not None:
            st31.write_bytes(st31_orig)
        else:
            st31.unlink()
        gate("G31 canary 坏文件报错不吞空",
             rc_cs31 != 0 and "损坏" in ecs31 and rc_cc31 != 0 and "损坏" in ecc31 and preserved31,
             f"stamp rc={rc_cs31}, check rc={rc_cc31}, 原坏文件未被覆写={preserved31}")

        # G32 新词定额真源贯通 opening_brief 与 dashboard_export（2026-12-06 第 2 批 P1-1）：
        # new_word_quota.json=12、低负载 valve=14、已砍状态下近 7 天裸答率 >80%：
        # dashboard_export 输出 new_quota_today==12，opening_brief 报今晚定额 12 且温度计
        # 建议 12 → 14（不许从写死 14 算成 14 → 16）。
        iso32 = tmp / "iso_g32"
        iso32.mkdir()
        l32, v32 = iso32 / "learning.db", iso32 / "vocab.db"
        env32 = {"LEARN_DB": str(l32), "VOCAB_DB": str(v32), "LEARN_SNAP": str(iso32 / "snapshots/status.md")}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env32)
        run(py, ["scripts/learn.py", "kp", "G32测试KP", "--subject", "math"], tmp, env_extra=env32)
        c32 = sqlite3.connect(l32)
        c32.execute("INSERT INTO metrics(name, value, note, day, created_at) "
                    "VALUES('温度计调额', 12, '砍：14->12', '2026-11-25', '2026-11-25 08:00:00')")
        c32.commit(); c32.close()
        v32_setup = (
            "import sqlite3, json\n"
            "from datetime import datetime\n"
            "from zoneinfo import ZoneInfo\n"
            "from fsrs import Card\n"
            f"con = sqlite3.connect(r'{v32}')\n"
            "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
            "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
            "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 1)')\n"
            "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, "
            "word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, "
            "review_duration INTEGER)')\n"
            "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))')\n"
            "now_ms = int(datetime.now(ZoneInfo('Asia/Shanghai')).timestamp() * 1000)\n"
            "for i in range(30):\n"
            "    con.execute('INSERT INTO words VALUES (?,?,?,?,0,NULL,\"\",\"\",?,0,NULL,1)', "
            "(f'q32w{i:02d}', '', '义', Card().to_json(), Card().to_json()))\n"
            "for i in range(110):\n"
            "    con.execute('INSERT INTO review_log(card_id, word, direction, review_time, review_rating, review_state, review_duration) "
            "VALUES(?,?,?,?,?,1,NULL)', (i, f'q32w{i % 30:02d}', 'fwd', now_ms - (i + 1) * 10000, 3 if i < 95 else 1))\n"
            "con.commit(); con.close()\n"
        )
        run(py, ["-c", v32_setup], tmp)
        q32_p = tmp / "data/new_word_quota.json"
        q32_orig = q32_p.read_bytes()
        q32_p.write_text(json.dumps({"effective_date": shanghai_today(), "new_words_per_day": 12}), encoding="utf-8")
        rc_de32, _ode32, _ede32 = run(py, ["scripts/dashboard_export.py"], tmp, env_extra=env32)
        dj32 = json.loads((iso32 / "dashboard.json").read_text(encoding="utf-8")) if rc_de32 == 0 else {}
        rc_ob32, out_ob32, _eob32 = run(py, ["scripts/opening_brief.py"], tmp, env_extra=env32)
        q32_p.write_bytes(q32_orig)
        gate("G32 新词定额真源贯通开场与仪表盘（12→14）",
             rc_de32 == 0 and dj32.get("vocab", {}).get("new_quota_today") == 12
             and rc_ob32 == 0 and "今晚新词定额 12 个" in out_ob32
             and "建议定额 12 → 14" in out_ob32 and "建议定额 14 → 16" not in out_ob32,
             f"de rc={rc_de32} quota={dj32.get('vocab', {}).get('new_quota_today')}, "
             f"ob rc={rc_ob32} 12→14={'建议定额 12 → 14' in out_ob32}")

        # G33 dashboard_export 总数核对＋碰撞后缀兼容＋0错题/无成绩空值分支（2026-12-06 第 2 批 P1-5）
        iso33 = tmp / "iso_g33"
        iso33.mkdir()
        l33, v33 = iso33 / "learning.db", iso33 / "vocab.db"
        env33 = {"LEARN_DB": str(l33), "VOCAB_DB": str(v33), "LEARN_SNAP": str(iso33 / "snapshots/status.md")}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env33)
        c33 = sqlite3.connect(l33)
        c33.execute("INSERT INTO knowledge_points(kp_id, title, subject, status, created_at, updated_at) "
                    "VALUES('kp_abcdef1234_9a0b1c', '碰撞后缀KP', 'math', '未学习', '2026-12-06', '2026-12-06')")
        c33.commit(); c33.close()
        shutil.copy2(v32, v33)
        rc_de33a, _o33a, _e33a = run(py, ["scripts/dashboard_export.py"], tmp, env_extra=env33)
        dj33 = json.loads((iso33 / "dashboard.json").read_text(encoding="utf-8")) if rc_de33a == 0 else {}
        # 插入一个非法非 hex kp_id 让 parse_kps 解析数 < 头部总数：必须大声报错非零退出
        c33 = sqlite3.connect(l33)
        c33.execute("INSERT INTO knowledge_points(kp_id, title, subject, status, created_at, updated_at) "
                    "VALUES('kp_BADID_ZZZ', '坏ID触发核总数', 'math', '未学习', '2026-12-06', '2026-12-06')")
        c33.commit(); c33.close()
        rc_de33b, _o33b, err33b = run(py, ["scripts/dashboard_export.py"], tmp, env_extra=env33)
        gate("G33 仪表盘导出核总数＋碰撞后缀＋0错题/无成绩不崩",
             rc_de33a == 0 and dj33.get("kp", {}).get("total") == 1
             and dj33.get("mistakes") == [] and dj33.get("mock_exam") is None
             and rc_de33b != 0 and "不一致" in err33b,
             f"空值+后缀 rc={rc_de33a} total={dj33.get('kp', {}).get('total')} "
             f"mock={dj33.get('mock_exam')} mistakes={dj33.get('mistakes')}, 总数不符 rc={rc_de33b}")

        # G34 预建 KP 激活重置到期日＋grade/review 10秒同分双写防重（2026-12-06 第 2 批 P1-6 ②③）
        iso34 = tmp / "iso_g34"
        iso34.mkdir()
        l34, v34 = iso34 / "learning.db", iso34 / "vocab.db"
        env34 = {"LEARN_DB": str(l34), "VOCAB_DB": str(v34), "LEARN_SNAP": str(iso34 / "snapshots/status.md")}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env34)
        rc_kp34, out_kp34, _ = run(py, ["scripts/learn.py", "kp", "预建待激活KP", "--subject", "computer"], tmp, env_extra=env34)
        kp34 = out_kp34.strip().splitlines()[-1]
        old_due34 = (date.fromisoformat(shanghai_today()) - timedelta(days=10)).isoformat()
        tom34 = (date.fromisoformat(shanghai_today()) + timedelta(days=1)).isoformat()
        c34 = sqlite3.connect(l34)
        c34.execute("UPDATE reviews SET next_due_at=?, last_reviewed_at=NULL WHERE kp_id=?", (old_due34, kp34))
        c34.commit(); c34.close()
        cl34_dir = tmp / "data/block_checklists"
        cl34_dir.mkdir(parents=True, exist_ok=True)
        (cl34_dir / f"{shanghai_today()}-G34测试清单.md").write_text(
            f"# 块清单 · G34\n日期：{shanghai_today()}\n科目：computer\nKP：预建待激活KP\n\n- [x] 已讲\n",
            encoding="utf-8",
        )
        rc_act34, _oact34, _ = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env34,
                                   inp=json.dumps({"event": "mastery", "kp_id": kp34, "status": "已讲解"}, ensure_ascii=False))
        c34 = sqlite3.connect(l34)
        new_due34 = c34.execute("SELECT next_due_at FROM reviews WHERE kp_id=?", (kp34,)).fetchone()[0]
        c34.close()
        rc_due34, out_due34, _ = run(py, ["scripts/learn.py", "due"], tmp, env_extra=env34)
        # review 同分短窗防重
        rc_r34a, out_r34a, _ = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env34,
                                   inp=json.dumps({"event": "review", "kp_id": kp34, "rating": 3}))
        rc_r34b, out_r34b, _ = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env34,
                                   inp=json.dumps({"event": "review", "kp_id": kp34, "rating": 3}))
        c34 = sqlite3.connect(l34)
        n_re34 = c34.execute("SELECT COUNT(*) FROM review_events WHERE kp_id=?", (kp34,)).fetchone()[0]
        stk34 = c34.execute("SELECT streak_ok FROM reviews WHERE kp_id=?", (kp34,)).fetchone()[0]
        c34.close()
        # vocab grade 同分短窗防重
        shutil.copy2(v32, v34)
        vc34 = sqlite3.connect(v34)
        vc34.execute("DELETE FROM review_log")
        vc34.execute("UPDATE words SET introduced=1, due=? WHERE word='q32w00'", (shanghai_today(),))
        vc34.commit(); vc34.close()
        rc_g34a, out_g34a, _ = run(py, ["scripts/vocab.py", "grade", "q32w00", "4"], tmp, env_extra=env34)
        vc34 = sqlite3.connect(v34)
        due_g34a = vc34.execute("SELECT due FROM words WHERE word='q32w00'").fetchone()[0]
        vc34.close()
        rc_g34b, out_g34b, _ = run(py, ["scripts/vocab.py", "grade", "q32w00", "4"], tmp, env_extra=env34)
        vc34 = sqlite3.connect(v34)
        due_g34b = vc34.execute("SELECT due FROM words WHERE word='q32w00'").fetchone()[0]
        n_vl34 = vc34.execute("SELECT COUNT(*) FROM review_log WHERE word='q32w00'").fetchone()[0]
        vc34.close()
        gate("G34 预建KP激活重置到期＋短窗同分双写防重",
             rc_kp34 == 0 and rc_act34 == 0 and new_due34 == tom34
             and rc_due34 == 0 and "预建待激活KP" not in out_due34
             and rc_r34a == 0 and rc_r34b == 0 and "[跳过]" in out_r34b and n_re34 == 1 and stk34 == 1
             and rc_g34a == 0 and rc_g34b == 0 and "[跳过]" in out_g34b and n_vl34 == 1 and due_g34a == due_g34b,
             f"激活到期={new_due34}(期望{tom34})无假逾期={'预建待激活KP' not in out_due34}, "
             f"review重发跳过={'[跳过]' in out_r34b}/rows={n_re34}/streak={stk34}, "
             f"grade重发跳过={'[跳过]' in out_g34b}/rows={n_vl34}/due不变={due_g34a == due_g34b}")

        # G35 opening_brief 唯一认 cli.md 英文 metric 名＋kp 事件激活带回读（2026-12-06 第 3 批 P1-2）
        iso35 = tmp / "iso_g35"
        iso35.mkdir()
        l35, v35 = iso35 / "learning.db", iso35 / "vocab.db"
        env35 = {"LEARN_DB": str(l35), "VOCAB_DB": str(v35), "LEARN_SNAP": str(iso35 / "snapshots/status.md")}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env35)
        rc_k35a, out_k35a, _ = run(py, ["scripts/learn.py", "kp", "G35激活KP", "--subject", "math"], tmp, env_extra=env35)
        kp35 = out_k35a.strip().splitlines()[-1]
        c35 = sqlite3.connect(l35)
        c35.execute("UPDATE reviews SET next_due_at=?, last_reviewed_at=NULL WHERE kp_id=?", (old_due34, kp35))
        c35.commit(); c35.close()
        (cl34_dir / f"{shanghai_today()}-G35测试清单.md").write_text(
            f"# 块清单 · G35\n日期：{shanghai_today()}\n科目：math\nKP：G35激活KP\n\n- [x] 已讲\n",
            encoding="utf-8",
        )
        # 通过 kp 事件（而非 mastery）把 未学习 激活为 已讲解：须同时重置到期日并回读 2 项
        rc_k35b, out_k35b, _ = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env35,
                                   inp=json.dumps({"event": "kp", "title": "G35激活KP", "status": "已讲解"}, ensure_ascii=False))
        c35 = sqlite3.connect(l35)
        due35 = c35.execute("SELECT next_due_at FROM reviews WHERE kp_id=?", (kp35,)).fetchone()[0]
        c35.close()
        # 写入 cli.md 英文名指标，并放一条旧中文名「计算机定额」验证不再误认中文名
        for _m35, _v35 in [("cold_test_rate", 0.85), ("weekly_en_quota", 1), ("计算机定额", 9)]:
            run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env35,
                inp=json.dumps({"event": "metric", "name": _m35, "value": _v35}, ensure_ascii=False))
        shutil.copy2(v32, v35)
        rc_ob35, out_ob35, _ = run(py, ["scripts/opening_brief.py"], tmp, env_extra=env35)
        gate("G35 指标名唯一认英文＋kp事件激活带回读",
             rc_k35a == 0 and rc_k35b == 0 and "[回读] 2 项" in out_k35b and due35 == tom34
             and rc_ob35 == 0
             and "cold_test_rate = 0.85" in out_ob35
             and "weekly_en_quota = 1.0" in out_ob35
             and "计算机定额 = 9" not in out_ob35
             and "name=weekly_cs_quota" in out_ob35,
             f"kp激活回读2项={'[回读] 2 项' in out_k35b}/due={due35}, "
             f"ob rc={rc_ob35}, 命中英文={'cold_test_rate = 0.85' in out_ob35 and 'weekly_en_quota = 1.0' in out_ob35}, "
             f"不认旧中文={'计算机定额 = 9' not in out_ob35}")

        # G36 全新安装链路：vocab.py build 一次建全 12 列+唯一卡号＋safe_commit.sh 双路径（2026-12-06 第 4 批 P1-3）
        iso36 = tmp / "iso_g36"
        iso36.mkdir()
        v36 = iso36 / "vocab.db"
        env36 = {"VOCAB_DB": str(v36)}
        wl36 = iso36 / "words.txt"
        wl36.write_text("apple\nbanana\ncherry\n", encoding="utf-8")
        ec36 = tmp / "data/dict/ecdict.csv"
        ec36.parent.mkdir(parents=True, exist_ok=True)
        ec36_orig = ec36.read_bytes() if ec36.exists() else None
        ec36.write_text(
            "word,phonetic,definition,translation\n"
            "apple,æpl,fruit,苹果\n"
            "banana,bəˈnɑːnə,fruit,香蕉\n"
            "cherry,ˈtʃeri,fruit,樱桃\n",
            encoding="utf-8",
        )
        rc_b36, _ob36, eb36 = run(py, ["scripts/vocab.py", "build", str(wl36)], tmp, env_extra=env36)
        rc_t36, _ot36, et36 = run(py, ["scripts/vocab.py", "today"], tmp, env_extra=env36)
        rc_s36, _os36, es36 = run(py, ["scripts/vocab.py", "stats"], tmp, env_extra=env36)
        if ec36_orig is not None:
            ec36.write_bytes(ec36_orig)
        else:
            ec36.unlink()
        cols36, uniq36 = set(), False
        if v36.exists():
            vc36 = sqlite3.connect(v36)
            cols36 = {r[1] for r in vc36.execute("PRAGMA table_info(words)").fetchall()}
            rows36 = vc36.execute("SELECT fsrs_card, rev_card FROM words").fetchall()
            vc36.close()
            fids36 = [json.loads(r[0])["card_id"] for r in rows36]
            rids36 = [json.loads(r[1])["card_id"] for r in rows36]
            uniq36 = (len(rows36) == 3 and len(set(fids36)) == 3
                      and len(set(rids36)) == 3 and set(fids36).isdisjoint(set(rids36)))
        sc36_txt = (tmp / "scripts/safe_commit.sh").read_text(encoding="utf-8")
        sc36_dual = ("$ROOT/git-hooks/pre-commit" in sc36_txt
                     and "$ROOT/learn-system/git-hooks/pre-commit" in sc36_txt)
        need_cols36 = {"word", "phonetic", "meaning", "fsrs_card", "introduced", "due",
                       "example", "hook", "rev_card", "rev_introduced", "rev_due", "tier"}
        gate("G36 新建词库12列唯一卡号＋safe_commit双路径",
             rc_b36 == 0 and rc_t36 == 0 and rc_s36 == 0
             and need_cols36.issubset(cols36) and uniq36 and sc36_dual,
             f"build={rc_b36} today={rc_t36} stats={rc_s36}, 12列全={need_cols36.issubset(cols36)}, "
             f"卡号唯一无交叉={uniq36}, safe_commit双路径={sc36_dual}")

        # G37 dashboard_export 去掉过时基线 247 并动态读取 weekly_quota.json（2026-12-06 第 4 批 P2-3）
        wq37_p = tmp / "data/weekly_quota.json"
        wq37_orig = wq37_p.read_bytes()
        wq37_data = json.loads(wq37_orig.decode("utf-8"))
        wq37_data["quotas"][0]["label"] = "G37动态定额项"
        wq37_p.write_text(json.dumps(wq37_data, ensure_ascii=False, indent=2), encoding="utf-8")
        rc_de37, _ode37, _ede37 = run(py, ["scripts/dashboard_export.py"], tmp, env_extra=env32)
        dj37 = json.loads((iso32 / "dashboard.json").read_text(encoding="utf-8")) if rc_de37 == 0 else {}
        wq37_p.write_bytes(wq37_orig)
        tgt37 = dj37.get("target", {})
        no_base37 = ("baseline_total" not in tgt37
                     and all("baseline" not in s for s in tgt37.get("subjects", [])))
        wk37 = dj37.get("weekly", [])
        dyn_wk37 = bool(wk37) and wk37[0].get("name") == "G37动态定额项"
        gate("G37 仪表盘导出无过时基线＋动态读周定额真源",
             rc_de37 == 0 and no_base37 and dyn_wk37,
             f"de rc={rc_de37}, 无247/baseline={no_base37}, 首项动态同步={wk37[0].get('name') if wk37 else None}")

        # G38 只读命令不持写锁（只读库可跑 due/brief/snap/selfcheck）＋JSON 原子写无残留 .tmp（2026-12-06 第 4 批 P2-4）
        iso38 = tmp / "iso_g38"
        iso38.mkdir()
        l38 = iso38 / "learning.db"
        snap38 = iso38 / "snapshots/status.md"
        env38 = {"LEARN_DB": str(l38), "LEARN_SNAP": str(snap38)}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env38)
        run(py, ["scripts/learn.py", "kp", "G38只读KP", "--subject", "math"], tmp, env_extra=env38)
        run(py, ["scripts/learn.py", "snap"], tmp, env_extra=env38)
        os.chmod(l38, 0o444)
        try:
            rc_d38, _od38, _ed38 = run(py, ["scripts/learn.py", "due"], tmp, env_extra=env38)
            rc_b38, _ob38, _eb38 = run(py, ["scripts/learn.py", "brief"], tmp, env_extra=env38)
            rc_sn38, _osn38, _esn38 = run(py, ["scripts/learn.py", "snap"], tmp, env_extra=env38)
            rc_sc38, _osc38, _esc38 = run(py, ["scripts/learn.py", "selfcheck"], tmp, env_extra=env38)
        finally:
            os.chmod(l38, 0o666)
        # 原子写核对：closing_check owe + canary stamp 后无残留 .tmp（先清空 owe.json 防前序用例占满上限2）
        owe38_p = tmp / "data/owe.json"
        owe38_orig = owe38_p.read_bytes() if owe38_p.exists() else None
        owe38_p.write_text("[]", encoding="utf-8")
        st38_p = tmp / "data/canary_stamps.json"
        st38_orig = st38_p.read_bytes() if st38_p.exists() else None
        rc_ow38, _oow38, _eow38 = run(py, ["scripts/closing_check.py", "owe", "g38_chk", "checker_bug", "atom"], tmp)
        rc_cs38, _ocs38, _ecs38 = run(py, ["scripts/canary.py", "stamp", "daily-todo-refresh"], tmp)
        leftover_tmp38 = list((tmp / "data").glob(".*.tmp"))
        if owe38_orig is not None:
            owe38_p.write_bytes(owe38_orig)
        elif owe38_p.exists():
            owe38_p.unlink()
        if st38_orig is not None:
            st38_p.write_bytes(st38_orig)
        elif st38_p.exists():
            st38_p.unlink()
        gate("G38 只读命令不写库＋JSON原子写无临时残留",
             rc_d38 == 0 and rc_b38 == 0 and rc_sn38 == 0 and rc_sc38 == 0
             and rc_ow38 == 0 and rc_cs38 == 0 and not leftover_tmp38,
             f"只读库 due={rc_d38}/brief={rc_b38}/snap={rc_sn38}/selfcheck={rc_sc38}, "
             f"owe={rc_ow38}/stamp={rc_cs38}/残留tmp={len(leftover_tmp38)}")

        # G39 已掌握降级带回读＋canary ping 走 urllib 不走 curl＋consistency_scan 坏预算大声报错（2026-12-06 第 4 批 P3-3）
        iso39 = tmp / "iso_g39"
        iso39.mkdir()
        l39 = iso39 / "learning.db"
        cl39 = iso39 / "block_checklists"
        cl39.mkdir()
        env39 = {"LEARN_DB": str(l39), "LEARN_SNAP": str(iso39 / "snapshots/status.md"),
                 "BLOCK_CHECKLIST_DIR": str(cl39)}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env39)
        rc_k39, out_k39, _ = run(py, ["scripts/learn.py", "kp", "G39降级KP", "--subject", "math"], tmp, env_extra=env39)
        kp39 = out_k39.strip().splitlines()[-1]
        # 2026-12-06 dsh 终审修复批后：直跳已掌握被清单门+回执门拦死，夹具改走正规
        # 路径（拉清单 -> 已讲解 -> 带盲判回执转已掌握），降级行为本身不变。
        (cl39 / "g39.md").write_text(
            f"# 块清单\n日期：{shanghai_today()}\n科目：math\nKP：G39降级KP\n\n- [x] 子项1\n",
            encoding="utf-8")
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env39,
            inp=json.dumps({"event": "mastery", "kp_id": kp39, "status": "已讲解"}, ensure_ascii=False))
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env39,
            inp=json.dumps({"event": "mastery", "kp_id": kp39, "status": "已掌握",
                            "evidence": "独立盲判回执：pass"}, ensure_ascii=False))
        rc_rv39, out_rv39, _ = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env39,
                                   inp=json.dumps({"event": "review", "kp_id": kp39, "rating": 1}))
        c39 = sqlite3.connect(l39)
        st39 = c39.execute("SELECT status FROM knowledge_points WHERE kp_id=?", (kp39,)).fetchone()[0]
        c39.close()
        # canary ping 本地 HTTP 回环测试 + 确认源码无 curl/subprocess
        canary_src39 = (tmp / "scripts/canary.py").read_text(encoding="utf-8")
        no_curl39 = ("subprocess" not in canary_src39 and '"curl"' not in canary_src39)
        ping_test_code = (
            "import http.server, json, subprocess, sys, threading\n"
            "from pathlib import Path\n"
            "hits = []\n"
            "class H(http.server.BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        hits.append(self.path)\n"
            "        self.send_response(200); self.end_headers(); self.wfile.write(b'OK')\n"
            "    def log_message(self, *a): pass\n"
            "srv = http.server.HTTPServer(('127.0.0.1', 0), H)\n"
            "port = srv.server_address[1]\n"
            "t = threading.Thread(target=srv.handle_request, daemon=True); t.start()\n"
            f"cfg = Path(r'{tmp / 'data/canary_config.json'}')\n"
            "orig = cfg.read_bytes() if cfg.exists() else None\n"
            "cfg.write_text(json.dumps({'healthchecks_ping_url': f'http://127.0.0.1:{port}/ping'}), encoding='utf-8')\n"
            f"r = subprocess.run([sys.executable, 'scripts/canary.py', 'ping'], cwd=r'{tmp}', capture_output=True, text=True)\n"
            "t.join(timeout=5); srv.server_close()\n"
            "if orig is not None: cfg.write_bytes(orig)\n"
            "elif cfg.exists(): cfg.unlink()\n"
            "sys.exit(0 if (r.returncode == 0 and hits == ['/ping']) else 1)\n"
        )
        rc_pg39, _opg39, _epg39 = run(py, ["-c", ping_test_code], tmp)
        # consistency_scan 坏 rule_budget.json 必须大声报错不覆写（用隔离 HOME/AGENTS.md 保证无宿主依赖）
        rb39_p = tmp / "data/rule_budget.json"
        rb39_orig = rb39_p.read_bytes() if rb39_p.exists() else None
        bad_rb39 = '{"broken": '
        rb39_p.write_text(bad_rb39, encoding="utf-8")
        (iso39 / "AGENTS.md").write_text("- rule1\n- rule2\n", encoding="utf-8")
        rc_rb39, _orb39, erb39 = run(
            py, ["-c",
                 f"import sys; from pathlib import Path; sys.path.insert(0, 'scripts'); "
                 f"import consistency_scan as cs; cs.HOME = Path(r'{iso39}'); cs.check_rule_budget()"],
            tmp,
        )
        rb39_preserved = rb39_p.read_text(encoding="utf-8") == bad_rb39
        if rb39_orig is not None:
            rb39_p.write_bytes(rb39_orig)
        elif rb39_p.exists():
            rb39_p.unlink()
        gate("G39 降级带回读＋canary无curl发心跳＋坏预算大声报错",
             rc_k39 == 0 and rc_rv39 == 0 and "[回读] 3 项" in out_rv39 and st39 == "需复习"
             and no_curl39 and rc_pg39 == 0
             and rc_rb39 != 0 and "损坏" in erb39 and rb39_preserved,
             f"降级回读3项={'[回读] 3 项' in out_rv39}/st={st39}, 无curl={no_curl39}/ping={rc_pg39}, "
             f"坏预算rc={rc_rb39}/保留原文件={rb39_preserved}")

        # ================= 核心批回归用例 G40–G46 =================
        # G40 无 verdict 被拒＋带 verdict 落库回读（核心批 1）
        iso40 = tmp / "iso_g40"
        iso40.mkdir()
        l40, v40 = iso40 / "learning.db", iso40 / "vocab.db"
        cl40 = iso40 / "block_checklists"
        cl40.mkdir()
        env40 = {"LEARN_DB": str(l40), "VOCAB_DB": str(v40),
                 "LEARN_SNAP": str(iso40 / "snapshots/status.md"),
                 "BLOCK_CHECKLIST_DIR": str(cl40)}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env40)
        rc_k40, out_k40, _ = run(py, ["scripts/learn.py", "kp", "G40判定KP", "--subject", "math"], tmp, env_extra=env40)
        kp40 = out_k40.strip().splitlines()[-1]
        (cl40 / f"{shanghai_today()}-G40.md").write_text(
            f"# 块清单 · G40\n日期：{shanghai_today()}\n科目：math\nKP：G40判定KP\n\n- [x] 子项1\n",
            encoding="utf-8")
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
            inp=json.dumps({"event": "mastery", "kp_id": kp40, "status": "已讲解"}, ensure_ascii=False))
        rc_a40_no, _o40n, e40n = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                     inp=json.dumps({"event": "attempt", "kp_id": kp40, "question": "Q1", "result": "right"}))
        rc_a40_ok, o40k, _e40k = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                     inp=json.dumps({"event": "attempt", "kp_id": kp40, "question": "Q1",
                                                     "result": "right", "verdict": "正确，步骤完整"}, ensure_ascii=False))
        c40 = sqlite3.connect(l40)
        vtxt40 = c40.execute("SELECT verdict FROM attempts WHERE kp_id=?", (kp40,)).fetchone()
        c40.close()
        gate("G40 无verdict被拒＋带verdict回读过关",
             rc_k40 == 0 and rc_a40_no != 0 and "verdict" in e40n
             and rc_a40_ok == 0 and "[回读]" in o40k
             and vtxt40 is not None and vtxt40[0] == "正确，步骤完整",
             f"无verdict rc={rc_a40_no}, 带verdict rc={rc_a40_ok}/db={vtxt40[0] if vtxt40 else None}")

        # G41 无块清单跃迁被拒＋未学习KP禁止attempt＋补清单后放行（核心批 2）
        rc_k41, out_k41, _ = run(py, ["scripts/learn.py", "kp", "G41无清单KP", "--subject", "computer"], tmp, env_extra=env40)
        kp41 = out_k41.strip().splitlines()[-1]
        rc_m41_deny, _om41d, em41d = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                         inp=json.dumps({"event": "mastery", "kp_id": kp41, "status": "已讲解"}, ensure_ascii=False))
        rc_kp41_deny, _ok41d, ek41d = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                          inp=json.dumps({"event": "kp", "title": "G41无清单KP", "status": "已讲解"}, ensure_ascii=False))
        rc_att41_deny, _oa41d, ea41d = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                           inp=json.dumps({"event": "attempt", "kp_id": kp41, "question": "Q",
                                                           "result": "right", "verdict": "对"}, ensure_ascii=False))
        (cl40 / f"{shanghai_today()}-G41.md").write_text(
            f"# 块清单 · G41\n日期：{shanghai_today()}\n科目：computer\nKP：G41无清单KP\n\n- [x] 子项1\n",
            encoding="utf-8")
        rc_m41_ok, _om41k, _ = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                   inp=json.dumps({"event": "mastery", "kp_id": kp41, "status": "已讲解"}, ensure_ascii=False))
        rc_att41_ok, _oa41k, _ = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                     inp=json.dumps({"event": "attempt", "kp_id": kp41, "question": "Q",
                                                     "result": "right", "verdict": "对"}, ensure_ascii=False))
        gate("G41 无清单跃迁被拒＋未学习禁attempt＋补单放行",
             rc_k41 == 0 and rc_m41_deny != 0 and "块清单" in em41d
             and rc_kp41_deny != 0 and "块清单" in ek41d
             and rc_att41_deny != 0 and "未学习" in ea41d
             and rc_m41_ok == 0 and rc_att41_ok == 0,
             f"mastery拒={rc_m41_deny}/kp拒={rc_kp41_deny}/未学att拒={rc_att41_deny}, 补单后={rc_m41_ok}/{rc_att41_ok}")

        # G42 留门放行全程留痕＋卡点关闭须review_events流水（核心批 2+5）
        rc_k42, out_k42, _ = run(py, ["scripts/learn.py", "kp", "G42留痕KP", "--subject", "english"], tmp, env_extra=env40)
        kp42 = out_k42.strip().splitlines()[-1]
        rc_ovr42, out_ovr42, _ = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                     inp=json.dumps({"event": "mastery", "kp_id": kp42, "status": "已讲解",
                                                     "override_reason": "Ben亲自口头放行"}, ensure_ascii=False))
        # 卡点无 review_events 直接 closed 被拒；补 review 通过后正常 closed
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
            inp=json.dumps({"event": "stuck", "id": "stk_g42", "kp_id": kp42, "subject": "english",
                            "title": "G42卡点"}, ensure_ascii=False))
        rc_st42_deny, _os42d, es42d = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                          inp=json.dumps({"event": "stuck-update", "id": "stk_g42", "status": "closed"}))
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
            inp=json.dumps({"event": "review", "kp_id": kp42, "rating": 3}))
        rc_st42_ok, _os42k, _ = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env40,
                                    inp=json.dumps({"event": "stuck-update", "id": "stk_g42", "status": "closed"}))
        ovr_file42 = iso40 / "gate_overrides.jsonl"
        ovr_recs42 = [json.loads(ln) for ln in ovr_file42.read_text(encoding="utf-8").splitlines() if ln.strip()] if ovr_file42.exists() else []
        gate("G42 留门放行全程留痕＋卡点销账须复验流水",
             rc_k42 == 0 and rc_ovr42 == 0 and "[留痕]" in out_ovr42
             and len(ovr_recs42) == 1 and ovr_recs42[0].get("gate") == "checklist_activate"
             and ovr_recs42[0].get("reason") == "Ben亲自口头放行"
             and rc_st42_deny != 0 and "review_events" in es42d and rc_st42_ok == 0,
             f"留门放行rc={rc_ovr42}/留痕条数={len(ovr_recs42)}, 卡点无复验拒={rc_st42_deny}/复验后闭={rc_st42_ok}")

        # G43 活动日零落账判红＋rest标记绿灯＋疑似重复降级警告不阻塞（核心批 3）
        iso43 = tmp / "iso_g43"
        iso43.mkdir()
        l43, v43 = iso43 / "learning.db", iso43 / "vocab.db"
        cl43 = iso43 / "block_checklists"
        cl43.mkdir()
        env43 = {"LEARN_DB": str(l43), "VOCAB_DB": str(v43),
                 "LEARN_SNAP": str(iso43 / "snapshots/status.md"),
                 "BLOCK_CHECKLIST_DIR": str(cl43), **env20}
        # 同步 G20 夹具到当前恢复后的 weekly_quota.json，保证无宿主路径依赖的纯绿对账
        run(py, ["scripts/quota_sync.py"], tmp, env_extra=env20)
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env43)
        run(py, ["scripts/learn.py", "kp", "G43KP", "--subject", "math"], tmp, env_extra=env43)
        shutil.copy2(v32, v43)
        vc43 = sqlite3.connect(v43)
        vc43.execute("DELETE FROM review_log")
        vc43.commit(); vc43.close()
        day43 = "2026-12-01"
        owe43_p = tmp / "data/owe.json"
        owe43_orig = owe43_p.read_bytes() if owe43_p.exists() else None
        owe43_p.write_text("[]", encoding="utf-8")
        rest43_p = tmp / "data/rest_days.json"
        rest43_orig = rest43_p.read_bytes() if rest43_p.exists() else None
        if rest43_p.exists():
            rest43_p.unlink()
        rc_z43_red, out_z43_red, _ = run(py, ["scripts/closing_check.py", day43], tmp, env_extra=env43)
        rc_r43_mark, _or43, _ = run(py, ["scripts/closing_check.py", "rest", day43, "周日休整"], tmp, env_extra=env43)
        rc_z43_grn, out_z43_grn, _ = run(py, ["scripts/closing_check.py", day43], tmp, env_extra=env43)
        # 疑似重复降级警告：同日写两条完全相同的 metric，对账打印 [警告] suspected_duplicate 但 rc==0
        t43_dup = shanghai_today()
        for _ in range(2):
            run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env43,
                inp=json.dumps({"event": "metric", "name": "cold_test_rate", "value": 0.9}))
        rc_d43, out_d43, _ = run(py, ["scripts/closing_check.py", t43_dup], tmp, env_extra=env43)
        if rest43_orig is not None:
            rest43_p.write_bytes(rest43_orig)
        elif rest43_p.exists():
            rest43_p.unlink()
        if owe43_orig is not None:
            owe43_p.write_bytes(owe43_orig)
        gate("G43 活动日零落账判红＋rest绿灯＋疑似重复只警告不阻塞",
             rc_z43_red == 1 and "activity_zero_log" in out_z43_red
             and rc_r43_mark == 0 and rc_z43_grn == 0 and "[休息日]" in out_z43_grn
             and rc_d43 == 0 and "[警告] suspected_duplicate" in out_d43,
             f"零落账红={rc_z43_red}/检出={'activity_zero_log' in out_z43_red}, "
             f"rest后绿={rc_z43_grn}, 疑似重复不阻塞rc={rc_d43}")

        # G44 B9 顺延逾期提醒＋连续顺延三次触发三选一（核心批新增 2）
        cl44 = iso43 / "cl44"
        cl44.mkdir()
        f44 = cl44 / f"{shanghai_today()}-G44块.md"
        f44.write_text(
            f"# 块清单 · G44块\n日期：{shanghai_today()}\n科目：math\nKP：G43KP\n\n- [ ] 未勾子项\n",
            encoding="utf-8")
        past44 = (date.fromisoformat(shanghai_today()) - timedelta(days=1)).isoformat()
        rc_df1, _od1, _ = run(py, ["scripts/block_checklist.py", "defer", str(f44), past44], tmp)
        # 逾期顺延在 opening_brief 与 closing_check 均被检出
        env44 = dict(env43, BLOCK_CHECKLIST_DIR=str(cl44))
        rc_ob44, out_ob44, _ = run(py, ["scripts/opening_brief.py"], tmp, env_extra=env44)
        rc_cc44a, out_cc44a, _ = run(py, ["scripts/closing_check.py", shanghai_today()], tmp, env_extra=env44)
        rc_df2, _od2, _ = run(py, ["scripts/block_checklist.py", "defer", str(f44), shanghai_today()], tmp)
        rc_df3_deny, _od3d, ed3d = run(py, ["scripts/block_checklist.py", "defer", str(f44), shanghai_today()], tmp)
        rc_df3_ok, out_df3k, _ = run(py, ["scripts/block_checklist.py", "defer", str(f44), shanghai_today(), "--choice", "split"], tmp)
        gate("G44 B9顺延逾期并入下场＋顺延三次触发三选一",
             rc_df1 == 0 and rc_ob44 == 0 and "块清单顺延到期" in out_ob44
             and "block_checklist_defer_overdue" in out_cc44a
             and rc_df2 == 0 and rc_df3_deny != 0 and "三选一" in ed3d
             and rc_df3_ok == 0 and "split" in out_df3k,
             f"1次={rc_df1}/逾期ob={'块清单顺延到期' in out_ob44}/cc={'block_checklist_defer_overdue' in out_cc44a}, "
             f"2次={rc_df2}, 3次无裁定拒={rc_df3_deny}, 3次带split={rc_df3_ok}")

        # G45 owe --day + ben_deferred 豁免上限 + 子步指纹粒度 + 系统核验自动销账（核心批 4 + 裁定 1 + 新增 1）
        owe45_orig = owe43_p.read_bytes() if owe43_p.exists() else None
        owe43_p.write_text("[]", encoding="utf-8")
        t45 = shanghai_today()
        # 先占满 2 条常规 owe
        rc_o45_1, _, _ = run(py, ["scripts/closing_check.py", "owe", "session_no_metric", "checker_bug", "o1", "--day", t45], tmp, env_extra=env43)
        rc_o45_2, _, _ = run(py, ["scripts/closing_check.py", "owe", "recheck_overdue", "checker_bug", "o2", "--day", t45], tmp, env_extra=env43)
        # 第 3 条常规 owe 被拒，但 ben_deferred 豁免上限放行
        rc_o45_3deny, _, _ = run(py, ["scripts/closing_check.py", "owe", "verdict_gap", "checker_bug", "o3", "--day", t45, "--substep", "att_x1"], tmp, env_extra=env43)
        rc_o45_ben, out_o45_ben, _ = run(py, ["scripts/closing_check.py", "owe", "verdict_gap", "ben_deferred", "今天先学账记着", "--day", t45, "--substep", "att_x1"], tmp, env_extra=env43)
        # 在 iso43 造一条缺 verdict 的 attempt att_x1，验证子步指纹匹配放行；再追加 att_x2，旧子步不盖新子步
        c45 = sqlite3.connect(l43)
        c45.execute("INSERT INTO attempts(event_id, kp_id, question, answer, result, hint_level, method, method_ok, verdict, created_at) "
                    "VALUES('att_x1', NULL, 'q1', 'a', 'right', 0, '', NULL, '', ?)", (t45 + " 12:00:00",))
        # 记录周（2026-12-07 起）当日有 attempt 必须有五格计时，否则对账多出
        # grid_timing_gap 缺项、退出码变 1，与本门要验的 owe 放行无关（2026-12-07 补夹具）
        for g45 in ("grid1", "grid2", "grid3", "grid4", "grid5"):
            c45.execute("INSERT INTO grid_timings(event_id, day, grid, minutes, created_at) "
                        "VALUES(?, ?, ?, 10, ?)", (f"gt45_{g45}", t45, g45, t45 + " 12:00:00"))
        c45.commit(); c45.close()
        rc_cc45_1, out_cc45_1, _ = run(py, ["scripts/closing_check.py", t45], tmp, env_extra=env43)
        # session_no_metric 与 recheck_overdue 在 iso43 本就不存在，跑完对账必须自动销账释放！
        owes_after45 = json.loads(owe43_p.read_text(encoding="utf-8"))
        auto_rel45 = ("[owe 自动销账]" in out_cc45_1 and len(owes_after45) == 1 and owes_after45[0]["check"] == "verdict_gap")
        # 追加 att_x2 缺 verdict，旧 substep='att_x1' 不许静默盖过 att_x1|att_x2
        c45 = sqlite3.connect(l43)
        c45.execute("INSERT INTO attempts(event_id, kp_id, question, answer, result, hint_level, method, method_ok, verdict, created_at) "
                    "VALUES('att_x2', NULL, 'q2', 'a', 'right', 0, '', NULL, '', ?)", (t45 + " 12:01:00",))
        c45.commit(); c45.close()
        rc_cc45_2, out_cc45_2, _ = run(py, ["scripts/closing_check.py", t45], tmp, env_extra=env43)
        if owe45_orig is not None:
            owe43_p.write_bytes(owe45_orig)
        gate("G45 ben_deferred豁免上限＋owe子步粒度＋系统核验自动销账",
             rc_o45_1 == 0 and rc_o45_2 == 0 and rc_o45_3deny != 0
             and rc_o45_ben == 0 and "豁免上限" in out_o45_ben
             and rc_cc45_1 == 0 and auto_rel45
             and rc_cc45_2 == 1 and "[缺项] verdict_gap" in out_cc45_2,
             f"常规第3拒={rc_o45_3deny}, ben_deferred放行={rc_o45_ben}, 自动销账={auto_rel45}, "
             f"匹配放行={rc_cc45_1}, 新子步不被旧owe盖过={rc_cc45_2}")

        # G46 verify_dashboard 扩展核对 vocab/stuck/weekly/target（核心批 5）
        vd_local = iso32 / "dashboard.json"
        vd_live = iso43 / "live_dash.json"
        vd_data = json.loads(vd_local.read_text(encoding="utf-8"))
        vd_live.write_text(json.dumps({"snapshot": vd_data}, ensure_ascii=False), encoding="utf-8")
        env46 = {"DASHBOARD_LOCAL": str(vd_local)}
        rc_vd_ok, _ovd, _ = run(py, ["scripts/verify_dashboard.py", str(vd_live)], tmp, env_extra=env46)
        vd_bad = json.loads(json.dumps(vd_data))
        vd_bad["vocab"]["total"] = -999
        vd_live.write_text(json.dumps({"snapshot": vd_bad}, ensure_ascii=False), encoding="utf-8")
        rc_vd_bad, _ovdb, evdb = run(py, ["scripts/verify_dashboard.py", str(vd_live)], tmp, env_extra=env46)
        gate("G46 verify_dashboard扩展核对vocab/stuck/weekly/target",
             rc_vd_ok == 0 and rc_vd_bad == 1 and "vocab" in evdb,
             f"全齐rc={rc_vd_ok}, 篡改vocab拒rc={rc_vd_bad}")

        # G47 dashboard core 段超 6000 不拦同步（2026-12-06 20:28 事故：
        # core 涨到 6030 字节，旧 6000 上限把整轮同步拦停；空间只认一个 core 段，
        # 修法是把上限提到 8000，距约 22KB 的单推截断实测点仍有 2.7 倍余量）。
        # 造一个 core 约 7500 字节的合成快照：必须切段成功且每段都不超上限。
        # dashboard_parts.py 按脚本自身位置取 data/dashboard.json，故合成快照
        # 直接写进临时副本的 data/ 目录（不碰活机导出文件）。
        (tmp / "data").mkdir(exist_ok=True)
        fake47 = {
            "generated_at": "2026-12-06 20:28",
            "target": {"total": 320},
            "calendar": [{"name": "X", "date": "2027-01-13", "note": "垫" * 900, "days_left": 38}],
            "syllabus_2027": {"title": "大纲", "summary": "垫" * 700, "items": []},
            "weekly": [{"name": "周定额", "detail": "垫" * 500}],
            "vocab": {"total": 1892}, "stuck": [], "mistakes": [], "today_tasks": [],
            "governance": {}, "mock_exam": {},
            "kp": {"total": 2, "status_counts": {"已讲解": 1, "未学习": 1},
                   "by_subject": {"math": [{"kp_id": "k1", "title": "极限"}]}},
        }
        (tmp / "data" / "dashboard.json").write_text(
            json.dumps(fake47, ensure_ascii=False), encoding="utf-8")
        rc_p47, _op47, _ep47 = run(py, ["scripts/dashboard_parts.py"], tmp)
        man47 = json.loads((tmp / "data" / "dashboard_parts" / "manifest.json").read_text(encoding="utf-8")) \
            if (tmp / "data" / "dashboard_parts" / "manifest.json").exists() else {"parts": []}
        max47 = max((p["bytes"] for p in man47["parts"]), default=0)
        core47 = next((p["bytes"] for p in man47["parts"] if p["part"] == "core"), 0)
        gate("G47 core段7500字节切段成功且每段不超8000",
             rc_p47 == 0 and 6000 < core47 <= 8000 and max47 <= 8000,
             f"rc={rc_p47}, core={core47}, 最大段={max47}")

        # G48 全新库 init 后 selfcheck 必须通过（2026-12-06 dsh 审阅 P1-1 实证：
        # SCHEMA 的 reviews 缺 fsrs_card 列、靠 connect() 迁移兜底，新库在第一次
        # 写入前 selfcheck 直查该列报「FSRS 引擎不可用: no such column: fsrs_card」，
        # 报错还甩锅 FSRS。修法：SCHEMA 建表直接带 fsrs_card 列，迁移只兜存量库。）
        iso48 = tmp / "iso_g48"
        iso48.mkdir()
        env48 = {"LEARN_DB": str(iso48 / "learning.db"),
                 "LEARN_SNAP": str(iso48 / "snapshots" / "status.md")}
        rc_i48, _oi48, _ei48 = run(py, ["scripts/learn.py", "init"], tmp, env_extra=env48)
        rc_s48, _os48, _es48 = run(py, ["scripts/learn.py", "snap"], tmp, env_extra=env48)
        rc_c48, _oc48, e_c48 = run(py, ["scripts/learn.py", "selfcheck"], tmp, env_extra=env48)
        gate("G48 全新库init后selfcheck通过（reviews带fsrs_card列）",
             rc_i48 == 0 and rc_s48 == 0 and rc_c48 == 0,
             f"init rc={rc_i48}, snap rc={rc_s48}, selfcheck rc={rc_c48}")

        # ================= dsh 终审修复批 G49–G58（2026-12-06 晚） =================
        iso49 = tmp / "iso_g49"
        iso49.mkdir()
        l49 = iso49 / "learning.db"
        cl49 = iso49 / "block_checklists"
        cl49.mkdir()
        env49 = {"LEARN_DB": str(l49),
                 "LEARN_SNAP": str(iso49 / "snapshots/status.md"),
                 "BLOCK_CHECKLIST_DIR": str(cl49)}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env49)
        T49 = shanghai_today()

        def _log49(ev, env=env49):
            return run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env,
                       inp=json.dumps(ev, ensure_ascii=False))

        def _kp49(title, subject="math"):
            rc, out, _ = run(py, ["scripts/learn.py", "kp", title, "--subject", subject],
                             tmp, env_extra=env49)
            return rc, out.strip().splitlines()[-1] if rc == 0 else None

        def _cl49(fname, kp_titles, items=("- [x] 子项1",)):
            (cl49 / fname).write_text(
                f"# 块清单\n日期：{T49}\n科目：math\nKP：{'|'.join(kp_titles)}\n\n"
                + "\n".join(items) + "\n", encoding="utf-8")

        def _db49(sql, args=()):
            c = sqlite3.connect(l49)
            r = c.execute(sql, args).fetchone()
            c.close()
            return r

        # G49 mastery 不带 evidence 不许清空已有盲判回执（dsh 终审 P0-2）
        _cl49("g49.md", ["G49回执KP"])
        _, kp49 = _kp49("G49回执KP")
        _log49({"event": "mastery", "kp_id": kp49, "status": "已讲解"})
        _log49({"event": "mastery", "kp_id": kp49, "status": "练习中",
                "evidence": "独立盲判回执：pass"})
        rc_m49, _o49, _e49 = _log49({"event": "mastery", "kp_id": kp49, "status": "已讲解"})
        row49 = _db49("SELECT status, evidence FROM knowledge_points WHERE kp_id=?", (kp49,))
        gate("G49 mastery无回执不清空已有evidence",
             rc_m49 == 0 and row49 is not None and row49[0] == "已讲解"
             and row49[1] == "独立盲判回执：pass",
             f"rc={rc_m49}, status={row49[0] if row49 else None}, evidence={row49[1] if row49 else None!r}")

        # G50 状态机补边：未学习->练习中同样要清单门；已掌握要 evidence 门（P1-2）
        _, kp50a = _kp49("G50绕门KP", "computer")
        rc_m50a, _o50a, _e50a = _log49({"event": "mastery", "kp_id": kp50a, "status": "练习中"})
        rc_k50a, _o50b, _e50b = _log49({"event": "kp", "title": "G50绕门KP", "status": "练习中"})
        _cl49("g50.md", ["G50回执门KP"])
        _, kp50b = _kp49("G50回执门KP")
        _log49({"event": "mastery", "kp_id": kp50b, "status": "已讲解"})
        rc_m50b, _o50c, _e50c = _log49({"event": "mastery", "kp_id": kp50b, "status": "已掌握"})
        rc_m50c, _o50d, _e50d = _log49({"event": "mastery", "kp_id": kp50b, "status": "已掌握",
                                        "evidence": "独立盲判回执：pass"})
        gate("G50 未学习->练习中要清单门＋已掌握要evidence门",
             rc_m50a != 0 and rc_k50a != 0 and rc_m50b != 0 and rc_m50c == 0,
             f"绕门mastery rc={rc_m50a}, 绕门kp rc={rc_k50a}, 无回执已掌握 rc={rc_m50b}, 带回执 rc={rc_m50c}")

        # G51 空清单不算覆盖、verify 判未过（P1-1）
        (cl49 / "g51.md").write_text(
            f"# 块清单 · 空\n日期：{T49}\n科目：math\nKP：G51空单KP\n来源：无真题台账行\n",
            encoding="utf-8")
        rc_v51, _ov51, _ev51 = run(py, ["scripts/block_checklist.py", "verify",
                                        str(cl49 / "g51.md")], tmp, env_extra=env49)
        _, kp51 = _kp49("G51空单KP")
        rc_m51a, _o51a, _e51a = _log49({"event": "mastery", "kp_id": kp51, "status": "已讲解"})
        _cl49("g51.md", ["G51空单KP"])
        rc_m51b, _o51b, _e51b = _log49({"event": "mastery", "kp_id": kp51, "status": "已讲解"})
        gate("G51 空清单verify未过＋不算覆盖、补条目后放行",
             rc_v51 != 0 and rc_m51a != 0 and rc_m51b == 0,
             f"verify rc={rc_v51}, 空单跃迁 rc={rc_m51a}, 补条目后 rc={rc_m51b}")

        # G52 无 KP 卡点 closed 必须走留门（P1-3）
        _log49({"event": "stuck", "title": "G52无KP卡点", "subject": "math"})
        sid52 = _db49("SELECT id FROM stuck_points WHERE title='G52无KP卡点'")[0]
        rc_s52a, _o52a, _e52a = _log49({"event": "stuck-update", "id": sid52, "status": "closed"})
        rc_s52b, _o52b, _e52b = _log49({"event": "stuck-update", "id": sid52, "status": "closed",
                                        "override_reason": "Ben 当面复验通过（回归门造景）"})
        st52 = _db49("SELECT status FROM stuck_points WHERE id=?", (sid52,))
        gate("G52 无KP卡点closed无放行被拒＋留痕放行通过",
             rc_s52a != 0 and rc_s52b == 0 and st52 is not None and st52[0] == "closed",
             f"无放行 rc={rc_s52a}, 留痕 rc={rc_s52b}, status={st52[0] if st52 else None}")

        # G53 归档 KP 冻结拒收 attempt/review（P1-4）
        _cl49("g53.md", ["G53归档KP"])
        _, kp53 = _kp49("G53归档KP")
        _log49({"event": "mastery", "kp_id": kp53, "status": "已讲解"})
        rc_ar53, _o53a, _e53a = run(py, ["scripts/learn.py", "archive", kp53], tmp, env_extra=env49)
        rc_a53, _o53b, _e53b = _log49({"event": "attempt", "kp_id": kp53, "question": "Q",
                                       "result": "right", "verdict": "对"})
        rc_r53, _o53c, _e53c = _log49({"event": "review", "kp_id": kp53, "rating": 3})
        gate("G53 归档后attempt/review被冻结拒绝",
             rc_ar53 == 0 and rc_a53 != 0 and rc_r53 != 0,
             f"archive rc={rc_ar53}, attempt rc={rc_a53}, review rc={rc_r53}")

        # G54 输入校验：hint_level 越界、NaN 指标、非对象 JSON（P1-5/P2-1/P2-2）
        rc_h54a, _o54a, _e54a = _log49({"event": "attempt", "kp_id": kp49, "question": "Q",
                                        "result": "right", "verdict": "对", "hint_level": -1})
        rc_h54b, _o54b, _e54b = _log49({"event": "attempt", "kp_id": kp49, "question": "Q",
                                        "result": "right", "verdict": "对", "hint_level": 4})
        rc_n54, _o54c, e54c = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env49,
                                  inp='{"event":"metric","name":"G54nan","value":NaN}')
        nan54 = _db49("SELECT COUNT(*) FROM metrics WHERE name='G54nan'")
        rc_j54, _o54d, e54d = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env49,
                                  inp='[1,2]')
        gate("G54 hint越界被拒＋NaN不落账＋非对象JSON干净失败",
             rc_h54a != 0 and rc_h54b != 0 and rc_n54 != 0
             and nan54 is not None and nan54[0] == 0
             and rc_j54 != 0 and "[失败]" in e54d and "Traceback" not in e54d,
             f"hint-1 rc={rc_h54a}, hint4 rc={rc_h54b}, NaN rc={rc_n54}/落账={nan54[0] if nan54 else '?'}, "
             f"非对象 rc={rc_j54}/干净失败={'[失败]' in e54d and 'Traceback' not in e54d}")

        # G55 metric 补账 day＋grid_timing/metric 未来日期被拒（P2-3＋附注）
        rc_d55a, _o55a, _e55a = _log49({"event": "metric", "name": "G55补账", "value": 1,
                                        "day": "2026-12-01"})
        d55 = _db49("SELECT day FROM metrics WHERE name='G55补账'")
        rc_d55b, _o55b, _e55b = _log49({"event": "metric", "name": "G55未来", "value": 1,
                                        "day": "2099-01-01"})
        rc_d55c, _o55c, _e55c = _log49({"event": "grid_timing", "grid": "grid1",
                                        "minutes": 10, "day": "2099-01-01"})
        gate("G55 metric支持补账day＋未来日期被拒",
             rc_d55a == 0 and d55 is not None and d55[0] == "2026-12-01"
             and rc_d55b != 0 and rc_d55c != 0,
             f"补账 rc={rc_d55a}/day={d55[0] if d55 else None}, metric未来 rc={rc_d55b}, grid未来 rc={rc_d55c}")

        # G56 标题字符门＋kp-rename 改名（P0-3）
        rc_t56a, _o56a, _e56a = _log49({"event": "kp", "title": "坏\n标题", "subject": "math"})
        rc_t56b, _o56b, _e56b = _log49({"event": "kp", "title": "带|竖线", "subject": "math"})
        rc_t56c, _o56c, _e56c = _log49({"event": "kp", "title": "伪装（kp_deadbeef）尾",
                                        "subject": "math"})
        _, kp56 = _kp49("G56旧名点")
        rc_r56a, _o56d, _e56d = _log49({"event": "kp-rename", "kp_id": kp56, "title": "G56新名点"})
        t56 = _db49("SELECT title FROM knowledge_points WHERE kp_id=?", (kp56,))
        rc_r56b, _o56e, _e56e = _log49({"event": "kp-rename", "kp_id": kp56,
                                        "title": "G49回执KP"})
        gate("G56 坏标题被拒＋改名成功＋改名撞车被拒",
             rc_t56a != 0 and rc_t56b != 0 and rc_t56c != 0
             and rc_r56a == 0 and t56 is not None and t56[0] == "G56新名点"
             and rc_r56b != 0,
             f"换行 rc={rc_t56a}, 竖线 rc={rc_t56b}, 伪造id rc={rc_t56c}, "
             f"改名 rc={rc_r56a}/title={t56[0] if t56 else None}, 撞车 rc={rc_r56b}")

        # G57 tiers.csv 改层经 build 生效（P2-4）：预置错层、build 后被真源纠正且学习状态保留
        import csv as _csv57
        with open(tmp / "data" / "tiers.csv", encoding="utf-8") as f57:
            rows57 = [r for r in _csv57.reader(f57) if len(r) >= 2 and r[1].isdigit()]
        w57, tier57 = rows57[0][0], int(rows57[0][1])
        v57 = iso49 / "vocab57.db"
        env57 = {"VOCAB_DB": str(v57)}
        s57 = ("import sqlite3, json\n"
               "from fsrs import Card\n"
               f"con = sqlite3.connect(r'{v57}')\n"
               "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
               "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
               "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 4)')\n"
               "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, "
               "word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, "
               "review_duration INTEGER)')\n"
               "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))')\n"
               f"con.execute('INSERT INTO words VALUES (?,?,?,?,1,NULL,NULL,NULL,?,0,NULL,999)', "
               f"('{w57}', '', '义', json.dumps(Card().to_json()), json.dumps(Card().to_json())))\n"
               "con.commit(); con.close()\n")
        run(py, ["-c", s57], tmp)
        # build 正路需要 ECDICT 词典：副本默认不带 data/dict，夹具把活机词典链进来（只读）
        dict57 = tmp / "data" / "dict"
        dict57.mkdir(exist_ok=True)
        src57 = BASE / "data" / "dict" / "ecdict.csv"
        if src57.exists() and not (dict57 / "ecdict.csv").exists():
            (dict57 / "ecdict.csv").symlink_to(src57)
        wl57 = iso49 / "wl57.txt"
        wl57.write_text(w57 + "\n", encoding="utf-8")
        rc_b57, _o57, _e57 = run(py, ["scripts/vocab.py", "build", str(wl57)], tmp, env_extra=env57)
        c57 = sqlite3.connect(v57)
        row57 = c57.execute("SELECT tier, introduced FROM words WHERE word=?", (w57,)).fetchone()
        c57.close()
        gate("G57 build后tier被tiers.csv纠正且introduced保留",
             rc_b57 == 0 and row57 is not None and row57[0] == tier57 and row57[1] == 1,
             f"build rc={rc_b57}, tier={row57[0] if row57 else None}(应={tier57}), "
             f"introduced={row57[1] if row57 else None}")

        # G58 stats 到期口径与 today 对齐：当日新引入词不算到期（P2-5）
        v58 = iso49 / "vocab58.db"
        env58 = {"VOCAB_DB": str(v58)}
        s58 = ("import sqlite3, json\n"
               "from fsrs import Card\n"
               f"con = sqlite3.connect(r'{v58}')\n"
               "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
               "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
               "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 1)')\n"
               "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, "
               "word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, "
               "review_duration INTEGER)')\n"
               "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))')\n"
               f"cj = json.dumps(Card().to_json())\n"
               f"con.execute('INSERT INTO words VALUES (?,?,?,?,1,?,NULL,NULL,?,0,NULL,1)', "
               f"('g58newword', '', '义', cj, '{T49}', cj))\n"
               f"con.execute('INSERT INTO words VALUES (?,?,?,?,1,?,NULL,NULL,?,0,NULL,1)', "
               f"('g58oldword', '', '义', cj, '{T49}', cj))\n"
               f"con.execute('INSERT INTO words VALUES (?,?,?,?,0,NULL,NULL,NULL,?,1,?,1)', "
               f"('g58revword', '', '义', cj, cj, '{T49}'))\n"
               f"con.execute('INSERT INTO today_picks VALUES (?,?,?)', ('{T49}', 'g58newword', 'new'))\n"
               f"con.execute('INSERT INTO today_picks VALUES (?,?,?)', ('{T49}', 'g58revword', 'rev_new'))\n"
               "con.commit(); con.close()\n")
        run(py, ["-c", s58], tmp)
        rc_s58, out58, _e58 = run(py, ["scripts/vocab.py", "stats"], tmp, env_extra=env58)
        m58 = re.search(r"正向 (\d+)、反向 (\d+)", out58)
        gate("G58 stats到期排除当日新引入（正向1/反向0）",
             rc_s58 == 0 and m58 is not None and m58.group(1) == "1" and m58.group(2) == "0",
             f"stats rc={rc_s58}, 正向/反向={m58.groups() if m58 else None}")

        # G59 重装路径演练（dsh 终审第四节）：全新词库从零到可用全程无裸 traceback
        v59 = iso49 / "vocab59.db"
        env59 = {"VOCAB_DB": str(v59)}
        rc_s59a, _o59a, e59a = run(py, ["scripts/vocab.py", "stats"], tmp, env_extra=env59)
        rc_i59, _o59b, _e59b = run(py, ["scripts/vocab.py", "init"], tmp, env_extra=env59)
        rc_s59b, o59b, _e59c = run(py, ["scripts/vocab.py", "stats"], tmp, env_extra=env59)
        # 无词典 build：副本 data/dict 可能被 G57 链入词典，先挪开、测完还原
        dict59 = tmp / "data" / "dict" / "ecdict.csv"
        moved59 = None
        if dict59.exists() or dict59.is_symlink():
            moved59 = tmp / "data" / "dict" / "ecdict.csv.g59bak"
            dict59.rename(moved59)
        wl59 = iso49 / "wl59.txt"
        wl59.write_text("able\n", encoding="utf-8")
        try:
            rc_b59a, _o59d, e59d = run(py, ["scripts/vocab.py", "build", str(wl59)], tmp,
                                       env_extra=env59)
        finally:
            if moved59 is not None:
                moved59.rename(dict59)
        rc_b59b, _o59e, _e59e = run(py, ["scripts/vocab.py", "build", str(wl59)], tmp,
                                        env_extra=env59)
        rc_s59c, o59c, _e59f = run(py, ["scripts/vocab.py", "stats"], tmp, env_extra=env59)
        rc_p59, _o59f, _e59g = run(py, ["scripts/vocab.py", "today", "--peek"], tmp,
                                   env_extra=env59)
        gate("G59 重装路径：未建库干净报错＋init建库＋无词典干净报错＋build后可用",
             rc_s59a != 0 and "[失败]" in e59a and "init" in e59a and "Traceback" not in e59a
             and rc_i59 == 0 and rc_s59b == 0 and "总词数 0" in o59b
             and rc_b59a != 0 and "词典缺失" in e59d and "Traceback" not in e59d
             and rc_b59b == 0 and rc_s59c == 0 and "总词数 1" in o59c
             and rc_p59 == 0,
             f"未建库 rc={rc_s59a}, init rc={rc_i59}, 空库stats rc={rc_s59b}, "
             f"无词典build rc={rc_b59a}, build rc={rc_b59b}, stats1 rc={rc_s59c}, peek rc={rc_p59}")

        # G60–G70 审计修复批一（2026-12-07 Gemini 全量审计 learn.py 侧：B01/B02/B07/B12/B15/B16/B19）
        iso60 = tmp / "iso_g60"
        iso60.mkdir()
        l60, v60 = iso60 / "learning.db", iso60 / "vocab.db"
        cl60 = iso60 / "block_checklists"
        cl60.mkdir()
        env60 = {"LEARN_DB": str(l60), "VOCAB_DB": str(v60),
                 "LEARN_SNAP": str(iso60 / "snapshots/status.md"),
                 "BLOCK_CHECKLIST_DIR": str(cl60), **env20}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env60)
        ovr60 = iso60 / "gate_overrides.jsonl"

        def ovr60_lines():
            if not ovr60.exists():
                return 0
            return len([ln for ln in ovr60.read_text(encoding="utf-8").splitlines() if ln.strip()])

        # G60 B01 归档冻结封口：archive 后 mastery/kp/kp-rename 全拒，unarchive＋清单才放行
        rc_k60, out_k60, _ = run(py, ["scripts/learn.py", "kp", "G60归档点", "--subject", "math"], tmp, env_extra=env60)
        kp60 = out_k60.strip().splitlines()[-1]
        rc_a60, _oa60, _ea60 = run(py, ["scripts/learn.py", "archive", kp60], tmp, env_extra=env60)
        rc_m60, _om60, em60 = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                  inp=json.dumps({"event": "mastery", "kp_id": kp60, "status": "已讲解"}, ensure_ascii=False))
        rc_e60, _oe60, ee60 = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                  inp=json.dumps({"event": "kp", "title": "G60归档点", "status": "练习中"}, ensure_ascii=False))
        rc_r60, _or60, er60 = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                  inp=json.dumps({"event": "kp-rename", "kp_id": kp60, "title": "G60新名"}, ensure_ascii=False))
        c60 = sqlite3.connect(l60)
        st60 = c60.execute("SELECT status FROM knowledge_points WHERE kp_id=?", (kp60,)).fetchone()[0]
        n_unarch60 = c60.execute("SELECT COUNT(*) FROM archive_log WHERE kp_id=? AND action='unarchive'", (kp60,)).fetchone()[0]
        c60.close()
        rc_u60, _ou60, _eu60 = run(py, ["scripts/learn.py", "unarchive", kp60], tmp, env_extra=env60)
        (cl60 / "2026-12-07-G60.md").write_text(
            f"日期：{shanghai_today()}\nKP：G60归档点\n- [x] 条目一\n", encoding="utf-8")
        rc_m60ok, _om60k, _em60k = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                       inp=json.dumps({"event": "mastery", "kp_id": kp60, "status": "已讲解"}, ensure_ascii=False))
        gate("G60 已归档KP被mastery/kp/rename冻结拒绝＋unarchive后有清单放行",
             rc_k60 == 0 and rc_a60 == 0 and rc_m60 != 0 and "已归档" in em60
             and rc_e60 != 0 and "已归档" in ee60 and rc_r60 != 0 and "已归档" in er60
             and st60 == "已归档" and n_unarch60 == 0
             and rc_u60 == 0 and rc_m60ok == 0,
             f"归档后拒={rc_m60}/{rc_e60}/{rc_r60}, 状态={st60}, unarchive痕={n_unarch60}, 恢复后转已讲解={rc_m60ok}")

        # G61 B02/B16 标题门口径（learn.py 侧）：1–5 位 hex 伪后缀与首尾空白标题被拒
        rc_t61a, _o61a, et61a = run(py, ["scripts/learn.py", "kp", "矩阵（kp_a1）乘法", "--subject", "math"], tmp, env_extra=env60)
        rc_t61b, _o61b, et61b = run(py, ["scripts/learn.py", "kp", "式（kp_abcde）子", "--subject", "math"], tmp, env_extra=env60)
        rc_t61c, _o61c, et61c = run(py, ["scripts/learn.py", "kp", " G61空格点 ", "--subject", "math"], tmp, env_extra=env60)
        rc_t61ok, _o61ok, _et61ok = run(py, ["scripts/learn.py", "kp", "G61正常点", "--subject", "math"], tmp, env_extra=env60)
        gate("G61 伪kp_id短后缀与首尾空白标题被拒（learn.py侧）",
             rc_t61a != 0 and "伪造 kp_id" in et61a and rc_t61b != 0
             and rc_t61c != 0 and "空白" in et61c and rc_t61ok == 0,
             f"1位hex拒={rc_t61a}, 5位hex拒={rc_t61b}, 空格拒={rc_t61c}, 正常={rc_t61ok}")

        # G62 B07 放行留痕延后落盘：失败事件零幽灵留痕，成功放行恰好一条
        n62_0 = ovr60_lines()
        rc_k62, out_k62, _ = run(py, ["scripts/learn.py", "kp", "G62幽灵点", "--subject", "math"], tmp, env_extra=env60)
        kp62 = out_k62.strip().splitlines()[-1]
        rc_f62a, _of62a, _ef62a = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                      inp=json.dumps({"event": "attempt", "kp_id": kp62, "question": "q", "result": "right",
                                                      "override_reason": "误操作放行"}, ensure_ascii=False))
        n62_1 = ovr60_lines()
        run(py, ["scripts/learn.py", "archive", kp62], tmp, env_extra=env60)
        rc_f62b, _of62b, _ef62b = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                      inp=json.dumps({"event": "review", "kp_id": kp62, "rating": 99,
                                                      "override_reason": "归档无效评分"}, ensure_ascii=False))
        n62_2 = ovr60_lines()
        run(py, ["scripts/learn.py", "unarchive", kp62], tmp, env_extra=env60)
        rc_ok62, _ook62, _eok62 = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                      inp=json.dumps({"event": "mastery", "kp_id": kp62, "status": "已讲解",
                                                      "override_reason": "Ben亲自放行"}, ensure_ascii=False))
        n62_3 = ovr60_lines()
        gate("G62 失败事件不写gate_overrides＋成功放行留痕恰好一条",
             rc_k62 == 0 and rc_f62a != 0 and n62_1 == n62_0
             and rc_f62b != 0 and n62_2 == n62_0
             and rc_ok62 == 0 and n62_3 == n62_0 + 1,
             f"失败1 rc={rc_f62a}/留痕{n62_0}->{n62_1}, 失败2 rc={rc_f62b}/留痕->{n62_2}, 成功 rc={rc_ok62}/留痕->{n62_3}")

        # G67 B12（learn.py 侧）：只有 stuck+metric 的库 brief 不误报空库；真空库仍报空
        iso67 = tmp / "iso_g67"
        iso67.mkdir()
        cl67 = iso67 / "block_checklists"
        cl67.mkdir()
        env67 = {"LEARN_DB": str(iso67 / "learning.db"), "VOCAB_DB": str(iso67 / "vocab.db"),
                 "LEARN_SNAP": str(iso67 / "snapshots/status.md"),
                 "BLOCK_CHECKLIST_DIR": str(cl67), **env20}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env67)
        rc_b67e, ob67e, _eb67e = run(py, ["scripts/learn.py", "brief"], tmp, env_extra=env67)
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env67,
            inp=json.dumps({"event": "stuck", "subject": "math", "title": "G67孤卡点"}, ensure_ascii=False))
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env67,
            inp=json.dumps({"event": "metric", "name": "G67孤指标", "value": 3}, ensure_ascii=False))
        rc_b67, ob67, _eb67 = run(py, ["scripts/learn.py", "brief"], tmp, env_extra=env67)
        gate("G67 仅有stuck/metric时brief不报空库（真空库仍报）",
             rc_b67e == 0 and "数据库为空" in ob67e
             and rc_b67 == 0 and "数据库为空" not in ob67 and "卡点池" in ob67,
             f"空库brief rc={rc_b67e}, 有数据brief rc={rc_b67}")

        # G69 B19（learn.py 侧）：0 字节残库 selfcheck/brief 干净报错；事件字段严格类型
        iso69 = tmp / "iso_g69"
        iso69.mkdir()
        (iso69 / "learning.db").write_bytes(b"")
        env69 = {"LEARN_DB": str(iso69 / "learning.db"),
                 "LEARN_SNAP": str(iso69 / "snapshots/status.md"),
                 "BLOCK_CHECKLIST_DIR": str(iso69 / "checklists"), **env20}
        rc_s69, _os69, es69 = run(py, ["scripts/learn.py", "selfcheck"], tmp, env_extra=env69)
        rc_b69, _ob69, eb69 = run(py, ["scripts/learn.py", "brief"], tmp, env_extra=env69)
        rc_h69, _oh69, _eh69 = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                   inp=json.dumps({"event": "attempt", "kp_id": kp62, "question": "q", "result": "right",
                                                   "verdict": "对", "hint_level": True}, ensure_ascii=False))
        rc_n69, _on69, _en69 = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                   inp=json.dumps({"event": "metric", "name": "   ", "value": 1}, ensure_ascii=False))
        rc_v69, _ov69, _ev69 = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                   inp=json.dumps({"event": "metric", "name": "G69指标", "value": True}, ensure_ascii=False))
        rc_d69, _od69, _ed69 = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                   inp=json.dumps({"event": "metric", "name": "G69指标", "value": 1, "day": ""}, ensure_ascii=False))
        rc_l69, _ol69, el69 = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                  inp=json.dumps({"event": "session", "subject": ["math"], "summary": "x"}, ensure_ascii=False))
        rc_g69a, _og69a, _eg69a = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                      inp=json.dumps({"event": "grid_timing", "grid": "grid1", "day": "2026-12-06GARBAGE", "minutes": 5}, ensure_ascii=False))
        rc_g69b, _og69b, eg69b = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                     inp=json.dumps({"event": "grid_timing", "grid": "grid1", "day": 20261206, "minutes": 5}, ensure_ascii=False))
        rc_g69c, _og69c, _eg69c = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                      inp=json.dumps({"event": "grid_timing", "grid": "grid1", "minutes": "30"}, ensure_ascii=False))
        rc_g69ok, _og69ok, _eg69ok = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                         inp=json.dumps({"event": "grid_timing", "grid": "grid1", "minutes": 5}, ensure_ascii=False))
        gate("G69 残库干净报错＋事件字段严格类型校验（learn.py侧）",
             rc_s69 != 0 and "[失败]" in es69 and "Traceback" not in es69
             and rc_b69 != 0 and "Traceback" not in eb69
             and rc_h69 != 0 and rc_n69 != 0 and rc_v69 != 0 and rc_d69 != 0
             and rc_l69 != 0 and "Traceback" not in el69
             and rc_g69a != 0 and rc_g69b != 0 and "Traceback" not in eg69b
             and rc_g69c != 0 and rc_g69ok == 0,
             f"残库 selfcheck={rc_s69}/brief={rc_b69}, 类型拒 hint={rc_h69}/名={rc_n69}/值={rc_v69}/day={rc_d69}/session={rc_l69}, grid拒={rc_g69a}/{rc_g69b}/{rc_g69c}, grid正常={rc_g69ok}")

        # G70 B15（执行单第三节未编号，自加）：review 拦未学习 KP＋卡点关闭须 rating>=3 复验
        rc_k70, out_k70, _ = run(py, ["scripts/learn.py", "kp", "G70未学点", "--subject", "math"], tmp, env_extra=env60)
        kp70a = out_k70.strip().splitlines()[-1]
        rc_r70deny, _or70d, er70d = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                        inp=json.dumps({"event": "review", "kp_id": kp70a, "rating": 3}, ensure_ascii=False))
        rc_r70ok, _or70k, _er70k = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                       inp=json.dumps({"event": "review", "kp_id": kp70a, "rating": 3,
                                                       "override_reason": "Ben放行"}, ensure_ascii=False))
        rc_k70b, out_k70b, _ = run(py, ["scripts/learn.py", "kp", "G70卡点点", "--subject", "math"], tmp, env_extra=env60)
        kp70b = out_k70b.strip().splitlines()[-1]
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
            inp=json.dumps({"event": "mastery", "kp_id": kp70b, "status": "已讲解",
                            "override_reason": "测试放行"}, ensure_ascii=False))
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
            inp=json.dumps({"event": "stuck", "id": "stk_g70", "kp_id": kp70b, "subject": "math",
                            "title": "G70卡点"}, ensure_ascii=False))
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
            inp=json.dumps({"event": "review", "kp_id": kp70b, "rating": 2, "force": True}, ensure_ascii=False))
        rc_c70deny, _oc70d, _ec70d = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                         inp=json.dumps({"event": "stuck-update", "id": "stk_g70", "status": "closed"}, ensure_ascii=False))
        run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
            inp=json.dumps({"event": "review", "kp_id": kp70b, "rating": 3, "force": True}, ensure_ascii=False))
        rc_c70ok, _oc70k, _ec70k = run(py, ["scripts/learn.py", "log", "-"], tmp, env_extra=env60,
                                       inp=json.dumps({"event": "stuck-update", "id": "stk_g70", "status": "closed"}, ensure_ascii=False))
        gate("G70 review拦未学习KP＋卡点关闭须rating>=3复验",
             rc_r70deny != 0 and "未学习" in er70d and rc_r70ok == 0
             and rc_c70deny != 0 and rc_c70ok == 0,
             f"未学review拒={rc_r70deny}/放行={rc_r70ok}, rating2关卡点拒={rc_c70deny}/rating3后={rc_c70ok}")

        # G63–G68 审计修复批二（2026-12-07 Gemini 全量审计 vocab.py 侧：B03/B13/B14/B19）
        iso63 = tmp / "iso_g63"
        iso63.mkdir()

        # G63 B03 enrich 撕裂修复：同批同词重复最终值生效 rc=0；数字/空白字段
        # 在 commit 前被拒、原值不变；数字 word 干净报错无 Traceback（B19 vocab 侧）；
        # grade/grade-rev 遇损坏 FSRS 卡友好报错（B19 vocab 侧，同归本门）
        v63 = iso63 / "vocab.db"
        env63 = {"VOCAB_DB": str(v63)}
        s63 = ("import sqlite3, json\n"
               "from fsrs import Card\n"
               f"con = sqlite3.connect(r'{v63}')\n"
               "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
               "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
               "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 4)')\n"
               "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, "
               "word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, "
               "review_duration INTEGER)')\n"
               "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))')\n"
               "cj = json.dumps(Card().to_json())\n"
               "con.execute('INSERT INTO words VALUES (?,?,?,?,1,?,NULL,?, ?,0,NULL,1)', "
               "('able', '', '能', cj, '2020-01-01', 'old hook', cj))\n"
               "con.execute('INSERT INTO words VALUES (?,?,?,?,1,?,NULL,NULL,?,1,?,1)', "
               "('badcard', '', '义', 'NOT-JSON', '2020-01-01', 'ALSO-BAD', '2020-01-01'))\n"
               "con.commit(); con.close()\n")
        run(py, ["-c", s63], tmp)
        rc_e63a, out_e63a, _ee63a = run(py, ["scripts/vocab.py", "enrich"], tmp, env_extra=env63,
                                        inp=json.dumps([{"word": "able", "hook": "first"},
                                                        {"word": "able", "hook": "second"}]))
        c63 = sqlite3.connect(v63)
        hook63a = c63.execute("SELECT hook FROM words WHERE word='able'").fetchone()[0]
        c63.close()
        rc_e63b, _oe63b, ee63b = run(py, ["scripts/vocab.py", "enrich"], tmp, env_extra=env63,
                                     inp=json.dumps({"word": "able", "hook": 123}))
        rc_e63c, _oe63c, _ee63c = run(py, ["scripts/vocab.py", "enrich"], tmp, env_extra=env63,
                                       inp=json.dumps({"word": "able", "hook": "   "}))
        rc_e63d, _oe63d, ee63d = run(py, ["scripts/vocab.py", "enrich"], tmp, env_extra=env63,
                                       inp=json.dumps({"word": 123, "hook": "x"}))
        c63 = sqlite3.connect(v63)
        hook63b = c63.execute("SELECT hook FROM words WHERE word='able'").fetchone()[0]
        c63.close()
        rc_g63, _og63, eg63 = run(py, ["scripts/vocab.py", "grade", "badcard", "3"], tmp, env_extra=env63)
        rc_gr63, _ogr63, egr63 = run(py, ["scripts/vocab.py", "grade-rev", "badcard", "3"], tmp, env_extra=env63)
        gate("G63 enrich同批同词最终值生效＋非法字段commit前拒＋损坏卡友好报错",
             rc_e63a == 0 and hook63a == "second" and "已给 able 配上例句和钩子" in out_e63a
             and rc_e63b != 0 and "必须是字符串" in ee63b
             and rc_e63c != 0 and rc_e63d != 0 and "Traceback" not in ee63d
             and hook63b == "second"
             and rc_g63 != 0 and "数据损坏" in eg63 and "Traceback" not in eg63
             and rc_gr63 != 0 and "数据损坏" in egr63 and "Traceback" not in egr63,
             f"重复批 rc={rc_e63a}/hook={hook63a}, 数字hook拒={rc_e63b}, 空白拒={rc_e63c}, "
             f"数字word拒={rc_e63d}, 拒后hook={hook63b}, 损坏卡 grade={rc_g63}/grade-rev={rc_gr63}")

        # G68 B13 缺库不建 0 字节＋旧库 migrate 补表；B14 today 新词不进 rev_new 且与 peek 一致
        v68_missing = iso63 / "missing68.db"
        env68m = {"VOCAB_DB": str(v68_missing)}
        rc_m68, _om68, em68 = run(py, ["scripts/vocab.py", "stats"], tmp, env_extra=env68m)
        v68leg = iso63 / "legacy68.db"
        env68l = {"VOCAB_DB": str(v68leg)}
        s68l = ("import sqlite3\n"
                f"con = sqlite3.connect(r'{v68leg}')\n"
                "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
                "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, tier INTEGER DEFAULT 4)')\n"
                "con.execute(\"INSERT INTO words VALUES ('able','','能',NULL,0,NULL,1)\")\n"
                "con.commit(); con.close()\n")
        run(py, ["-c", s68l], tmp)
        rc_mig68, _omig68, _emig68 = run(py, ["scripts/vocab.py", "migrate"], tmp, env_extra=env68l)
        rc_s68, _os68, _es68 = run(py, ["scripts/vocab.py", "stats"], tmp, env_extra=env68l)
        v68 = iso63 / "vocab68.db"
        env68 = {"VOCAB_DB": str(v68)}
        s68 = ("import sqlite3, json\n"
               "from fsrs import Card\n"
               f"con = sqlite3.connect(r'{v68}')\n"
               "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
               "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
               "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 4)')\n"
               "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, "
               "word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, "
               "review_duration INTEGER)')\n"
               "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))')\n"
               "cj = json.dumps(Card().to_json())\n"
               "for i in range(20):\n"
               "    con.execute('INSERT INTO words VALUES (?,?,?,?,0,NULL,NULL,NULL,?,0,NULL,1)', "
               "(f'g68new{i:02d}', '', '义', cj, cj))\n"
               "for i in (1, 2, 3):\n"
               "    con.execute('INSERT INTO words VALUES (?,?,?,?,1,?,NULL,NULL,?,0,NULL,1)', "
               "(f'g68old{i}', '', '义', cj, '2020-01-01', cj))\n"
               "con.commit(); con.close()\n")
        run(py, ["-c", s68], tmp)
        rc_pk68, out_pk68, _epk68 = run(py, ["scripts/vocab.py", "today", "--peek"], tmp, env_extra=env68)
        rc_td68, out_td68, _etd68 = run(py, ["scripts/vocab.py", "today"], tmp, env_extra=env68)
        pk68 = json.loads(out_pk68) if rc_pk68 == 0 else {}
        td68 = json.loads(out_td68) if rc_td68 == 0 else {}
        old68 = {"g68old1", "g68old2", "g68old3"}
        gate("G68 缺库不建空文件＋migrate补表后stats可用＋today新词不进rev_new且peek一致",
             rc_m68 != 0 and "[失败]" in em68 and "init" in em68 and "Traceback" not in em68
             and not v68_missing.exists()
             and rc_mig68 == 0 and rc_s68 == 0
             and rc_pk68 == 0 and rc_td68 == 0
             and set(pk68.get("rev_new", [])) == old68
             and set(td68.get("rev_new", [])) == old68
             and not (set(td68.get("rev_new", [])) & set(td68.get("new_words", []))),
             f"缺库 rc={rc_m68}/建文件={v68_missing.exists()}, migrate={rc_mig68}/stats={rc_s68}, "
             f"peek rev_new={sorted(pk68.get('rev_new', []))}, today rev_new={sorted(td68.get('rev_new', []))}, "
             f"新词重叠={len(set(td68.get('rev_new', [])) & set(td68.get('new_words', [])))}")

        # G64–G66 审计修复批三（2026-12-07 Gemini 全量审计 opening_brief /
        # closing_check / block_checklist 侧：B08/B09/B04/B10/B11/B17/B05/B13）
        iso64 = tmp / "iso_g64"
        iso64.mkdir()

        # G64 B08 到期口径与 vocab today 对齐：155 个层 1 词（135 昨日到期
        # ＋20 未学），today 锁定名单后 opening_brief 正向到期必须仍是 135
        # （当日新词/反向新卡不许混进到期把负载算虚高、误触刹车阀），
        # words_left 四项互斥合计（到期＋新词未清＋反向新卡未清）不双算
        v64 = iso64 / "vocab.db"
        l64 = iso64 / "learning.db"
        env64 = {"LEARN_DB": str(l64), "VOCAB_DB": str(v64),
                 "LEARN_SNAP": str(iso64 / "snapshots/status.md")}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env64)
        y64 = (date.fromisoformat(shanghai_today()) - timedelta(days=1)).isoformat()
        s64 = ("import sqlite3, json\n"
               "from fsrs import Card\n"
               f"con = sqlite3.connect(r'{v64}')\n"
               "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
               "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
               "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 4)')\n"
               "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, "
               "word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, "
               "review_duration INTEGER)')\n"
               "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))')\n"
               "cj = json.dumps(Card().to_json())\n"
               "for i in range(135):\n"
               "    con.execute('INSERT INTO words VALUES (?,?,?,?,1,?,NULL,NULL,?,0,NULL,1)', "
               f"(f'g64due{{i:03d}}', '', '义', cj, '{y64}', cj))\n"
               "for i in range(20):\n"
               "    con.execute('INSERT INTO words VALUES (?,?,?,?,0,NULL,NULL,NULL,?,0,NULL,1)', "
               "(f'g64new{i:02d}', '', '义', cj, cj))\n"
               "con.commit(); con.close()\n")
        run(py, ["-c", s64], tmp)
        rc_t64, out_t64, _et64 = run(py, ["scripts/vocab.py", "today"], tmp, env_extra=env64)
        td64 = json.loads(out_t64) if rc_t64 == 0 else {}
        rc_ob64, out_ob64, _eob64 = run(py, ["scripts/opening_brief.py"], tmp, env_extra=env64)
        n_new64 = len(td64.get("new_words", []))
        n_rev64 = len(td64.get("rev_new", []))
        words_left64 = 135 + n_new64 + n_rev64
        gate("G64 brief到期口径对齐today＋words_left不双算新词",
             rc_t64 == 0 and td64.get("load_count") == 135
             and rc_ob64 == 0 and "正向到期 135、反向到期 0" in out_ob64
             and f"到期与未清新词 {words_left64} 个" in out_ob64,
             f"today rc={rc_t64}/load={td64.get('load_count')}, brief rc={rc_ob64}, "
             f"到期行={'正向到期 135、反向到期 0' in out_ob64}, words_left 期望={words_left64}")

        # G64 B09 温度计状态判定：上次调额 note 是脚本自身文案「…退出砍、
        # 恢复 +2」时状态必须判「正常」——82%（正常态 75%–90% 死区）不调、
        # 70%（正常态 <75%）建议砍 −2；不许再被「砍」字锁死在砍态
        l64b = iso64 / "learning64b.db"
        env64b = {"LEARN_DB": str(l64b),
                  "LEARN_SNAP": str(iso64 / "snapshots/status64b.md")}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env64b)
        q64 = json.loads((tmp / "data/new_word_quota.json").read_text(encoding="utf-8"))["new_words_per_day"]
        adj_day64 = (date.fromisoformat(shanghai_today()) - timedelta(days=10)).isoformat()
        c64b = sqlite3.connect(l64b)
        c64b.execute("INSERT INTO metrics(name, value, note, day, created_at) "
                     "VALUES('温度计调额', ?, '已砍状态下裸答率 >80%，退出砍、恢复 +2', ?, ?)",
                     (q64, adj_day64, adj_day64 + " 08:00:00"))
        c64b.commit(); c64b.close()

        def _thermo64(n_bare):
            v64b = iso64 / "vocab64b.db"
            if v64b.exists():
                v64b.unlink()
            s64b = ("import sqlite3\n"
                    "from datetime import datetime\n"
                    "from zoneinfo import ZoneInfo\n"
                    f"con = sqlite3.connect(r'{v64b}')\n"
                    "con.execute('CREATE TABLE words (word TEXT PRIMARY KEY, phonetic TEXT, meaning TEXT, "
                    "fsrs_card TEXT, introduced INTEGER DEFAULT 0, due TEXT, example TEXT, hook TEXT, "
                    "rev_card TEXT, rev_introduced INTEGER DEFAULT 0, rev_due TEXT, tier INTEGER DEFAULT 4)')\n"
                    "con.execute('CREATE TABLE review_log (id INTEGER PRIMARY KEY AUTOINCREMENT, card_id INTEGER, "
                    "word TEXT, direction TEXT, review_time INTEGER, review_rating INTEGER, review_state INTEGER, "
                    "review_duration INTEGER)')\n"
                    "con.execute('CREATE TABLE today_picks (date TEXT, word TEXT, kind TEXT, PRIMARY KEY(date, word, kind))')\n"
                    "now_ms = int(datetime.now(ZoneInfo('Asia/Shanghai')).timestamp() * 1000)\n"
                    "for i in range(100):\n"
                    "    con.execute('INSERT INTO review_log(card_id, word, direction, review_time, review_rating, review_state, review_duration) "
                    f"VALUES(?, \\'w\\', \\'fwd\\', ?, ?, 1, NULL)', (i, now_ms - i * 60000, 3 if i < {n_bare} else 1))\n"
                    "con.commit(); con.close()\n")
            run(py, ["-c", s64b], tmp)
            envx = dict(env64b, VOCAB_DB=str(v64b))
            return run(py, ["scripts/opening_brief.py"], tmp, env_extra=envx)

        rc_th82, out_th82, _eth82 = _thermo64(82)
        rc_th70, out_th70, _eth70 = _thermo64(70)
        gate("G64 温度计退出砍文案不锁死状态（82%死区不调/70%建议砍）",
             rc_th82 == 0 and "状态 正常" in out_th82
             and "结论：不调" in out_th82 and "死区" in out_th82
             and rc_th70 == 0 and f"建议定额 {q64} → {q64 - 2}" in out_th70
             and "进砍" in out_th70,
             f"82% rc={rc_th82}/状态正常={'状态 正常' in out_th82}/死区不调={'死区' in out_th82}, "
             f"70% rc={rc_th70}/建议砍至 {q64 - 2}={f'建议定额 {q64} → {q64 - 2}' in out_th70}")

        # G65 B17 pull 遵循 BLOCK_CHECKLIST_DIR；B04 defer/pull 日期真实
        # 校验＋30 天上限（不拦过去日期，G44 口径）；B10 三选一 drop 不再
        # 阻塞收尾；B11 前日清单覆盖次日首练＋顺延到期当晚拦截；B04 当日
        # 无新教 KP 时未勾清单照样检出（含假顺延日期不认）
        iso65 = tmp / "iso_g65"
        iso65.mkdir()
        l65, v65 = iso65 / "learning.db", iso65 / "vocab.db"
        cl65 = iso65 / "block_checklists"
        cl65.mkdir()
        env65 = {"LEARN_DB": str(l65), "VOCAB_DB": str(v65),
                 "LEARN_SNAP": str(iso65 / "snapshots/status.md"),
                 "BLOCK_CHECKLIST_DIR": str(cl65)}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env65)
        run(py, ["scripts/learn.py", "kp", "G65隔离KP", "--subject", "math"], tmp, env_extra=env65)
        run(py, ["scripts/learn.py", "kp", "G65跨天KP", "--subject", "math"], tmp, env_extra=env65)
        shutil.copy2(v32, v65)
        rc_pull65_bad, _opb65, _epb65 = run(
            py, ["scripts/block_checklist.py", "pull", "math", "G65块", "G65隔离KP",
                 "--date", "2026-02-31", "--items", "子项甲|子项乙"], tmp, env_extra=env65)
        rc_pull65, _op65, _ep65 = run(
            py, ["scripts/block_checklist.py", "pull", "math", "G65块", "G65隔离KP",
                 "--items", "子项甲|子项乙"], tmp, env_extra=env65)
        f65 = cl65 / f"{shanghai_today()}-G65块.md"
        rc_df65_bad1, _od651, _ed651 = run(py, ["scripts/block_checklist.py", "defer", str(f65), "9999-99-99"], tmp, env_extra=env65)
        rc_df65_bad2, _od652, _ed652 = run(py, ["scripts/block_checklist.py", "defer", str(f65), "2026-02-31"], tmp, env_extra=env65)
        far65 = (date.fromisoformat(shanghai_today()) + timedelta(days=60)).isoformat()
        rc_df65_bad3, _od653, _ed653 = run(py, ["scripts/block_checklist.py", "defer", str(f65), far65], tmp, env_extra=env65)
        yday65 = (date.fromisoformat(shanghai_today()) - timedelta(days=1)).isoformat()
        rc_df65_ok1, _od654, _ed654 = run(py, ["scripts/block_checklist.py", "defer", str(f65), yday65], tmp, env_extra=env65)
        fut65 = (date.fromisoformat(shanghai_today()) + timedelta(days=7)).isoformat()
        rc_df65_ok2, _od655, _ed655 = run(py, ["scripts/block_checklist.py", "defer", str(f65), fut65], tmp, env_extra=env65)
        # closing_check 场景（独立清单目录）：跨天覆盖、drop 终结、到期当晚拦
        cl65b = iso65 / "cl_b"
        cl65b.mkdir()
        (cl65b / "2026-12-05-跨天.md").write_text(
            "# 块清单 · 跨天块\n日期：2026-12-05\n科目：math\nKP：G65跨天KP\n\n"
            "- [x] G65跨天KP｜子项甲\n", encoding="utf-8")
        (cl65b / "2026-12-04-drop.md").write_text(
            "# 块清单 · 放弃块\n日期：2026-12-04\n科目：math\nKP：G65放弃KP\n"
            "顺延：剩余项顺延至 2026-12-03（第 3 次）\n三选一裁定：drop（明确放弃或降级移出本轮）\n\n"
            "- [ ] G65放弃KP｜子项甲\n", encoding="utf-8")
        (cl65b / "2026-12-04-due.md").write_text(
            "# 块清单 · 到期块\n日期：2026-12-04\n科目：math\nKP：G65到期KP\n"
            "顺延：剩余项顺延至 2026-12-06（第 1 次）\n\n"
            "- [ ] G65到期KP｜子项甲\n", encoding="utf-8")
        c65 = sqlite3.connect(l65)
        kp65_id = c65.execute("SELECT kp_id FROM knowledge_points WHERE title='G65跨天KP'").fetchone()[0]
        c65.execute("INSERT INTO attempts(event_id, kp_id, question, answer, result, hint_level, method, method_ok, verdict, created_at) "
                    "VALUES('att_g65', ?, 'q', 'a', 'right', 0, '', NULL, '对', '2026-12-06 10:00:00')", (kp65_id,))
        c65.commit(); c65.close()
        env65b = dict(env65, BLOCK_CHECKLIST_DIR=str(cl65b))
        rc_cc65_1, out_cc65_1, _ecc65_1 = run(py, ["scripts/closing_check.py", "2026-12-06"], tmp, env_extra=env65b)
        # 当日无新教 KP：未勾清单（且顺延日期是假日期、不认）照样检出
        (cl65b / "2026-12-08-未勾.md").write_text(
            "# 块清单 · 当日未勾块\n日期：2026-12-08\n科目：math\nKP：G65未勾KP\n"
            "顺延：剩余项顺延至 9999-99-99（第 1 次）\n\n"
            "- [ ] G65未勾KP｜子项甲\n", encoding="utf-8")
        rc_cc65_2, out_cc65_2, _ecc65_2 = run(py, ["scripts/closing_check.py", "2026-12-08"], tmp, env_extra=env65b)
        gate("G65 清单目录 env＋defer 日期门＋drop 终结＋跨日覆盖/到期当晚拦/无新教也检出",
             rc_pull65_bad != 0 and rc_pull65 == 0 and f65.exists()
             and rc_df65_bad1 != 0 and rc_df65_bad2 != 0 and rc_df65_bad3 != 0
             and rc_df65_ok1 == 0 and rc_df65_ok2 == 0
             and rc_cc65_1 == 1 and "block_checklist_missing" not in out_cc65_1
             and "block_checklist_defer_overdue" in out_cc65_1
             and "2026-12-04-due.md" in out_cc65_1
             and "2026-12-04-drop.md" not in out_cc65_1
             and rc_cc65_2 != 0 and "block_checklist_unchecked" in out_cc65_2
             and "2026-12-08-未勾.md" in out_cc65_2,
             f"pull坏日期拒={rc_pull65_bad}/pull={rc_pull65}/落盘={f65.exists()}, "
             f"defer假日期拒={rc_df65_bad1}/{rc_df65_bad2}/超30天拒={rc_df65_bad3}, "
             f"合法顺延={rc_df65_ok1}/{rc_df65_ok2}, "
             f"跨日对账 rc={rc_cc65_1}/误报缺失={'block_checklist_missing' in out_cc65_1}/"
             f"due检出={'2026-12-04-due.md' in out_cc65_1}/drop不扰={'2026-12-04-drop.md' not in out_cc65_1}, "
             f"无新教对账 rc={rc_cc65_2}/未勾检出={'block_checklist_unchecked' in out_cc65_2}")

        # G66 B05 closing_check 日期严格校验：畸形日期（8 位串/ISO 周日期）
        # 在对账、rest、owe 三个入口全拒且不许把坏键写进 rest_days/owe；
        # B13 closing 侧面：0 字节 vocab.db 必须报故障显性化、不许静默跳过
        iso66 = tmp / "iso_g66"
        iso66.mkdir()
        l66 = iso66 / "learning.db"
        v66zero = iso66 / "vocab.db"
        v66zero.write_bytes(b"")
        cl66 = iso66 / "block_checklists"
        cl66.mkdir()
        env66 = {"LEARN_DB": str(l66), "VOCAB_DB": str(v66zero),
                 "LEARN_SNAP": str(iso66 / "snapshots/status.md"),
                 "BLOCK_CHECKLIST_DIR": str(cl66)}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env66)
        owe66_p = tmp / "data/owe.json"
        rest66_p = tmp / "data/rest_days.json"
        owe66_orig = owe66_p.read_bytes() if owe66_p.exists() else None
        rest66_orig = rest66_p.read_bytes() if rest66_p.exists() else None
        rc_d66, _od66, ed66 = run(py, ["scripts/closing_check.py", "20261206"], tmp, env_extra=env66)
        rc_r66, _or66, _er66 = run(py, ["scripts/closing_check.py", "rest", "2026-W49-7", "坏键测试"], tmp, env_extra=env66)
        rc_o66, _oo66, _eo66 = run(py, ["scripts/closing_check.py", "owe", "verdict_gap", "checker_bug", "坏键测试", "--day", "2026-W49-7"], tmp, env_extra=env66)
        owe66_txt = owe66_p.read_text(encoding="utf-8") if owe66_p.exists() else ""
        rest66_txt = rest66_p.read_text(encoding="utf-8") if rest66_p.exists() else ""
        rc_f66, out_f66, _ef66 = run(py, ["scripts/closing_check.py", "2026-12-06"], tmp, env_extra=env66)
        if owe66_orig is not None:
            owe66_p.write_bytes(owe66_orig)
        elif owe66_p.exists():
            owe66_p.unlink()
        if rest66_orig is not None:
            rest66_p.write_bytes(rest66_orig)
        elif rest66_p.exists():
            rest66_p.unlink()
        gate("G66 closing日期严格校验拒坏键＋0字节vocab故障显性化",
             rc_d66 != 0 and "日期格式不对" in ed66
             and rc_r66 != 0 and "2026-W49-7" not in rest66_txt
             and rc_o66 != 0 and "2026-W49-7" not in owe66_txt
             and rc_f66 != 0 and "vocab.db 缺 words 表" in out_f66,
             f"对账畸形日期拒={rc_d66}, rest拒={rc_r66}/坏键写入={'2026-W49-7' in rest66_txt}, "
             f"owe拒={rc_o66}/坏键写入={'2026-W49-7' in owe66_txt}, "
             f"0字节库对账 rc={rc_f66}/故障显性化={'vocab.db 缺 words 表' in out_f66}")

        # G61–G69 审计修复批四（2026-12-07 Gemini 全量审计 dashboard/quota/canary/
        # safe_commit 侧：B02 导出侧、B06、B12 导出侧、B18、B19 残余行）
        # G61 B02（dashboard_export 侧）：标题含 1 位 hex 伪后缀的快照行，
        # 行尾锚定后标题不截断、下次复习日不丢（learn.py 侧拒绝已在 G61 前半）
        iso61d = tmp / "iso_g61d"
        (iso61d / "snapshots").mkdir(parents=True)
        (iso61d / "snapshots/status.md").write_text(
            "知识点总数: 1\n状态计数: 已讲解 1\n\n## 高等数学\n"
            "- [已讲解] 矩阵（kp_a1）乘法（kp_018a4dc00e），下次复习 2026-12-07\n",
            encoding="utf-8")
        rc_p61d, out_p61d, _ep61d = run(
            py, ["-c", "import sys, json; sys.path.insert(0, 'scripts'); "
                       "import dashboard_export as de; "
                       "print(json.dumps(de.parse_kps(), ensure_ascii=False))"],
            tmp, env_extra={"LEARN_SNAP": str(iso61d / "snapshots/status.md")})
        parsed61d = []
        if rc_p61d == 0:
            try:
                parsed61d = json.loads(out_p61d)
            except Exception:
                parsed61d = []
        gate("G61 dashboard_export行尾锚定不截断短伪后缀标题（dashboard侧）",
             rc_p61d == 0 and len(parsed61d) == 1
             and parsed61d[0]["title"] == "矩阵（kp_a1）乘法"
             and parsed61d[0]["next_review"] == "2026-12-07",
             f"parse rc={rc_p61d}, title={parsed61d[0]['title'] if parsed61d else None!r}, "
             f"next_review={parsed61d[0]['next_review'] if parsed61d else None!r}")

        # G67 B12（dashboard 侧）：全新空库（init+snap+vocab init）上
        # dashboard_export rc=0、by_subject={} 的快照 dashboard_parts 只切 core
        # 段 rc=0、标了休息日的 closing_check 不再被导出失败拖成 rc=2
        iso67d = tmp / "iso_g67d"
        (iso67d / "snapshots").mkdir(parents=True)
        (iso67d / "checklists").mkdir(parents=True)
        qdir67d = iso67d / "quota"
        qdir67d.mkdir()
        _marker67 = "<!-- weekly-quota:begin -->\n（待生成）\n<!-- weekly-quota:end -->\n"
        (qdir67d / "proto.md").write_text("# 协议占位\n" + _marker67, encoding="utf-8")
        (qdir67d / "cron.md").write_text("# 任务书占位\n" + _marker67, encoding="utf-8")
        env67d = {"LEARN_DB": str(iso67d / "learning.db"),
                  "VOCAB_DB": str(iso67d / "vocab.db"),
                  "LEARN_SNAP": str(iso67d / "snapshots/status.md"),
                  "DASHBOARD_OUT": str(iso67d / "dashboard.json"),
                  "BLOCK_CHECKLIST_DIR": str(iso67d / "checklists"),
                  "CLOSING_OWE_PATH": str(iso67d / "owe.json"),
                  "CLOSING_REST_DAYS_PATH": str(iso67d / "rest_days.json"),
                  "QUOTA_PROTOCOL_PATH": str(qdir67d / "proto.md"),
                  "QUOTA_CRON_FILES": str(qdir67d / "cron.md"),
                  "QUOTA_NOTION_OUT": str(qdir67d / "notion.md")}
        run(py, ["scripts/learn.py", "init"], tmp, env_extra=env67d)
        run(py, ["scripts/vocab.py", "init"], tmp, env_extra=env67d)
        run(py, ["scripts/learn.py", "snap"], tmp, env_extra=env67d)
        run(py, ["scripts/quota_sync.py"], tmp, env_extra=env67d)
        rc_de67d, _ode67d, _ede67d = run(py, ["scripts/dashboard_export.py"], tmp, env_extra=env67d)
        snap67d = {}
        if (iso67d / "dashboard.json").exists():
            snap67d = json.loads((iso67d / "dashboard.json").read_text(encoding="utf-8"))
        dash_p67d = tmp / "data/dashboard.json"
        dash_orig67d = dash_p67d.read_bytes() if dash_p67d.exists() else None
        dash_p67d.write_bytes((iso67d / "dashboard.json").read_bytes())
        rc_dp67d, _odp67d, _edp67d = run(py, ["scripts/dashboard_parts.py"], tmp)
        parts67d = []
        man67d = tmp / "data/dashboard_parts/manifest.json"
        if man67d.exists():
            parts67d = [p["part"] for p in json.loads(man67d.read_text(encoding="utf-8"))["parts"]]
        if dash_orig67d is not None:
            dash_p67d.write_bytes(dash_orig67d)
        elif dash_p67d.exists():
            dash_p67d.unlink()
        rc_rest67d, _or67d, _er67d = run(
            py, ["scripts/closing_check.py", "rest", shanghai_today(), "G67空库冒烟"],
            tmp, env_extra=env67d)
        rc_cc67d, _occ67d, _ecc67d = run(py, ["scripts/closing_check.py"], tmp, env_extra=env67d)
        gate("G67 空库export/parts rc=0＋休息日closing不被导出拖垮（dashboard侧）",
             rc_de67d == 0 and snap67d.get("kp", {}).get("total") == 0
             and snap67d.get("kp", {}).get("by_subject") == {}
             and rc_dp67d == 0 and parts67d == ["core"]
             and rc_rest67d == 0 and rc_cc67d == 0,
             f"export rc={rc_de67d}, parts rc={rc_dp67d}/段={parts67d}, "
             f"rest rc={rc_rest67d}, closing rc={rc_cc67d}")

        # G69 B19（canary 侧）：一条无时区时间戳只标该任务异常，
        # 不许 TypeError 拖垮整个 check（修复前 rc=2 全表中止）
        from datetime import datetime as _dt69
        from zoneinfo import ZoneInfo as _ZI69
        stamps_p69 = tmp / "data/canary_stamps.json"
        stamps_orig69 = stamps_p69.read_bytes() if stamps_p69.exists() else None
        now69 = _dt69.now(_ZI69("Asia/Shanghai")).isoformat(timespec="seconds")
        stamps69 = {j: now69 for j in ("dashboard-sync", "daily-closing-check",
                                       "daily-todo-refresh", "dagang-2027-watch",
                                       "weekly-backup-learn-db", "weekly-memory-tidy")}
        stamps69["daily-todo-refresh"] = "2026-12-06T12:00:00"
        stamps_p69.write_text(json.dumps(stamps69, ensure_ascii=False), encoding="utf-8")
        rc_cn69, out_cn69, err_cn69 = run(py, ["scripts/canary.py", "check"], tmp)
        if stamps_orig69 is not None:
            stamps_p69.write_bytes(stamps_orig69)
        elif stamps_p69.exists():
            stamps_p69.unlink()
        gate("G69 canary无时区戳只标单任务不崩全表（canary侧）",
             rc_cn69 == 1 and "daily-todo-refresh" in out_cn69 and "缺少时区" in out_cn69
             and "dashboard-sync:" not in out_cn69
             and "自身异常" not in err_cn69 and "Traceback" not in err_cn69,
             f"check rc={rc_cn69}, 只标坏戳任务={'daily-todo-refresh' in out_cn69}, "
             f"误伤其他任务={'dashboard-sync:' in out_cn69}")

        # G69 B18（quota 侧）：weekly_quota.json 缺 items 键（结构残缺、JSON 合法）
        # 必须走 .bak 回退并 rc=1，不许 KeyError 裸崩 rc=2 且不回退
        wq_p69 = tmp / "data/weekly_quota.json"
        wqbak_p69 = tmp / "data/weekly_quota.json.bak"
        wq_orig69 = wq_p69.read_bytes() if wq_p69.exists() else None
        wqbak_orig69 = wqbak_p69.read_bytes() if wqbak_p69.exists() else None
        wqbak_p69.write_text(json.dumps(
            {"effective_date": "2026-12-03",
             "quotas": [{"label": "英语题量", "items": "翻译 2 小段", "per": "周"}]},
            ensure_ascii=False), encoding="utf-8")
        wq_p69.write_text(json.dumps(
            {"effective_date": "2026-12-03", "quotas": [{"label": "bad"}]},
            ensure_ascii=False), encoding="utf-8")
        rc_q69, _oq69, err_q69 = run(py, ["scripts/quota_sync.py", "--check"], tmp)
        restored69 = False
        try:
            restored69 = json.loads(wq_p69.read_text(encoding="utf-8"))["quotas"][0].get("items") == "翻译 2 小段"
        except Exception:
            restored69 = False
        if wq_orig69 is not None:
            wq_p69.write_bytes(wq_orig69)
        if wqbak_orig69 is not None:
            wqbak_p69.write_bytes(wqbak_orig69)
        gate("G69 quota缺键结构校验触发bak回退（quota侧）",
             rc_q69 == 1 and "已回退" in err_q69 and "KeyError" not in err_q69
             and restored69,
             f"--check rc={rc_q69}, 已回退={'已回退' in err_q69}, 文件恢复={restored69}")

        # G69 B06（safe_commit 侧）：-a 与路径参数在跑钩子前被拒、HEAD 不动；
        # 正常 -m 路径照常提交；已暂存的大文件仍被原钩子拦截（正道不变）
        repo69 = tmp / "iso_sc69"
        repo69.mkdir()
        (repo69 / "git-hooks").mkdir()

        def _run69c(args):
            env = dict(os.environ)
            env.pop("GIT_ALLOW_LARGE", None)
            r = subprocess.run(args, cwd=str(repo69), capture_output=True,
                               text=True, env=env, timeout=120)
            return r.returncode, r.stdout, r.stderr

        shutil.copy2(BASE / "git-hooks/pre-commit", repo69 / "git-hooks/pre-commit")
        shutil.copy2(tmp / "scripts/safe_commit.sh", repo69 / "safe_commit.sh")
        _run69c(["git", "init", "-q"])
        _run69c(["git", "config", "user.email", "gate@test"])
        _run69c(["git", "config", "user.name", "gate"])
        (repo69 / "tracked.bin").write_bytes(b"small")
        _run69c(["git", "add", "tracked.bin"])
        rc_ok69, _ook69, _eok69 = _run69c(["bash", "safe_commit.sh", "-m", "init"])
        (repo69 / "tracked.bin").write_bytes(b"x" * 1500000)
        rc_a69, _oa69, err_a69 = _run69c(["bash", "safe_commit.sh", "-a", "-m", "bypass"])
        rc_p69, _op69, err_p69 = _run69c(["bash", "safe_commit.sh", "tracked.bin", "-m", "bypass2"])
        _rc_h69, out_h69, _eh69 = _run69c(["git", "cat-file", "-s", "HEAD:tracked.bin"])
        _run69c(["git", "add", "tracked.bin"])
        rc_s69b, _os69b, _es69b = _run69c(["bash", "safe_commit.sh", "-m", "staged big"])
        gate("G69 safe_commit拒-a与路径参数＋暂存大文件仍拦（safe_commit侧）",
             rc_ok69 == 0 and rc_a69 != 0 and "禁止" in err_a69
             and rc_p69 != 0 and "禁止" in err_p69
             and out_h69.strip() == "5" and rc_s69b != 0,
             f"正常提交 rc={rc_ok69}, -a拒={rc_a69}, 路径拒={rc_p69}, "
             f"HEAD大小={out_h69.strip()}, 暂存大文件拒={rc_s69b}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"回归用例集：{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过"
          + (f"；不过: {failed}" if failed else ""))
    if failed:
        return 1
    return check_baseline()


BASELINE_PATH = BASE / "data/regression_baseline.json"


def check_baseline() -> int:
    """双门槛的相对线：基线用例集只许经 --update-baseline 显式评审更新。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    names = [n.split(" ", 1)[0] + " " + n.split(" ", 1)[1].split("（")[0] if " " in n else n
             for n, _ok, _e in RESULTS]
    ids = [n.split(" ", 1)[0] for n, _ok, _e in RESULTS]
    if "--update-baseline" in sys.argv:
        BASELINE_PATH.write_text(json.dumps(
            {"gate_ids": ids, "gate_names": names,
             "set_at": datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
             "note": "经 --update-baseline 显式更新（=一次评审）"},
            ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"基线已更新：{len(ids)} 条用例（{', '.join(ids)}）")
        return 0
    if not BASELINE_PATH.exists():
        BASELINE_PATH.write_text(json.dumps(
            {"gate_ids": ids, "gate_names": names,
             "set_at": datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
             "note": "首次建立（2026-12-01 定稿第二批第 6 件）"},
            ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"基线首次建立：{len(ids)} 条用例")
        return 0
    base = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    base_ids = base.get("gate_ids", [])
    missing = [g for g in base_ids if g not in ids]
    added = [g for g in ids if g not in base_ids]
    if missing:
        print(f"[基线跌幅] 基线用例 {missing} 本轮没跑到——用例变少按失败计；"
              f"确属废除的先评审再 --update-baseline", file=sys.stderr)
        return 1
    if added:
        print(f"基线对照：新增用例 {added}（基线未含，评审后 --update-baseline 纳入）")
    else:
        print(f"基线对照：与基线 {len(base_ids)} 条一致，无跌幅")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(f"[失败] regression_gates 自身异常: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
