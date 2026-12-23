---
name: multica-team-workflow
description: 安装、更新、清理 Multica 团队工作流，清理已结工单的 worktree 和本地、远端分支，或设置工作窗口让团队做完剩余工单后暂停。
---

安装或更新使用 python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。默认先预览，获准后用相同参数加 --apply；清理已结工单 worktree 用 `cleanup_worktrees.py`，工作窗口与收尾用 `work_window.py`（参数见各脚本 `--help`）。
