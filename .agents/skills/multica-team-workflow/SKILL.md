---
name: multica-team-workflow
description: 安装、更新或清理 Multica 团队工作流。
---

使用 python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。默认先预览，获准后用相同参数加 --apply。已安装的管理员套件仅更新脚本或指令时，优先追加 --reuse --refresh-nodes 受影响角色（如 qa,test,dispatch），共享脚本须覆盖所有调用方。涉及授权、配置变更或不确定影响范围时走完整更新。普通更新用 Run 和心跳核实上线。

用户要求 force、强制刷新或不等交接时，加 --reuse --force。管理员套件按现有配置刷新用 --refresh-nodes all，指定角色时只传这些角色。成员套件或完整更新省略 --refresh-nodes。已获准上线时直接加 --apply，利用内置预检立即写入。按本套清单和模板覆盖受管设置，清除多余参数和调用授权，以线上回读核实结果。不等待空闲、Run、handoff 或下一轮心跳，不取消在途任务。

退出 2 展示选项，保留已有参数。按实际 CI 验证基线。提交、推送、合并分别授权。说明本机 worktree 用全局 Git 个人身份，不披露凭据。
