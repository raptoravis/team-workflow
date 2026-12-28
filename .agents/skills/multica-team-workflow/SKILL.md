---
name: multica-team-workflow
description: 安装、更新、清理 Multica 团队工作流，清理已结工单的 worktree 和本地、远端分支，设置多个工作时间窗口及各窗口的探索或仅处理工单模式（保留 Issuebot 手工提单），或创建与维护目标仓库的 `.mtw/verify/` 验证技能。
---

未指定目标先查 `.multica/cache/*/set.json` 的 `repo_dir`，问复用或新装。

改源码、配置、测试、文档前按 README.md「人工协助的工作目录边界」核实独立 worktree，在其中编辑验证。主目录只读，勿借活动工单目录。误写先核属备份并校验迁移。

安装更新先预览，后加 `--apply`。参数见 `scripts/wizard.py --help`。

首次管理安装须设密，线上写入须验密，优先用已保存密码。见 `MTW_ACTION_REQUIRED workflow-password` 须停下请本人终端执行，禁代输或索取密码。
