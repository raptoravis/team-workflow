---
name: multica-team-workflow
description: 安装、更新、清理 Multica 团队工作流，配置飞书通知成员映射与 @ 测试，清理已结工单的 worktree 和本地、远端分支，设置多个工作时间窗口及各窗口的探索或仅处理工单模式（保留 Issuebot 手工提单），或创建与维护目标仓库的 `.mtw/verify/` 验证技能。
---

未指定目标先查 `.multica/cache/*/set.json` 的 repo_dir，问复用或全新安装。

通过对话直接修改本仓库且不涉及 Multica 工单时，由执行任务的 coding agent 根据实际情况选择工作目录和分支。用户有明确要求时，以用户要求为准。

执行 Multica 工单或修改所管理目标仓库的受版本控制文件时，先创建或核实本任务的独立 Git worktree，并在该目录内编辑、运行测试。此时主工作目录仅用于定位与只读检查。相关的人工协助、凭据清理和临时补救也遵守此规则。不得借用活动工单 worktree，需另建人工修复 worktree。详见 README。验证见 verify_skill.py。

预览 python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。再加 `--apply`。含强制更新在内，仅改本套管理员创建的资源。

首次须设密，线上须验密。遇 `MTW_ACTION_REQUIRED workflow-password` 停下请本人终端执行，禁代输或索取。

处理“未绑定飞书ID”、成员映射或测试消息时，读 [README.md 的成员绑定和测试](README.md#成员绑定和测试)。先确认实际发送应用，不跨应用复用 `open_id`；用户已授权发送时，才执行 `--test --apply`。
