# `new-learn`（Ben 专升本学习系统 · 重建版 v1.3 · 第一批底座交付）

> 严格按《新系统建造方案文档（v1.3）》实施；本仓 **仅存代码与配置，严禁任何学习数据或 `.db` 文件入仓**。

## 第一批交付范围（Batch 1）

1. **薄共用底座（`new-learn/core/`）**：
   - `events.py`：单写方只追加事件流水账 `events.db`（WAL + 跨平台文件锁 + 另开只读连接回读校验 + 禁 NaN/Infinity + 禁止绕过 `gate` 直写 `station.passed` + 第一天写死 `is_synthetic` / `payload.synthetic` 隔离标记 + 4 组降级机制预留字段）。
   - `projections.py`：`projections.db` 全量确定性重建、`compute_projection_hashes()` 全表校验和，以及 `verify_synthetic_isolation()` 对全部 19 张业务投影表逐表断言 0 探针污染。
   - `gate.py`：唯一过站盖章机 `TransitionGate`，强制校验站点表放行凭证、分支合法性、显式自报项计数与 `cross_checkable` 边界，并物理拒绝在学习站/核对站（`auto_heal=false`）挂载自愈器。
   - `handoff.py`：跨流/跨对话交接单（`open -> acked -> fulfilled`）。
   - `upcasters.py`：事件只升版本不原地改结构 + 链式向上转换。
   - `runtime.py` & `clock.py`：`STUDY_ENV=sandbox|prod` 物理隔离开关（沙箱检出生产凭证即 `exit 2` 自杀）+ 本地测试桩写入 + `Asia/Shanghai` 与虚拟时钟。
2. **机器可读站点表与登记簿（`new-learn/config/`）**：
   - `config/flows/registry.json` + 12 份流 JSON（11 条主工作流 65 站 + 新件窗口 4 站 = **严格 69 站**），每站完整定义五格（进站条件 / 站内动作 / 放行凭证 / 超时处置 / 岔口条件）、`auto_heal`、`poka_yoke_level`、`slo_reserved`。
   - `config/expected_events.json`：15 条预期事件登记簿（带 `trigger_condition` 区分无条件周期与条件触发，按真实节奏设周期并含头 7 天收紧宽限）。
   - `config/component_registry.json` & `config/runtime.json`。
3. **必过档静态检查与幂等搬运/四层对账（`new-learn/scripts/`）**：
   - `check_flow_graph.py`：站图 7 项静态检查（69 站红线、无死胡同、超时有终点、凭证有生产者、预期事件有生产者/消费者/触发条件、零孤儿站、自愈红线）。
   - `migrate_from_legacy.py`：只读打开旧库，幂等可重跑全量 + 增量迁移（含补遗 `exam_freq_original.csv` 与 `ocr/2021-2026.txt` 支持）。
   - `reconcile_migration.py`：四层数据对账 + 投影重放哈希等值 + 逐表探针零污染校验。

## 本地验证命令

```bash
# 1. 站图静态检查（必过档第 1 项）
python new-learn/scripts/check_flow_graph.py

# 2. 底座与反例单元测试
python -m unittest discover -s new-learn/tests -v

# 3. 在沙箱副本库演练幂等搬运与四层对账（输出放仓外目录）
STUDY_ENV=sandbox python new-learn/scripts/migrate_from_legacy.py \
  --learning-db <copy>/learning.db \
  --vocab-db <copy>/vocab.db \
  --exam-freq-csv learn-system/data/exam_freq_original.csv \
  --data-dir <outside-repo>/sandbox-run

STUDY_ENV=sandbox python new-learn/scripts/reconcile_migration.py \
  --learning-db <copy>/learning.db \
  --vocab-db <copy>/vocab.db \
  --exam-freq-csv learn-system/data/exam_freq_original.csv \
  --data-dir <outside-repo>/sandbox-run
```
