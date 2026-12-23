---
name: multica-team-workflow
description: 安装、更新、清理 Multica 团队工作流，清理已结工单的 worktree 和本地、远端分支，或设置工作窗口让团队做完剩余工单后暂停。
---

仅调用本技能或未指定目标时，先检查 `.multica/cache/` 中的已有缓存（可从 `set.json` 读取 `repo_dir`），向用户优先询问使用哪个已有 cache，还是为新的目标目录全新安装。

安装或更新使用 python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。默认先预览，获准后用相同参数加 --apply；清理已结工单 worktree 用 `cleanup_worktrees.py`，工作窗口与收尾用 `work_window.py`（参数见各脚本 `--help`）。
