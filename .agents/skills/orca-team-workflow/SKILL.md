---
name: orca-team-workflow
description: 在 Orca 中安装、更新、强制同步或卸载基于 GitHub Issues、协调 Bot 与 Orchestration Workers 的研发团队工作流，清理已结工单的 worktree 和本地/远端分支，管理循环工作时间窗口与收尾暂停，配置飞书通知与项目巡检/日报/周报。
---

用户要求清理不再需要的 worktree 或工作树时，用 `python "<技能目录>/scripts/cleanup_worktrees.py" --state-dir "<本机套件缓存>"` 预览。可重复加 `--issue 42` 限定 GitHub 工单编号。报告 `eligible` 中的工作树、本地 `otw/...` 分支和 `origin` 上的 `fix/otw-...` 远端分支，以及 `kept` 的保留原因。仅清理 GitHub 已关闭、无活动 Orca Worker 且全部提交已合入目标分支的工单。测试缓存随树清理，其他忽略依赖目录（`node_modules`、`.venv`）仅获准后加 `--include-caches`。确认删除范围包含远端分支后，按获准工单加 `--apply`，回报 `removed` 和 `failed` 中的已完成步骤。禁止用卸载入口 `--mode cleanup` 或强制删除代替。

安装或更新使用 `python "<技能目录>/scripts/wizard.py" --non-interactive --repo-dir "<目标仓库>" --state-dir "<项目>/.orca/cache/<仓库代号>"`（可选 `--bot "<Orca Bot 名称>"` 绑定协调 Bot，或默认使用本机默认 Agent）。默认先只读预览，获准后用相同参数加 `--apply`。已安装套件仅更新脚本或局部角色时，优先追加 `--reuse --refresh-nodes` 指定受影响角色（如 `dispatch,qa,verify`），共享脚本须覆盖所有调用方。涉及授权、CI 策略或不确定影响范围时走完整更新。普通更新后用 `health.py` 和实际 Run 核实上线。

用户要求 force、强制刷新或全量对齐时，加 `--reuse --force`。默认省略 `--refresh-nodes`，走完整强制刷新，一并同步所有受管 GitHub `otw:*` 标签、Orca Automations、不可变发布快照与本地配置，并清理本套线上多余的受管 Automation，回读核实结果；仅当用户明确限定部分角色时，才加 `--refresh-nodes` 指定角色。已获准上线时直接加 `--apply`，不取消在途 Orca Workers。

用户要求“把剩余工作做完”或调整作息时，用原缓存运行 `python "<技能目录>/scripts/work_window.py" --state-dir "<缓存目录>" --drain`。新装默认启用周一至周五 09:00–17:00（`Asia/Shanghai`）循环工作窗口（可用 `wizard.py --work-window 09:00-17:00 | off` 或 `work_window.py --schedule 09:00-17:00 | default | off` 搭配 `--days mon-fri | daily` 调整）：每个工作日 17:00 自动进入 `--drain` 收尾已有工单后暂停受管自动化（保留日报、周报与 Watchdog 独立排期），下个工作日 09:00 由 Watchdog 自动恢复。单次限时覆盖可用 `--run-for 2h`、`--pause-at 18:00`（保留循环排班）；显式立即暂停用 `--pause-now`（不随排班自动恢复）。若上个窗口已暂停，加 `--resume`。先预览并核对 `would_resume` 与 `still_paused_manual`，获准后加 `--apply`。

时限只约束探索新问题和创建新工单。到期自动进入 `--drain`，直接用 `--drain` 则立即生效；在途任务也停止探索和建单。截止前已有的未结工单继续正常派发 Dev、Review、Verify、CI 核查和按授权合并；已有 QA 单只完成原定范围。没有可推进的工单后自动暂停，逐项报告 `deferred` 中未完成的工单及原因。已配置飞书通知（`feishu_notify.py` 支持 Webhook、自建应用及 Orca Bot 飞书通道，密钥支持 `env:` 与 Windows `dpapi:`）时，窗口到期进入收尾及收尾完成暂停时自动发飞书卡片，可用 `--event work_window=off` 关闭。

项目只读巡检、日报、周报、质量审计、外部提交、发版追踪与效率分析用 `python "<技能目录>/scripts/general.py" --state-dir "<缓存目录>" --mode overview|patrol|daily|weekly|quality|commits|release|efficiency`（单工单排查加 `--issue <编号>`）。`general-patrol` 默认每小时以零 Token `--precheck` 运行，启用 Watchdog 时自动将规则失败与心跳巡检委派给 Watchdog 避免重复告警；Watchdog 区分核心调度告警与辅助轨道提醒（主派单正常时发橙色提醒并跳过 LLM 唤醒），恢复后自动发送恢复通知。管理员解阻（`--unblock`）、补触发（`--recover`）与临时并发限额（`--limit`/`--restore`）必须在本机终端用 `general_control.py` 先预览获取 10 分钟有效的 `--confirm`，核对后再加 `--apply --confirm <token>`。

退出码 2 展示缺省选项，补全时保留已有参数。按实际 CI 验证基线。提交（`--verify-commit`）、推送（`--verify-push`）、合并（`--verify-merge`）及优化项/CI 修复单分别独立授权。本机 worktree 沿用全局 Git 个人身份，严禁披露任何凭据。
