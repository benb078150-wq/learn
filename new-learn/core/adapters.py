"""Unified external I/O adapters with hard STUDY_ENV=sandbox stub isolation (v1.3 Section 6.1).

In sandbox mode, ALL 6 external channels hit local disk stubs under `ctx.stubs_dir`
so the entire system runs 100% offline with zero accidental writes to Notion,
GitHub data repos, Healthchecks, exam websites, or live chats.

Prod wiring (Step 6 second half, 2026-12-09):
- Healthchecks: real HTTP ping; URL read at runtime from config/prod_endpoints.json
  (local-only file, never committed). ok -> POST base URL; fail -> POST base + "/fail".
- ChatOutbox: appends to data/chat_outbox.jsonl (drained & delivered by the main agent).
- GitRemote: local bare repos under PACKAGE_ROOT/remotes (git init --bare -b main).
- ExamSite: read-only GET of public exam-authority pages (URLs in prod_endpoints.json).
- Notion: payload-file layer ONLY — writes records identical in shape to the sandbox
  stub under data/notion_payloads/; the real Notion push still goes through the
  already-verified cron route (dashboard-sync / daily-todo-refresh). This adapter
  does NOT talk to the Notion API.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .clock import now_iso_ms
from .runtime import PACKAGE_ROOT, RuntimeContext, SandboxViolationError, write_stub_record

PROD_ENDPOINTS_PATH = PACKAGE_ROOT / "config" / "prod_endpoints.json"
PROD_REMOTES_DIR = PACKAGE_ROOT / "remotes"


def _load_prod_endpoints() -> dict:
    try:
        return json.loads(PROD_ENDPOINTS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise AdapterFaultError(f"prod 端点配置读不到（{PROD_ENDPOINTS_PATH}）：{e}") from e


class AdapterFaultError(RuntimeError):
    """Raised when an external adapter fails (or hits an injected sandbox fault)."""


class NotionAdapter:
    """Reads/writes Notion pages (每日待办 / 每周要做) with SHA256 verification."""

    def __init__(self, ctx: RuntimeContext):
        self.ctx = ctx
        # sandbox: stubs/notion; prod: data/notion_payloads (payload-file layer, see module docstring)
        self._dir = ctx.stubs_dir / "notion" if ctx.is_sandbox else ctx.data_dir / "notion_payloads"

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
        # prod: payload-file layer (same record shape as sandbox stub); real Notion
        # delivery stays on the verified cron route — NOT a Notion API call.
        if self.ctx.is_sandbox and self._consume_fault(page_id):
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
        p = self._page_path(page_id)
        if not p.exists():
            return None
        return json.loads(p.read_text(encoding="utf-8"))


class GitRemoteAdapter:
    """Manages sandbox bare Git remotes (`stubs/remotes/<name>.git`) for real fetch/push/ls-remote."""

    def __init__(self, ctx: RuntimeContext):
        self.ctx = ctx
        # sandbox: stubs/remotes; prod: PACKAGE_ROOT/remotes (local bare repos only)
        self._dir = ctx.stubs_dir / "remotes" if ctx.is_sandbox else PROD_REMOTES_DIR

    def ensure_bare_remote(self, name: str) -> Path:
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
        if remote_url.startswith(("http://", "https://", "git@", "ssh://")):
            # sandbox: hard violation; prod: this adapter is local-remotes only
            # (GitHub pushes go through the github-upload connector, never here).
            if self.ctx.is_sandbox:
                raise SandboxViolationError(f"沙箱模式禁止直接操作远端网络仓: {remote_url}")
            raise AdapterFaultError(f"prod GitRemote 仅允许本地裸仓路径，拒绝网络远端: {remote_url}")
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
        # prod: real HTTP ping. URL comes from local-only config/prod_endpoints.json
        # (never logged/printed). ok -> POST base; fail -> POST base + "/fail".
        base = (_load_prod_endpoints().get("healthchecks_ping_url") or "").strip()
        if not base:
            raise AdapterFaultError("prod_endpoints.json 缺 healthchecks_ping_url，Healthchecks 无法投递")
        url = base if ok else base.rstrip("/") + "/fail"
        # GET 打法与旧 canary.py 已验通路径一致（本机出口代理下 POST 曾实测超时）；
        # summary/missing_count 只留本地记录，不随 ping 外发。
        req = urllib.request.Request(url, headers={"User-Agent": "learn-system-next/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                rec["http_status"] = resp.status
        except urllib.error.HTTPError as e:
            raise AdapterFaultError(f"Healthchecks ping 返回 HTTP {e.code}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise AdapterFaultError(f"Healthchecks ping 投递失败：{e}") from e
        return rec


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
            # prod: read-only GET of a public exam-authority page (no login).
            # Unknown slug / HTTP failure / network failure -> loud AdapterFaultError.
            urls = _load_prod_endpoints().get("exam_site_urls") or {}
            url = urls.get(slug)
            if not url:
                raise AdapterFaultError(f"prod_endpoints.json 未配置考试院页面 slug: {slug!r}")
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (learn-system-next exam watch)"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as e:
                raise AdapterFaultError(f"考试院页面 GET 返回 HTTP {e.code}（slug={slug}）") from e
            except (urllib.error.URLError, TimeoutError) as e:
                raise AdapterFaultError(f"考试院页面 GET 失败（slug={slug}）：{e}") from e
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
        # prod: append to data/chat_outbox.jsonl (same record shape as sandbox stub);
        # the main agent drains this file and performs the actual chat delivery.
        self.ctx.data_dir.mkdir(parents=True, exist_ok=True)
        target = self.ctx.data_dir / "chat_outbox.jsonl"
        with open(target, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, allow_nan=False) + "\n")
        return rec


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
