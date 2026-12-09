# learn- —— 专升本学习系统（新系统）

Ben 的专升本学习系统仓库。**现行系统是 `new-learn/`**（2026-12-09 完成重组并切换上线，旧系统同日退役封存）。

## 新系统速览

- 架构：**事件账（events.db）为唯一真源 + 投影（projections.db）**，规则以站点凭证机检为准，不靠记忆衔接。
- 结构：11 条工作流 + 新件窗口，共 **69 站**——内部学习（词、知识点、卡点、学习场次、周计划）与外部服务圈（材料、同步、备份、盯守、修系统），规矩流为宪法层。
- 数据口径：1892 词（FSRS-6 卡）、259 条 KP、六年真题台账与原卷词频均已由旧系统**无损迁入**（四层对账 0 差）；迁移脚本幂等可重跑（`new-learn/scripts/migrate_from_legacy.py`）。
- 本仓**只存代码与配置**，严禁学习数据与 .db 入仓；学习数据在私有仓 `learn-data` 与本地新系统数据目录。

## 验证命令（在 new-learn/ 下）

```bash
STUDY_ENV=sandbox python3 -m unittest discover -s tests   # 全量单元测试
python3 scripts/check_flow_graph.py                        # 69 站站图静态检查
python3 scripts/ops.py vocab-today                         # 操作入口示例：今日背词队列
```

## 旧系统

旧系统（learn.py / vocab.py 一代）已于 2026-12-09 退役，完整封存为本地压缩包备份（唯一一份），本仓不再保留旧代码副本。历史沿革见仓库提交记录（2026-12-09 前的 main 历史）。
