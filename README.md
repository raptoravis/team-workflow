# Multica 团队工作流

技能包位于 `.agents/skills/multica-team-workflow`。参数与行为以脚本 `--help` 和 `tests/` 为准；验证命令见 `AGENTS.md` 与 `.github/workflows/contracts.yml`；历史完整人工操作手册可在 git 历史（`git show 6041ad4:README.md`）查阅。

## 在开发项目中运行 RSI

管理员首次安装和完整更新默认在当前 Multica 项目启用 [mtw:RSI](.agents/skills/multica-team-workflow/README.md#在现有项目启用-rsi)。每 5 分钟巡检卡单、等待时间和 Token 用量，按需调用修复节点，独立验证通过后可发布工作流修复。无需另建项目或分支。

已有项目可用 `wizard.py --reuse --force` 预览完整更新，追加 `--apply` 后补齐缺失的 RSI 规则。用 `--no-project-rsi` 停用，后续更新保留停用选择。用 `--project-rsi` 重新启用。

## 二阶段验收

Dispatch 核实交付和 CI 后，快进、文件树相同或双方改动不重叠且合并内容符合预期的工单直接完成。改动重叠或合并结果出现额外变更时，进入二阶段。证据不全时继续等待核实。完成后按原规则清理工作目录、工作分支和交付分支。

二阶段以当前 Verify 票据、`mtw_published` 内的审查链、`mtw_merged` 和真实 PR 为准。交接时可回收一阶段的文件清单、审查字段和单独的测试记录。无需补写这些字段。

1. 在 `native_verify.py` 使用 `--action stage2-plan`。先检查合并提交。若目标分支已前进且存在相关改动，按 `targets` 再检查分支最新提交。仅变更 `.mtw/` 或能够证明无关的文件时，保留单目标。重命名按新旧路径判断，依赖锁文件等共享配置变化仍须复验。
2. 在登记工作树逐个检出计划指定的提交，使用干净的 detached HEAD。每次完整执行 `--action run-checks` 后，用只读入口 `--action stage2-target` 核对当前提交 `target`、文件树 `tree` 和该版本的验收技能。若有 `replay`，在切换提交前完成已注册的专项验收。实验环境的部署版本和一阶段审查树都不能替代当前实测目标。
3. 全部通过后，按原顺序使用 `--action finalize --tested-shas <合并提交>[,<分支提交>]`。每个目标单独留存日志和回执。重跑某一目标会清除它及后续目标的旧结果。验收期间出现新的相关改动时，交回调度器重新验收。

## 本仓库的独立工作流

用 `python tools/rsi.py bootstrap --help` 查看安装选项。首次安装时，普通工单、优化工单、CI 修复、功能清单和测试用例的 Git 交付授权默认均为 `deny`。提交、推送和合并分别授权。更新时省略的授权项沿用原设置。目标分支须已存在，安装前先预览，确认后再加 `--apply`。

`python tools/rsi.py status` 显示各节点的运行版本。出现 `mixed_releases` 为 `true` 时，需完成节点同步。`promote` 在临时工作树预检候选提交，预览保留引导仓的当前提交。应用成功且节点版本一致后才更新发布台账。`rollback` 使用台账中上一版的提交和运行版本，默认也只预览。

用 `python tools/rsi.py schedule enable` 预览 [Multica 每两小时自动晋升](docs/rsi-guide.md#自动晋升)，追加 `--apply` 为 RSI 私有节点签发晋升权限。用 `python tools/rsi.py schedule` 查看下次执行时间，用 `python tools/rsi.py schedule disable --apply` 暂停规则并撤销授权。

离线验证步骤见 [验证技能](.mtw/verify/SKILL.md)。运行 `python -m unittest discover -s tools` 可检查安装、发布、回滚和沙盒隔离行为。
