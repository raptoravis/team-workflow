---
name: multica-team-workflow
description: 安装、更新、清理 Multica 团队工作流，清理已结工单的 worktree 和本地、远端分支，或设置工作窗口让团队做完剩余工单后暂停。
---

用户要求清理不再需要的 worktree 或工作树时，用 python "<技能目录>/scripts/cleanup_worktrees.py" --state-dir "<本机套件缓存>" 预览。可重复加 --issue BMTX-79 限定工单。报告 eligible 中的工作树、本地分支和 origin 远端分支，以及 kept 的保留原因。仅清理已关闭、无活动任务且全部合入目标分支的工单。测试缓存和 DokiWorlds 指定的生成文件、构建产物、测试依赖及测试库随树清理，预览时说明范围。其他依赖目录仅获准后加 --include-caches。确认删除范围包含远端分支后，按获准工单加 --apply，回报 removed 和 failed 中的已完成步骤。禁止用卸载入口 --mode cleanup 或强制删除代替。

安装或更新使用 python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.multica/cache/<仓库代号>"。默认先预览，获准后用相同参数加 --apply。首次管理员安装完成后提示原管理员在交互终端运行输出的 `--workflow-access set-password` 命令设密，禁止在聊天或命令参数中索要或传递密码。已安装的管理员套件仅更新脚本或指令时，优先追加 --reuse --refresh-nodes 受影响角色（如 qa,test,dispatch），共享脚本须覆盖所有调用方。涉及授权、配置变更或不确定影响范围时走完整更新。普通更新用 Run 和心跳核实上线。

用户要求 force、强制刷新或不等交接时，加 --reuse --force。默认省略 --refresh-nodes，走完整强制刷新，一并同步所有受管节点、工作流、标签、视图、自动化规则及触发器、Watchdog 绑定与飞书通知配置，并清理线上多余的受管资源，使线上与本套配置完全一致；仅当用户明确限定部分角色时，才加 --refresh-nodes 指定角色。已获准上线时直接加 --apply，利用内置预检立即写入。按本套清单和模板覆盖受管设置，清除多余参数和调用授权，以线上回读核实结果。不等待空闲、Run、handoff 或下一轮心跳，不取消在途任务。

用户要求“把剩余工作做完”时，用原管理员缓存运行 python "<技能目录>/scripts/work_window.py" --state-dir "<管理员缓存>" --drain。新装或升级默认启用周一至周五 09:00–17:00（Asia/Shanghai）循环工作窗口（可用 wizard.py --work-window 09:00-17:00 / off 或 work_window.py --schedule 09:00-17:00 / default / off 搭配 --days mon-fri / daily 调整）：每个工作日 17:00 自动进入 --drain 收尾已有工单后暂停，下个工作日 09:00 由 Watchdog 自动恢复。单次限时覆盖可用 --run-for 2h、--run-for 4h 或 --pause-at 18:00（保留循环排班）。若上个窗口已暂停，加 --resume。先预览并检查 upgrade_required，获准后加 --apply。

时限只约束探索新问题和创建新工单。到期自动进入 --drain，直接用 --drain 则立即生效。在途任务也停止探索和建单。截止前已有的未结工单继续正常派发、开发、返工、审查、验证和按授权合并。已有 QA 单只完成原定范围。没有可推进的工单后自动暂停，逐项报告 deferred 中未完成的工单及原因。已配置飞书通知时，窗口到期进入收尾及收尾完成暂停时自动在飞书群发通知（含运行时长、处理工单数、待完成与暂缓工单及下次恢复说明，可用 `--event work_window=off` 关闭）。

退出 2 展示选项，保留已有参数。按实际 CI 验证基线。提交、推送、合并分别授权。说明本机 worktree 用全局 Git 个人身份，不披露凭据。
