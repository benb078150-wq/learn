"""Unified external I/O adapters with hard STUDY_ENV=sandbox stub isolation (v1.3 Section 6.1).

In sandbox mode, ALL 6 external channels hit local disk stubs under `ctx.stubs_dir`
so the entire system runs 100% offline with zero accidental writes to Notion,
GitHub data repos, Healthchecks, exam websites, or live chats.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .clock import now_iso_ms
from .runtime import RuntimeContext, SandboxViolationError, write_stub_record


class AdapterFaultError(RuntimeError):
    """Raised when an external adapter fails (or hits an injected sandbox fault)."""


class NotionAdapter:
    """Reads/writes Notion pages (每日待办 / 每周要做) with SHA256 verification."""

    def __init__(self, ctx: RuntimeContext):
        self.ctx = ctx
        self._dir = ctx.stubs_dir / "notion"

    def _page_path(self, page_id: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in page_id)
        return self._dir / f"{safe}.json"

    def set_fault(self, page_id: str, fail_times: int) -> None:
        if not self.ctx.is_sandbox:
            raise SandboxViolationError("仅允许在 sandbox 模式注入故障")
        self._dir.mkdir(parents=True, exist_ok=True)
        fpath = self._dir / f".fault_{page_id}.json"
        fpath.write_text(json.dumps({"remaining": int(fail_times)}), encoding="utf-8")

    def _consume_fault(self, page_id: str) -> bool:
        fpath = self._dir / f".fault_{page_id}.json"
        if not fpath.exists():
            return False
        data = json.loads(fpath.read_text(encoding="utf-8"))
        rem = int(data.get("remaining", 0))
        if rem > 0:
            fpath.write_text(json.dumps({"remaining": rem - 1}), encoding="utf-8")
            return True
        return False

    def write_page(self, page_id: str, content: str) -> dict:
        if not self.ctx.is_sandbox:
            raise NotImplementedError("prod Notion API 适配器需在 Step 6 切换前接入真实凭证")
        if self._consume_fault(page_id):
            raise AdapterFaultError(f"sandbox Notion 注入超时故障: page={page_id}")
        self._dir.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        rec = {
            "page_id": page_id,
            "content": content,
            "sha256": sha,
            "updated_at": now_iso_ms(),
        }
        self._page_path(page_id).write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        return rec

    def read_page(self, page_id: str) -> dict | None:
        if not self.ctx.is_sandbox:
            raise NotImplementedError("prod Notion API 适配器需在 Step 6 切换前接入真实凭证")
        p = self._page_path(page_id)
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))


class GitRemoteAdapter:
    """Manages sandbox bare Git remotes (`stubs/remotes/<name>.git`) for real fetch/push/ls-remote."""

    def __init__(self, ctx: RuntimeContext):
        self.ctx = ctx
        self._dir = ctx.stubs_dir / "remotes"

    def ensure_bare_remote(self, name: str) -> Path:
        if not self.ctx.is_sandbox:
            raise SandboxViolationError("ensure_bare_remote 仅允许在 sandbox 模式调用")
        bare = self._dir / f"{name}.git"
        if not bare.exists():
            bare.mkdir(parents=True, exist_ok=True)
            res = subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], capture_output=True, text=True)
            if res.returncode != 0:
                raise AdapterFaultError(f"初始化沙箱裸仓失败: {res.stderr}")
            subprocess.run(
                ["git", "-C", str(bare), "symbolic-ref", "HEAD", "refs/heads/main"],
                check=True,
                capture_output=True,
                text=True,
            )
        return bare

    def ls_remote_head(self, remote_url: str, branch: str = "main") -> str | None:
        if self.ctx.is_sandbox and remote_url.startswith(("http://", "https://", "git@", "ssh://")):
            raise SandboxViolationError(f"沙箱模式禁止直接操作远端网络仓: {remote_url}")
        res = subprocess.run(
            ["git", "ls-remote", "--heads", remote_url, branch],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            raise AdapterFaultError(f"git ls-remote 失败: {res.stderr.strip()}")
        line = res.stdout.strip().splitlines()
        if not line:
            return None
        return line[0].split()[0]


class HealthchecksAdapter:
    """Single aggregated external dead-man's switch (v1.3 Revision Item 4: strictly 1 check)."""

    def __init__(self, ctx: RuntimeContext):
        self.ctx = ctx

    def ping(self, *, ok: bool, summary: str, missing_count: int = 0, announced_drill: bool = False) -> dict:
        rec = {
            "ts": now_iso_ms(),
            "endpoint": "GET /" if ok else "POST /fail",
            "status": "ok" if ok else "fail",
            "external_check_count": 1,
            "missing_count": int(missing_count),
            "announced_drill": bool(announced_drill),
            "summary": summary,
        }
        if self.ctx.is_sandbox:
            write_stub_record(self.ctx, "healthchecks", rec)
            return rec
        raise NotImplementedError("prod Healthchecks HTTP 投递需在 Step 6 切换时注入真实 URL")


class ExamSiteAdapter:
    """Reads exam authority pages from local HTML fixtures in sandbox mode."""

    def __init__(self, ctx: RuntimeContext):
        self.ctx = ctx
        self._dir = ctx.stubs_dir / "exam_site"

    def write_fixture(self, slug: str, html: str) -> Path:
        if not self.ctx.is_sandbox:
            raise SandboxViolationError("write_fixture 仅允许在 sandbox 模式调用")
        self._dir.mkdir(parents=True, exist_ok=True)
        p = self._dir / f"{slug}.html"
        p.write_text(html, encoding="utf-8")
        return p

    def fetch_html(self, slug: str) -> str:
        if not self.ctx.is_sandbox:
            raise NotImplementedError("prod 考试院 HTTP 抓取需在 Step 6 启用")
        p = self._dir / f"{slug}.html"
        if not p.exists():
            raise AdapterFaultError(f"沙箱考试院夹具不存在: {p}")
        return p.read_text(encoding="utf-8")


class ChatOutboxAdapter:
    """Writes main-chat / study-session messages to local outbox JSONL in sandbox mode."""

    def __init__(self, ctx: RuntimeContext):
        self.ctx = ctx
        self._dir = ctx.stubs_dir / "chat_outbox"

    def send(self, chat_id: str, text: str, *, kind: str = "notice", metadata: dict | None = None) -> dict:
        rec = {
            "ts": now_iso_ms(),
            "chat_id": chat_id,
            "kind": kind,
            "text": text,
            "metadata": metadata or {},
        }
        if self.ctx.is_sandbox:
            self._dir.mkdir(parents=True, exist_ok=True)
            safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in chat_id)
            target = self._dir / f"{safe}.jsonl"
            with open(target, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, allow_nan=False) + "\n")
            return rec
        raise NotImplementedError("prod 对话投递需接入真实 chat.send_message 通道")


@dataclass(frozen=True)
class AdapterBundle:
    ctx: RuntimeContext
    notion: NotionAdapter
    git_remote: GitRemoteAdapter
    healthchecks: HealthchecksAdapter
    exam_site: ExamSiteAdapter
    chat: ChatOutboxAdapter


def get_adapters(ctx: RuntimeContext) -> AdapterBundle:
    return AdapterBundle(
        ctx=ctx,
        notion=NotionAdapter(ctx),
        git_remote=GitRemoteAdapter(ctx),
        healthchecks=HealthchecksAdapter(ctx),
        exam_site=ExamSiteAdapter(ctx),
        chat=ChatOutboxAdapter(ctx),
    )
