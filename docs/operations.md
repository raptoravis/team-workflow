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

自托管 Multica 工单先通过对应 profile 的 Multica CLI 读取，不要仅凭 `DOKI-858` 一类编号把链接当作 Linear 工单。先用子命令帮助核对当前 CLI 参数，再读取原单和讨论。

Generalbot 若已安装，可提供项目概览、巡检、日报、周报和效率汇总。它的结论应回到原工单和运行记录核对；报告中的等待、失败和完成是不同状态。派发卡住时，先用受管配置文件执行只读审计：

```text
python .agents/skills/multica-team-workflow/scripts/native_dispatch.py --mode audit --dry-run --config-file <已安装的调度配置文件>
```

审计可比较登记容量、线上节点、指令版本、临时限额和派发阻碍，但“节点可匹配”不等于原工单已经恢复。按原单的 assignee、claim 与对应 Run 核实实际推进。源码修复要先通过发布和 CI，再同步节点并回读运行版本；跨节点版本不同的修复不能靠改旧 release 生效。`native_dispatch.py --help` 列出当前只读和运行入口。

## 交接停在 prepared

`mtw_native_handoff.phase=prepared` 表示多步交接已经开始，不代表下一阶段已派发。先读取原单 metadata、活动 Run 和最近调度 Run 的结果，再核对线上 Dispatch 指令绑定的发布版本与配置。工单带有验收标签、调度退出码为 0 或 dry-run 显示可交接，都不能证明真实交接已完成；调度可能只完成了部分写入，并将该单记为 `issue_metadata_capacity` 后继续处理其他工单。

Multica 工单 metadata 有 8 KB 容量限制。交接标记、下一阶段索引与票据消费会短暂共存，旧恢复记录和完整返工清单可能让后续写入超限。当前脚本在交接标记、`mtw_next` 和 `mtw_consumed` 写入失败时使用同一容量恢复逻辑。只有旧 `mtw_human_recovery` 属于更早的有效票据、当前 claim 一致、没有人工介入标签、待发通知、RSI 处理或活动 Run 时，才会先将原值归档到安装状态目录的 `metadata-archive/`，回读并重新核对原单后回收该字段。归档不可用、记录不明或原单发生变化时保留字段，继续报告容量阻塞。当前候选、审查证据和返工清单不属于这项回收范围。

清单本身也会占满交接空间：较大的返工清单采用有字节上限和完整性摘要的无损存储编码，读取时还原全部字段，继续检查未解决项和候选绑定。读取器兼容原始 JSON；损坏、截断或展开后超限的内容会被拒绝。旧清单造成容量错误时，只在无活动 Run 且原单状态未变的情况下原位编码，并回读核对内容完全一致，再重试原写入。内容仍在工单内，不能用删减案例、摘要或本地文件指针代替。需要先更新全部接单节点，再让新调度器转换存量清单，避免旧读取器接手新格式。

旧版实例需要管理员手动处理时，先备份完整原单和拟移除字段，确认旧票据已过期且没有活动 Run，只清理能证明已失效的记录，再由原受管调度器续接。不要直接删除 `prepared`、消费票据、伪造下一阶段索引或重跑旧 worker。若没有可安全回收的字段，应保留证据并报告容量缺口，不能通过删减验收条件腾空间。

评论也是运行触发器：向仍分配给 Review 的工单新增或编辑管理员记录，可能唤醒一个评论 Run。恢复期间先回查活动 Run，避免追加重复评论或反复触发调度；活动 Run 结束后再续接。操作记录尽量一次写准，需更正时准确说明本轮实际修改，不能把并行操作计为自己的处理。

恢复完成要同时确认：交接标记已清除，原票据已消费，下一阶段索引与证据一致，负责人和新 claim 对应目标节点，并且该 claim 的 Run 已真实创建。验收 Run 启动只说明流程恢复，最终通过仍以该轮验证结果为准。

## 清理已结工单

`cleanup_worktrees.py` 默认只预览候选工作树、本地分支和远端交付分支。先看 `eligible` 与 `kept` 的原因，核对真实路径和工单号，再对指定已结单应用清理：

```text
python .agents/skills/multica-team-workflow/scripts/cleanup_worktrees.py --state-dir <状态目录>
python .agents/skills/multica-team-workflow/scripts/cleanup_worktrees.py --state-dir <状态目录> --issue <工单号> --local-only
```

第二条仍是预览；加 `--apply` 后只清本地工作树和分支。若不加 `--local-only`，应用时也会处理允许删除的远端交付分支。被 Git 忽略的依赖缓存只有显式指定 `--include-caches` 才纳入范围。安装器的 `--mode cleanup` 是卸载整套工作流，不能用来代替这里的工单清理。
