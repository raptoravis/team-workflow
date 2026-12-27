# Multica 团队工作流

技能包位于 `.agents/skills/multica-team-workflow`。参数与行为以脚本 `--help` 和 `tests/` 为准；验证命令见 `AGENTS.md` 与 `.github/workflows/contracts.yml`；历史完整人工操作手册可在 git 历史（`git show 6041ad4:README.md`）查阅。

## 在开发项目中运行 RSI

优先把 [mtw:RSI](.agents/skills/multica-team-workflow/README.md#在现有项目启用-rsi) 装在已有的管理员套件中。它每 5 分钟分析卡单、等待时间和 Token 用量，在权限范围内恢复工单、合并派单请求、调整临时并发上限。项目、分支、模型和交付权限保持不变。

## 本仓库的独立工作流

用 `python tools/rsi.py bootstrap --help` 查看安装选项。首次安装时，普通工单、优化工单、CI 修复、功能清单和测试用例的 Git 交付授权默认均为 `deny`。提交、推送和合并分别授权。更新时省略的授权项沿用原设置。目标分支须已存在，安装前先预览，确认后再加 `--apply`。

`python tools/rsi.py status` 显示各节点的运行版本。出现 `mixed_releases` 为 `true` 时，需完成节点同步。`promote` 在临时工作树预检候选提交，预览保留引导仓的当前提交。应用成功且节点版本一致后才更新发布台账。`rollback` 使用台账中上一版的提交和运行版本，默认也只预览。

用 `python tools/rsi.py schedule enable` 预览 [Multica 每两小时自动晋升](docs/rsi-guide.md#自动晋升)，追加 `--apply` 为 RSI 私有节点签发晋升权限。用 `python tools/rsi.py schedule` 查看下次执行时间，用 `python tools/rsi.py schedule disable --apply` 暂停规则并撤销授权。

离线验证步骤见 [验证技能](.mtw/verify/SKILL.md)。运行 `python -m unittest discover -s tools` 可检查安装、发布、回滚和沙盒隔离行为。
