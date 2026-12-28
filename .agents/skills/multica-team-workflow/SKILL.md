---
name: multica-team-workflow
description: 安装、更新、清理 Multica 团队工作流，清理已结工单的 worktree 和本地、远端分支，设置多个工作时间窗口及各窗口的探索或仅处理工单模式（保留 Issuebot 手工提单），或创建与维护目标仓库的 `.mtw/verify/` 验证技能。
---

未指定目标时先查 `.multica/cache/`（`set.json` 含 `repo_dir`），问复用已有 cache 还是全新安装。

人工排障或恢复流转涉及目标仓库源码、配置、测试和文档修改时，也须先创建或核实本任务的独立 Git worktree，在其中编辑和验证；主工作目录只读，活动工单 worktree 不得借用。凭据清理、临时补救不能跳过此步骤。复用工单 worktree 须核对本单登记与活动 Run；需独立补救则另建人工修复 worktree，不冒充或覆盖 `mtw_issue_workspace`。误写迁移先确认文件归属、备份、逐文件校验，再仅恢复已确认的源路径；保留未知改动，禁止整体 reset、stash。cache、运行证据和经授权的运行管理按原契约处理。详见 `README.md` 的“人工协助的工作目录边界”。

安装更新：python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。先预览再 `--apply`；`cleanup_worktrees.py`、`work_window.py`、`verify_skill.py` 见 `--help`。含强制更新在内，仅改本套管理员创建的资源，保留其他成员设置。

首次管理安装须设密，线上 `--apply` 均须验密（优先用系统保存的密码）。见 `MTW_ACTION_REQUIRED workflow-password` 须停下请本人终端执行，禁代输或索取密码。
