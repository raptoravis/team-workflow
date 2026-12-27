---
name: multica-team-workflow
description: 安装、更新、清理 Multica 团队工作流，清理已结工单的 worktree 和本地、远端分支，设置多个工作时间窗口及各窗口的探索或仅处理工单模式（保留 Issuebot 手工提单），或创建与维护目标仓库的 `.mtw/verify/` 验证技能。
---

未指定目标时先查 `.multica/cache/`（`set.json` 含 `repo_dir`），问复用已有 cache 还是全新安装。

安装更新：python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。先预览再 `--apply`；`cleanup_worktrees.py`、`work_window.py`、`verify_skill.py` 见 `--help`。

首次管理安装须设密，线上 `--apply` 均须验密（优先用系统保存的密码）。见 `MTW_ACTION_REQUIRED workflow-password` 须停下请本人终端执行，禁代输或索取密码。
