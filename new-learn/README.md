# `new-learn`（Ben 专升本学习系统 · 重建版 v1.3）

> 严格按《新系统建造方案文档（v1.3）》实施；本仓 **仅存代码与配置，严禁任何学习数据或 `.db` 文件入仓**。

## 模块总览（全量 11 条工作流 ＋ 新件窗口 ＝ 69 站）

1. **薄共用底座（`new-learn/core/`）**：
   - `events.py` / `projections.py` / `gate.py` / `handoff.py` / `upcasters.py` / `runtime.py` / `clock.py`
   - `adapters.py`（6 大外部 I/O 沙箱物理测试桩）、`sweeper.py`（闹钟扫账、条件预期事件、当周课表避让与 `if-then` 提问门）、`station_metrics.py`、`fsrs_adapter.py`（词评 1 拉回当天、KP 14 天封顶与保持率分诊）
2. **机器可读站点表与登记簿（`new-learn/config/`）**：
   - `config/flows/registry.json` + 12 份流 JSON（严格 69 站）、`expected_events.json`（15 项含 `trigger_condition`）、`schedules.json`（16 个活机定时任务）、`component_registry.json`、`runtime.json`
3. **11 条流 ＋ 新件窗口运行引擎（`new-learn/flows/`）**：
   - 宪法与系统运维：`rules_flow.py` (R1–R5)、`syschange_flow.py` (X1–X6)、`intake_flow.py` (N1–N4)
   - 内部学习主块：`vocab_flow.py` (V1–V7)、`kp_flow.py` (K1–K7)、`stuck_flow.py` (S1–S6)、`session_flow.py` (L1–L6)、`weekly_flow.py` (W1–W6)
   - 外部服务圈：`materials_flow.py` (M1–M6)、`sync_flow.py` (Y1–Y5)、`backup_flow.py` (B1–B5)、`watch_flow.py` (D1–D6)
4. **验收、演练与迁移工具（`new-learn/scripts/`）**：
   - `check_flow_graph.py`：必过档第 1 项站图静态检查
   - `verify_mandatory_gates.py`：v1.3 必过档 8 项总验（①②⑤⑥⑦⑧⑩⑮）
   - `simulate_replay.py`：虚拟时钟 14 天快进回放 ＋ 最笨随机丢单版模拟 Ben ＋ 8 类沙箱混沌故障注入
   - `e2e_live_rehearsal.py`：活库只读副本端到端演练（L1→L6→Y1–Y5）＋ 旧表 vs 新投影搬运保真核对报告（不调老脚本；真行为差分见后续 `diff_legacy_vs_new.py`）
   - `migrate_from_legacy.py` / `reconcile_migration.py` / `project.py` / `extract_contracts.py` / `audit_legacy_data.py`

## 一键验证命令（全程 `STUDY_ENV=sandbox`，零外网写入）

```bash
# 1. 站图静态检查（必过档第 1 项）
python new-learn/scripts/check_flow_graph.py

# 2. 全量单元测试（Batch 1-5）
STUDY_ENV=sandbox python -m unittest discover -s new-learn/tests -v

# 3. 必过档 8 项总验
STUDY_ENV=sandbox python new-learn/scripts/verify_mandatory_gates.py

# 4. 虚拟时钟回放 + 8 类混沌故障演习
STUDY_ENV=sandbox python new-learn/scripts/simulate_replay.py

# 5. 活库新鲜副本端到端演练 + 旧表/新投影搬运保真核对（输出放仓外目录；不调老脚本）
STUDY_ENV=sandbox python new-learn/scripts/e2e_live_rehearsal.py \
  --learning-db <fresh_copy>/learning.db \
  --vocab-db <fresh_copy>/vocab.db \
  --exam-freq-csv learn-system/data/exam_freq_original.csv \
  --out-dir /tmp/new-learn-rehearsal \
  --day 2026-12-09
```
