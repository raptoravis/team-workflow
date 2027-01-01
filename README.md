# Multica 团队工作流（MTW）

MTW 把一个 Multica 项目的需求、缺陷、测试与工作流维护接成可追踪的工单流程。它在本机安装一组分工明确的 Bot；工单、交接和调度状态保存在 Multica，代码交付走目标仓库的 Git 与 CI。这个仓库提供安装器、运行脚本、Bot 指令模板和离线验证，不是需要复制到业务仓库的旧版 Starter 模板集合。

## 从哪里开始

| 想做什么 | 阅读 |
| --- | --- |
| 在现有项目安装、更新或卸载 MTW | [安装与更新](docs/setup.md) |
| 更新自托管 Multica 服务器，或配置 Desktop、CLI 和 MTW 成员节点 | [自托管服务器更新与成员接入](docs/yunxing-onboarding.md) |
| 理解一张工单如何从签收到验收 | [工单流程](docs/workflow.md) |
| 查看排班、巡检、卡单和清理方法 | [日常运行](docs/operations.md) |
| 管理项目内 RSI 或独立的 MTW 自我演进环境 | [RSI 指南](docs/rsi-guide.md) |

安装需要目标 Git 仓库、可访问目标工作区的 Multica 账号，以及本机可用的运行引擎。首次管理员安装先预览，再按预览结果决定是否应用。已安装技能包也可从其 `__main__.py` 入口运行；本仓库内的等价示例如下，`<...>` 由操作者按本机实际路径填写：

```text
python .agents/skills/multica-team-workflow --project-dir <项目目录> --repo-dir <目标仓库> --repo-code <仓库代号> --mode admin --team
```

命令默认预览；确认作用范围和权限后追加 `--apply`。成员接入用 `--mode member`，不加 `--team`。安装器把该套件的本机状态放在项目目录的 `.multica/cache/<仓库代号>`，与代码仓库分开。完整步骤、登录与更新方式见[安装与更新](docs/setup.md)。

## 现在的流程

用户可以把明确的需求交给 Issuebot，或在允许探索的工作窗口由 Scanbot、Testbot、QAbot 等发现候选。Issuebot 查重并登记工单，Dispatchbot 按任务类型和可用节点派发。Devbot 在该工单的独立工作树实现并自测，Reviewbot 审查，Verifybot 独立运行仓库检查并处理交付与合并后的验收。没有足够证据、缺权限或需业务决定时，流程会留下原因并等待处理，而不是把未完成的工单算作成功。具体路径随工单类型和安装授权变化，见[工单流程](docs/workflow.md)。

工作窗口内缺省为 `explore`：可自动探索和登记新问题。窗口外以已有工单的收尾为主；临时窗口、人工暂停和额度阻断有各自的恢复条件。查看和调整方式见[日常运行](docs/operations.md)。

## 仓库里的权威入口

人类文档解释用途和操作顺序。执行前仍以对应脚本的 `--help`、安装预览、目标仓库的 `.mtw/verify/SKILL.md` 和自动化检查结果核对当前参数与实际范围。主要实现位于 [技能包](.agents/skills/multica-team-workflow/)；本仓库合同检查由 `python .agents/skills/multica-team-workflow/tests/contracts.py all`、`python tools/doc_lint.py` 和 `python -m unittest discover -s tools` 执行。

旧版中英文模板手册对应已经删除的 `templates/`、`scripts/multica-sync/` 等结构，不能直接用来操作当前版本；历史原文仍可通过 Git 查看。本文档只描述现行技能包。
