# `new-learn` 建造日志（BUILD_LOG）

记录建造过程中对照活库代码/数据发现并经小鱼裁定确认的口径修正（只记事实与出处，不改架构方向）。

## 2026-12-09 · Batch 1/2 活库口径核对留痕

1. **`vocab.db` 反向 FSRS 卡列名**
   - 方案 v1.3 4.2/4.4 文字初写 `rev_fsrs_card`，活库 `vocab.db` 实际列名为 **`rev_card`**。
   - 处置：`projections.py`、`migrate_from_legacy.py`、`reconcile_migration.py` 及方案 4.2 均按活库真实列名 `rev_card` 保真。
2. **4.2 搬运基线时点更新**
   - 方案 4.2 已由 12-08 基线更新至 2026-12-09 活库实测（`attempts` 237、`review_log` 总行数 559 且空时长行数 559/559、`review_events` 10、`sessions` 32、`today_picks` 158、`stuck_points` 8、`grid_timings` 10）；最终切换严格按 4.3 用切换当天新鲜副本执行。
3. **词流 V1/V7 `tier` 1..7 现行口径（2026-12-09 小鱼裁定，出处：`vocab.py` `load_tier_map` 与 `tiers.csv`）**
   - `tier 1` = 真题出现 ≥3 年（470 词）；`tier 2` = 出现 2 年（339 词）；`tier 3` = 出现 1 年（503 词）；`tier 4–7` = 未在真题原卷出现，按 ECDICT 词频 A1/A2/B/C 兜底分档（120/171/216/73，共 580 词）。
   - V1 校验口径：**按 `1..7` 原值保真**；`tier` 是数据不是公式，不拿 `exam_freq_original.csv` 重新归层（词频表是 `tier 1–3` 的证据来源，非重算指令）。
   - V7 反向拼写准入：**仅 `tier == 1`** 允许开启反向拼写卡（与现行 `vocab.py` 一致）。
   - 同步更新 `config/flows/vocab.json` 与建造方案文档 V1 条目。
4. **第五批活数据端到端演练捕获的真实搬运缺陷（2026-12-09）**
   - 现象：对真实 `vocab.db` 搬运后执行晚间场 L5 收尾对账，L5 拦截了全部 88 个历史评 1 词。
   - 根因：`migrate_from_legacy.py` 搬运 `review_log` 时未将 `review_time`（Unix 毫秒时间戳）转为历史 `ts`，导致全部历史评分事件落成搬运当天的 `ts`，被 L5 当成当日未回炉/缺钩子词。
   - 修复：`migrate_from_legacy.py` 新增 `_epoch_to_iso()`，自动识别毫秒/秒时间戳并还原 `Asia/Shanghai` 历史 `ts`（`today_picks` 同步按 `date` 设历史 `ts`），修后活数据端到端真跑 0 差通过。

