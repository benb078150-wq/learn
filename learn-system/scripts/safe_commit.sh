#!/bin/bash
# 本机等效提交门（2026-12-01）：本机 git 被运行环境在命令行层注入
# -c core.hookspath=/dev/null，任何钩子都不执行（平台安全设置，不绕过）。
# 本脚本先跑与 git-hooks/pre-commit 完全相同的 1MB 检查，通过了才 git commit。
# 用法: safe_commit.sh -m "说明" [其余 git commit 参数...]（放在仓库任意子目录均可）
# 越门: GIT_ALLOW_LARGE=1 safe_commit.sh ...（钩子内打印 [越门] 留痕）
set -e
ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
# 兼容独立 learn-system 仓（$ROOT/git-hooks/pre-commit）与骨架仓嵌套目录（$ROOT/learn-system/git-hooks/pre-commit）（2026-12-06 P1-3）
if [ -f "$ROOT/git-hooks/pre-commit" ]; then
  HOOK="$ROOT/git-hooks/pre-commit"
elif [ -f "$ROOT/learn-system/git-hooks/pre-commit" ]; then
  HOOK="$ROOT/learn-system/git-hooks/pre-commit"
else
  echo "[safe_commit] 找不到 git-hooks/pre-commit，已中止提交" >&2
  exit 1
fi
if ! bash "$HOOK"; then
  echo "[safe_commit] 大文件检查未通过，已中止提交" >&2
  exit 1
fi
exec git commit "$@"
