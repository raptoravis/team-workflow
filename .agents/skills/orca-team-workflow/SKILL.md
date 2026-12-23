---
name: orca-team-workflow
description: 在 Orca 中安装、更新、强制同步或卸载基于 GitHub Issues、协调 Bot 与 Orchestration Workers 的研发团队工作流，清理已结工单的 worktree 和本地/远端分支，管理循环工作时间窗口与收尾暂停，配置飞书通知与项目巡检/日报/周报。
---

仅调用本技能或未指定目标时，先查 `.orca/cache/` 已有缓存（`config.json` 含 `repo_dir`），优先询问使用已有 cache 还是为新目录全新安装。

安装或更新使用 `python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.orca/cache/<仓库代号>"`。默认先预览，获准后加 `--apply`；清理已结工单 worktree 用 `cleanup_worktrees.py`，工作窗口与收尾用 `work_window.py`，巡检/日报/周报用 `general.py`（参数见各脚本 `--help`）。
