#!/usr/bin/env bash
# 专升本学习系统一键安装：建虚拟环境、装依赖、初始化账本数据库。
set -euo pipefail
cd "$(dirname "$0")/learn-system"
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
mkdir -p data/dict data/snapshots
.venv/bin/python scripts/learn.py init
.venv/bin/python scripts/learn.py snap
.venv/bin/python scripts/vocab.py init
echo "安装完成。日常命令见仓库 README 的速查表。"
echo "如需词典：把 ecdict.csv 放到 learn-system/data/dict/（见该目录说明）。"
echo "如需恢复个人数据：把 learn-data 仓库的 data/learning.db 与 data/vocab.db 复制到 learn-system/data/。"
