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
# 堵 -a/路径参数绕过（2026-12-07 审计 B06）：本脚本在 git commit 之前手动跑
# pre-commit，而钩子只查暂存区（git diff --cached）；git commit -a 或
# git commit <路径> 会把未暂存的大文件直接带入提交、钩子看到空暂存区放行。
# 故这类参数在跑钩子之前就拒：先 git add 暂存、让钩子查得到，再走本脚本。
for arg in "$@"; do
  case "$arg" in
    -a|--all|-i|--include|-o|--only)
      echo "[safe_commit] 禁止用 $arg 绕过暂存区大文件检查，请先 git add 后再提交" >&2
      exit 1
      ;;
  esac
done
skip_next=0
for arg in "$@"; do
  if [ "$skip_next" = 1 ]; then skip_next=0; continue; fi
  case "$arg" in
    -m|-F|-C|-c|-t|-u|--message|--file|--reuse-message|--reedit-message|--template|--author|--date|--cleanup|--untracked-files)
      skip_next=1 ;;
    --)
      echo "[safe_commit] 禁止通过路径参数绕过暂存区大文件检查，请先 git add 后再提交" >&2
      exit 1 ;;
    -*) ;;
    *)
      echo "[safe_commit] 禁止直接传路径参数 ($arg) 绕过暂存区检查，请先 git add 后再提交" >&2
      exit 1 ;;
  esac
done
if ! bash "$HOOK"; then
  echo "[safe_commit] 大文件检查未通过，已中止提交" >&2
  exit 1
fi
exec git commit "$@"
