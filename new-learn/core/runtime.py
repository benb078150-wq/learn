"""Runtime mode switch (STUDY_ENV=sandbox|prod) and physical external stub guard.

In sandbox mode, ANY attempt to load real production URLs/tokens or point at
production paths aborts immediately (exit 2) so sandbox runs can never leak
external writes to Notion, GitHub data repos, Healthchecks, or live chats.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PACKAGE_ROOT / "config"
FLOWS_DIR = CONFIG_DIR / "flows"

FORBIDDEN_PROD_ENV_IN_SANDBOX = (
    "HEALTHCHECKS_PING_URL",
    "NOTION_API_TOKEN",
    "NOTION_TOKEN",
    "PROD_CHAT_TOKEN",
)


class SandboxViolationError(RuntimeError):
    """Raised when sandbox mode detects production credentials or forbidden targets."""


@dataclass(frozen=True)
class RuntimeContext:
    env: str
    data_dir: Path
    events_db: Path
    projections_db: Path
    stubs_dir: Path

    @property
    def is_sandbox(self) -> bool:
        return self.env == "sandbox"


FORBIDDEN_PROD_DATA_DIRS_IN_SANDBOX = (
    "/workspace/learn-system/data",  # 旧活系统
    "/workspace/learn-system-next/data",  # 新活系统（prod）
)


def _assert_sandbox_clean(data_dir: Path) -> None:
    for key in FORBIDDEN_PROD_ENV_IN_SANDBOX:
        val = os.environ.get(key, "").strip()
        if val and not val.startswith("stub://"):
            print(
                f"[严重失败] STUDY_ENV=sandbox 下检测到生产凭证环境变量 {key}，已中止防误写！",
                file=sys.stderr,
            )
            sys.exit(2)
    resolved = str(data_dir.resolve()).replace("\\", "/").lower()
    if any(forbidden in resolved for forbidden in FORBIDDEN_PROD_DATA_DIRS_IN_SANDBOX):
        print(
            f"[严重失败] STUDY_ENV=sandbox 禁止指向活系统数据目录: {data_dir}",
            file=sys.stderr,
        )
        sys.exit(2)


def get_runtime(data_dir: Path | str | None = None) -> RuntimeContext:
    """Resolve runtime context. Defaults to sandbox mode unless STUDY_ENV=prod."""
    env = os.environ.get("STUDY_ENV", "sandbox").strip().lower()
    if env not in ("sandbox", "prod"):
        raise ValueError(f"STUDY_ENV 必须是 sandbox 或 prod，收到: {env!r}")

    if data_dir is not None:
        ddir = Path(data_dir)
    elif os.environ.get("NEW_LEARN_DATA_DIR"):
        ddir = Path(os.environ["NEW_LEARN_DATA_DIR"])
    else:
        ddir = PACKAGE_ROOT / ("sandbox/data" if env == "sandbox" else "data")

    if env == "sandbox":
        _assert_sandbox_clean(ddir)

    stubs_dir = Path(os.environ.get("NEW_LEARN_STUBS_DIR") or (ddir.parent / "stubs"))
    events_db = Path(os.environ.get("NEW_LEARN_EVENTS_DB") or (ddir / "events.db"))
    projections_db = Path(os.environ.get("NEW_LEARN_PROJ_DB") or (ddir / "projections.db"))
    return RuntimeContext(
        env=env,
        data_dir=ddir,
        events_db=events_db,
        projections_db=projections_db,
        stubs_dir=stubs_dir,
    )


def write_stub_record(ctx: RuntimeContext, stub_name: str, record: dict) -> Path:
    """Append a structured stub record in sandbox mode (never sends real external I/O)."""
    if not ctx.is_sandbox:
        raise SandboxViolationError("write_stub_record 仅允许在 sandbox 模式调用")
    ctx.stubs_dir.mkdir(parents=True, exist_ok=True)
    target = ctx.stubs_dir / f"{stub_name}.jsonl"
    line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
    with open(target, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())
    return target
