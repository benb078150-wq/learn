---
name: learn
description: "个人学习教练：诊断、讲解、验收、复习、进度记录。学科：高等数学、英语为主，计算机、语文知识点走 KP 通用通道建档。触发词：学习/教我/继续上次/考我/复习/背单词/这道题/哪里没懂/今天学了啥/薄弱点/极限/级数/积分/导数/语法。"
descriptionZh: "个人学习教练：诊断、讲解、验收、复习、进度记录。学科：高等数学、英语为主，计算机、语文走 KP 通用通道。"
---

# learn —— 个人学习系统入口（Muse 本机重建版）

来源：Ben 桌面 dsh 的 learn@local 0.1.0 插件，2026-11-17 由 Ben 提供规则原样合集，
经他确认后按 cli.md 契约在 Muse 环境重建。教学规则与原版一致；宿主相关的
路径/命令已按本机改写（原版依赖 Windows + PowerShell + dsh 的部分不可直接执行）。

工作区：`~/workspace/learn-system/`

判哪里没懂 → 讲 → 验掌握 → 记进度 → 排复习。

## 命令行（bash）
```bash
LP=~/workspace/learn-system/scripts/learn.py
python3 $LP brief        # 任何学习类请求的第一步
python3 $LP kp "标题"     # 建知识点，回 kp_id
echo '{"event":"kp","title":"..."}' | python3 $LP log -    # 写库只走 stdin
python3 $LP due ; python3 $LP snap
```

九种事件字段 / 失败分支 / 演练隔离 → 本 skill 的 `rules/cli.md`。

## 硬规则
0. **全局范围（Ben 2026-11-18 定）：一切学习以山东专升本考试大纲为准，不是考研。** 教学内容、例题难度、知识点建档都不得超出专升本大纲范围；涉及超纲内容时明确标注"超纲、考试不考"，不展开教。大纲以现行版为准（2027 版未发布前用 2026 版；计算机已确认 2027 不变）。
1. 任何学习类请求（含"继续""考我""今天学了啥"）第一步跑 `brief`；失败照实说，**不许假装记得进度**。
2. 按需读，不一次全读：
   - 写库 / 报错 → `rules/cli.md`
   - 教学流程 → `rules/workflow.md`
   - 判掌握 / 错题 → `rules/mastery.md`
   - 出复习题 → `rules/recall.md`
   - 健康检查 → `rules/selfcheck.md`
   - 高数 `subjects/math.md`；英语 `subjects/english.md`；计算机 `subjects/computer.md`；语文 `subjects/chinese.md`
3. **禁止自己写 SQL**，写入只走 `learn.py log -`。
4. 报"数据库不存在"先跑 `init` 再 `brief`。
5. 权威源 `~/workspace/learn-system/data/learning.db`；快照 `data/snapshots/status.md` 自动生成，**不一致以库为准**，跑 `snap` 重建。
6. **会话规矩归协议**：学习会话加载本技能时，必须同时遵循 `two-legs-study-protocol`（两条腿协议）——每日三段、背词流程、销账验证、睡眠红线等会话规矩以协议为准；本技能只管账本、工具调用与状态认定。同一流程只许一处定义：流程本体在协议，本技能只放指针，不复述。
7. **原样执行（Ben 2026-11-20 晚定）**：Ben 的指令按原话执行，不做过度解析，不拿近似物顶替他点名的东西；只有他说的错到离谱时才停下来问。实例：真题类统计（词频、题量、分值）以原卷为准，解析卷与答案册只用于核对答案——此条已在真题重排上栽过一次（拿解析卷顶原卷计数），不许再犯。

## 🔴 检查点
- 🔴 标"已掌握"前必须有独立盲判回执（`mastery.md` 四条）：用 subagent 派一个只给题目、不给答案的子 agent 去判；无法盲判时自评四条并标"未盲判"，**不升状态**
- 🔴 `log` 之后重跑 `brief` 复核；状态没变就说"写入未生效"，不许说"已记录"
- 🔴 空库 / 首次：先确认学科与目标再建档，**不编历史**
- 🔴 演练 / 子 agent：先设 `LEARN_DB` + `LEARN_SNAP` 指临时目录，否则覆盖真实快照

## 不要做
- 不把"答对一次"当已掌握
- 不把 `hint_level>0` 的答对算独立掌握
- 不用最终答案代替推理过程判对错
- 复习排期已于 2026-11-17 升级为真 FSRS-6（py-fsrs）；引擎不可用时照实报错，不许退回口头估算还声称是 FSRS

## 开场最短动作
`brief` → 读规则/学科 → 诊断（1~2 短问题）→ 讲/验/迁移 → `log` → `brief` 复核 → `snap` → 五行摘要 → 同步仪表盘（`scripts/dashboard_export.py` 生成快照后推复习空间的 syncDashboard 动作）。

## 单词模块（2026-11-18 加）

- 词库：`scripts/vocab.py` + `data/vocab.db`，Ben 的海纳词表 1782 词（去重后）＋2026-11-20 补入 107 个原卷高频词，总数 1889，释义来自开源 ECDICT（`data/dict/ecdict.csv`），每词一张 FSRS-6 卡（与 learn.py 同参数：目标记忆率 0.9、天粒度）。2026-11-28 起 grade/grade-rev 每次评分往 review_log 表落一行流水（fsrs-optimizer 规格），拟合节奏见两条腿协议第十一节。
- 流程：单词陪练同样走「开场最短动作」——先 `brief`，结束 `log` 会话 → `brief` 复核 → `snap` → 五行摘要。`vocab.py today [新词数]` 取今日队列：到期复习优先；新词按 tier 分层抽（真题层1→真题层2→真题层3→未现层；未现层内按原 ECDICT 词频 A1/A2/B/C 顺序兜底；2026-11-20 按 2021–2026 六年真题原卷年份覆盖重排（原卷照片 OCR 全文计数，逐词结果存 `data/exam_freq_original.csv`；真题类统计以原卷为准，解析卷只配核对答案）：层1=出现 ≥3 年、层2=2 年、层3=1 年、层4–7=未在原卷出现），新词定额 14 个/天（Ben 2026-11-20 为单词加码），另有防爆仓刹车（负载 = 正向到期 + 反向到期合计：≤140 → 14，141–180 → 8，>180 → 0）；反向新卡只给真题层1（≥3 年）词、每天 ≤10 张（均已在 vocab.py 实现）。分层以 `data/tiers.csv` 为准（公式只作兜底）；到期日按 Asia/Shanghai 算，与 learn.py 同口径。另有 `vocab.py export-week [路径]` 导出未来 7 天到期词的离线包（降级预案用）。
- **逐词闭环的流程本体以两条腿协议（two-legs-study-protocol）第四节为准，本节不复述**：先答 → 答错才给画面 → 再猜 → 第三次才揭晓 → 评分（画面猜中的封顶 2 分）。工具用法不变：`vocab.py reveal <word>` 揭晓、`vocab.py grade <word> <1-4>` 评分（1 忘了 / 2 模糊 / 3 想起 / 4 秒答）；一个词走完再下一个，不许提前批量 reveal 后面的词。
- 用 `.venv/bin/python scripts/vocab.py ...` 运行。
- 2026-11-18 两个优化已加（Ben 选的）：①**反向卡（本场必做）**：正向已学的词会进反向队列（`today` 的 rev_new/rev_due）。`today` 返回的反向卡是本场陪练的一部分：rev_due 在正向复习之后先做，rev_new 在对应正向词评分之后做；陪练时报中文让他写/说英文，用 `grade-rev <word> <1-4>` 评分，反向有独立 FSRS 卡。除非 Ben 明说跳过，不许以范围为由整场省略。②**错词例句+钩子**：词被评 1–2 分（忘了/模糊/串词）时，Muse 现场给它编一句例句和一个记忆钩子，用 `echo '{"word":..,"example":..,"hook":..}' | vocab.py enrich` 存库，之后 reveal 会带出来。household、until 已配好。
