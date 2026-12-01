#!/usr/bin/env python3
"""门控回归测试（2026-12-01，定稿第二批「事故变回归用例集」第一版）。

把出过事的门控做成固定用例：改完系统跑一遍，全过才算没改坏。
全部用例在真实系统的临时副本上跑（scripts+data 拷贝、.venv 软链），不碰活账本。
每条用例对应一类已发生事故，注释里标了出处。

用法: .venv/bin/python scripts/regression_gates.py
退出码: 全过 0；任一不过 1（逐条打印 PASS/FAIL 与证据行）。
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
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"回归用例集：{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过"
          + (f"；不过: {failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        print(f"[失败] regression_gates 自身异常: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
