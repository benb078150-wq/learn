#!/usr/bin/env python3
"""金丝雀看门狗（2026-12-01 定稿第 5 件最小版，本机版）。

背景：QQ 监控瞎了 7 小时没人知道（S11）——定时任务死了/没跑，必须有东西出声。
做法：关键定时任务每次跑完在 data/canary_stamps.json 留一个时间戳；
看门狗按预期周期核对，超时或从没跑过就非零退出并逐项打印，
由看门狗 cron 把缺项报到主聊天。全绿时只打印一行。

覆盖边界（明说）：本机看门狗只能发现「机器还活着、任务死了」；
整机/VM 死了它跟着一起死——那一层要外部托管心跳（Healthchecks），
已建：muse-canary，2026-12-01 Ben 注册账号后接入，首心跳 up，
周期 12h＋宽限 3h，报警到 Ben 的 Gmail。

用法:
  canary.py stamp <job-id>     任务收尾时留戳
  canary.py check              核对全部预期任务，缺项退出码 1
  canary.py ping               向 Healthchecks 发心跳（托管版死人开关，2026-12-01
                               Ben 注册账号后接入；地址存 data/canary_config.json，
                               不进 Git）。看门狗每跑完一轮 check 就 ping 一次：
                               ping 只表示「看门狗还活着」，任务缺项照走主聊天报警。
                               整机/VM 死了 ping 就停，Healthchecks 超过周期+宽限
                               （12h+3h）没收到就发邮件到 Ben 的 Gmail。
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
STAMPS = BASE / "data/canary_stamps.json"

# job-id -> 最长允许间隔（小时）。留了宽限：日任务 26h、周任务 8 天、小时任务 3h。
# 例外（2026-12-03 Ben 拍板，盲检待裁 B7「只补两项」落地）：daily-closing-check
# 与 weekly-backup-learn-db 是 Ben 点名补盯的两项（静默失败后果最重：对账是兜底、
# 备份挂了没人知道），容忍按各自周期 1.5 倍——日任务 24h×1.5=36h、周任务
# 168h×1.5=252h。其余任务维持原宽限，不再扩围。
# 省 token 例外（2026-12-06 Ben 批准，Gemini 审阅成本节第 1、2 名落地）：
# dashboard-sync 夜间 00:00–07:00 停跑（任务书第 0 步自检退出），末戳 23:28 到
# 首戳 07:28 间隔 8h，容忍放宽到 9h；dagang-2027-watch 在 2027-02-21 恢复日检
# 前为周检（每周三），容忍按周任务口径 24*8，恢复日检时由恢复任务改回 26。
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
    """原子写文件（同目录临时文件 + fsync + os.replace；2026-12-06 P2-4）。"""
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
            # 无时区的时间戳能被 fromisoformat 解析、却会在相减时抛 TypeError；
            # 解析与算龄必须同在一个 try 里，单条坏戳只标该任务异常，
            # 不许拖垮整个 check（2026-12-07 审计 B19）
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
    cfg_path = BASE / "data/canary_config.json"
    if not cfg_path.exists():
        print("[失败] canary_config.json 不存在，托管心跳未配置", file=sys.stderr)
        return 1
    url = json.loads(cfg_path.read_text(encoding="utf-8")).get("healthchecks_ping_url")
    if not url:
        print("[失败] canary_config.json 里没有 healthchecks_ping_url", file=sys.stderr)
        return 1
    # 用 urllib 进程内发心跳，不再起 curl 子进程把私钥 URL 暴露在进程命令行（2026-12-06 P3-3）
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "learn-canary/1.0"})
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
