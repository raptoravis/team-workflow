# RSI：项目内修复与独立演进

MTW 有两种不同范围的 RSI。管理员套件可在当前业务项目启用私有 RSI，巡检卡单和效率问题、按授权分析或修复；`tools/rsi.py` 则管理一个独立的 MTW 自我演进环境，使用隔离的 clone、工作树和状态目录。独立环境的候选代码不会因为 Git 合并就自动成为业务项目正在运行的节点版本。

## 当前项目内的 RSI

管理员完整安装和更新默认启用项目 RSI。已有项目曾用 `--no-project-rsi` 停用时，更新保留该选择；显式 `--project-rsi` 可重新启用。先用 `project_rsi_setup.py status --state-dir <状态目录>` 查看绑定、规则和近期结果，`preview` 查看变更。启停、同步和立即运行都应先看预览，再按授权追加 `--apply`。项目 RSI 的修复工作树、推送与成员同步由独立权限选项控制，不会因“启用巡检”而一并获得。

```text
python .agents/skills/multica-team-workflow/scripts/project_rsi_setup.py status --state-dir <状态目录>
python .agents/skills/multica-team-workflow/scripts/project_rsi_setup.py sync --state-dir <状态目录>
```

若报告 `GrantScopeChanged`，应核对安装范围，由管理员预览并应用 `sync`，随后确认下一次巡检。若报告源码工作区非干净 `main`，保留当前用户改动，待条件恢复再重试，不要为了通过巡检丢弃工作区内容。

## 独立的 MTW 自我演进环境

`tools/rsi.py` 默认把环境放在当前仓库父目录的 `mtw-rsi`，其中分别保存干净 clone、工作树和状态。`bootstrap` 先预览创建计划，`status` 只读查看运行版本与候选分支，`promote` 先执行金丝雀预检，确认后才用 `--apply` 晋升节点；`rollback` 以发布台账中的上一健康版本为目标，默认也只预览。

```text
python tools/rsi.py bootstrap
python tools/rsi.py status
python tools/rsi.py promote
python tools/rsi.py schedule status
```

`schedule enable` 可预览每两小时一次的自动晋升，追加 `--apply` 才启用；`schedule disable` 同理。业务项目要获得已验证的改进，须先检查并合入主线，再通过该项目的安装器预览、应用更新、回读节点版本和必要的 CI。完整参数以各子命令的 `--help` 为准；不要在日常开发检出目录里手工改独立环境的发布台账。
