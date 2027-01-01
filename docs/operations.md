# 日常运行

本页中的 `<状态目录>` 是管理员套件的准确缓存路径，通常为 `<项目目录>/.multica/cache/<仓库代号>`。先用技能包入口的 `--list-sets` 确认所选套件；多个仓库或多套节点时不要凭目录名猜测。

## 工作窗口与暂停

新管理员安装的默认排班为工作日 09:00–18:00 探索，其余时间只处理已有工单；时区缺省为 `Asia/Shanghai`。可以在安装时用 `--work-window` 设置循环窗口，也可以在安装后用 `work_window.py` 管理。新窗口省略模式时使用 `explore`；已有旧排班无模式时继承保存的缺省模式，因此升级前应查看预览。

```text
python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir <状态目录>
python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir <状态目录> --schedule 'mon-fri@09:00-18:00=explore'
```

第二条仍是只读预览，核对时区、窗口和在途任务后加 `--apply`。`--schedule off` 关闭循环排班；`--schedule default` 恢复缺省。`--mode existing-only` 将缺省工作模式改为只处理已有及 Issuebot 手工工单；`--run-for 2h` 或 `--pause-at 18:00` 可设置一次性窗口。`--drain` 停止探索和新提单，继续处理在途及已有队列，完成后暂停并报告未完成项。`--pause-now` 立即暂停受管自动化，但不杀死在途 Run；`--resume` 只解除非额度暂停，人工暂停与额度阻断有更严格的恢复条件。变更命令均先预览、后应用。

## 空闲时补充探索

统一收单模式下，Dispatchbot 每 5 分钟巡检，也会在收到交接时运行。它先派发已有工单。如果 QA 全部空闲、没有可执行的探索单，且 QA 和 Issuebot 都有可用容量，Dispatchbot 会提前唤醒 Explorebot。仍由 Explorebot 规划候选，再由 Issuebot 查重建单。等待重试的探索单继续占用原来的计划名额，剩余名额按 `--explore-percent` 和批次上限计算。

每小时第 7、37 分钟的定时探索保持不变。距上一轮不足 5 分钟、距下一轮不超过 5 分钟、已有探索运行或待登记请求时，调度器不会重复唤醒。暂停、收尾、仅处理已有工单和探索比例为零时不触发空闲补单。派发报告的 `idle_exploration` 记录唤醒结果，`would_request` 表示只读预览。实际建单以 Issuebot 的回执为准。

## 巡检与卡单

Generalbot 若已安装，可提供项目概览、巡检、日报、周报和效率汇总。它的结论应回到原工单和运行记录核对；报告中的等待、失败和完成是不同状态。派发卡住时，先用受管配置文件执行只读审计：

```text
python .agents/skills/multica-team-workflow/scripts/native_dispatch.py --mode audit --dry-run --config-file <已安装的调度配置文件>
```

审计可比较登记容量、线上节点、指令版本、临时限额和派发阻碍，但“节点可匹配”不等于原工单已经恢复。按原单的 assignee、claim 与对应 Run 核实实际推进。源码修复要先通过发布和 CI，再同步节点并回读运行版本；跨节点版本不同的修复不能靠改旧 release 生效。`native_dispatch.py --help` 列出当前只读和运行入口。

## 清理已结工单

`cleanup_worktrees.py` 默认只预览候选工作树、本地分支和远端交付分支。先看 `eligible` 与 `kept` 的原因，核对真实路径和工单号，再对指定已结单应用清理：

```text
python .agents/skills/multica-team-workflow/scripts/cleanup_worktrees.py --state-dir <状态目录>
python .agents/skills/multica-team-workflow/scripts/cleanup_worktrees.py --state-dir <状态目录> --issue <工单号> --local-only
```

第二条仍是预览；加 `--apply` 后只清本地工作树和分支。若不加 `--local-only`，应用时也会处理允许删除的远端交付分支。被 Git 忽略的依赖缓存只有显式指定 `--include-caches` 才纳入范围。安装器的 `--mode cleanup` 是卸载整套工作流，不能用来代替这里的工单清理。
