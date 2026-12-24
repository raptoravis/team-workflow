---
name: multica-team-workflow
description: 安装、更新、清理 Multica 团队工作流，清理已结工单的 worktree 和本地、远端分支，设置工作窗口让团队做完剩余工单后暂停，或创建与维护目标仓库的 `.mtw/verify/` 验证技能。
---

未指定目标时，先查 `.multica/cache/`（`set.json` 含 `repo_dir`），向用户询问复用已有 cache 还是全新安装。

安装或更新使用 python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。先预览，获准后加 --apply；清理 worktree 用 `cleanup_worktrees.py`，工作窗口用 `work_window.py`，`.mtw/verify/` 验证技能用 `verify_skill.py`（详见 `--help`）。
