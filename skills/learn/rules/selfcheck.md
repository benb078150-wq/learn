# 自愈 / 健康检查（rules/selfcheck.md，本机版）

当用户说「检查学习系统」/「学习系统还在不在」，执行：

1. `python3 ~/workspace/learn-system/scripts/learn.py selfcheck` → 表齐全？数据能读？
2. 确认 skill 入口在目录：`~/workspace/custom-skills/learn/SKILL.md`
3. 若用户设立过 20:00 复习提醒定时任务：用 `cron.list` 查它还在不在，缺了报告用户（不要擅自重设）
4. `learn.py brief` 能正常输出（顺带验证库可读）
5. 上述任何一项失败 → 照实报告，该 rebuild 的 rebuild

## 已知可自愈项
- 库/快照损坏或不一致 → `learn.py init`（不删数据）+ `snap` 重建
- 快照丢失 → `snap` 重建

## 不可自愈（如实上报）
- Python 环境消失/损坏 → brief 会失败，需用户处理
- skill 机制整体不可用 → 明说并给降级路径（把规则贴进对话手动执行）
