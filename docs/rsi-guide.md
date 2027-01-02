# RSI：项目内修复与独立演进

MTW 有两种不同范围的 RSI。管理员套件可在当前业务项目启用私有 RSI，巡检卡单和效率问题、按授权分析或修复；`tools/rsi.py` 则管理一个独立的 MTW 自我演进环境，使用隔离的 clone、工作树和状态目录。独立环境的候选代码不会因为 Git 合并就自动成为业务项目正在运行的节点版本。

## 当前项目内的 RSI

管理员完整安装和更新默认启用项目 RSI。已有项目曾用 `--no-project-rsi` 停用时，更新保留该选择；显式 `--project-rsi` 可重新启用。先用 `project_rsi_setup.py status --state-dir <状态目录>` 查看绑定、规则和近期结果，`preview` 查看变更。启停、同步和立即运行都应先看预览，再按授权追加 `--apply`。项目 RSI 的修复工作树、推送与成员同步由独立权限选项控制，不会因“启用巡检”而一并获得。

```text
python .agents/skills/multica-team-workflow/scripts/project_rsi_setup.py status --state-dir <状态目录>
python .agents/skills/multica-team-workflow/scripts/project_rsi_setup.py sync --state-dir <状态目录>
```

若报告 `GrantScopeChanged`，应核对安装范围，由管理员预览并应用 `sync`，随后确认下一次巡检。若报告源码工作区非干净 `main`，保留当前用户改动，待条件恢复再重试，不要为了通过巡检丢弃工作区内容。

匹配当前票据的 QA 服务超时和续测耗尽案例会按需附带固定的 `diagnostic_guidance`，普通任务和已结单复盘不追加恢复步骤。元数据容量指引由维护人确认真实调度原因后按需读取。这些指引仅辅助定位，不授予环境配置、额外 Run 或解阻权限；用法与证据边界见[日常运行](operations.md#服务读取超时与代理)。

`project_rsi_worker.py context` 按案例返回 `case_guidance`。在途诊断按需提供业务补丁、测试用例返工或 QA 恢复步骤，结束单只提供复盘要求。复盘时间线里只有 `run` 的行按 `runs.id` 查同一次运行，原始记录和不一致的观测仍完整保留。显式报告 `environment` 的一阶段验收只有在原票据、预检 Run 和已审候选匹配，修复经独立验证、CI、部署及节点回读后，才可恢复同一阶段。授权、业务决定和工作树风险不能走该路径。

真实跨节点补验另有按需主题和只读源码身份工具，见[真实跨节点补验](operations.md#真实跨节点补验)。它不因工单标题或普通复盘自动加载；跨端送达、接收端缓存变化和失败轮次仍需真实观测，不能由复盘建议代替实测。

项目 RSI 也会复盘最近两天结束的工单：失败、取消、恢复记录或长耗时会触发复盘；正常完成的受管执行按稳定的十分之一抽样。每次空闲扫描只读取一小页、最多启动一项复盘；待处理队列持续有任务时，复盘扫描间隔至少一小时，避免一直被普通诊断挤掉。同一原工单形成有效复盘后不会重复复盘，即使后续状态或执行快照改变；未形成有效报告的启动失败最多重试三次。复盘记录区分执行时间、等待和证据缺口；确认可修复的工作流问题须提交补丁和新增回归测试，经独立验证、发布及节点部署后才计为改进。若根因涉及 RSI 禁止自行修改的控制器或授权模块，复盘保留为 `needs_maintainer`，附修复方案和验证方法，不计作已完成。`status` 中的 `retrospectives` 显示完成、待处理和待维护数量，`recurring_roots` 只提供根因线索，不能单独授权重试或认定修复有效。

## 独立的 MTW 自我演进环境

`tools/rsi.py` 默认把环境放在当前仓库父目录的 `mtw-rsi`，其中分别保存干净 clone、工作树和状态。`bootstrap` 先预览创建计划，`status` 只读查看运行版本与候选分支，`promote` 先执行金丝雀预检，确认后才用 `--apply` 晋升节点；`rollback` 以发布台账中的上一健康版本为目标，默认也只预览。

```text
python tools/rsi.py bootstrap
python tools/rsi.py status
python tools/rsi.py promote
python tools/rsi.py schedule status
```

`schedule enable` 可预览每两小时一次的自动晋升，追加 `--apply` 才启用；`schedule disable` 同理。业务项目要获得已验证的改进，须先检查并合入主线，再通过该项目的安装器预览、应用更新、回读节点版本和必要的 CI。完整参数以各子命令的 `--help` 为准；不要在日常开发检出目录里手工改独立环境的发布台账。
