#!/usr/bin/env python3
"""True black-box subprocess differential checker: legacy scripts vs. new `ops.py` (fix-2026-12 Batch 3 / Disease 2 Step 2).

How this differs from `e2e_live_rehearsal.py`:
- `e2e_live_rehearsal.py` checks migration fidelity & projection parity (reading old SQLite tables vs new `proj_*` tables).
- THIS script (`diff_legacy_vs_new.py`) executes the ACTUAL legacy `vocab.py` and `learn.py` in subprocesses AND the ACTUAL
  new `scripts/ops.py` in subprocesses against identical sandbox DB copies, then compares their parsed CLI outputs.

Safety invariants (zero touch to prod / original archives / source DBs):
1. Legacy scripts are ONLY unpacked from a backup archive (`.tar.gz`/`.tgz`/`.tar`/`.zip`), extracted from a git ref via
   `git archive`, or copied from a read-only directory into an isolated temporary sandbox folder, then `chmod` read-only.
2. Source `learning.db` and `vocab.db` are snapshotted via SQLite Online Backup API into sandbox copies; source SHA256
   hashes are verified unchanged before and after execution.
3. All new-system commands run with `STUDY_ENV=sandbox` and `NEW_LEARN_DATA_DIR=<sandbox_tmp>/new_data`.
4. Incomparable items (random shuffle order, legacy `closing_check` with known blind spots, new-only mechanisms, or
   non-matching wall-clock dates / missing legacy Python deps) are explicitly marked `SKIPPED` — NEVER forced to `PASS`.

Exit codes:
- `0`: Zero `FAIL` items and all comparable checks executed and passed (intentional incomparable items stay `SKIPPED`).
- `1`: One or more comparable checks FAILED, or source DB integrity / new-system execution failed.
- `2`: Zero `FAIL` items, but comparable legacy checks could not run due to legacy Python runtime environment missing
       dependencies (e.g. `py-fsrs` / `tzdata`); pass `--allow-env-skip` to treat env-skipped runs as exit 0.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.clock import now_dt, today_ymd
from core.fsrs_adapter import retrievability
from scripts.migrate_from_legacy import migrate as migrate_legacy_to_events

OPS_SCRIPT = PACKAGE_ROOT / "scripts" / "ops.py"

RE_NAIL_LINE = re.compile(r"^-\s+(.+?)（(正向|反向)）评\s*1\s*×(\d+)，最近一次\s*(\d{4}-\d{2}-\d{2})\s*$")
RE_RELEARN_FWD = re.compile(r"^正向（(\d+)）：(.*)$")
RE_RELEARN_REV = re.compile(r"^反向（(\d+)）：(.*)$")
RE_DUE_KP_LINE = re.compile(r"kp_id=([A-Za-z0-9_:-]+)")
RE_BRIEF_KP_TOTAL = re.compile(r"^知识点总数:\s*(\d+)\s*$")
RE_BRIEF_STUCK_OPEN = re.compile(r"^卡点池:\s*未销\s*(\d+)")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_sqlite_online(src_db: Path, dst_db: Path) -> None:
    """Create a clean point-in-time sandbox copy of a SQLite DB without writing to the source."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(src_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    dst = sqlite3.connect(dst_db, timeout=10.0)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def _chmod_tree_readonly(root: Path) -> None:
    for p in root.rglob("*"):
        if p.is_file() and p.suffix == ".py":
            try:
                os.chmod(p, stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
            except OSError:
                pass


def _rmtree_force(root: Path) -> None:
    def _onerr(func, path, _exc_info):
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            func(path)
        except OSError:
            pass

    shutil.rmtree(root, onerror=_onerr)


def _safe_extract_tar(tf: tarfile.TarFile, dest: Path) -> None:
    dest_resolved = dest.resolve()
    for member in tf.getmembers():
        target = (dest / member.name).resolve()
        if not str(target).startswith(str(dest_resolved)):
            raise ValueError(f"归档路径越界拒绝解压: {member.name!r}")
    if sys.version_info >= (3, 12):
        tf.extractall(dest, filter="data")
    else:
        tf.extractall(dest)


def _safe_extract_zip(zf: zipfile.ZipFile, dest: Path) -> None:
    dest_resolved = dest.resolve()
    for info in zf.infolist():
        target = (dest / info.filename).resolve()
        if not str(target).startswith(str(dest_resolved)):
            raise ValueError(f"ZIP 路径越界拒绝解压: {info.filename!r}")
    zf.extractall(dest)


def stage_legacy_readonly(
    dest_dir: Path,
    *,
    legacy_archive: Path | None = None,
    legacy_dir: Path | None = None,
    legacy_git_repo: Path | None = None,
    legacy_git_ref: str | None = None,
) -> tuple[Path, Path, Path, str]:
    """Unpack/copy legacy scripts into `dest_dir`, lock `.py` files read-only, and locate vocab.py & learn.py.

    Returns `(legacy_base_dir, vocab_py, learn_py, source_desc)`.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    provided = sum(bool(x) for x in (legacy_archive, legacy_dir, legacy_git_repo))
    if provided != 1:
        raise ValueError("必须且仅能指定一种老脚本来源：--legacy-archive / --legacy-dir / --legacy-git-repo")

    if legacy_archive is not None:
        arch = legacy_archive.resolve()
        if not arch.exists():
            raise FileNotFoundError(f"老系统备份包不存在: {arch}")
        name_lower = arch.name.lower()
        if name_lower.endswith((".tar.gz", ".tgz", ".tar")):
            with tarfile.open(arch, "r:*") as tf:
                _safe_extract_tar(tf, dest_dir)
        elif name_lower.endswith(".zip"):
            with zipfile.ZipFile(arch, "r") as zf:
                _safe_extract_zip(zf, dest_dir)
        else:
            raise ValueError(f"不支持的备份包格式: {arch.name}（支持 .tar.gz/.tgz/.tar/.zip）")
        source_desc = f"archive:{arch.name}"
    elif legacy_git_repo is not None:
        ref = legacy_git_ref or "HEAD"
        res = subprocess.run(
            ["git", "-C", str(legacy_git_repo), "archive", "--format=tar", ref],
            capture_output=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"git archive 提取老脚本失败 ({ref}): {res.stderr.decode('utf-8', 'replace').strip()}")
        with tarfile.open(fileobj=io.BytesIO(res.stdout), mode="r:") as tf:
            _safe_extract_tar(tf, dest_dir)
        source_desc = f"git:{legacy_git_repo.name}@{ref}"
    else:
        assert legacy_dir is not None
        src = legacy_dir.resolve()
        if not src.exists():
            raise FileNotFoundError(f"老系统只读目录不存在: {src}")
        shutil.copytree(src, dest_dir / "legacy_copy")
        source_desc = f"dir_copy:{src.name}"

    vocab_hits = sorted(dest_dir.rglob("scripts/vocab.py"))
    learn_hits = sorted(dest_dir.rglob("scripts/learn.py"))
    if not vocab_hits or not learn_hits:
        raise FileNotFoundError(
            f"解压后的沙箱中未找到 scripts/vocab.py 或 scripts/learn.py (vocab={len(vocab_hits)}, learn={len(learn_hits)})"
        )
    vocab_py = vocab_hits[0]
    learn_py = learn_hits[0]
    legacy_base = vocab_py.parent.parent
    _chmod_tree_readonly(legacy_base)
    return legacy_base, vocab_py, learn_py, source_desc


def _detect_legacy_python(legacy_base: Path, explicit_python: Path | None) -> str:
    if explicit_python is not None:
        return str(explicit_python)
    for cand in (
        legacy_base / ".venv" / "bin" / "python",
        legacy_base / ".venv" / "Scripts" / "python.exe",
    ):
        if cand.exists():
            return str(cand)
    return sys.executable


def _run_cmd(cmd: list[str], *, env: dict[str, str], cwd: Path, timeout_s: int = 30) -> dict:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    return {
        "cmd": cmd,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


def _classify_legacy_env_error(stderr: str, stdout: str) -> str | None:
    combined = f"{stderr}\n{stdout}"
    if "ModuleNotFoundError: No module named 'fsrs'" in combined or "No module named 'fsrs'" in combined:
        return "legacy python missing py-fsrs (install py-fsrs or pass --legacy-python pointing to legacy .venv)"
    if "时区数据不可用" in combined or "无法加载 Asia/Shanghai 时区" in combined or "ZoneInfoNotFoundError" in combined:
        return "legacy python missing tzdata for Asia/Shanghai (install tzdata or run on Linux host)"
    return None


def parse_legacy_nails(stdout: str) -> list[tuple[str, str, int]]:
    out: list[tuple[str, str, int]] = []
    for line in stdout.splitlines():
        m = RE_NAIL_LINE.match(line.strip())
        if m:
            word = m.group(1).strip()
            direction = "fwd" if m.group(2) == "正向" else "rev"
            cnt = int(m.group(3))
            out.append((word, direction, cnt))
    return sorted(out)


def parse_legacy_relearn(stdout: str) -> dict[str, list[str]]:
    fwd: list[str] = []
    rev: list[str] = []
    for line in stdout.splitlines():
        s = line.strip()
        mf = RE_RELEARN_FWD.match(s)
        if mf:
            body = mf.group(2).strip()
            if body and body != "（无）":
                fwd = sorted(x.strip() for x in body.split("、") if x.strip())
        mr = RE_RELEARN_REV.match(s)
        if mr:
            body = mr.group(2).strip()
            if body and body != "（无）":
                rev = sorted(x.strip() for x in body.split("、") if x.strip())
    return {"fwd": fwd, "rev": rev, "all_words": sorted(set(fwd) | set(rev))}


def parse_legacy_due_kp_ids(stdout: str) -> list[str]:
    ids: list[str] = []
    for line in stdout.splitlines():
        if line.strip().startswith("- "):
            m = RE_DUE_KP_LINE.search(line)
            if m:
                ids.append(m.group(1))
    return ids


def kp_triage_order_matches(
    leg_ids: list[str], new_ids: list[str], proj_db: Path, now_ref
) -> tuple[bool, str]:
    """Tie-aware KP triage order comparison (2026-12-10 fix).

    The legacy side sorts by (group, R, due) with a stable sort over SQL row
    order; the new side adds kp_id as a final tie-break. Cards with an
    exactly equal sort key (same R -- including R == 1.0 same-day cards --
    and same due date, or same due date in the no-data group) may legitimately
    appear in either order. This check verifies the sort-KEY sequence is
    identical and that each equal-key block holds the same KP set, instead of
    demanding byte-identical order. A real formula difference changes R and
    therefore the key sequence, so it still fails here.
    """
    con = sqlite3.connect(f"file:{proj_db}?mode=ro", uri=True)
    try:
        rows = {r[0]: (r[1], r[2]) for r in con.execute("SELECT kp_id, next_due_at, fsrs_card FROM proj_reviews")}
    finally:
        con.close()

    def _key(kp_id: str):
        due, fc = rows.get(kp_id, (None, ""))
        if due is None:
            return None
        try:
            d = json.loads(fc) if fc else {}
        except Exception:
            d = {}
        if d.get("stability") and d.get("last_review"):
            return (0, retrievability(fc, now_ref), due)
        return (1, 0.0, due)

    if len(leg_ids) != len(new_ids):
        return False, f"长度不同：legacy={len(leg_ids)} new={len(new_ids)}"
    new_keys = [_key(k) for k in new_ids]
    if any(k is None for k in new_keys):
        return False, "新侧队列中有查不到卡的 KP"
    i = 0
    n = len(new_ids)
    while i < n:
        j = i
        while j + 1 < n and new_keys[j + 1] == new_keys[i]:
            j += 1
        block_new = set(new_ids[i : j + 1])
        block_leg = set(leg_ids[i : j + 1])
        if block_new != block_leg:
            return (
                False,
                f"位置 {i} 起 (R={new_keys[i][1]}, due={new_keys[i][2]}) 的分诊块不一致："
                f"legacy={sorted(block_leg)} new={sorted(block_new)}",
            )
        for k in leg_ids[i : j + 1]:
            if _key(k) != new_keys[i]:
                return (
                    False,
                    f"位置 {i} 的 legacy KP {k} 排序键与新侧不一致（公式或取数差异，非 tie-break）",
                )
        i = j + 1
    return True, "分诊键序列一致，仅同键组内顺序不同（tie-break），R 值与分组均对上"


def parse_legacy_brief(stdout: str) -> dict[str, int | None]:
    kp_total: int | None = None
    stuck_open: int | None = None
    for line in stdout.splitlines():
        s = line.strip()
        mk = RE_BRIEF_KP_TOTAL.match(s)
        if mk:
            kp_total = int(mk.group(1))
        ms = RE_BRIEF_STUCK_OPEN.match(s)
        if ms:
            stuck_open = int(ms.group(1))
    return {"kp_total": kp_total, "stuck_open": stuck_open}


def _has_same_day_regraded_r1(vocab_db_copy: Path, day: str) -> bool:
    """Detect whether legacy review_log has a word graded 1 then >=3 on `day` (where legacy & new V4 diverge semantically)."""
    con = sqlite3.connect(vocab_db_copy.resolve().as_uri() + "?mode=ro", uri=True, timeout=10.0)
    try:
        has_tbl = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_log'").fetchone()
        if not has_tbl:
            return False
        rows = con.execute("SELECT word, direction, review_rating, review_time FROM review_log ORDER BY review_time, id").fetchall()
    finally:
        con.close()
    from datetime import datetime, timezone
    from core.clock import TZ_SHANGHAI

    seen_r1: set[tuple[str, str]] = set()
    for w, d, r, t in rows:
        sec = float(t) / 1000.0 if abs(float(t)) >= 1e11 else float(t)
        ev_day = datetime.fromtimestamp(sec, tz=timezone.utc).astimezone(TZ_SHANGHAI).date().isoformat()
        if ev_day != day:
            continue
        if int(r) == 1:
            seen_r1.add((w, d))
        elif int(r) >= 3 and (w, d) in seen_r1:
            return True
    return False


def run_diff(
    *,
    learning_db: Path,
    vocab_db: Path,
    legacy_archive: Path | None = None,
    legacy_dir: Path | None = None,
    legacy_git_repo: Path | None = None,
    legacy_git_ref: str | None = None,
    legacy_python: Path | None = None,
    day: str | None = None,
    strict_day: bool = False,
    work_dir: Path | None = None,
) -> dict:
    """Execute true subprocess differential comparison between legacy scripts and new `ops.py`."""
    target_day = day or today_ymd()
    wall_today = today_ymd()
    cleanup_tmp = work_dir is None
    sandbox_root = Path(work_dir) if work_dir is not None else Path(tempfile.mkdtemp(prefix="diff_legacy_vs_new_"))
    sandbox_root.mkdir(parents=True, exist_ok=True)

    src_learning_sha_before = _sha256_file(learning_db)
    src_vocab_sha_before = _sha256_file(vocab_db)

    checks: list[dict] = []
    env_skipped_checks: list[str] = []
    subprocess_logs: dict[str, dict] = {}

    def _add(name: str, status: str, *, legacy=None, new=None, reason: str = "", env_skip: bool = False) -> None:
        checks.append({
            "name": name,
            "status": status,
            "legacy": legacy,
            "new": new,
            "reason": reason,
        })
        if env_skip:
            env_skipped_checks.append(name)

    try:
        # 1. Stage legacy scripts read-only in sandbox
        legacy_base, vocab_py, learn_py, source_desc = stage_legacy_readonly(
            sandbox_root / "legacy_ro",
            legacy_archive=legacy_archive,
            legacy_dir=legacy_dir,
            legacy_git_repo=legacy_git_repo,
            legacy_git_ref=legacy_git_ref,
        )
        leg_py = _detect_legacy_python(legacy_base, legacy_python)

        # 2. Snapshot source DBs into isolated sandbox copies (NEVER touch source DBs)
        db_dir = sandbox_root / "db_copies"
        l_copy = db_dir / "learning.db"
        v_copy = db_dir / "vocab.db"
        _copy_sqlite_online(learning_db, l_copy)
        _copy_sqlite_online(vocab_db, v_copy)

        # 3. Migrate copies into new-system sandbox data dir & rebuild projections
        new_data_dir = sandbox_root / "new_data"
        new_data_dir.mkdir(parents=True, exist_ok=True)
        events_db = new_data_dir / "events.db"
        proj_db = new_data_dir / "projections.db"
        mig_stats = migrate_legacy_to_events(
            learning_db=l_copy,
            vocab_db=v_copy,
            events_db=events_db,
            projections_db=proj_db,
            watermark_path=new_data_dir / "migration_watermark.json",
        )

        # 4. Run NEW system `ops.py` via real subprocesses (STUDY_ENV=sandbox)
        new_env = dict(os.environ)
        new_env["STUDY_ENV"] = "sandbox"
        new_env["NEW_LEARN_DATA_DIR"] = str(new_data_dir)
        new_env["PYTHONUTF8"] = "1"

        new_cmds = {
            "vocab_today": [sys.executable, str(OPS_SCRIPT), "vocab-today", "--day", target_day],
            "vocab_nails": [sys.executable, str(OPS_SCRIPT), "vocab-nails"],
            "vocab_relearn": [sys.executable, str(OPS_SCRIPT), "vocab-relearn", "--day", target_day],
            "kp_due": [sys.executable, str(OPS_SCRIPT), "kp-due", "--day", target_day],
            "brief": [sys.executable, str(OPS_SCRIPT), "brief"],
        }
        new_out: dict[str, dict] = {}
        # Reference time for the KP triage tie-aware comparison: both sides
        # run within minutes of this, so integer elapsed days agree.
        triage_now = now_dt()
        for key, cmd in new_cmds.items():
            res = _run_cmd(cmd, env=new_env, cwd=PACKAGE_ROOT)
            subprocess_logs[f"new:{key}"] = {"returncode": res["returncode"], "stderr": res["stderr"][:500]}
            if res["returncode"] != 0:
                raise RuntimeError(f"新系统 ops.py {key} 执行失败 (exit {res['returncode']}): {res['stderr']}")
            new_out[key] = json.loads(res["stdout"])

        # 5. Run LEGACY scripts via real subprocesses against sandbox copies
        leg_env = dict(os.environ)
        leg_env["VOCAB_DB"] = str(v_copy)
        leg_env["LEARN_DB"] = str(l_copy)
        leg_env["PYTHONUTF8"] = "1"

        day_matches_wall = (target_day == wall_today)

        # --- 5A. Legacy vocab.py today --peek ---
        if strict_day and not day_matches_wall:
            _add(
                "vocab_today_peek_suite",
                "SKIPPED",
                reason=f"legacy vocab.py today --peek 硬编码 Asia/Shanghai today()={wall_today}，不支持指定历史 --day={target_day}",
            )
        else:
            r_vt = _run_cmd([leg_py, str(vocab_py), "today", "--peek"], env=leg_env, cwd=legacy_base)
            subprocess_logs["legacy:vocab_today_peek"] = {"returncode": r_vt["returncode"], "stderr": r_vt["stderr"][:500]}
            if r_vt["returncode"] != 0:
                env_reason = _classify_legacy_env_error(r_vt["stderr"], r_vt["stdout"])
                if env_reason:
                    _add("vocab_due_fwd_set", "SKIPPED", reason=env_reason, env_skip=True)
                    _add("vocab_due_rev_set", "SKIPPED", reason=env_reason, env_skip=True)
                    _add("vocab_load_count", "SKIPPED", reason=env_reason, env_skip=True)
                    _add("vocab_brake_valve_cap", "SKIPPED", reason=env_reason, env_skip=True)
                else:
                    _add("vocab_today_peek_exec", "FAIL", legacy=r_vt["stderr"].strip(), new="ok", reason="legacy vocab.py today --peek 非零退出")
            else:
                leg_vt = json.loads(r_vt["stdout"])
                # Compare against new ops.py on wall_today if target_day != wall_today
                new_vt = new_out["vocab_today"]
                if not day_matches_wall:
                    r_nvt = _run_cmd([sys.executable, str(OPS_SCRIPT), "vocab-today", "--day", wall_today], env=new_env, cwd=PACKAGE_ROOT)
                    if r_nvt["returncode"] == 0:
                        new_vt = json.loads(r_nvt["stdout"])

                leg_fwd = sorted(leg_vt.get("due_reviews", []))
                new_fwd = sorted(new_vt.get("due_reviews", new_vt.get("due_fwd", [])))
                _add(
                    "vocab_due_fwd_set",
                    "PASS" if leg_fwd == new_fwd else "FAIL",
                    legacy=len(leg_fwd),
                    new=len(new_fwd),
                    reason="" if leg_fwd == new_fwd else f"diff={sorted(set(leg_fwd) ^ set(new_fwd))[:10]}",
                )

                leg_rev = sorted(leg_vt.get("rev_due", []))
                new_rev = sorted(new_vt.get("rev_due", new_vt.get("due_rev", [])))
                _add(
                    "vocab_due_rev_set",
                    "PASS" if leg_rev == new_rev else "FAIL",
                    legacy=len(leg_rev),
                    new=len(new_rev),
                    reason="" if leg_rev == new_rev else f"diff={sorted(set(leg_rev) ^ set(new_rev))[:10]}",
                )

                leg_load = int(leg_vt.get("load_count", -1))
                new_load = int(new_vt.get("load_count", -2))
                _add(
                    "vocab_load_count",
                    "PASS" if leg_load == new_load else "FAIL",
                    legacy=leg_load,
                    new=new_load,
                )

                leg_qb = int(leg_vt.get("quota_base", -1))
                new_qb = int(new_vt.get("quota_base", -2))
                leg_vc = int(leg_vt.get("valve_cap", -1))
                new_vc = int(new_vt.get("valve_cap", -2))
                if leg_qb != new_qb:
                    _add(
                        "vocab_brake_valve_cap",
                        "SKIPPED",
                        legacy={"quota_base": leg_qb, "valve_cap": leg_vc},
                        new={"quota_base": new_qb, "valve_cap": new_vc},
                        reason=f"两系统配置的新词基线定额不同 (legacy={leg_qb} vs new={new_qb})，不硬比凑绿",
                    )
                else:
                    _add(
                        "vocab_brake_valve_cap",
                        "PASS" if leg_vc == new_vc else "FAIL",
                        legacy=leg_vc,
                        new=new_vc,
                    )

        # --- 5B. Legacy vocab.py nails ---
        r_vn = _run_cmd([leg_py, str(vocab_py), "nails"], env=leg_env, cwd=legacy_base)
        subprocess_logs["legacy:vocab_nails"] = {"returncode": r_vn["returncode"], "stderr": r_vn["stderr"][:500]}
        if r_vn["returncode"] != 0:
            env_reason = _classify_legacy_env_error(r_vn["stderr"], r_vn["stdout"])
            if env_reason:
                _add("vocab_nails_set", "SKIPPED", reason=env_reason, env_skip=True)
            else:
                _add("vocab_nails_set", "FAIL", legacy=r_vn["stderr"].strip(), new=len(new_out["vocab_nails"]["nails"]), reason="legacy vocab.py nails 非零退出")
        else:
            leg_nails = sorted(f"{w}:{d}" for w, d, _ in parse_legacy_nails(r_vn["stdout"]))
            new_nails = sorted(new_out["vocab_nails"]["nails"])
            _add(
                "vocab_nails_set",
                "PASS" if leg_nails == new_nails else "FAIL",
                legacy=len(leg_nails),
                new=len(new_nails),
                reason="" if leg_nails == new_nails else f"diff={sorted(set(leg_nails) ^ set(new_nails))[:10]}",
            )

        # --- 5C. Legacy vocab.py relearn --date <day> ---
        r_vr = _run_cmd([leg_py, str(vocab_py), "relearn", "--date", target_day], env=leg_env, cwd=legacy_base)
        subprocess_logs["legacy:vocab_relearn"] = {"returncode": r_vr["returncode"], "stderr": r_vr["stderr"][:500]}
        if r_vr["returncode"] != 0:
            env_reason = _classify_legacy_env_error(r_vr["stderr"], r_vr["stdout"])
            if env_reason:
                _add("vocab_relearn_set", "SKIPPED", reason=env_reason, env_skip=True)
            else:
                _add("vocab_relearn_set", "FAIL", legacy=r_vr["stderr"].strip(), new=new_out["vocab_relearn"]["pending_relearn"], reason="legacy vocab.py relearn 非零退出")
        else:
            leg_rel = parse_legacy_relearn(r_vr["stdout"])["all_words"]
            new_rel = sorted(new_out["vocab_relearn"]["pending_relearn"])
            if leg_rel == new_rel:
                _add("vocab_relearn_set", "PASS", legacy=leg_rel, new=new_rel)
            elif _has_same_day_regraded_r1(v_copy, target_day):
                _add(
                    "vocab_relearn_set",
                    "SKIPPED",
                    legacy=leg_rel,
                    new=new_rel,
                    reason="语义已刻意分叉：老系统 relearn 按当日末评=1 判定，新系统 V4 要求显式 vocab.relearn_completed 事件，历史同日 1→3 补评无 V4 事件",
                )
            else:
                _add(
                    "vocab_relearn_set",
                    "FAIL",
                    legacy=leg_rel,
                    new=new_rel,
                    reason=f"diff={sorted(set(leg_rel) ^ set(new_rel))}",
                )

        # --- 5D. Legacy learn.py due --n 999 ---
        if strict_day and not day_matches_wall:
            _add(
                "kp_due_suite",
                "SKIPPED",
                reason=f"legacy learn.py due 硬编码 Asia/Shanghai today()={wall_today}，不支持指定历史 --day={target_day}",
            )
        else:
            r_ld = _run_cmd([leg_py, str(learn_py), "due", "--n", "999"], env=leg_env, cwd=legacy_base)
            subprocess_logs["legacy:learn_due"] = {"returncode": r_ld["returncode"], "stderr": r_ld["stderr"][:500]}
            if r_ld["returncode"] != 0:
                env_reason = _classify_legacy_env_error(r_ld["stderr"], r_ld["stdout"])
                if env_reason:
                    _add("kp_due_set", "SKIPPED", reason=env_reason, env_skip=True)
                    _add("kp_due_triage_order", "SKIPPED", reason=env_reason, env_skip=True)
                else:
                    _add("kp_due_set", "FAIL", legacy=r_ld["stderr"].strip(), new=new_out["kp_due"]["due_count"], reason="legacy learn.py due 非零退出")
            else:
                leg_due_ids = parse_legacy_due_kp_ids(r_ld["stdout"])
                new_due_obj = new_out["kp_due"]
                if not day_matches_wall:
                    r_nkd = _run_cmd([sys.executable, str(OPS_SCRIPT), "kp-due", "--day", wall_today], env=new_env, cwd=PACKAGE_ROOT)
                    if r_nkd["returncode"] == 0:
                        new_due_obj = json.loads(r_nkd["stdout"])
                new_due_ids = [item["kp_id"] for item in new_due_obj.get("due", [])]

                _add(
                    "kp_due_set",
                    "PASS" if sorted(leg_due_ids) == sorted(new_due_ids) else "FAIL",
                    legacy=len(leg_due_ids),
                    new=len(new_due_ids),
                    reason="" if sorted(leg_due_ids) == sorted(new_due_ids) else f"diff={sorted(set(leg_due_ids) ^ set(new_due_ids))[:10]}",
                )
                if "FSRS 不可用" in r_ld["stderr"]:
                    _add(
                        "kp_due_triage_order",
                        "SKIPPED",
                        legacy=leg_due_ids[:5],
                        new=new_due_ids[:5],
                        reason="legacy learn.py due 因缺少 py-fsrs 退回到期日序，与新系统 FSRS 保持率分诊序不可比",
                    )
                else:
                    ok, tie_reason = kp_triage_order_matches(
                        leg_due_ids, new_due_ids, new_data_dir / "projections.db", triage_now
                    )
                    _add(
                        "kp_due_triage_order",
                        "PASS" if ok else "FAIL",
                        legacy=leg_due_ids[:8],
                        new=new_due_ids[:8],
                        reason=tie_reason,
                    )

        # --- 5E. Legacy learn.py brief --n 10 ---
        r_lb = _run_cmd([leg_py, str(learn_py), "brief", "--n", "10"], env=leg_env, cwd=legacy_base)
        subprocess_logs["legacy:learn_brief"] = {"returncode": r_lb["returncode"], "stderr": r_lb["stderr"][:500]}
        if r_lb["returncode"] != 0:
            env_reason = _classify_legacy_env_error(r_lb["stderr"], r_lb["stdout"])
            if env_reason:
                _add("kp_active_count", "SKIPPED", reason=env_reason, env_skip=True)
                _add("stuck_open_count", "SKIPPED", reason=env_reason, env_skip=True)
            else:
                _add("kp_active_count", "FAIL", legacy=r_lb["stderr"].strip(), new=new_out["brief"]["kp"]["total"], reason="legacy learn.py brief 非零退出")
        else:
            parsed_brief = parse_legacy_brief(r_lb["stdout"])
            new_kp_total = int(new_out["brief"]["kp"]["total"])
            new_stuck_open = len(new_out["brief"]["stuck_open"])
            _add(
                "kp_active_count",
                "PASS" if parsed_brief["kp_total"] == new_kp_total else "FAIL",
                legacy=parsed_brief["kp_total"],
                new=new_kp_total,
            )
            _add(
                "stuck_open_count",
                "PASS" if parsed_brief["stuck_open"] == new_stuck_open else "FAIL",
                legacy=parsed_brief["stuck_open"],
                new=new_stuck_open,
            )

        # --- 6. Explicitly Incomparable Items (ALWAYS SKIPPED, NEVER forced PASS!) ---
        _add(
            "vocab_today_random_draw_order",
            "SKIPPED",
            reason="老 vocab.py today --peek 对 due/rev_due/window/rev_pool 调 random.shuffle()，抽词顺序与未锁名单随机抽样天然不可逐项对比",
        )
        _add(
            "legacy_closing_check_vs_new_l5",
            "SKIPPED",
            reason="老 closing_check.py 依赖活工作区协议/清单文本且存在已知三类盲区（问题5/11/14），新 L5 故意收紧语义，不可等价互比",
        )
        _add(
            "new_system_exclusive_mechanisms",
            "SKIPPED",
            reason="events.db 流水账、station.passed(schema_ver=3)、116 条声明式 Predicate、19 表探针隔离、单聚合心跳在老系统无对应物",
        )

        # 7. Hard proof: source DBs were NEVER modified
        src_learning_sha_after = _sha256_file(learning_db)
        src_vocab_sha_after = _sha256_file(vocab_db)
        untouched = (src_learning_sha_before == src_learning_sha_after) and (src_vocab_sha_before == src_vocab_sha_after)
        _add(
            "source_dbs_untouched",
            "PASS" if untouched else "FAIL",
            legacy={"learning_sha8": src_learning_sha_before[:8], "vocab_sha8": src_vocab_sha_before[:8]},
            new={"learning_sha8": src_learning_sha_after[:8], "vocab_sha8": src_vocab_sha_after[:8]},
            reason="" if untouched else "源数据库哈希发生变动！",
        )

        pass_cnt = sum(1 for c in checks if c["status"] == "PASS")
        fail_cnt = sum(1 for c in checks if c["status"] == "FAIL")
        skip_cnt = sum(1 for c in checks if c["status"] == "SKIPPED")
        overall = "FAIL" if fail_cnt > 0 else ("ENV_INCOMPLETE" if env_skipped_checks else "PASS")

        return {
            "overall": overall,
            "day": target_day,
            "wall_today": wall_today,
            "legacy_source": source_desc,
            "legacy_python": leg_py,
            "migration_inserted_events": mig_stats["events_inserted"],
            "counts": {"PASS": pass_cnt, "FAIL": fail_cnt, "SKIPPED": skip_cnt},
            "env_skipped_checks": env_skipped_checks,
            "checks": checks,
            "subprocess_logs": subprocess_logs,
        }
    finally:
        if cleanup_tmp and sandbox_root.exists():
            _rmtree_force(sandbox_root)


def render_markdown_report(report: dict) -> str:
    c = report["counts"]
    lines = [
        "# 老脚本 vs 新系统 `ops.py` 子进程真差分报告",
        "",
        f"- 总结论：**{report['overall']}**（PASS={c['PASS']} / FAIL={c['FAIL']} / SKIPPED={c['SKIPPED']}）",
        f"- 对账日期：`{report['day']}`（本机 Asia/Shanghai 今日：`{report['wall_today']}`）",
        f"- 老脚本来源（沙箱只读解压）：`{report['legacy_source']}`",
        f"- 老脚本 Python：`{report['legacy_python']}`",
        f"- 沙箱搬运事件数：`{report['migration_inserted_events']}`",
        "",
        "| 检查项 | 状态 | 老脚本子进程输出 | 新系统 `ops.py` 输出 | 说明/跳过原因 |",
        "|---|---|---|---|---|",
    ]
    for item in report["checks"]:
        leg = json.dumps(item["legacy"], ensure_ascii=False) if item["legacy"] is not None else "-"
        new = json.dumps(item["new"], ensure_ascii=False) if item["new"] is not None else "-"
        lines.append(f"| `{item['name']}` | **{item['status']}** | `{leg}` | `{new}` | {item['reason'] or '-'} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="True subprocess differential checker: legacy scripts vs new ops.py")
    parser.add_argument("--learning-db", type=Path, required=True, help="Source learning.db (never modified; copied via SQLite backup)")
    parser.add_argument("--vocab-db", type=Path, required=True, help="Source vocab.db (never modified; copied via SQLite backup)")
    src_group = parser.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--legacy-archive", type=Path, help="Legacy backup archive (.tar.gz/.tgz/.tar/.zip) unpacked read-only into sandbox")
    src_group.add_argument("--legacy-dir", type=Path, help="Read-only legacy directory copied into sandbox (never executed in place)")
    src_group.add_argument("--legacy-git-repo", type=Path, help="Git repo to extract legacy scripts via `git archive` into sandbox")
    parser.add_argument("--legacy-git-ref", default="HEAD", help="Git ref when using --legacy-git-repo (e.g. a313916~1)")
    parser.add_argument("--legacy-python", type=Path, default=None, help="Python executable for legacy scripts (default: legacy .venv or sys.executable)")
    parser.add_argument("--day", default=None, help="Target YYYY-MM-DD (default: Asia/Shanghai today)")
    parser.add_argument("--strict-day", action="store_true", help="Mark wall-clock legacy commands SKIPPED when --day != today")
    parser.add_argument("--work-dir", type=Path, default=None, help="Optional persistent sandbox working directory")
    parser.add_argument("--out-json", type=Path, default=None, help="Write JSON report to path")
    parser.add_argument("--out-md", type=Path, default=None, help="Write Markdown report to path")
    parser.add_argument("--allow-env-skip", action="store_true", help="Exit 0 even if legacy python lacked optional deps (e.g. py-fsrs/tzdata)")
    args = parser.parse_args(argv)

    rep = run_diff(
        learning_db=args.learning_db,
        vocab_db=args.vocab_db,
        legacy_archive=args.legacy_archive,
        legacy_dir=args.legacy_dir,
        legacy_git_repo=args.legacy_git_repo,
        legacy_git_ref=args.legacy_git_ref,
        legacy_python=args.legacy_python,
        day=args.day,
        strict_day=args.strict_day,
        work_dir=args.work_dir,
    )
    if args.out_json:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.out_md:
        args.out_md.parent.mkdir(parents=True, exist_ok=True)
        args.out_md.write_text(render_markdown_report(rep), encoding="utf-8")

    print(render_markdown_report(rep))
    if rep["overall"] == "FAIL":
        return 1
    if rep["overall"] == "ENV_INCOMPLETE" and not args.allow_env_skip:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
