# 命令行与写入协议（rules/cli.md，本机 bash 版）

`learn.py` 是唯一写入口。本文是它的**契约文档**——SKILL.md 只指路，细节在这。
（原版为 Windows PowerShell 契约；本机重建版改写为 bash + python3，事件与字段语义与原版一致。）

## 0. 变量约定

```bash
LP=~/workspace/learn-system/scripts/learn.py
```

所有命令都写成 `python3 $LP <子命令>`。默认库 `~/workspace/learn-system/data/learning.db`，
默认快照 `~/workspace/learn-system/data/snapshots/status.md`。

## 1. 写 JSON 的规矩

**一律用 stdin 管道**，不要把 JSON 当命令行参数传：

```bash
echo '{"event":"kp","title":"..."}' | python3 $LP log -
```

bash 单引号内可安全包含双引号、中文与空格。长 JSON 可先写临时文件再 `python3 $LP log - < file.json`。

## 2. 子命令

| 命令 | 作用 | 备注 |
|---|---|---|
| `init` | 建表 + 播种学科 | 库不存在时才需要；**不删数据**，可反复跑 |
| `brief [--n 5]` | 读进度 | 空库会明确说"数据库为空"；`--n` 控制到期复习条数 |
| `kp "标题" --subject X` | 建知识点，回 `kp_id` | 同名幂等，重跑回同一个 id；已注册学科四科：math / english / computer / chinese；**新建必须显式给 `--subject`**（不许默认记进高数，缺了直接报错）；同名已存在时给的学科与原记录不一致也会报错。建 KP 时自动生成 FSRS 复习排期行（排期次日到期，但到期队列只列已讲解/理解待验证/练习中/需复习/已掌握五种状态，未学习不进队列），`init` 会给存量 KP 回填排期（已归档不回填） |
| `log -` | 写事件 | 见第 3 节，只读 stdin |
| `due [--n 5]` | 列到期复习 | 裸数字 `due 3` 也认；口径是**今天及以前**，不含明天；只列状态为已讲解/理解待验证/练习中/需复习/已掌握的 KP（未学习、已归档不列） |
| `snap` | 生成人读快照 | 写 `data/snapshots/status.md`（UTF-8） |
| `selfcheck` | 健康检查 | 查表、status 合法性、KP 有无排期行、FSRS 卡可解析性、**库/快照一致性（总数 + 各状态计数，状态漂移也能查出）**；有问题 exit 1 |
| `archive <kp_id>` | 归档知识点 | 置第七态 `已归档`：退出总数、到期队列、快照与仪表盘计数，历史 attempts/reviews/mistakes 保留不删；归档前状态记入 `archive_log`，重复归档幂等回 `[跳过]` |
| `unarchive <kp_id>` | 取消归档 | 按 `archive_log` 记录恢复归档前状态（无记录则恢复为 `需复习`） |

## 3. log 的十二种事件（JSON 契约）

每条都要带 `event`。`event_id` 可选，带上则**幂等**（重复提交回 `[跳过]`，不覆盖旧内容）；不带时由系统按时间戳＋递增序自动编号。输入先过校验：JSON 必须是单个对象、含 `NaN`/`Infinity` 直接拒（2026-12-06 dsh 终审修复批）。

**留门放行全程留痕（`override_reason`）**：以下强门禁默认拒绝——① `未学习` 转任一已学态（已讲解/理解待验证/练习中/需复习/已掌握）无块清单覆盖（清单至少 1 个条目，空清单不算）；② 对 `未学习` KP 记 `attempt`；③ 卡点 `stuck-update` 转 `closed` 无入池后通过的 `review_events` 流水（未挂 KP 的卡点无流水可查，一律走留门）；④ 转 `已掌握` 时无独立盲判回执 `evidence`；⑤ 对 `已归档` KP 记 `attempt`/`review`（归档冻结）。仅当 Ben 亲自放行时，才可在事件 JSON 中附非空 `"override_reason":"<原话/理由>"`，脚本会打印 `[留痕]` 并将 `{ts, gate, kp_id, title, reason}` 写入同库目录 `gate_overrides.jsonl` 并回读核对。

### kp — 建/更新知识点
```json
{"event":"kp","title":"级数收敛与通项极限","subject":"math","description":"可选","status":"未学习","evidence":"可选"}
```
同 `title` 已存在 → UPDATE，不报错（但所给 `subject` 与原记录不一致会报错）。新建时 `subject` 必填，四科：math / english / computer / chinese。新建成功即自动生成 FSRS 排期行（排期次日到期；首次从 `未学习` 激活到已学状态时自动把未复习过的到期日重置为次日并回读核对）。kp/mastery 事件的 `status` 只许六态，直置 `已归档` 会报错——归档走 `archive` 子命令。从 `未学习` 转为任一已学态必须已有块清单覆盖，否则被拒（留门放行传 `override_reason`）。**标题字符门**：标题含换行/制表/竖线 `|`、或伪造 `（kp_xxxx）` 后缀会被拒（会破坏快照与清单格式）；标题写错改名走 `kp-rename` 事件，不许新建一个点顶替。

### kp-rename — 知识点改名（2026-12-06 新增）
```json
{"event":"kp-rename","kp_id":"kp_xxx","title":"新标题"}
```
按 `kp_id` 改名，新标题同样过字符门、且不许与已有标题撞车；错名点不再靠新建顶替。

### session — 一次学习会话
```json
{"event":"session","id":"s_20261114","subject":"math","summary":"一句话总结本次"}
```
`subject` 给了就必须是已注册学科，否则报错（不再静默存任意字符串）。

### attempt — 一次作答（带当场判定与证据）
```json
{"event":"attempt","event_id":"evt_001","kp_id":"kp_xxx","question":"题目","answer":"我的答案","result":"right","verdict":"正确，步骤完整","hint_level":0,"method":"比值判别法","method_ok":true}
```
`result` 用 `right` / `wrong`。**`verdict` 必填非空字符串**（判定门已合并进 `attempt` 一步落账，缺或空直接被拒并随回读门核对）。若挂了 `kp_id` 且该 KP 仍为 `未学习`，禁止直接记 `attempt`（先拉块清单并转 `已讲解`；留门放行传 `override_reason`）；KP 已归档同样冻结拒收。`hint_level` 0=无提示，只许 0–3，越界被拒（负数会冒充独立答对）。`method` / `method_ok`（可选，混题用）：动手前选的方法及选得对不对（`method_ok` 只认 `true`/`false` 或 `0`/`1`）。

### mistake — 一道错题
```json
{"event":"mistake","event_id":"mis_001","kp_id":"kp_xxx","category":"条件遗漏","cause":"把必要条件当充分条件","correction":"1/n 是反例"}
```
`category` 必须取八类之一，否则 brief 里统计成"未分类"：
`概念错误 / 条件遗漏 / 推理错误 / 计算错误 / 识别错误 / 记忆错误 / 表达错误 / 审题错误`

### mistake-update — 错题改分类
```json
{"event":"mistake-update","event_id":"mis_001","category":"推理错误"}
```
仅改已有错题的 `category` 一列（须取八类之一或 `未分类`），`cause`/`correction` 原样保留；目标 `event_id` 不存在直接失败。

### review — 一次复习
```json
{"event":"review","kp_id":"kp_xxx","rating":2}
```
- `rating`（推荐）: 1 Again / 2 Hard / 3 Good / 4 Easy，也可写英文词 again/hard/good/easy
- 旧写法仍兼容：`{"result":"fail","hint_level":1}`，映射 fail→Again、pass 有提示→Hard、pass 无提示→Good
- **FSRS-6**（py-fsrs）按该知识点历史计算 next_due_at（目标记忆率 0.9，按天粒度，间隔封顶 14 天）；FSRS 卡片状态存 reviews.fsrs_card。KP 侧定位（只记账＋出分诊信号、不排期）以两条腿协议第五节为准，本文件不复述；attempt 落账同样会喂卡（映射见 rules/recall.md）
- 已存在的 `kp_id` 走 UPSERT，`streak_ok` / `streak_fail` 自动累加
- **副作用**：`已掌握` 的知识点复习评 Again → 自动降级为 `需复习`

### mastery — 改掌握状态
```json
{"event":"mastery","kp_id":"kp_xxx","status":"已掌握","evidence":"盲判四条全过"}
```
`status` 必须取六态之一：`未学习 / 已讲解 / 理解待验证 / 练习中 / 已掌握 / 需复习`（第七态 `已归档` 不经 mastery 设置，走 `archive` 子命令）。
`kp_id` 不存在 → 直接失败，不会凭空建点。从 `未学习` 转为任一已学态必须已有块清单覆盖（否则被拒，留门放行传 `override_reason`）。转 `已掌握` 必须已有 `evidence` 盲判回执（本次事件给或库里已有），否则被拒。**`evidence` 只在事件显式给出时才写**：不带 `evidence` 的状态变更不会清空已有回执。

### stuck — 卡点入池（第五轮审计新增，卡点池的数据实体）
```json
{"event":"stuck","title":"比值判别法 ρ=1 时不会判","subject":"math","kp_id":"kp_xxx","detail":"卡在第二步"}
```
`title`、`subject` 必填；回 `stk_...` id。brief 会报卡点池水位与躺超 10 天的条数。

### stuck-update — 卡点状态流转
```json
{"event":"stuck-update","id":"stk_xxx","status":"rechecking","recheck_at":"2026-11-23"}
```
`status` 取：`open`（在池）/ `rechecking`（当晚销账过关、必填 `recheck_at` 为 YYYY-MM-DD）/ `closed`（复验也过了，真关闭；挂了 `kp_id` 时须查到入池后通过的 `review_events` 流水，未挂 KP 时无流水可查、一律须留门放行，否则被拒）/ `downgraded`（重新诊断后降级处理）。

### metric — 指标记账（第五轮审计新增，验腿指标的数据出处）
```json
{"event":"metric","name":"cold_test_rate","value":0.8,"note":"抽 20 词裸测"}
```
常用 name（`opening_brief.py` 唯一认英文名）：`cold_test_rate`（冷测通过率）、`weekly_en_quota` / `weekly_en_grammar` / `weekly_cs_quota` / `weekly_cn_writing` / `weekly_math_proof`（周定额完成数）、`monthly_essay_timed`（月度整篇限时作文）、`school_test_score`（学校测验分数）、`blind_unjudged`（未盲判计数）、`vocab_due_stock`（单词到期存量，周验腿记一次）。brief 会列出每项最新一条。可选 `day`（YYYY-MM-DD）补账，缺省记今天；未来日期与 `NaN` 值会被拒。

### grid_timing — 晚间场五格实测计时（2026-12-07 记录周起）
```json
{"event":"grid_timing","grid":"grid1","started_at":"2026-12-07 19:00:00","ended_at":"2026-12-07 19:25:00"}
```
`grid` 取 `mindmap` / `grid1` / `grid2` / `grid3` / `grid4` / `grid5`；可直给 `minutes` 或给齐 `started_at`＋`ended_at` 自动推算，两样都缺直接失败。`day` 是场景日期，须为合法日期且离今天不超过 7 天，超出按写错拒。

## 4. 失败分支

| 症状 | 一线修复 | 仍失败 |
|---|---|---|
| `数据库不存在，先跑 learn.py init` | `init` 再 `brief` | 贴报错原文，停 |
| `JSON 解析失败` | 改 stdin 管道 `... \| python3 $LP log -` | 临时文件重定向输入 |
| `kp_id 不存在` | 先 `kp "标题"` 拿 id | 报错给用户，别猜 id |
| `非法 status` / `未知 event 类型` | 查第 3 节清单改字面量 | 同上 |
| `[跳过] 同 event_id 已存在` | 正常幂等，不是错误 | 要改内容就换 `event_id` |
| `[提示] category 不在八类内` | 改八类之一 | 照写也行，但会统计成未分类 |
| `FSRS 卡数据损坏，解析失败` | 不要重试 review（不会静默重置了） | 人工检查该 KP 的 `reviews.fsrs_card`，修好或报用户 |
| `KP 没有复习排期行`（selfcheck） | 跑 `init` 回填 | 仍失败贴原文 |

## 5. 演练隔离（重要）

任何测试/演示/子 agent 干活，**必须**把库和快照都指到临时目录，否则会覆盖真实进度：

```bash
export LEARN_DB=/tmp/learn_demo/learning.db
export LEARN_SNAP=/tmp/learn_demo/snapshots/status.md
python3 $LP init
# ...演练...
unset LEARN_DB LEARN_SNAP
```

只设 `LEARN_DB` 时，快照会自动落到 `LEARN_DB` 同级的 `snapshots/status.md`。

## 6. 退出码语义

- `0` = 成功（含 `[跳过]` 幂等）
- `1` = 失败，原因在 stderr 的 `[失败] ...` 行
- `[提示]` 走 stderr，不影响退出码

## 7. 配套日常脚本速查

以下命令均用 `~/workspace/learn-system/.venv/bin/python ~/workspace/learn-system/scripts/<脚本>` 运行：

- **开场清单**：`opening_brief.py`（只读账本＋块清单顺延到期/三次三选一提醒＋排课闸试算＋温度计）
- **块清单**：
  - `block_checklist.py pull <subject> <块名> <KP标题> [KP标题...] [--date YYYY-MM-DD] [--items 条目1|条目2]`
  - `block_checklist.py verify <清单文件>`
  - `block_checklist.py defer <清单文件> <YYYY-MM-DD> [--choice clear|split|drop]`（顺延逾期并入下场；连续第 3 次顺延须加 `--choice` 落三选一裁定：`clear` 当场清完 / `split` 拆小块重拉 / `drop` 明确放弃或降级）
- **收尾对账**：
  - `closing_check.py [YYYY-MM-DD]`（含活动日零落账检查、自动销账已清零的当日 owe、非阻塞疑似重复警告、自动刷新 `dashboard.json`）
  - `closing_check.py rest [YYYY-MM-DD] [备注]`（标记休息日，零落账绿灯放行）
  - `closing_check.py owe <check> <reason> [note] [--day YYYY-MM-DD] [--substep 指纹]`（`ben_deferred` 豁免同时最多 2 条活 owe 上限；带 `--substep` 时只覆盖匹配子步的缺项）
- **仪表盘机械核对**：`verify_dashboard.py <getDashboard JSON 文件>`（核对 `generated_at` / `kp` / `mock_exam` / `vocab` / `stuck` / `weekly` / `target`）
