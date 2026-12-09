#!/usr/bin/env python3
"""金丝雀看门狗（新系统移植版，Step 6 接线 2026-12-09）。

与旧 learn-system/scripts/canary.py 逐项同口径移植：
- EXPECTED 预期表一字未改（job-id -> 最长允许间隔小时）；
- stamp/check/ping 三个子命令与退出码语义不变（stamp 未登记=1、回读不一致=2；
  check 缺项=1、全绿=0；ping 失败=1）。
差别只有落点：戳文件在新系统 data/canary_stamps.json（初始状态由旧
canary_stamps.json 只读迁入，2026-12-09）；ping 地址只读新系统自己的
config/prod_endpoints.json（healthchecks_ping_url），不再读旧 canary_config.json。
本脚本是新系统侧的留戳真源；旧 canary.py 随旧树封存，不再执行。
"""
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")
STAMPS = BASE / "data" / "canary_stamps.json"
ENDPOINTS = BASE / "config" / "prod_endpoints.json"

# job-id -> 最长允许间隔（小时）。与旧版 EXPECTED 逐项一致（移植时不许改值）：
# 日任务 26h、周任务 8 天、小时任务 3h 的宽限口径；daily-closing-check 与
# weekly-backup-learn-db 按各自周期 1.5 倍（36h / 252h，2026-12-03 Ben 拍板补盯）；
# dashboard-sync 夜间停跑放宽到 9h、dagang-2027-watch 周检 24*8（2026-12-06 省 token 例外，
# 2027-02-21 恢复日检时由恢复任务改回 26）。
EXPECTED = {
    "dashboard-sync": 9,
    "daily-closing-check": 36,
    "daily-todo-refresh": 26,
    "dagang-2027-watch": 24 * 8,
    "weekly-backup-learn-db": 252,
    "weekly-memory-tidy": 24 * 8,
}


def load_stamps() -> dict:
    if not STAMPS.exists():
        return {}
    try:
        data = json.loads(STAMPS.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[失败] canary_stamps.json 损坏，无法解析: {e}", file=sys.stderr)
        sys.exit(2)
    if not isinstance(data, dict):
        print(f"[失败] canary_stamps.json 格式损坏：顶层应为对象，收到 {type(data).__name__}", file=sys.stderr)
        sys.exit(2)
    return data


def _atomic_write_text(path: Path, text: str):
    """原子写文件（同目录临时文件 + fsync + os.replace；与旧版同口径）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def cmd_stamp(job: str) -> int:
    if job not in EXPECTED:
        print(f"[失败] 未登记的任务 {job}，先在 EXPECTED 里登记预期周期", file=sys.stderr)
        return 1
    stamps = load_stamps()
    stamps[job] = datetime.now(TZ).isoformat(timespec="seconds")
    _atomic_write_text(STAMPS, json.dumps(stamps, ensure_ascii=False, indent=1))
    back = load_stamps()
    if back.get(job) != stamps[job]:
        print(f"[失败] canary_stamps.json 写入回读不一致（{job}）", file=sys.stderr)
        return 2
    print(f"[金丝雀] {job} 已留戳 {stamps[job]}")
    return 0


def cmd_check() -> int:
    now = datetime.now(TZ)
    stamps = load_stamps()
    dead = []
    for job, max_h in EXPECTED.items():
        raw = stamps.get(job)
        if not raw:
            dead.append(f"{job}: 从没留过戳（没跑过，或还没接入留戳）")
            continue
        try:
            last = datetime.fromisoformat(raw)
            if last.tzinfo is None:
                raise ValueError("缺时区偏移")
            age_h = (now - last).total_seconds() / 3600
        except Exception:
            dead.append(f"{job}: 时间戳读不出来或缺少时区（{raw}）")
            continue
        if age_h > max_h:
            dead.append(f"{job}: 已 {age_h:.1f} 小时没跑（上限 {max_h} 小时，上次 {raw}）")
    if dead:
        print(f"[金丝雀报警] {len(dead)} 个定时任务疑似死了/没跑:")
        for d in dead:
            print(" -", d)
        return 1
    print(f"[金丝雀] {len(EXPECTED)} 个定时任务都活着（{now.isoformat(timespec='seconds')}）")
    return 0


def cmd_ping() -> int:
    if not ENDPOINTS.exists():
        print("[失败] prod_endpoints.json 不存在，托管心跳未配置", file=sys.stderr)
        return 1
    url = json.loads(ENDPOINTS.read_text(encoding="utf-8")).get("healthchecks_ping_url")
    if not url:
        print("[失败] prod_endpoints.json 里没有 healthchecks_ping_url", file=sys.stderr)
        return 1
    # 进程内发心跳，不起子进程、不把 URL 暴露在命令行（与旧版 P3-3 同口径）
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "learn-canary-next/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status >= 400:
                print(f"[失败] 心跳发送失败: HTTP {resp.status}", file=sys.stderr)
                return 1
    except urllib.error.URLError as e:
        print(f"[失败] 心跳发送失败: {e}", file=sys.stderr)
        return 1
    except Exception as e:
        print(f"[失败] 心跳发送失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(f"[金丝雀] 心跳已发送（{datetime.now(TZ).isoformat(timespec='seconds')}）")
    return 0


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "stamp":
            sys.exit(cmd_stamp(sys.argv[2]))
        if len(sys.argv) == 2 and sys.argv[1] == "check":
            sys.exit(cmd_check())
        if len(sys.argv) == 2 and sys.argv[1] == "ping":
            sys.exit(cmd_ping())
        print(__doc__)
        sys.exit(2)
    except SystemExit:
        raise
    except Exception as e:
        print(f"[失败] canary 自身异常: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
