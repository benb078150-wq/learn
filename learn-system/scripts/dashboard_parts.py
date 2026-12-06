#!/usr/bin/env python3
"""把 data/dashboard.json 切成可分段推送的段文件 + 清单。

分段推（Ben 2026-12-03 批准试行）：整份快照约 22KB 经 invoke_action 推送时
间歇性被参数校验截断（报缺 slug），改走复习空间的新动作：
  syncDashboardPart {sync_id, part, data} 逐段暂存（同段重推覆盖，幂等）
  syncDashboardCommit {sync_id, parts} 校验段齐全后拼装写入正式快照
段大小上限 8000 字节（紧凑 JSON；2026-12-06 由 6000 上调，见 LIMIT 注释），语文等大科按行顺序切多块。

用法：.venv/bin/python scripts/dashboard_parts.py
输出：data/dashboard_parts/manifest.json + p0.json、p1.json…（每段一个文件）
stdout 打印清单摘要；输入缺失/损坏/单行超限时非零退出并报错（失败必须出声）。
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "data" / "dashboard.json"
OUT_DIR = ROOT / "data" / "dashboard_parts"
LIMIT = 8000  # 每段紧凑 JSON 字节上限。原 6000 是 2026-12-03 的保守口径；
# 2026-12-06 20:28 实证 core 段涨到 6030（只超 30 字节）把同步拦停，
# 而单次整推被截断的实测点在约 22KB。8000 距 22KB 仍有 2.7 倍余量，
# 且空间只认一个 core 段、不能靠再拆 core 解决（见 syncDashboardPart 动作口径）。
# 若某字段单体超过上限，仍按失败大声报错，不许静默截断。


def compact_bytes(obj) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def chunk_rows(rows):
    """按行顺序贪心切块，每块紧凑字节数 <= LIMIT；单行超限直接报错。"""
    chunks, cur = [], []
    for row in rows:
        if compact_bytes([row]) > LIMIT:
            raise ValueError(f"单行 KP 紧凑体积超过 {LIMIT} 字节上限，无法切段：{row!r:.100}")
        if cur and compact_bytes(cur + [row]) > LIMIT:
            chunks.append(cur)
            cur = []
        cur.append(row)
    if cur:
        chunks.append(cur)
    return chunks


def main() -> int:
    if not SRC.exists():
        print(f"[失败] 找不到 {SRC}，先跑 dashboard_export.py", file=sys.stderr)
        return 1
    try:
        snap = json.loads(SRC.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        print(f"[失败] dashboard.json 读不进来：{e}", file=sys.stderr)
        return 1

    sync_id = snap.get("generated_at")
    if not sync_id:
        print("[失败] 快照缺 generated_at，不能当 sync_id", file=sys.stderr)
        return 1
    kp = snap.get("kp") or {}
    by_subject = kp.get("by_subject")
    if not isinstance(by_subject, dict):
        print("[失败] 快照缺 kp.by_subject，分段无从切起", file=sys.stderr)
        return 1
    # by_subject == {} 是合法的空库快照（2026-12-07 审计 B12）：只切 core 段，
    # 不许把「一个 KP 都没有」误判成快照损坏

    core = {k: v for k, v in snap.items() if k != "kp"}
    core["kp"] = {k: v for k, v in kp.items() if k != "by_subject"}
    if compact_bytes(core) > LIMIT:
        print(f"[失败] core 段 {compact_bytes(core)} 字节超过上限 {LIMIT}，需再拆 core", file=sys.stderr)
        return 1

    parts = [("core", core)]
    for subject, rows in by_subject.items():
        for i, chunk in enumerate(chunk_rows(rows)):
            parts.append((f"kp_{subject}#{i}", chunk))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for old in OUT_DIR.glob("*.json"):
        old.unlink()
    manifest = {"sync_id": sync_id, "parts": []}
    for idx, (name, data) in enumerate(parts):
        fname = f"p{idx}.json"
        (OUT_DIR / fname).write_text(
            json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )
        manifest["parts"].append({"part": name, "file": fname, "bytes": compact_bytes(data)})
    (OUT_DIR / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    total = sum(p["bytes"] for p in manifest["parts"])
    print(f"[切段] sync_id={sync_id} 共 {len(parts)} 段，合计 {total} 字节")
    for p in manifest["parts"]:
        print(f"  {p['part']}: {p['bytes']} 字节 -> data/dashboard_parts/{p['file']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
