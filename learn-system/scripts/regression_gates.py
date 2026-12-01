#!/usr/bin/env python3
"""门控回归测试（2026-12-01，定稿第二批「事故变回归用例集」第一版）。

把出过事的门控做成固定用例：改完系统跑一遍，全过才算没改坏。
全部用例在真实系统的临时副本上跑（scripts+data 拷贝、.venv 软链），不碰活账本。
每条用例对应一类已发生事故，注释里标了出处。

用法: .venv/bin/python scripts/regression_gates.py [--update-baseline]
退出码: 全过 0；任一不过 1（逐条打印 PASS/FAIL 与证据行）。

用例与事故的对位（2026-12-01 事故标注，goals/goal/hidden_files/事故标注-2026-12-01.md）：
G1/G2↔S8 评分静默丢失、G3/G4↔S13 门控死锁、G5↔S12 enrich 吞失败、
G6↔S15/S16 复验零落账、G7↔S1 解析卷顶原卷、G8↔S9 假 0。
24 件事故里能拦 5 件、能报警 3 件都在本用例集或对账/扫描覆盖内；
其余 16 件是行为层事故（读题/读引用/会话执行），没有代码判据，
只在标注报告里作人工清单，不许假装自动化。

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
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
RESULTS = []


def gate(name, ok, evidence=""):
    RESULTS.append((name, ok, evidence))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {evidence}" if evidence else ""))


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
    for f in ["learning.db", "vocab.db", "tiers.csv", "exam_freq_original.csv"]:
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
        rc, out, _ = run(py, ["scripts/dashboard_export.py"], tmp)
        total = None
        if rc == 0:
            total = json.loads((tmp / "data/dashboard.json").read_text(encoding="utf-8"))["kp"]["total"]
        gate("G8 仪表盘导出对账", rc == 0 and total == 249, f"rc={rc}, kp_total={total}")

        # G9 新词刹车阀（门控登记第 3 位，盘点第二版点名未验）：负载 >180 时新词必须为 0
        c = sqlite3.connect(tmp / "data/vocab.db")
        today_str = run(py, ["-c", "from datetime import date; print(date.today().isoformat())"], tmp)[1].strip()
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
