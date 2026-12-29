---
name: multica-team-workflow
description: 安装、更新、清理 Multica 团队工作流，配置飞书通知成员映射与 @ 测试，清理已结工单的 worktree 和本地、远端分支，设置多个工作时间窗口及各窗口的探索或仅处理工单模式（保留 Issuebot 手工提单），或创建与维护目标仓库的 `.mtw/verify/` 验证技能。
---

未指定目标先查 `.multica/cache/*/set.json` 的 repo_dir，问复用或全新安装。

目录见 AGENTS.md；验证见 verify_skill.py；流程、飞书及 Playwright 安装见 [README](README.md)，发送须授权。使用前检查依赖，缺失先提示安装。

预览 python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。加 `--apply` 写入，仅改本套管理员资源。

首次设密、线上验密。遇 `MTW_ACTION_REQUIRED workflow-password` 请本人终端执行，禁代输索取。
