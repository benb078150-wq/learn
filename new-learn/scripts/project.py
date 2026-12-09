#!/usr/bin/env python3
"""Projection CLI: rebuild projections.db from events.db, print hashes, verify synthetic isolation."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from core.projections import compute_projection_hashes, rebuild_all, verify_synthetic_isolation
from core.runtime import get_runtime


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deterministic projection rebuild & verifier")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--rebuild", action="store_true", help="Drop and rebuild projections.db from events.db")
    parser.add_argument("--hashes", action="store_true", help="Compute global & per-table SHA256 digests")
    parser.add_argument("--verify-synthetic-isolation", action="store_true", help="Assert 0 synthetic rows across all 19 business tables")
    args = parser.parse_args(argv)

    ctx = get_runtime(args.data_dir)
    out: dict = {"env": ctx.env, "events_db": str(ctx.events_db), "projections_db": str(ctx.projections_db)}

    if args.rebuild:
        out["rebuild_counts"] = rebuild_all(ctx.events_db, ctx.projections_db)
    if args.hashes:
        g_hash, tbl_hashes = compute_projection_hashes(ctx.projections_db)
        out["global_sha256"] = g_hash
        out["table_sha256"] = tbl_hashes
    if args.verify_synthetic_isolation:
        violations = verify_synthetic_isolation(ctx.events_db, ctx.projections_db)
        out["synthetic_isolation_passed"] = len(violations) == 0
        out["synthetic_violations"] = violations
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if not violations else 1

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
