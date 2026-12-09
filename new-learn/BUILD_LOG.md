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

## 2026-12-10 · `fix-2026-12` 第 2 批（病一：单一出处声明式 Predicate 进 `flows/*.json` 与 Gate 直接求值）逐文件清理留痕

- **底座与版本升级**：
  - 新增 `core/predicates.py`（13 个白名单算子，零 `eval()`）；
  - `core/events.py` 新增按 `idx_events_flow_entity` 索引查询的 `iter_entity_events()`（不改 `events` 表 DDL）；
  - `core/upcasters.py` 升 `station.passed` 至 **`schema_ver=3`**（链式 `v1 -> v2 -> v3` 补 `predicates_evaluated: []`）；
  - `core/gate.py` `try_advance()` 直接对 `exit_evidence[].predicate` 与 `branches[].predicate` 求值，不通过则 `GateRejectedError` 拒放行，通过则把求值明细写入 `station.passed.payload.predicates_evaluated`；
  - `scripts/check_flow_graph.py` 新增第 8 项静态检查：所有非自报 `exit_evidence` 必须声明 `predicate`，且全部 116 条 `predicate` 必须通过白名单算子、参数及事件生产者校验。
- **附带跨零点时钟修复**：在 `vocab_flow.py`（`v3`/`v4`/`v7`）、`kp_flow.py`（`k4`/`k6`）、`stuck_flow.py`（`s1`/`s5`）向 `store.append()` 透传 `ts=cur.isoformat()`，避免调用方传入历史/虚拟 `now` 时事件落成墙钟次日日期。

### `flows/*_flow.py` 逐文件核销表（删了什么 vs 留了什么）

| 文件 | 删除/移交至 Gate + `flows/*.json` 的过站门条件 | 完整保留的站内格式/内容/安全校验（一条未伤） |
|---|---|---|
| `flows/kp_flow.py` | **删**：`k4_log_attempt` 中手写遍历事件账统计 `indep_ok >= 2 and len(open_stuck) == 0` 决定是否推进 K5 的门控逻辑 → 移交 `kp.json` K4 `event_count_where(attempt.logged, right & hint_level==0 & verdict nonempty, >=2) AND no_open_linked_stuck()` 由 Gate 直接裁决 | **留**：K1 大纲范围/合法学科/标题字符门与伪 `kp_id` 正则/重名拦；K2 归档拦截/空块清单拦/来源枚举；K3 未勾项顺延窗口(30天)与第 3 次顺延三选一(`clear/split/drop`)；K4 未学习禁考/非空 `verdict`/合法 `result`/混题必填 `method`+`method_ok`；K5 代码级剔除即时自评(`FORBIDDEN_BLIND_JUDGE_KEYS`)/四条 rubric 齐备；K6 评分范围；K7 归档冻结与解冻校验 |
| `flows/vocab_flow.py` | **删**：`v6_nail_session_and_check_graduation` 中 `if stats["ready_to_graduate"]:` 手写毕业门判定 → 移交 `vocab.json` V6 `consecutive_tail_count(vocab.graded, review_rating==3, min_count=2)` 由 Gate 先裁决放行，通过后再写 `vocab.nail_graduated`（另 `V3/V4/V5/V7 -> V6` 钉子户入站与各评分分支已由 `vocab.json` `count_since_last_reset` 等 predicate 双重硬锁） | **留**：V1 `tier∈1..7` 原值保真/词与释义非空；V2 刹车阀三档/`tier==1` 且 `rev_new<=10` 且排除当日新词；V3 评分 `1..4`/带线索封顶 2 分/延迟分歧标记；V4 `relearn_rating∈1..4`；V5 `validate_enrich_quality`（非空钩子、例句>=5词、含目标词、禁中文正则、禁空壳模板正则）；V6 非空 `hook`/`example`/词根与易混辨析；V7 物理限定 `tier==1`、拼错必收齐两次确认 |
| `flows/stuck_flow.py` | **删**：`s5_delayed_recheck` 中手写 `if days_since_created < 2: raise StuckFlowError(...)` 延迟门 → 移交 `stuck.json` S5 `all([field_in_range(rating,3,4), elapsed_days_gte(stuck.upserted, stuck.recheck_passed, min_days=2)])` 由 Gate 直接拦截，捕获 `GateRejectedError` 转抛 `StuckFlowError`（未过闸绝不写 `stuck.closed`） | **留**：S1 合法学科/非空标题；S2 满 10 天必选 `split`/`downgrade` 输入守卫；S3 变式题独立无提示+非空 `verdict`+非空口头复述+`recheck_at>=today+2d`；S4 `recheck_at` 存在校验；S5 评分 `1..4`、无 `kp_id` 必带 `no_kp_override_reason` |
| `flows/rules_flow.py` | **删**：`r2_quality_review` 中手写 `if not passed:` 分支裁决 → 移交 `rules.json` R2 `R2->R3` 与 `R2->R1` 分支 predicate 由 Gate 直接裁决；**删**：`r3_compile_and_verify` 中手写 `if current_rule_count > rule_cap:` → 移交 `rules.json` R3 `field_in_range(rule_count, 0, 19)` 由 Gate 拦截 | **留**：R1 非空 `target_flow`/`reason`、`net_rule_delta<=0` 与 `cut_old_rule` 规矩预算只降不升校验；R3 未经新件窗口转正禁增站（发 `intake:N1` 交接单）与 `check_flow_graph` 静态检查；R5 核验 `handoff.acked` 且首例激活事件非 `synthetic` |
| `flows/materials_flow.py` | **删**：`m2_quality_and_completeness_gate` 中手写 `if not complete: raise ...` 完整度过站拦 → 移交 `materials.json` M2 `complete==True` predicate 由 Gate 拦截；**删**：`m3_bind_triggers` 中手写 `if m["role"]=="active_binding" and not clean:` 触发器硬门 → 移交 `materials.json` M3 `any([len_gte(triggers,1), role=="stage_gated"])` 由 Gate 拦截（不通过绝不更新 `material.registered`） | **留**：M1 文件存在/非空/SHA256 查重；M2 合法 `role` 与大纲核查；M3 未知材料/未完成前置检查与 `VALID_TRIGGER_KEYS` 清洗；M5 每日积累期号防重抽；M6 三选一合法选项与 `reclassify` 角色校验 |
| `flows/weekly_flow.py` | **保留前置防污守卫 + JSON Predicate 同步硬锁**：`W2`(场次 `1..3`) 与 `W5`(调整单 `0..5`) 在写交接单前保留输入校验以防无效调用污染 `handoff.created`，同时 `weekly.json` W1–W6 已全量写入对应 predicate，直接调 Gate 亦无法绕过 | **留**：W4 验腿指标必填 `source_query`；W5 调整项必落 `rules.R1`/`session.L1`；W6 成绩只展示不改配额(`auto_quota_mutated==False`) |
| `flows/session_flow.py` | 无删除（全部校验均为站内安全/格式/投影对账）；`session.json` L1–L6 已全量挂上 predicate（含 L1 `reread_stamp`/`opening_brief_stamped`、L4 `forbidden_keys_absent` 禁即时自评、L6 5 行摘要） | **留**：L1 协议 1 字节篡改 SHA256 拦截、晚间场开场简报、英语双门(语法<6/审题未过)；L3 合法跳过码；L4 禁止当场收尾自评；L5 全投影零盲区对账与 owe 上限/豁免 |
| `flows/sync_flow.py` / `backup_flow.py` / `watch_flow.py` / `syschange_flow.py` / `intake_flow.py` | 无删除（均为外部 I/O 协议、完整性、探针隔离、自愈红线与上线闸校验）；对应 5 份 `flows/*.json` 共 26 站全部挂上声明式 predicate 由 Gate 同步硬锁 | **留**：Y2 8000B 切段、Y4 0-diff 机械核对、B2 `PRAGMA integrity_check`、B5 重放哈希等值+合成探针隔离、D1 16-cron 注册核对、D5 处置动作+单聚合外部心跳、D6 生产 `announced=True`、X2 沙箱与防错分级、X3 KP 层阈值物理禁令、X4 仓卫生扫描、X5 二模周避让与上线闸、N1 四项齐备与大纲筛选、N4 下架零残留 |

## 2026-12-10 · `fix-2026-12` 第 3 批（病二第 2 步：子进程真差分 `scripts/diff_legacy_vs_new.py`）

- **老脚本只读沙箱解压**：支持 `--legacy-archive`（`.tar.gz`/`.tgz`/`.tar`/`.zip`，带路径穿越防御）、`--legacy-git-repo --legacy-git-ref`（`git archive` 提取）、`--legacy-dir`（拷入临时沙箱、绝不原地运行），解压后对 `.py` 文件 `chmod` 设为只读。
- **源库零触碰**：使用 SQLite Online Backup API 拷贝 `learning.db` 与 `vocab.db` 至临时沙箱副本，并在跑前/跑后校验源库 SHA256（`source_dbs_untouched` 硬断言）。
- **双边真实子进程对账**：老侧起子进程执行 `vocab.py today --peek` / `nails` / `relearn --date`、`learn.py due --n 999` / `brief --n 10`；新侧在沙箱内搬运同一批副本后起子进程执行 `ops.py vocab-today` / `vocab-nails` / `vocab-relearn` / `kp-due` / `brief` 逐项比对。
- **诚实三态（`PASS` / `FAIL` / `SKIPPED`，绝不硬比凑绿）**：
  - 永久标 `SKIPPED` 的不可比项：`vocab_today_random_draw_order`（老脚本 `random.shuffle`）、`legacy_closing_check_vs_new_l5`（老对账有已知三类盲区且依赖活工作区文件）、`new_system_exclusive_mechanisms`（事件账/Predicate/19 表隔离等新机制）；
  - 条件标 `SKIPPED` 项：新旧 `quota_base` 配置不同时的 `vocab_brake_valve_cap`、老脚本无 `py-fsrs` 退回到期日序时的 `kp_due_triage_order`、同日历史 1→3 补评导致的 `vocab_relearn_set` 语义分叉；
  - 若运行机老 Python 缺少 `py-fsrs`/`tzdata`，标 `SKIPPED` 且退出码 `2`（`ENV_INCOMPLETE`），真实不一致一律 `FAIL` 且退出码 `1`，全过退出码 `0`。
- **真差分实测抓虫与修复（2026-12-10，Ben 拍板）**：
  - 小鱼在 Linux 真机带 `py-fsrs 6.3.3` 实跑 `diff_legacy_vs_new.py` 捕获 `kp_due_triage_order` 不一致——根因是 `core/fsrs_adapter.py` 的 `retrievability()` 误用了旧版 FSRS v4 近似公式 `(1 + t/(9S))^-1` 及浮点小数天。
  - 修复：`core/fsrs_adapter.py` `retrievability()` 改为 FSRS-6 原公式 `R = (1 + (19/81) * t / S)^(-0.5)`，且 `t = max(0, (now - last_review).days)` 按整天计（与 `py-fsrs 6.3.3` `elapsed_days` 口径完全对齐）；删除 FSRS v4 老公式与 approx 注释；分诊排序逻辑本身未动。




