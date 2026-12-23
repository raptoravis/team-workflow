# Orca 团队工作流 (`orca-team-workflow`)

`orca-team-workflow`（简称 **OTW**）是专门为 **Orca** 原生架构打造的研发团队自动化工作流，参考 `multica-team-workflow` 的完整流水线和工程门禁，同时彻底消除外部平台耦合，原生基于：

- **GitHub Issues & PRs (`gh` CLI)**：作为唯一工单池、标签状态机与交付基线
- **Orca 协调 Bot + Orca Automations (`orca automations`)**：负责需求受理（先检索代码库、单测与历史工单再按需追问）、定时/即时唤醒调度（2 分钟轮询 + Worker 结束即时 `--wake` + `--precheck` 零 Token 空转跳过，含每小时 `general-patrol` 零 Token 预检与 Watchdog 巡检去重分流）与项目巡检/日报/周报
- **Orca Orchestration Workers (`orca orchestration worker-start`)**：按需在独立 worktree 拉起 Dev / Review / Verify / QA / Scan / Test 执行节点，内置脱敏工单上下文直注、并行测试与树哈希缓存、`deliver`/`ci` 零 Token 内联快通、相同目录树免二次复验、既有基线失败自动建跟踪单解锁、三方冲突自动暂存、配额/瞬时故障自愈与交互权限弹窗自动拒绝（`worker_deny`）
- **飞书通知 (`feishu_notify.py`)**：支持 Webhook（签名校验）、飞书自建应用（支持 `@` 成员）、以及直接复用 Orca Bot 已绑定的飞书通道（`orca bot post`），密钥支持 `env:` 和 Windows `dpapi:`

## 架构总览

```mermaid
flowchart TB
    User[团队成员] -->|需求与缺陷| Issue[协调 Bot / finding_intake.py]
    User <-->|项目问答与汇报| General[General 巡检 / general.py]
    Issue -->|otw:kind 查重建单| Pool[GitHub Issues 工单池]
    Scan[Scan Worker] -->|.otw/features/ 清单| QA[QA Worker]
    Dispatch[Orca Automation: Dispatch + precheck] -->|派发 QA| QA
    QA -->|finding_intake.py| Pool
    Test[Test Worker] -->|finding_intake.py| Pool
    Pool --> Dispatch
    Dispatch -->|worker-start 独立 worktree| Dev[Dev Worker]
    Dev -->|dev_checks.py 冻结 TREE| Review[Review Worker]
    Review -->|approved| Verify[Verify Worker / verify_gate.py]
    Verify -->|stage-1 -> deliver -> ci -> stage-2| Delivery[GitHub PR / CI / Merge]
    Watchdog[Orca Automation: Watchdog] -->|工作日到点恢复 / 核心与辅助分流告警| Dispatch
    Dispatch -->|人工介入 / 手动合并 / 窗口收尾| Feishu[飞书通知 / Orca Bot]
    General -.->|只读巡检 / 日报 / 周报| Feishu
    Admin[管理员本机终端] -->|preview + 10m confirm| Control[general_control.py]
    Control -->|解阻 / 补触发 / 临时限额| Pool
```

## 统一命名与标签体系 (`otw:`)

- **工单标题**：`otw:[kind] 标题`，其中 `kind` 为 `bug`、`feature`、`opt`、`qa`、`ci`。
- **类型标签**：`otw:type:bug`、`otw:type:feature`、`otw:type:optimization`（对应 `opt`，涵盖性能、内存/资源优化及更直接、更简单、更少代码量的代码质量/重构优化）、`otw:type:qa-session`、`otw:type:ci-repair`。
- **来源标签**：`otw:source:issuebot`、`otw:source:qabot`、`otw:source:testbot`、`otw:source:verifybot`、`otw:source:ci`。
- **阶段标签（互斥）**：`otw:stage:todo` → `otw:stage:in-progress` → `otw:stage:review` → `otw:stage:verify-1` → `otw:stage:deliver` → `otw:stage:ci` → `otw:stage:verify-2` → 关闭（`CLOSED`）。
- **控制标签**：`otw:need-human`、`otw:regression`、`otw:quota-retry`、`otw:attempt:0..3`。
- **分支规范**：本地工单分支 `otw/issue-<编号>-<ascii-slug>`，远端交付分支 `fix/otw-<编号>-<ascii-slug>`。

## 快速开始

所有写操作默认**只读预览**，核对输出并获准后，给同一条命令追加 `--apply`。

### 1. 安装或更新套件 (`wizard.py`)

```powershell
$skill = ".agents/skills/orca-team-workflow"
$state = ".orca/cache/myrepo"

# 预览安装（缺必选授权项时以退出码 2 列出选项）
python "$skill/scripts/wizard.py" `
  --non-interactive `
  --repo-dir "D:/dev/myrepo" `
  --state-dir $state `
  --bot "空明" `
  --verify-commit allow --verify-push allow --verify-merge deny `
  --scan-publish split --test-publish deny `
  --ci-mode configured --ci-check "CI / test" `
  --merge-policy manual `
  --generalbot

# 获准后应用
python "$skill/scripts/wizard.py" ... --apply
```

常用运维参数：
- **局部刷新**（仅更新脚本和受影响角色）：`--reuse --refresh-nodes dispatch,qa,verify`
- **立即强制全量对齐**（同步标签、Automations、配置并清理多余受管 Automation，不取消在途 Worker）：`--reuse --force`
- **按角色指定模型与远端机器**：`--role-model dev=codex:gpt-5:high --role-server verify=mac-mini`
- **预设验证命令**（可重复，加速并统一验收门禁）：`--verify-check "python -m pytest -q" --verify-check "npm test"`
- **卸载整套自动化**（保留代码仓库与业务工单）：`--mode cleanup`

### 2. 工作时间窗口与收尾暂停 (`work_window.py`)

新安装默认启用 **周一至周五 09:00–17:00 (`Asia/Shanghai`)** 循环工作窗口：每个工作日 17:00 自动进入 `--drain` 收尾已有工单后暂停托管自动化（保留日报、周报和 Watchdog 独立排期），下个工作日 09:00 由 Watchdog 自动恢复。

```powershell
# 查看当前窗口、排班与上次暂停报告
python "$skill/scripts/work_window.py" --state-dir $state

# 立即停止探索新问题与建单，把当前剩余工单做完后自动暂停
python "$skill/scripts/work_window.py" --state-dir $state --drain
python "$skill/scripts/work_window.py" --state-dir $state --drain --apply

# 单次限时覆盖（例如加班 2 小时）或调整循环排班
python "$skill/scripts/work_window.py" --state-dir $state --run-for 2h --resume --apply
python "$skill/scripts/work_window.py" --state-dir $state --schedule 09:00-18:00 --days mon-fri --apply
python "$skill/scripts/work_window.py" --state-dir $state --schedule off --apply
```

### 3. 清理已结工单的工作树和分支 (`cleanup_worktrees.py`)

```powershell
# 只读预览：检查 eligible 与 kept 保留原因
python "$skill/scripts/cleanup_worktrees.py" --state-dir $state

# 获准后按工单执行清理（先精确删远端 fix/otw-* 分支，再删本地 worktree 和 otw/* 分支）
python "$skill/scripts/cleanup_worktrees.py" --state-dir $state --issue 42 --apply
```

### 4. 配置飞书通知 (`feishu_notify.py`)

```powershell
# 方式 A：复用 Orca Bot 已绑定的飞书通道
python "$skill/scripts/feishu_notify.py" --state-dir $state --enable --mode orca_bot --orca-bot "空明" --apply

# 方式 B：飞书群 Webhook 或自建应用（密钥推荐 env:变量名 或 Windows dpapi:）
python "$skill/scripts/feishu_notify.py" --state-dir $state --enable --mode webhook --webhook-url "env:OTW_FEISHU_WEBHOOK" --apply

# 关闭单独某类事件通知（如静音工作窗口通知）
python "$skill/scripts/feishu_notify.py" --state-dir $state --event work_window=off --apply
```

### 5. 只读巡检、Watchdog 分流告警与受控管理员操作 (`general.py` / `watchdog.py` / `general_control.py`)

- **General 巡检降频与去重**：`general-patrol` 默认按每小时（`0 * * * *`）以零 Token `--precheck` 运行；当 `watchdog` 自动化处于启用状态时，自动将规则失败与心跳巡检委派给 Watchdog（`rules_delegated_to: "watchdog"`），避免重复拉取运行记录与重复告警，聚焦运行态、缺失自动化及工单业务风险（待人工介入、48 小时无活动）。Watchdog 暂停或缺失时自动回退全量检查。
- **Watchdog 核心/辅助分流与可操作心跳诊断**：`health.py` 与 `watchdog.py` 对心跳状态（`missing`/`invalid`/`future`/`unmatched`/`stale`/`fresh`）和 `scan`/`test` 已完成 Run 的未写心跳原因（`wait_deployment`、`tip_changed`、`env_dependency_missing`、`preflight_failed`、`test_gate_failed`、`window_stopped` 及近期根因回溯）做闭集安全归类（不泄露原始日志或凭据）。仅存在 `scan`/`test`/`general_*` 等辅助轨道阻塞时发送橙色提醒卡片（`auxiliary_stalled`，明确标注“主派单正常”），且不唤醒 LLM；核心调度阻塞发红色告警（`dispatch_stalled`），全部恢复后自动发送绿色恢复通知。

```powershell
# 只读报告（不发送飞书，除非显式加 --notify）
python "$skill/scripts/general.py" --state-dir $state --mode overview
python "$skill/scripts/general.py" --state-dir $state --mode patrol
python "$skill/scripts/general.py" --state-dir $state --mode daily
python "$skill/scripts/general.py" --state-dir $state --mode weekly
python "$skill/scripts/general.py" --state-dir $state --mode quality
python "$skill/scripts/general.py" --state-dir $state --mode efficiency
python "$skill/scripts/general.py" --state-dir $state --issue 42

# 受控管理员操作（先预览获取 confirm，再在 10 分钟内 --apply --confirm）
python "$skill/scripts/general_control.py" --state-dir $state --unblock 42 --evidence "已人工补齐测试凭据"
python "$skill/scripts/general_control.py" --state-dir $state --recover dispatch
python "$skill/scripts/general_control.py" --state-dir $state --limit dev --slots 1 --minutes 60
python "$skill/scripts/general_control.py" --state-dir $state --restore dev
```

## 运行契约测试

所有测试完全离线运行，使用真实本地 Git 裸仓库 + 模拟 `gh` / `orca` CLI，不访问网络、不改动线上状态：

```powershell
$skill = ".agents/skills/orca-team-workflow"
python "$skill/tests/contracts.py" all
```
