#!/bin/bash
# 本机等效提交门（2026-12-01）：本机 git 被运行环境在命令行层注入
# -c core.hookspath=/dev/null，任何钩子都不执行（平台安全设置，不绕过）。
# 本脚本先跑与 git-hooks/pre-commit 完全相同的 1MB 检查，通过了才 git commit。
# 用法: safe_commit.sh -m "说明" [其余 git commit 参数...]（放在仓库任意子目录均可）
# 越门: GIT_ALLOW_LARGE=1 safe_commit.sh ...（钩子内打印 [越门] 留痕）
set -e
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
if ! bash "$ROOT/git-hooks/pre-commit"; then
  echo "[safe_commit] 大文件检查未通过，已中止提交" >&2
  exit 1
fi
exec git commit "$@"
