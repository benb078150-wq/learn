# Git 钩子

- pre-commit：大文件拦截（>1MB 拒绝提交），规则与背景写在钩子文件头。
- 钩子不随仓库分发：新克隆后手动安装——
  cp git-hooks/pre-commit .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit
- 本机（Muse VM）实测：运行环境会把 .git/hooks 隔离成 hooks.untrusted，钩子从不执行
  （2026-12-01 实测，提交 2MB 文件未被拦）。所以本机的执行形态是兜底检测：
  consistency_scan.py 的「大文件存量检查」每周三报告两仓新增 >1MB 已跟踪文件；
  钩子保留给钩子能正常运行的环境（如 Ben 本机克隆）。
- 历史重写触发条件（D2，2026-12-01 定）：仓库 >1GB / 远端拒绝推送 / 大文件含敏感数据。
  未触发前不重写历史，只堵新增源头。现存量：ecdict.csv 63MB 已在基线历史里，.git 约 191MB。

## 本机（Muse 侧）运行方式（2026-12-01 补）
本机 git 被运行环境在命令行层注入 -c core.hookspath=/dev/null（`git config --show-origin` 实测来源为 command line），原生钩子一律不执行——这是平台的安全设置，不绕过。本机改用等效脚本 scripts/safe_commit.sh：提交前先跑同一份 pre-commit 检查、通过才真提交（实测 2MB 文件被拦、无提交产生；小文件正常）。它靠调用方自觉，不是 git 强制，周三 consistency_scan 的大文件存量检查继续兜底。Ben 电脑的克隆上原生钩子照旧有效。
