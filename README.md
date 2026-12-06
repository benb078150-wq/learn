# 专升本学习系统（骨架）

一套单人使用的专升本复习系统：知识点账本 + 单词间隔复习 + 每日简报与仪表盘导出。
为山东专升本四科设计：高等数学Ⅰ、英语、计算机、语文，目标总分 320/400。

本仓库只有骨架（代码、技能、协议），不含个人数据。
个人数据（学习账本数据库、单词库）在另一个私有仓库 learn-data 里，分开存放。

## 组成

- learn-system/scripts/learn.py —— 学习账本唯一写入口。管知识点（知识树）、
  学习场次、做题记录、错题、卡点、复习排期（FSRS-6）、指标和每日简报。
- learn-system/scripts/vocab.py —— 单词系统。词表分层（按历年真题原卷覆盖年数）、
  FSRS-6 排复习、正反向卡、每次评分落 review_log 流水（供个人参数拟合）。
- learn-system/scripts/dashboard_export.py —— 把账本导出成仪表盘用的 JSON 快照。
- learn-system/scripts/ 其余脚本 —— 开场简报（opening_brief）、收尾对账
  （closing_check）、仪表盘分段推送与机械核对（dashboard_parts、verify_dashboard）、
  周定额单一出处生成（quota_sync）、一致性扫描（consistency_scan）等。
- skills/learn/ —— Muse 技能：账本的操作契约（命令、状态机、记账规则）。
- skills/two-legs-study-protocol/ —— 两条腿学习协议：学校管覆盖与节奏，
  AI 只管单词滚动、卡点回炉和难点拆解；含晚间五格流程、砍序与睡眠硬闸。

## 环境要求

- Python 3.12（其他 3.10+ 大概率可跑，未逐一验过）
- Linux 或 macOS
- 依赖：py-fsrs（fsrs==6.3.3）与 tzdata（均列在 learn-system/requirements.txt，装进虚拟环境即可）

## 安装步骤

1. 克隆本仓库

   git clone https://github.com/benb078150-wq/learn.git
   cd learn

2. 一键安装（建虚拟环境、装依赖、初始化账本数据库）

   bash install.sh

   手动等价步骤：

   cd learn-system
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   .venv/bin/python scripts/learn.py init
   .venv/bin/python scripts/learn.py snap

3. 放词典（只有重建词库或给新词配释义时才需要，日常复习不用）

   从 ECDICT 项目（https://github.com/skywind3000/ECDICT）取得 ecdict.csv，
   放到 learn-system/data/dict/ecdict.csv。仓库里该目录有占位说明文件。

4. 装技能（给 Muse / dsh 用）

   把 skills/ 下全部 7 套技能文件夹复制到你的自定义技能目录
   （例如 ~/workspace/custom-skills/）：learn、two-legs-study-protocol、
   vocab-session、evening-session、exercise-session、system-change-check、
   hallmark（网页设计去 AI 味流程，渲染检查部分另需 Node 环境）。

5. 恢复个人数据（可选，见下一节）

## 恢复个人数据

数据在私有仓库 learn-data，里面只有两个文件：

- data/learning.db —— 知识树、做题、错题、卡点、复习与指标全账
  （条数随学习进度变化，以 learn.py brief 实测为准，本文不写死）
- data/vocab.db —— 词库、FSRS 卡片状态与评分流水
  （词数以 vocab.py stats 实测为准，本文不写死）

恢复方法：把这两个文件复制到 learn-system/data/ 下同名位置，覆盖即可。
之后所有命令照常跑，排期和进度无缝接上。

注意：数据库只能通过 learn.py 写（单主账本）。不要用 SQL 直接改库，
不要让第二个程序同时写库。

## 日常命令速查

以下命令都在 learn-system 目录下、用 .venv/bin/python 运行：

- 今日简报：python scripts/learn.py brief
- 记一笔（JSON 从 stdin 读）：python scripts/learn.py log -
- 到期复习队列：python scripts/learn.py due
- 生成快照：python scripts/learn.py snap
- 单词今日队列：python scripts/vocab.py today
- 单词释义揭晓：python scripts/vocab.py reveal 单词
- 单词评分（正向）：python scripts/vocab.py grade 单词 1到4
- 单词评分（反向，中到英）：python scripts/vocab.py grade-rev 单词 1到4
- 单词统计：python scripts/vocab.py stats
- 导出仪表盘数据：python scripts/dashboard_export.py

评分口径：1 忘了，2 模糊，3 想起，4 秒答。目标记忆率 0.9。

## 本机外部目录依赖（自用说明）

以下脚本默认读写仓库外的本机目录。换机器时先备好这些目录，
或用注明的环境变量改路径；没备好时对应脚本会报错退出，不会静默跳过。

- learn-system/scripts/consistency_scan.py —— 扫描 ~/workspace/custom-skills/
  下的技能文件，以及 ~/MEMORY.md、~/AGENTS.md（无环境变量覆盖）
- learn-system/scripts/count_exam_freq.py —— 默认读
  ~/workspace/goals/goal/files/真题存档（环境变量 EXAM_ARCHIVE_DIR 可覆盖）
- learn-system/scripts/block_checklist.py —— 默认读
  ~/workspace/goals/goal/files/ 下的真题台账
  （环境变量 BLOCK_CHECKLIST_LEDGER_DIR 可覆盖）
- learn-system/scripts/quota_sync.py —— 默认写
  ~/workspace/custom-skills/two-legs-study-protocol/SKILL.md 与
  ~/workspace/goals/goal/crons/ 下的任务书
  （环境变量 QUOTA_PROTOCOL_PATH、QUOTA_CRON_FILES 可覆盖）

## 备份

- learn.py 的数据库每周至少备份一次（系统自带 data/backups 约定目录）。
- 本仓库的 .gitignore 已排除 *.db、.venv 和备份文件，
  防止把个人数据误提交进公开仓库。数据只进私有仓库 learn-data。
