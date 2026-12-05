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


def make_copy() -> Path:
    tmp = Path(tempfile.mkdtemp(prefix="learn-regression-"))
    shutil.copytree(BASE / "scripts", tmp / "scripts")
    (tmp / "data").mkdir()
    for f in ["learning.db", "vocab.db", "tiers.csv", "exam_freq_original.csv",
              "new_word_quota.json", "new_word_quota.json.bak"]:
        src = BASE / "data" / f
        if src.exists():
            shutil.copy2(src, tmp / "data" / f)
    os.symlink(BASE / ".venv", tmp / ".venv")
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

        # G13 判定门（2026-12-02 晚「抢跑」事故：Ben 答对菱形，Muse 没给判定
        # 就跳下一格）：副本里今天已有 attempt（G12 刚造了一条）而判定记录为 0，
        # 收尾对账必须报 verdict_gap；用 verdict_gate.py hit 把判定记录补到与
        # attempt 等数后，verdict_gap 必须消失。本门只卡记录数对不对得上，
        # 判定内容对不对仍靠人，不许假装全自动。
        c = sqlite3.connect(tmp / "data/learning.db")
        n_att = c.execute("SELECT COUNT(*) FROM attempts WHERE substr(created_at, 1, 10) = ?",
                          (today_str,)).fetchone()[0]
        c.close()
        rc1, out1, _e = run(py, ["scripts/closing_check.py"], tmp)
        hit_ok = True
        for i in range(n_att):
            rc_h, out_h, _e = run(py, ["scripts/verdict_gate.py", "hit",
                                       f"回归测试判定{i + 1}", "right"], tmp)
            hit_ok = hit_ok and rc_h == 0 and "[回读]" in out_h
        rc2, out2, _e = run(py, ["scripts/closing_check.py"], tmp)
        gate("G13 判定门拦缺/补齐放行", n_att > 0 and "verdict_gap" in out1
             and hit_ok and "verdict_gap" not in out2,
             f"attempt={n_att}, 缺判定检出={'verdict_gap' in out1}, "
             f"补齐后消失={'verdict_gap' not in out2}")

        # G15 判定坏行不堵后续判定（2026-12-03 盲检 B10 修：旧版 hit 复用严格读，
        # 一行坏行会让此后每次 hit 都失败）：先落一条好判定，再手写一行坏行，
        # 此后 hit 必须照常成功（容忍读核对本次写入），count 仍须因坏行报错（严格审计）。
        rc_h1, out_h1, _e = run(py, ["scripts/verdict_gate.py", "hit",
                                     "回归测试判定-坏行前", "right"], tmp)
        vdir = tmp / "data/verdict_log"
        vfiles = sorted(vdir.glob("*.jsonl")) if vdir.exists() else []
        bad_appended = False
        if vfiles:
            with vfiles[-1].open("a", encoding="utf-8") as f:
                f.write('{"broken": \n')
            bad_appended = True
        rc_h2, out_h2, _e = run(py, ["scripts/verdict_gate.py", "hit",
                                     "回归测试判定-坏行后", "right"], tmp)
        rc_c, _oc, _ec = run(py, ["scripts/verdict_gate.py", "count"], tmp)
        gate("G15 判定坏行不堵 hit、count 仍报错", rc_h1 == 0 and bad_appended
             and rc_h2 == 0 and "[回读]" in out_h2 and rc_c != 0,
             f"首 hit rc={rc_h1}, 坏行已追加={bad_appended}, 坏行后 hit rc={rc_h2}, count rc={rc_c}")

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
        kp18 = c.execute("SELECT kp_id FROM knowledge_points WHERE status != '已归档' LIMIT 1").fetchone()[0]
        c.close()

        def _att18(q):
            return json.dumps({"event": "attempt", "kp_id": kp18, "question": q,
                               "answer": "x", "result": "right"}, ensure_ascii=False)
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
        qdir = tmp / "quota_fixtures"
        qdir.mkdir()
        proto20 = qdir / "proto.md"
        cron20 = qdir / "cron.md"
        notion20 = qdir / "notion.md"
        _marker = "<!-- weekly-quota:begin -->\n（待生成）\n<!-- weekly-quota:end -->\n"
        proto20.write_text("# 协议占位\n" + _marker, encoding="utf-8")
        cron20.write_text("# 任务书占位\n" + _marker, encoding="utf-8")
        (tmp / "data/weekly_quota.json").write_text(json.dumps(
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
        (tmp / "data/weekly_quota.json").write_text("{broken json", encoding="utf-8")
        rc_bk, _obk, _ebk = run(py, ["scripts/quota_sync.py", "--check"], tmp, env_extra=env20)
        restored20 = False
        try:
            restored20 = json.loads((tmp / "data/weekly_quota.json").read_text(
                encoding="utf-8")).get("effective_date") == "2026-12-03"
        except Exception:
            restored20 = False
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
