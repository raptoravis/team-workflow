# Multica 团队工作流

MTW 在 Multica 创建的 Bot、标签、自动化、工作流和共享视图统一以 `mtw:` 开头。只有 Issue 标题用 `mtw:[kind] 标题`，例如 `mtw:[bug] 保存失败`。业务单分为 `bug`（缺陷）、`feature`（新功能）、`opt`（优化，涵盖性能、内存/资源以及行为等价下更直接、更简单、更少代码量的代码质量/重构优化，对应 `mtw:type:optimization` 标签）。QA 会话、CI 修复和调度控制单分别用 `qa`、`ci`、`control`。

QA 会话标题直接显示功能和路径（如 `mtw:[qa] login / mobile`）或只读代码审计目标（如 `mtw:[qa] refactor:auth`）。创建日期可在工单详情中查看。

更新时会为能核实来源的历史工单补齐前缀，将历史 `mtw:[refactor]` 统一收敛为 `mtw:[opt]`，并移除 QA 会话标题开头的日期，包括已关闭的工单。正在运行的业务单和 QA 会话留到下次更新处理，人工创建的工单保持原题。

[安装技能](.agents/skills/multica-team-workflow/SKILL.md) · [向导](.agents/skills/multica-team-workflow/scripts/wizard.py) · [自动化检查](.github/workflows/contracts.yml)

## 管理员与更新权限

**只有原安装管理员可以首次设密、忘记密码时重置或撤销授权。** 已知当前密码的工作区管理员可以换新密码，也可凭密码单次代改、长期接管、清理本人或指定成员的执行节点，或卸载整套共享工作流。**换密和远程清理都必须验证当前密码，长期接管不免密。**

下表中的管理员均须在操作时具备工作区 `owner` 或 `admin` 角色。普通成员即使知道密码，也不能取得管理权限。

| MTW 操作 | 原安装管理员 | 其他工作区管理员 | 当前长期接管人 | 普通成员 |
| --- | --- | --- | --- | --- |
| 查询共享工作流授权状态 `status` | 可以 | 可以 | 可以 | 不可 |
| 修改流程说明、重排已有状态列 | 可以 | 每次验证密码 | 免密 | 不可 |
| 逐条暂停或恢复托管自动化 | 可以 | 每次验证密码 | 免密 | 不可 |
| 取得长期管理权 `takeover` | 已有管理权 | 验证密码后接管 | 已接管 | 不可 |
| 首次设密、忘记密码时重置或撤销授权 | 可以 | 不可 | 不可 | 不可 |
| 修改授权密码 `change-password` | 验证当前密码 | 验证当前密码 | 验证当前密码 | 不可 |
| 更新原安装套件、管理私有节点及 Git 授权 | 可以 | 不可 | 不可 | 不可 |
| 归档本人或指定成员的 MTW 执行节点 | 每次验证密码 | 每次验证密码 | 每次验证密码 | 不可 |
| 卸载整套共享工作流 | 每次验证密码 | 每次验证密码 | 每次验证密码 | 不可 |
| 清理原管理员的本机安装缓存与工作树 `--mode cleanup` | 可以 | 不可 | 不可 | 不可 |

**如何选择授权方式**

- **只改一次**用 `--workflow-access edit`。密码仅授权本次操作，长期接管人保持不变。
- **持续管理**用 `--workflow-access takeover`。同时只能有一名长期接管人。新接管人替换上一位，原管理员保留管理权。接管不迁移私有 Agent、Runtime、登录凭据或安装资源，也不改变工作流所有者。
- **修改密码**用 `change-password`。输入当前密码，再输入两次不同于当前密码的新密码。成功后旧密码和全部长期接管授权立即失效。改密人不会自动成为接管人，原安装管理员身份保持不变。
- **收回权限**由原管理员执行 `revoke`，或用 `set-password` 重置密码。两者都会取消长期接管。其他管理员使用 `set-password` 时仍会要求验证当前密码，不能绕过验证重置。

免密操作仍须用本人账号登录、预览并确认。具体命令见[设置授权密码与接管共享工作流](#设置授权密码与接管共享工作流)。

### 安装、更新与清理

首次建立项目流程须核对工作区管理角色。普通成员使用 `--mode member` 和独立缓存维护自己的执行节点及调用授权。项目负责人、技术负责人、Agent 调用权限和 `--mode admin`、`--team`、`--reuse` 参数均不授予管理权。

已有托管规则时，其他机器上的独立新安装按成员模式处理。更新原套件须使用原账号和原缓存。向导在预览和应用前核对实时角色、规则创建者、Dispatch 和 CONTROL 归属。指定了无权使用的管理员配置、归属不明或清单不完整时，停止更新。

远程清理使用 [`--workflow-access cleanup`](#凭密码清理执行节点或卸载工作流)。原套件的本机清理入口 `--mode cleanup` 仍须核对原账号、管理套件与资源账本。对已登记工作流和 CONTROL 的套件，先完成远程卸载，再由原管理员清理本机缓存和工作树。旧 `--switch-admin` 的 `release`、`grant`、`accept` 与历史移交凭据均已禁用。遇到归属冲突时保留 CONTROL 和现有规则，先核实远端状态。

### 设置授权密码与接管共享工作流

原管理员应在需要兜底前设置密码。首次管理员交互安装完成时，向导会直接在终端隐藏提示输入两次密码完成首次设密（若当前 Python 缺少 `cryptography`，自动通过 `uv run --with-requirements` 隔离执行，缺失 `uv` 时输出手工命令）；`--non-interactive` 首次安装不会通过命令参数或聊天接收密码，而是在完成后输出交互设密命令。未设置时，其他账号无权代改或接管，远程清理也不可用。授权仅适用于当前项目独占、原安装管理员创建的 MTW 工作流。`edit` 可修改流程说明、重排已有状态列，或逐条暂停、恢复同项目托管自动化。不能通过 `edit` 删除资源、增删状态、覆盖交接处理器、修改 Git 授权或重装私有节点。暂停和恢复不取消在途任务，也不能越过工作窗口或维护保护。

在仓库根目录的交互终端运行。以下 PowerShell 示例用 `uv` 隔离密码功能依赖，也可在独立 Python 环境中先安装 `requirements-workflow-access.txt`。每次写入先预览，核对目标账号、工作流和变更，再给同一命令追加 `--apply --confirm <本次预览的 confirm>`。`confirm` 有效期为 10 分钟，只用于核对计划，不能代替密码。

```powershell
$skill = ".agents/skills/multica-team-workflow"
$access = @("run", "--no-project", "--python", "3.12", "--with-requirements", "$skill/requirements-workflow-access.txt", "python", "$skill/scripts/wizard.py", "--workflow-access")

# 原安装管理员首次设密，或忘记密码时重置
$homeArgs = @("--state-dir", ".multica/cache/dokiworlds")
uv @access status @homeArgs
uv @access set-password @homeArgs
uv @access set-password @homeArgs --apply --confirm "<本次预览的 confirm>"

# 新管理员在自己的机器登录本人账号，无须取得原管理员的缓存或登录凭据
$target = @("--workspace", "<工作区 UUID>", "--project", "<项目 UUID>")
uv @access status @target

# 持有当前密码的工作区管理员修改密码，无须先接管
uv @access change-password @target
uv @access change-password @target --apply --confirm "<本次改密预览的 confirm>"

# 需要单次代改时使用生效中的密码
uv @access edit @target --description "项目研发与验收流程"
uv @access edit @target --description "项目研发与验收流程" --apply --confirm "<本次预览的 confirm>"

# 需要持续管理时，单独预览并应用接管
uv @access takeover @target
uv @access takeover @target --apply --confirm "<本次预览的 confirm>"

# 后续修改示例，按需选择一项
uv @access edit @target --order "backlog,todo,in_progress,in_review,blocked,done,cancelled"
uv @access edit @target --rule qa --rule-status paused
uv @access edit @target --rule qa --rule-status active

# 原管理员撤销全部授权
uv @access revoke @homeArgs
uv @access revoke @homeArgs --apply --confirm "<本次预览的 confirm>"
```

- 密码只在实际执行的交互终端隐藏输入。设置时输入两次。使用密码管理器生成独立的 20 至 512 字符长随机密码，经可信渠道交付。不要把密码写入命令参数、环境变量、工单、聊天、Git 或配置文件。
- 首次设密会在 CONTROL 上新增两条机器可读的根评论，保存随机盐、验签公钥和授权记录。密码和私钥不落盘、不上传。公钥可被有权限读取 CONTROL 的人看到，因此要使用高强度随机密码。
- 每次换密都会新建一条授权记录，以当前密码对应的签名确认新公钥和记录版本。验证从原管理员首次发布且未编辑的记录开始。记录冲突或签名校验失败时停止授权，不回退使用旧密码。操作中断后先查询 `status`，必要时由原管理员重置。
- 每次执行都会复核当前身份、归属和授权。需要确认 Multica 允许当前账号访问 CONTROL、更新共享工作流及对应自动化。命令不能代替平台权限。授权密码不提供原管理员的登录能力。

### 凭密码清理执行节点或卸载工作流

使用上面的 `$access` 和 `$target`。以下三种范围互斥，必须明确选一种。先预览并逐项核对节点 ID、归属、将删除的自动化、视图和工作流。预览不需要输入密码，应用时在交互终端输入当前授权密码。

```powershell
# 仅本人在该项目、仓库和分支下的执行节点
uv @access cleanup @target --target-user self

# 指定一名工作区成员，使用完整成员 UUID
uv @access cleanup @target --target-user "<成员 UUID>"
uv @access cleanup @target --target-user "<成员 UUID>" --apply --confirm "<该成员本次预览的 confirm>"

# 整套共享工作流，包含所有成员在本套下的执行节点
uv @access cleanup @target --whole-workflow
uv @access cleanup @target --whole-workflow --apply --confirm "<整套卸载本次预览的 confirm>"
```

- **成员清理**先停止向目标节点派单，再归档该成员的 Dev、Review、Verify 和 QA 节点。保留管理节点、项目工作流和其他成员的节点。清理某个角色的最后一个节点会导致该角色暂时无法接单。原管理员可在下次更新时同步队列。
- **整套卸载**暂停并删除本套自动化，归档本套执行和管理节点，移除本套共享视图，将项目切回默认流程，删除原 MTW 工作流和 CONTROL。CONTROL 上的密码及接管授权随之失效。此操作不会删除工作区成员、业务工单、工作区共用标签、代码仓库或其他机器上的文件。
- **中断处理**　节点忙、工单未释放、票据未结清、身份变化或归属不明时停止，不强制取消在途任务。已暂停的规则或节点可能保持暂停。核实当前状态后重新预览，不能用旧确认码扩大范围。解绑后中断时，原命令会验证签名回执，重新验密后仅完成剩余卸载步骤。

**平台权限边界**　以上限制由当前版本的 MTW 管理工具执行。[Multica 的工作流权限](https://multica.ai/docs/workflows)仍允许工作区管理员设置流程交接，项目负责人也可能切换项目绑定。直接使用平台界面、原生 CLI、API 或旧版工具的操作不经过本仓库的校验。若要阻止这些入口的修改，需要在服务端限制工作流修改、删除和项目绑定权限，并保护原管理员账号及运行环境。

## 团队架构

有新需求、要报 Bug 或修改需求时找 **Issuebot**。想知道项目进展、测试情况、哪些工单卡住时找 **Generalbot**。Generalbot 是可选的管理节点，研发流水线无需等待它批准或在线。

```mermaid
flowchart TB
    User[团队成员] -->|需求与问题| Issue[mtw:Issuebot]
    User <-->|项目问答与汇报| General[mtw:General]
    Issue --> Pool[Multica 工单池]
    Scan[mtw:Scanbot] -->|功能清单| QA[mtw:QAbot]
    Dispatch[mtw:Dispatchbot] -->|派发测试| QA
    QA -->|测试发现| Pool
    Test[mtw:Testbot] -->|测试发现| Pool
    Pool --> Dispatch
    Dispatch -->|按阶段调度| Dev[mtw:Devbot]
    Dev -->|候选版本| Review[mtw:Reviewbot]
    Review -->|审查结果| Verify[mtw:Verifybot]
    Verify --> Delivery[PR、CI 与合并记录]
    General -.->|工单与风险| Pool
    General -.->|运行健康| Dispatch
    General -.->|QA 会话| QA
    General -.->|自动化测试清单| Test
    General -.->|功能与测试路径| Scan
    GitHub[GitHub Push 与工作流事件] -->|Webhook 唤醒| General
    General -.->|核实版本和复验回执| Env[部署环境]
    General -.->|交付统计| Delivery
    General -.->|模型与并发分析| Runs[项目 Run 与模型对照记录]
    Admin[安装管理员] -->|本机预览与确认| Ops[general_control.py]
    Ops -->|受控解阻| Pool
    Ops -->|失败恢复与限额| Dispatch
```

实线表示业务流转，阶段间由 Dispatchbot 调度。虚线表示 Generalbot 只读查询。图中使用角色名，实际节点名带成员和机器等后缀。

| 角色 | 负责的工作 |
| --- | --- |
| Issuebot | 受理、澄清和拆分需求，查重、建单、记录验收条件并回复提出人 |
| Scanbot | 从目标分支维护功能清单与测试路径 |
| QAbot | 执行实际功能测试、记录证据和测试缺口，提交发现 |
| Testbot | 维护并运行自动化测试，按授权发布测试资产，提交缺陷 |
| Dispatchbot | 选择节点、派单、跟踪票据、处理重试与冷却、即时提醒人工介入 |
| Devbot | 实现和修复，提交候选版本及自测证据 |
| Reviewbot | 独立审查候选变更，指出风险和遗漏 |
| Verifybot | 验收候选版本，按授权交付、跟踪 CI 与合并结果 |
| Generalbot | 回答项目问题，诊断运行异常，跟踪人工介入、外部提交与发版，审计 QA 覆盖和重复缺陷，分析模型和资源利用率，提供调度建议与日报、周报 |

### 启用 mtw:General

在管理员套件安装或更新时加 `--generalbot`。未选择的套件保持原样，已安装的套件随 `--reuse` 升级。Generalbot 沿用 Dispatch 的 Runtime 和模型，独立节点串行运行。默认仅本人可调用，关闭飞书推送。聊天和自动化只读查询项目、Git 历史和部署信息，不建单、不改工单、不发起重试、不写仓库。需求全部由 Issuebot 处理，执行调度与合并继续走原工作流。解阻、恢复和资源调整使用独立的本机管理员入口。

```powershell
$scripts = ".agents/skills/multica-team-workflow/scripts"
$state = ".multica/cache/dokiworlds"
# 新版首次管理员安装套件代号默认为 admin；旧版存量管理员缓存请改为 default，单套件目录也可省略 --set
$general = @("--non-interactive", "--repo-dir", "D:/dev/dokiworlds.git", "--state-dir", $state, "--set", "admin", "--reuse", "--generalbot")
python "$scripts/wizard.py" @general
```

预览中核对项目、节点、调用范围和自动化。GitHub 项目有四条定时规则和两条 Webhook 规则，其他仓库只安装定时规则。安装授权后使用 `python "$scripts/wizard.py" @general --apply`。如果已有合并票据，先确认真实合入结果，保留原记录。升级保留各条规则原有暂停状态。

| 可选参数 | 作用 |
| --- | --- |
| `--general-workspace` / `--no-general-workspace` | 开放给工作区全体成员或收回至仅本人。开放前确认成员均可查看该项目的工单摘要。不会修改 Issuebot 的权限 |
| `--general-notify` / `--no-general-notify` | 开启或关闭由 Generalbot 专用飞书应用发送摘要。与聊天调用权限分别设置 |

聊天可以问“哪些工单解除人工介入后还没重启”“哪些功能变更后缺少测试证据”“这个 PR 合并后在 test 复验过吗”。飞书聊天需要单独绑定该 Agent，群聊需明确 @，只回原会话。推送不沿用默认 @ 名单，不发送工单正文。

**专用飞书机器人**　在管理员缓存的 `general-feishu-notify.json` 中设置 `enabled: true` 和 `mode: app`，在 `app` 中填写 Generalbot 的 `app_id`、`app_secret` 和该应用可见的目标群 `chat_id`。密钥可用独立的 `env:变量名`，Windows 也可用 `dpapi:` 加当前用户加密后的 Base64 值。发送前核对机器人名称与本套 Generalbot 节点名称，支持飞书截断到 32 个字符。缺少专用配置或身份不符时停止发送，不回退到 Issue 的 `feishu-notify.json`。从旧版升级时也需单独配置。

开启 `--general-notify` 后，在 Multica 自动化页面手动运行任一 Generalbot 任务都会向群里发送摘要，即使没有新增风险、提交或发版。每次手动运行按 Run ID 单独去重，不占用定时或 Webhook 通知的去重额度。只有核实为对应自动化的在途 Run 才能推送，聊天和本地只读命令不会推送。未开启时可在 Run 结果查看报告。

| 自动化 | 触发方式（北京时间） | 输出 |
| --- | --- | --- |
| `mtw:General项目巡检` | 每小时 | 聚焦工单业务风险（需人工介入、阻塞、超截止日、48 小时无进展）、工单级流程诊断、人工介入后重启追踪与节点/Runtime 状态；已启用 `mtw:Watchdog 健康巡检` 时自动跳过已由 Watchdog 覆盖的规则失败、定时逾期与心跳重复告警。无异常不推送，同一组风险 24 小时内去重 |
| `mtw:General项目日报` | 每天 10:00 | 按功能点总结线上项目昨天给用户带来的变化，可展开缺陷、优化、功能等分类明细 |
| `mtw:General项目周报` | 每周一 10:10 | 按相同方式总结上周一至周日的产品进展、质量和未完事项 |
| `mtw:General质量审计` | 每天 09:15 | 按模块和路径核查 QA 证据、自动化测试清单、历史相似缺陷和共同修改的文件 |
| `mtw:General提交监听` | GitHub `push` | 排除已知工作流提交，列出关联工单、可能解除的依赖和并行修改风险 |
| `mtw:General发版追踪` | GitHub `workflow_run.completed` | 分别核对 PR、检查结果、合并版本、部署流程、实际版本与复验回执 |

**独立排期**　工作窗口收尾、立即暂停和流水线保护会保留日报、周报各自的开关。暂停流水线后，两份报告仍按北京时间运行。单独手动暂停的报告保持暂停。报告仍需 Generalbot 的 Runtime 在线、模型可用、飞书专用应用已配置并开启推送。

**巡检零 Token 脚本运行（降本优化）**　`mtw:General项目巡检` 的全部逻辑均为确定性只读统计。在具有本机 Daemon 的环境下，通过 `wizard.py` 安装（`--generalbot`）或更新（`--reuse --apply` / `--force`）管理员套件时，会自动创建专用无模型 Python `stream-json` Runtime Profile 与私有 Patrol Agent，并将 `mtw:General项目巡检` 切换至该无模型 Runtime 运行（无需再单独执行迁移命令），避免每小时唤醒一次 LLM，同时保持严格只读且与 Watchdog 的受控写权限完全隔离。Generalbot 仍保留在 LLM Runtime 上负责聊天问答及日报/周报的产品总结。

```powershell
# 核实自动安装的零 Token 巡检绑定与最近一次定时巡检回执
python "$scripts/general_patrol_setup.py" --state-dir "$state" --verify
# 若需显式指定 daemon 或自定义 Python 路径单独迁移，仍可使用：
python "$scripts/general_patrol_setup.py" --state-dir "$state" --apply
```

绑定信息保存在 `general-patrol-binding.json`，后续 `wizard.py --reuse` / `--force`、`node_refresh.py` 与 `cleanup.py` 会自动同步发布版本或在卸载时归档对应节点并禁用 Runtime Profile。

**产品总结**　Generalbot 先以 `--brief` 只读提取期内完成的事项，再按用户场景合并同类改动，用 `--product-stdin` 输入带工单依据的总结。脚本重新检查引用是否属于本期完成单。卡片首屏只展示产品变化与关键数字，展开分类才显示短标题、工单号和对应 PR。没有可靠总结时仍发出可核实的进展，未完成和取消事项单列。仅预览时不传 `--notify` 和 `--record`。

**接入 GitHub**　向导创建 Multica 触发器，不修改 GitHub 仓库设置。仓库管理员需将两个触发器分别接入对应仓库的 Push 和 Workflow runs 事件。目标分支和仓库由过滤条件限定。Webhook 地址及密钥仅在管理界面配置，不要放入工单、聊天或仓库。检查 Multica 的投递记录和对应 Run。事件仅用于唤醒，Generalbot 用本机已登录的 `gh` 重新读取数据。没有 GitHub 读取权限时，报告标记缺口。

未开启推送时，手动触发项目巡检、日报、周报和质量审计会返回只读预览。巡检按定时触发器的实际触发时间和对应 Run 判断执行状态。已排期但没有定时记录的规则会单独列出。超过应执行时间 5 分钟仍未推进时，巡检报告逾期，手动执行不抵消漏跑。

更新或恢复规则时，管理员脚本会用原有 cron 和北京时间刷新已经逾期的定时触发器，并回读下次执行时间。不会补发错过的报告，也不会改动仍暂停的规则和 Webhook。

### V2 报告怎么读

| 能力 | 证据与边界 |
| --- | --- |
| 外部提交 | 首次检查最近 24 小时，之后从上次提交位置继续。单次读取至多 100 条，检查前 20 个候选的文件。通过提交标题中的完整工单号或同版本候选文件交集关联。窗口不完整时保留游标，建议人工核对历史，不能据此自动解阻 |
| QA 覆盖 | 使用本机 `origin/<branch>` 快照的 Scanbot v1/v2 清单。逐路径核对已完成 QA 会话、票据结果及派单版本是否包含功能变更。旧版无路径记录单列，超过 30 天标记待补测。Testbot 另核对清单范围、功能版本、通过版本和测试资产。缺清单时显示未知 |
| 缺陷复发 | 根据标题相似度和时间先后列出疑似复发，按候选文件交集列出共性问题线索。确认根因仍需复现与独立审查 |
| 流程诊断 | 对照 CONTROL 心跳、自动化连续失败、执行池和工单 Run，识别两小时无活动、并行执行、反复返工和调度停滞。每轮最多核对 20 张工单的 Run，剩余项轮换，报告标注未核查数 |
| 人工介入 | 记录首次观察到 `mtw:need-human` 的时间。标签移除后核对新 Run，区分等待重启、已恢复、执行失败、执行结束待结单与终态。不代替负责人关闭原单 |
| 交付追踪 | 核对目标分支 PR 与检查对应的 HEAD。默认查最近活跃的至多 8 个未记录合并的 PR，可按工单号单查。工作流取最近 100 条运行记录，按名称筛选部署线索。只有目标版本包含合并 SHA 才进入待复验，回执必须匹配工单号和该环境完整 SHA |

日报和周报的当前版本包含情况和人工介入状态是查询时快照。DokiWorlds 仅核对本期完成单的合并提交能否在当前环境版本中找到。短版本号需要在已核验的项目仓库里唯一对应一个提交。版本包含不代表复验通过。巡检、提交监听和发版追踪通过 `general-records/general-history.json` 保存待跟踪工单、提交游标和环境版本。日报、周报、手动运行和普通查询不会推进游标。飞书通知另用 `general-records/general-notify-state.json` 去重。

**环境版本与复验回执**　DokiWorlds 的 `dev` 套件只读查询 dev、test、master 对应站点的 `/api/deploy-info`，不传登录凭据。其他项目或接口不可用时，可由可信部署和测试流程提供 `$state/general-receipts.json`。以下为格式示例，替换为本套 `native.json` 中的 `embedded.native_scope`、实际分支、带时区的观测时间和完整提交 SHA。有效期为 24 小时，实时版本优先，旧版复验不能沿用。

```json
{
  "scope": "<本套范围>",
  "environments": {
    "dev": {
      "commit": "<部署 SHA>",
      "observed_at": "2026-12-20T10:00:00+08:00",
      "retests": {
        "BMTX-49": {"commit": "<部署 SHA>", "result": "pass"}
      }
    }
  }
}
```

复验结果仅接受 `pass` 或 `fail`。缺少可核实的环境版本或提交历史时，标为未知。流程成功和 PR 合并都不能替代实际版本证据。

定时日报和周报各按统计周期去重。按 Dispatch 绑定的工作区、项目和 CONTROL 校验线上工单，排除 CONTROL，单列 QA 会话。新增按创建时间统计。完成数只计入期内转为 `done` 且截至期末最后一次状态变化仍为 `done` 的业务单。后续评论或状态变化不改变历史完成日期。时间线读取失败会标注缺口。飞书展示项目名、工单号、规范 MTW 短标题、目前可核对的关联 PR 和期末状态，不发送工单描述、评论或本机路径。节点负载、模型、质量审计和全量发版记录由各自的专项查询提供。

已有管理员缓存可直接只读检查，无需安装新节点。下列命令不会发送飞书消息。

```powershell
python "$scripts/generalbot.py" --state-dir $state --mode overview
python "$scripts/generalbot.py" --state-dir $state --mode patrol
python "$scripts/generalbot.py" --state-dir $state --mode daily
python "$scripts/generalbot.py" --state-dir $state --mode weekly
python "$scripts/generalbot.py" --state-dir $state --mode quality
python "$scripts/generalbot.py" --state-dir $state --mode commits
python "$scripts/generalbot.py" --state-dir $state --mode release
python "$scripts/generalbot.py" --state-dir $state --mode efficiency
python "$scripts/generalbot.py" --state-dir $state --issue BMTX-49
```

将示例编号换为本项目工单。明细每页 30 条，用 `--offset 30` 查看下一页。统计基于全部分页，发现跨项目数据、重复工单或缺页时停止汇总。应用后用 `native_health.py` 核对规则和 Run，Generalbot 不写 CONTROL 心跳。

### 模型分析、资源利用率与调度建议

可以问 Generalbot “过去七天哪些节点排队最久”“同一角色不同模型的失败比例和耗时如何”“当前并发上限和临时限额是多少”。`efficiency` 查询滚动七天，不额外创建定时任务。

| 输出字段 | 如何理解 |
| --- | --- |
| `efficiency.models` | 按执行角色和 Run 实际报告的模型分组，给出终态数、完成数、失败数、额度中断数、耗时中位数及输入、输出、缓存读写 Token。每项用量附有效样本量，缺失记为未知。单次 Run 用过多个模型记为 `mixed`，不按目前配置反推历史 |
| `efficiency.workers` | 每个节点的在线、暂停、冷却、当前运行数、排队数、登记上限、限额与到期时间，以及周期内排队时间中位数和并发峰值。时间戳 `capacity_until` 为 Unix 秒 |
| `busy_pct` / `utilization_pct` | 忙碌率按有任务运行的时间并集计算。并发利用率按占用槽位秒数除以登记上限与观察秒数的乘积计算。跨周期任务只计重叠部分，观察起点不早于节点创建时间。分母使用当前登记上限，含离线及暂停时间 |
| `efficiency.comparisons` | 同角色每个已知模型至少 5 个终态样本时，提示失败率相差至少 10 个百分点或耗时中位数相差至少 1.5 倍的情况。需结合任务难度、额度和独立验收判断 |
| `efficiency.trial_cumulative` | 复用当前模型实验的累计观测，单列对照组、实验组和下游验收结果。普通 Run 完成不表示业务验收通过 |
| `efficiency.suggestions` | 优先提示离线、暂停、冷却、额度和集中失败。存在排队、等待中位数达到 120 秒或并发利用率达到 80% 时，建议核对临时限额、可分流节点和上下游瓶颈。不会自动改模型、授权或调度参数 |

统计限定在本套 Dev、Review、Verify、QA 执行池和当前项目工单。每个节点最多读取五页、每页 200 条 Run。遇到历史截断、时间缺失会显示 `partial`，节点身份不符或读取失败显示 `unavailable`。模型使用量和资源占用仅代表可核实样本，不代表账户账单或整机 CPU 使用率。

### 管理员操作：受控解阻、异常恢复与资源调整

使用原安装管理员的本机终端和原缓存。聊天、Webhook、定时 Run 均不能执行管理命令。以下命令都只预览。先核对项目、目标、原因和受影响的工作流，再对**同一个操作**追加 `--apply --confirm <预览返回的 confirm>`。校验码有效期 10 分钟，状态变化需要重新预览。维护、暂停、工作窗口过期、额度保护、清理或管理员切换期间不能执行。

```powershell
# 解阻。首次查看原 Run 和工单，确认处理记录后再生成可执行预览
python "$scripts/general_control.py" --state-dir $state --unblock BMTX-45
python "$scripts/general_control.py" --state-dir $state --unblock BMTX-45 --evidence "<原单处理记录的根评论 UUID>"

# 恢复时指定 dev 或 qa。目标分支 CI 巡检随 dev 一起恢复。
python "$scripts/general_control.py" --state-dir $state --recover dev

# 资源调整。将示例节点名替换为效率报告中的准确名称或 ID
python "$scripts/general_control.py" --state-dir $state --limit "mtw:Dev-alice-home-cd" --slots 1 --minutes 60
python "$scripts/general_control.py" --state-dir $state --restore "mtw:Dev-alice-home-cd"
```

- **解阻**支持本套 QA、Bug、Feature、优化、重构、CI 修复和符合原票据的审查、验收、交付及 PR 合并阶段。单独解阻不要求启用 Generalbot。原票据须已消费，且有明确的人工交接、已转人工的 QA 等待或重试耗尽记录。校验原单来源、阶段输入、最近 Run、执行节点和管理员或技术负责人在 Run 结束后的处理评论。存在活动 Run、未结依赖、未完成交接、归属变化或未核实的合并时拒绝解阻。开发和 QA 恢复到 Todo，有阶段的工单保留原阶段和 In Review。脚本逐步回读，最后移除人工标签。中断时核对原单再预览，不重跑旧票。
- **恢复**仅针对仍启用且最近一次定时 Run 失败或超时的原 Dispatch 规则。核对调度节点空闲、Runtime 在线、无在途合并票据，距下一次定时触发超过 75 秒。每个失败 Run 只允许补触发一次。补触发会执行原规则已获授权的正常工作，不能重放旧 Run、解除人工暂停或跳过额度保护。
- **临时并发**只影响新派单，允许 0 至该节点登记上限，有效期 1 至 1440 分钟，默认 60 分钟。0 表示暂不接新单。规则写入 CONTROL 的 `mtw_general_limit.<节点 UUID>`，Dispatch 在选人和签票前检查。到期或 `--restore` 后恢复登记上限，独立的暂停和冷却仍有效。在途任务继续运行，不会改 Agent 的 `max_concurrent_tasks`。需先更新 Dispatch 至支持 `MTW_NATIVE_GENERAL_CAPACITY 1` 的版本。

操作计划与回读结果保存在管理员缓存的 `general-operations.json`。出现 `unconfirmed` 时先核对实际 Run、工单或 CONTROL。原规则补触发成功只表示已有新 Run，后续结果仍需查看运行记录。

## 清理已结工单的工作树和分支

可以直接对 MTW 说“预览可清理的 worktree”或“清理 BMTX-79 的工作树和分支”。管理员和成员都可以用自己的本机套件缓存运行。**执行清理会删除工单工作树、对应的本地 `mtw/…` 分支和 `origin` 上的 `fix/…` 交付分支。** 节点引导目录、安装缓存及线上工作流保持不变。`--mode cleanup` 用于卸载。

```powershell
$scripts = ".agents/skills/multica-team-workflow/scripts"
$state = ".multica/cache/dokiworlds"
# 预览全部，查看 eligible 和 kept 中的保留原因
python "$scripts/cleanup_worktrees.py" --state-dir $state
# 核实预览中的目录、本地和远端分支后，清理指定工单
python "$scripts/cleanup_worktrees.py" --state-dir $state --issue BMTX-79 --apply
```

`--issue` 可重复，支持工单号或 UUID。省略时处理全部符合条件的工作树。仅处理本套登记、状态为 `done` 或 `cancelled`、无活动 Run 和未完成交接的工单。工作树 HEAD、本地分支和远端分支的最新提交都必须已合入 `origin` 上的目标分支。脚本读取实时远端引用，用本地提交历史验证合入关系。历史不全时先更新本地仓库再预览。已删除的分支可跳过，旧 UUID 目录和 detached HEAD 也能识别。

执行时先按核实的提交删除已登记的远端分支，回读确认后再移除工作树和本地分支。默认分支、目标分支和其他工作树正在使用的本地分支受保护。跨远端与本地的删除无法一次完成。若中断，检查 `failed` 中的 `completed` 和实际状态，再重新预览。成功清理的工单列在 `removed`。

锁定、已暂存改动、未跟踪文件、普通源码修改和未识别的忽略文件都会阻止清理。Git 忽略的 `__pycache__`、`.pytest_cache`、`.mypy_cache`、`.ruff_cache` 可随工作树移除。DokiWorlds 工单还有以下例外。

- `generated` 列出构建脚本生成的 `frontend/src/i18n/gameplay-slice.generated.json` 和 `frontend/src/lib/world-first-screen-css.generated.ts` 的未暂存修改。预览只读，执行时只还原列出的文件，其他 `*.generated.*` 文件仍受保护。
- `outputs` 列出被忽略的测试依赖 `backend/.venv`、`frontend/node_modules`，Next.js 构建目录 `frontend/.next`、`.next-e2e`、`.next-run-all`，以及前端生成的 `next-env.d.ts` 和 `tsconfig.tsbuildinfo`。这些目录及其内容随工作树移除。
- 仅当 `backend/data/` 中只有 `pytest-import.db`、本单的 E2E 测试库（如 `bmtx29-e2e-6.db`）及对应的 SQLite 辅助文件时才允许移除。普通数据库、`.env` 和 `.yunxing` 下的验证记录或附件仍会阻止清理。

如需额外移除其他被忽略的 `node_modules` 或 `.venv` 目录及其内容，获准后在预览和执行时都加 `--include-caches`。

## 更新已有管理员套件

在仓库根目录运行以下 PowerShell 命令。把目标仓库、缓存目录和套件代号换成实际值（新版首次管理员安装默认为 `admin`，旧版存量管理员缓存仍为 `default`，单套件目录也可省略 `--set`）。预览只读，确认范围并获准后才使用同一组参数加 `--apply`。本机 worktree 沿用全局 Git 个人身份。

```powershell
$scripts = ".agents/skills/multica-team-workflow/scripts"
$state = ".multica/cache/dokiworlds"
$update = @("--non-interactive", "--repo-dir", "D:/dev/dokiworlds.git", "--state-dir", $state, "--set", "admin", "--reuse")
# 仅更新 QA、Testbot 和 Dispatch 的运行脚本和指令
python "$scripts/wizard.py" @update --refresh-nodes qa,test,dispatch
```

日常更新脚本和指令时，用 `--refresh-nodes` 指定涉及的角色，可选 `qa,dev,review,verify,dispatch,issue,scan,test,general`。上例适用于部署检查同时影响三种角色的情况。共享模块有多个调用方时，列出所有受影响的角色。向导核实原管理员、项目、工作流、调度规则和节点身份，按已有授权重新生成指令。只写指定节点有变化的指令，保留规则状态、工作窗口、调用权限、环境、模型和并发。选中的待更新节点有任务或交接时，等待释放后再执行。其他角色的在途任务继续使用旧版本。

获准后对同一组选项加 `--apply`。中途失败时保留已核实的更新，重新预览再应用可跳过已完成的节点。普通更新用 `native_health.py` 和下一轮实际 Run 核实脚本版本。不要为了验证而恢复已暂停的规则。

### 立即强制刷新

已有管理员套件可用 `--refresh-nodes all` 选中本套在本机安装的全部节点，也可以把 `all` 换成 `qa,test,dispatch` 等角色列表。加 `--force` 后，向导不等节点空闲、在途 Run 结束或工单交接（handoff），直接同步选中节点。调度规则和工作窗口保持原状，已经开始的任务可能继续使用旧版本。

```powershell
# 只读预览
python "$scripts/wizard.py" @update --refresh-nodes all --force
# 获准后立即写入并回读
python "$scripts/wizard.py" @update --refresh-nodes all --force --apply
```

**强制刷新会覆盖线上手工修改。** 向导按当前模板和本套清单核对指令、模型、推理强度、并发、启动参数、调用权限和已配置的托管环境变量。补齐缺项，移除多余启动参数和调用授权。未配置调用名单或工作区授权的节点仅本人可调用。保留其他环境变量、其他套件和运行记录。回读不一致即报错，无需等待下一轮心跳。身份、项目、Runtime、Git 授权与合并票据检查仍然生效。

### 完整更新

如果要迁移配置、修改权限和并发、调整节点或调度、更新需要停机切换的协议，或无法确认调用范围，执行完整预览 `python "$scripts/wizard.py" @update`，并按需追加配置参数。成员套件也沿用原入口。已有套件的完整更新也支持 `--force`，按本次明确选项和保存的配置同步。管理员完整更新仍会暂时暂停调度规则，更新后恢复原有启停状态。已移出本套的节点停止接单并保留历史。新建和清理套件不支持 `--force`。

在技能目录运行 `python tests/benchmark_node_refresh.py` 可离线比较两种流程。它模拟 Dispatch 和 Scanbot 的指令更新，验证回读结果和最终调度一致，统计预览到应用的中位耗时和请求数。每次模拟请求默认延迟 100 毫秒，可用 `--latency-ms` 调整。测试不访问真实 Multica，不计排队时间。

已有 Testbot 的套件沿用节点、发布授权和 Playwright 目录。旧管理员套件首次补装时，若尚未选择，向导会以退出码 2 列出选项。把选择追加到上面的 `$update`，预览和应用使用同一组选项。

| 参数 | 结果 |
| --- | --- |
| `--test-publish deny` | 安装 Testbot 和测试自动化，只读验证与提 Bug |
| `--test-publish allow` | 安装两者，仅在提交与普通推送均已获授权时向目标分支发布白名单测试资产 |
| `--test-publish skip` | 保持未安装，应用后记住选择。后续可用前两项补装 |

首次启用时检查检测出的 Playwright 目录，多包仓库可显式传入 `--playwright-root frontend --playwright-test-dir tests/e2e`。预览中应同时看到 Testbot 节点和 `mtw:Testbot生成测试用例`。遇到未结清的合并票据，先核对 PR 和实际 Run，保留原始记录。

应用后用 `python "$scripts/native_health.py" --state-dir $state` 核对节点对应的规则、最近 Run 和心跳。测试未全绿时，Testbot 的 Run 可以完成但不发布、不更新发布心跳。

工作窗口到期或进入收尾时，Testbot 没有对应的回归任务就直接结束。巡检保留原发布心跳，改查最近 90 分钟内启动的 Run 是否有已完成的记录。没有完成记录时报告 `awaiting_completed_run:test`，已有记录但超时未更新时报告 `stale_completed_run:test`。Run 失败、额度异常和 Scanbot 目录检查仍单独报告。重新开放建单后恢复发布心跳检查。

### Scanbot 和 Testbot 发布前检查

允许发布的节点在切换版本前和生成文件前运行 `python "$scripts/publisher_check.py" --repo "<登记工作树>"`。它核对登记目录是干净的 detached worktree，并比较该目录实际生效的 Git 作者、提交者与本机全局个人身份。提交前和提交后复查身份，输出不包含姓名或邮箱。Multica 任务启动目录的托管身份仅适用于对应托管 checkout。遇到 `worktree_not_clean` 要先核对当前 Run 和遗留修改，不自动清空工作树或覆盖 Git 配置。

Testbot 先在干净基线上验证受影响的测试，再生成新用例和账本。实际运行的本地 Playwright 抽查也须通过。健康检查的 `active` 只说明调度与心跳状态，具体用例结果仍需查看 Run 报告。

对 `raptoravis/dokiworlds` 的 `dev` 套件，`testbot_gate.py --phase baseline` 还会运行 16 条真实部署 E2E。检查涵盖首屏登录就绪、邮箱登录、游客入口、存档隔离和读取、普通创作、账户访问限制，以及 BMTX-18 要求关闭的高级模式。高级模式须明确返回 `disabled`，已登录用户不能打开工作台或访问会话和技能。不会启动付费生成、真实支付或高级编辑任务。

线上检查前后以及提交、推送前，脚本都核对 `origin/dev`、目标 SHA 和 `dev.aimeng.ai/api/deploy-info`。站点短 SHA 至少 12 位，须能唯一对应目标提交。部署落后、版本变动、报告缺项、失败、跳过或重试均阻止发布。等待下一轮从干净基线重新检查。成功回执的 `online_e2e` 单独记录站点、版本、用例集和通过数。此门禁约束 Testbot 发布测试资产，业务部署仍按目标仓库的 CI 流程执行。

目录基线后如只有同套 Testbot 最新一次发布的白名单测试资产变化，且提交标识、测试账本范围、父提交与变更路径均匹配，目录检查会单列 `delta=test_assets_only`。产品文件变化、账本不符或本地引用过期仍报告落后或无法确认。

更新会保留暂停状态。用 `python "$scripts/work_window.py" --state-dir $state --run-for 3h --resume` 预览恢复范围，核对 `would_resume` 和 `still_paused_manual`。仅在用户明确要求恢复全部托管规则时，把 `--resume` 换成 `--resume-all`，这也包含手动暂停的 QA 和新装的 Testbot。获准后才加 `--apply`。

### 工作时间窗口与收尾暂停

新安装和首次升级的管理员套件**默认启用周一至周五 09:00–17:00（Asia/Shanghai）循环工作时间窗口**（写入 CONTROL 的 `mtw_native_work_schedule` 与本地 `native.json`，已有自定义或已关闭配置在后续更新中保持原样）。安装或更新时可用 `--work-window 09:00-17:00`、`--work-window off`（全天运行）、`--work-days mon-fri` / `daily` 和 `--work-timezone` 调整，或随时通过 `work_window.py --schedule` 预览并修改。

**时间限制只适用于探索新问题和创建新工单。** 循环窗口每个工作日 17:00 自动进入 `--drain` 收尾已有未结工单，没有可推进的工单后自动暂停托管自动化（保留日报、周报和原本手动暂停的规则），并在下个工作日 09:00 由本机已绑定的 Watchdog 自动恢复；周末不自动恢复。已配置飞书群通知时，工作窗口到期进入收尾及收尾完成自动暂停时会自动向飞书群发送状态卡片，说明本轮运行时长、窗口期内已处理工单数、仍在等待完成的工单与阶段、暂缓未完成工单及原因，以及下次自动恢复时间（如需静音可在 `feishu_notify.py` 使用 `--event work_window=off`）。临时加班或单次调整可用原管理员套件的 `--run-for 2h`、`--run-for 4h` 或 `--pause-at 18:00` 覆盖当次（不影响已保存的循环排班）。直接用 `--drain` 可立即停止探索建单并收尾，只有 `--pause-now` 会立即暂停托管自动化（且不会随下个工作日排班自动恢复，需手动 `--resume`）。

```powershell
# 查看当前工作窗口、循环排班与上次暂停报告
python "$scripts/work_window.py" --state-dir $state
# 调整循环排班（或用 --schedule off 关闭改为全天运行，--schedule default 恢复缺省工作日 09:00-17:00）
python "$scripts/work_window.py" --state-dir $state --schedule 09:00-17:00 --days mon-fri
# 单次临时覆盖（从已暂停状态恢复需加 --resume；正在运行无需 --resume）
python "$scripts/work_window.py" --state-dir $state --run-for 2h --resume
# 或者立即停止探索和建单
python "$scripts/work_window.py" --state-dir $state --drain --resume
```

检查 `upgrade_required` 和 `would_resume`。先更新 Dispatch、Issuebot、所有 QA 及已安装的 Testbot，确认这些节点都带有 `MTW_NATIVE_DRAIN 4`，再对预览命令追加 `--apply`。直接启用 `--drain` 时还要检查 `drain` 并等建单节点空闲。只恢复上个工作窗口暂停的规则。手动暂停的规则保持原样。

定时窗口的建单入口直接检查 `pause_at`。到期后的巡检核对在途建单，按工单创建时间锁定截止前本套已有的未结工单，并在 `intake_until` 保留原截止时间。即使巡检延迟，截止后手工创建的工单也不加入本批。直接启用 `--drain` 时锁定当时的未结工单，生效期间重复执行不会扩大范围。

原单继续开发、返工、审查、验收和按授权合并。已有 QA 会话只验证原定路径或审计范围，Testbot 只做已有工单需要的回归。偶遇问题时，QA 在原单记录证据，Testbot 在运行报告中记录。Issuebot 保留草稿。期间不新建 QA 会话、分支 CI 修复单、缺陷、优化或需求。

人工介入、依赖阻塞和明确排除的工单保留原状。等待重试的 QA 单继续计入未完成队列，巡检保留原单，到期后按原范围签新票。已确认缺少环境能力的任务按具体缺口列入暂缓清单。手动暂停的巡检或节点池无法接手的待派工单也会列入 `drain.deferred`。部署、CI、合并节点临时冷却、运行中的任务和未完成的交接仍会等待。已启用的飞书人工介入通知发送失败时，后续巡检会重试。调度巡检确认没有可继续处理的工单后自动暂停，在 Run 和工作窗口的 `drain.deferred` 中列出保留的工单号和原因。缺失的工单、未确认的建单和合并记录不会当作已完成。查看报告后，用 `--clear` 可撤销工作窗口，恢复派单需另加 `--resume`。

直接应用 `--drain` 时先在 CONTROL 暂时关闭建单入口，再核实在途请求并读取最终清单。如果管理员命令中断，确认没有其他管理员操作后，重新运行 `--drain` 可继续，`--clear` 会同时移除临时标记 `mtw_native_drain_closing` 和工作窗口。若有未确认的 `mtw_intake.*` 登记，先核对建单 Run、来源和项目工单，确认请求已结束、结果明确后仅清除对应登记，避免重复建单。

## 运行版本与恢复

向导预览只计算版本路径。安装或更新时，脚本和指令模板按内容生成在状态目录下的 `releases/<版本>/`。新版本先检查语法和导入，再整体发布到本机目录。旧目录保留给运行中的任务。检查 Agent 指令里的脚本路径即可核对使用的版本。直接使用开发目录的旧节点保持原调度和串行检查路径，需分别更新执行节点与管理节点才能使用新功能。

### 更新与验证

更新本机管理员和各执行节点后，新票才完整使用本节的检查。让在途任务继续使用原版本。试运行先核对 Dispatch 的运行身份、心跳、派单和交接，再按相同工作窗口比较各角色的运行次数、耗时中位数、输入、输出和缓存读取量。区分手动唤醒和定时任务。

本地可按 CI 的分组在仓库根目录运行下列 PowerShell 命令。每组使用独立 Python 3.12 环境依赖，避免系统 Python 升级后加载旧版二进制扩展。管理、安装和核心三组互不重叠。临时裸仓库只缓存测试基线，每个用例仍有独立克隆。

```powershell
$skill = ".agents/skills/multica-team-workflow"
foreach ($suite in "core", "install", "admin") {
    uv run --no-project --python 3.12 --with-requirements "$skill/requirements-workflow-access.txt" python "$skill/tests/contracts.py" $suite
    if ($LASTEXITCODE) { throw "Failed $suite" }
}
node --test "$skill/tests/doki_qa.test.mjs"
```

### Dev 派单与目标分支 CI

`mtw:Dispatchbot派发Dev处理工单` 每 5 分钟运行一次。每小时第 05、25、45 分起，首轮可运行的 Dev 派单会检查目标分支最新提交的 GitHub Actions `push` 工作流。同一时段内，手动唤醒和定时派单共用 CONTROL 上的 CI 心跳，错过的时段不补跑。PR 检查仍按原工单跟进。

符合条件的代码失败按分支和提交去重，生成一张 `mtw:[ci]` 工单，进入同一 Dev 队列。Dispatch 检查 Dev、Review 和 Verify 的同机授权。GitHub 读取失败时，普通工单继续流转。可在 CONTROL 的 `mtw_native_ci_health` 查看检查的提交、失败 Run 和等待原因，`mtw_native_ci_heartbeat` 记录上次巡检时间。

升级时保留 Dev 规则 ID，核实并暂停原独立 CI 规则，保留其运行历史。工作窗口恢复和配额恢复都不会重新启用旧规则。暂停 Dev 也会暂停新的 CI 巡检。

Dispatch 的远端指令只嵌入调度节点、CONTROL 和合并策略，完整配置仍由本机 `dispatch-config.json` 提供。自动触发须匹配当前规则的唯一对应运行中 Run。传入任务标识与守护进程提供的标识冲突、找不到任务或任务已结束时停止。未传标识时只接受唯一在途且运行中的 Run。空闲 Dev 巡检跳过执行节点查询。巡检按角色读取任务占用，并行读取各规则详情。

已安装的 [dispatch_entry.py](.agents/skills/multica-team-workflow/scripts/dispatch_entry.py) 可供兼容的自定义运行时直接调用，无需模型解析提示。宿主必须在原任务进程环境中运行 `python "<当前发布目录>/scripts/dispatch_entry.py"`，传回退出码及标准输出，异常时仅报告脱敏诊断。入口按守护进程注入的工作区、节点、任务身份及平台在途记录核实绑定，再调用原派单脚本。请勿手动构造环境变量或直接把它绑定为某一模型协议。标准安装保持原有 Autopilot 和执行器，切换前需要宿主提供对应的协议适配并验证试运行。

常规派单按规则缓存已结束的历史区间，最长一小时。每轮复读所有在途记录、最近成功之后的失败和边界记录，边界变化、顺序异常或缓存失效时全量读取。审计和只读演练始终读取全量。运行历史分页期间如果总数变化或出现重复 Run，调度器丢弃本轮快照，从第一页重新读取，首次读取后最多重试 3 次。只重读历史，不重放派单或写入。

已安装的 Dispatch 脚本执行失败时返回退出码 1，并将 `MTW_DISPATCH_ERROR` 写入标准错误和安装目录的 `dispatcher.log`。按 UTC 时间或任务 UUID 定位，查看失败位置、异常类型和原因代码。日志不保存命令参数、工单内容或原始错误文本。只读演练和审计不写本地日志。

### 自动推进与飞书人工介入

`mtw:Dispatchbot派发QA探索提单` 派发 QAbot 主动探索 bug 和 opt（含性能、内存/资源及更直接简洁的代码质量/重构优化），暂停该规则可停止新的探索派发。`mtw:Dispatchbot推进QA会话` 单独推进已有 QA 会话，包括交接、重试和部署等待恢复，不创建新的探索会话。两条规则共用互斥锁，避免并发认领；已运行的 QAbot 任务不会自动取消，仍可能提单。Testbot 和 Issuebot 的提单不受探索规则控制。已有业务工单由 Dev 派发通道推进开发、审查和验证，仍受各自授权、节点状态及全局保护约束。

已有套件首次启用此拆分需执行完整更新，以创建并核实新自动化；旧 QA 派发仍有排队或运行中的任务时，更新会等待其结束。仅刷新节点不会创建新规则。

Dev、Review 回读结果后运行 `dispatch_runtime.py`，Verify 写回结果后自动尝试唤醒 Dev 巡检。QA 的非完成结果唤醒 QA 巡检。临近定时巡检、已有巡检或权限不足时等待定时规则。刚收到结果但对应 Run 仍在收尾时，每轮最多等 2 秒复查一次。只有确认 Run 结束、归属未变且满足授权、暂停、工作窗口、并发和写入预算时，才会签下一张票。

- **派单中断**　Dev 和 QA 在写入前预留整次派单和交接预算。普通票据停在 `prepared` 且未分配时，经过至少 120 秒和三次缺席确认，只有历史 Run 与签票前完全一致、归属和证据未变且无在途任务，才注销旧票、恢复原队列。下轮按正常准入签新票。历史不明时保留现场，禁止重放。
- **临时故障**　可安全重复的读取先自行复试。开发、审查、验收和 QA 的基础设施故障可在同轮换合格节点。原节点前两次分别冷却 5、10 分钟，没有备用节点时等到期后的巡检。连续第三次失败转人工。交付和合并保留原有保护，禁止重放结果不明的写入。
- **CI 与合并**　明确的代码检查失败按返工预算退回开发。GitHub 暂时读不到证据时保留原单，继续检查其他工单。证据持续缺失 15 分钟后通知管理员并继续核查。确认合并后可在同轮核验并结单，或派发第二阶段验收。人工合并策略仍由技术负责人处理。
- **人工介入**　Dispatch 通过本套 `feishu-notify.json` 配置的群发送原因、工单、可用的 Run 或 PR 信息及下一步。按工单关联技术负责人、执行节点归属人和相关成员，系统异常通知安装管理员。实际 @ 取决于飞书成员映射。该通道独立于 Generalbot 摘要。
- **补发与恢复**　转人工前在原单登记 `mtw_pending_human_notice`。发送失败不影响其他工单。后续 Dev 巡检复核项目范围、人工标签和票据后补发，通知接口接受且有效 @ 命中责任人，或命中此前成功的通知去重时清除登记。若消费或转交中断，先复查原负责人和 Run，再补齐交接。处理人应在原单记录结论和恢复条件，核对没有在途任务后按原阶段恢复。切勿重跑旧票。
- Dev 记录与候选版本绑定的变更文件。评审和首次验收优先处理较早的重叠工单，报告记为 `wait_overlap`。旧候选或超过 30 分钟无更新的工单不再挡住后续工单。该提示不替代 Git 冲突检查。
- 配额失败后，Dispatch 保留已核实的有效结果，其他任务按原流程释放旧票。存在符合权限、机器和并发条件的备用节点时，可以当轮重新签票。不要手工重跑已消费的票据。合并结果不明时仍需人工核实。

### 中断与长时间等待

- **工单隔离**　调度器单独报告工单字段解析异常、工单读取异常。CONTROL 身份、全局读取或写入结果不明时依然停止当轮，避免把未知状态当成成功。
- **合并**　占位超过 120 秒后复查原票、Run 历史、PR、分支和提交。能证明未启动才回收占位。已记录合并请求时不重发。若系统因请求结果不明转人工，后续读到同一 PR 已合并且提交在目标分支上，原负责人、票据及执行记录均未变化时，自动恢复到 CI 和合并后验收。证据矛盾时保留占位并通知。
- **CI**　PR 检查等待审批时立即提醒。取消、超时、启动失败、平台错误和排队均留在原版本复查，持续 15 分钟后提醒。调度器不主动重跑 GitHub Actions。目标分支按失败 Job 分别识别非代码故障，避免部署故障掩盖同次运行中的代码问题。连续两轮目标分支巡检遇到相同阻塞时提醒管理员。
- **通知可靠性**　已启用的人工合并提醒发送失败或未命中责任人时，原单登记 `mtw_pending_manual_merge`，后续巡检重新读取 PR 和检查结果，再决定是否补发。未交付的必要提醒会阻止队列提前暂停。调度健康记录和 Run 摘要中的 `notifications` 只含计数与配置状态。健康记录中的 `recoveries` 按类型统计当轮恢复次数。

### 飞书责任人和独立巡检

在原安装缓存的 `feishu-notify.json` 中保留现有群配置和 `members`，可选增加 `routes`。下面的值应替换为已绑定飞书 ID 的 Multica 成员 ID。未覆盖的情形仍使用原来的技术负责人、节点归属人和创建人。可以按原因代码指定名单。

```json
{
  "routes": {
    "admin": ["安装管理员ID"],
    "repository": ["仓库审批人ID"],
    "deployment": ["部署负责人ID"],
    "runtime": ["节点负责人ID"],
    "quota": ["额度负责人ID"],
    "decision": ["产品负责人ID"],
    "identity": ["账号管理员ID"],
    "fixture": ["测试数据负责人ID"],
    "billing": ["计费负责人ID"],
    "environment": ["环境负责人ID"]
  }
}
```

如果指定的责任人均未映射，仍尝试通知其他关联成员和管理员，同时标记 `unmapped`。补齐映射后可以立即补发，不受未绑定卡片的去重时间影响。若启用了角色路由，请在安装更新后核对成员 ID、群成员身份和机器人发送权限。默认不 @ 全员。飞书接受卡片只能证明接口受理，不能证明个人已读或已接手。

**Multica 定时巡检**　已迁移的项目由专用的私有 Watchdog Agent 接收每五分钟一次的 `run_only` 定时任务。Multica 的自定义 Runtime 使用 `claude` 兼容的 `stream-json` 协议，固定启动 `python -I -B -X utf8 <发布目录>/scripts/watchdog_runtime.py`。它不调用模型，不解释任务正文或自定义命令，只通过 [watchdog_entry.py](.agents/skills/multica-team-workflow/scripts/watchdog_entry.py) 执行单轮检查。巡检使用 Multica 当前任务的 CLI 身份，需要绑定的 Runtime 在线并可访问本机缓存、Git 和飞书通道。Multica 调度或该 Runtime 整体不可用时，这条规则自身也无法送出告警。

管理员缓存中的 `watchdog-binding.json` 固定已发布版本、项目、CONTROL、规则清单、负责人、Agent、Runtime、指令、触发器和时区。脚本将在线任务与定时 Run 逐一核对，拒绝手动触发、身份变化和额外参数。恢复操作只允许对已核实的积压暂停名单执行恢复和失败回滚、按原配置重置逾期触发时间，以及更新对应 CONTROL 保护字段。清理额度回执不能启用规则。更新受管规则 ID 或更换版本时需重新核实绑定。判断巡检是否成功时，核对最近的 `source=schedule`、`status=completed`、`watchdog-run.json` 中的 Run ID、任务 ID、版本和观察时间。仅凭 Agent 完成状态无法证明脚本运行成功。目录落后连续两小时才升级人工告警，其他阻塞独立处理。

**管理员手动诊断**　[原巡检脚本](.agents/skills/multica-team-workflow/scripts/native_watchdog.py) 仍限原安装管理员在 Multica 任务之外运行。安装或更新套件不会自动创建后台进程。已启用 Multica 巡检时不要同时启动外部轮询。

```powershell
$scripts = ".agents/skills/multica-team-workflow/scripts"
$state = "<管理员套件缓存绝对路径>"
# 单次只读预览
python "$scripts/native_watchdog.py" --state-dir $state
# 在定时 Run 结束后核对 Multica 配置、版本和本机回执
python "$scripts/watchdog_verify.py" --state-dir $state
```

也可由现有系统计划任务每五分钟执行一次，省略 `--watch`。只需要提醒时省略 `--recover-backlog`。巡检跟踪自动化失败、心跳和保护状态，从首次观察到人工标签或仍待补发的交接记录起满六小时提醒管理员和技术负责人。原安装管理员或技术负责人可在原单发一条内容为 `/mtw ack` 的顶层评论确认接手。巡检在提醒时核对作者和评论时间，确认接手后将提醒延至满 24 小时。确认接手不授权运行，也不移除人工标签。标签移除或结单后发送解除通知。跟踪记录保存在 `watchdog.json`。请监控巡检自身的退出码和输出，尤其是 `failed`、`unconfigured` 和 `unmapped`。

工作窗口解除暂停后，管理员缓存只记录本次实际恢复的规则和解除暂停的时间。巡检按各自的心跳超时阈值等待首轮更新，Dev 最多等待 15 分钟，QA、Scan 和 Test 最多等待 90 分钟。收尾期间 Test 等待已完成的 Run。等待中的规则列在 `waiting_after_resume`，没有其他阻塞时状态为 `awaiting_run`。巡检保留原心跳，重复设置窗口不会延长等待。到期仍未更新时照常告警，Run 失败、额度异常、定时触发逾期和积压始终单独检查。

只有本机 `backlog-pause.json` 与 CONTROL 的暂停记录完全相符、积压已消退、健康检查没有阻塞且没有维护、工作窗口、额度或合并保护时，才恢复该次由调度器实际暂停并回读过的规则。保留原本暂停的规则。额度和人工暂停仍由管理员核实。机器离线或飞书不可用时，脚本无法保证即时告警。

**额度恢复后的扫描**　管理员通过向导 `--resume-native` 或原有恢复入口明确恢复规则时，脚本复核 CONTROL 和本套 `mtw_native_protection`。仅当暂停名单中的规则均已启用、没有当前暂停、维护或移交，且原回执未变时，才清除旧额度暂停回执并回读确认。回执本身不授权恢复任何规则。

旧版本已恢复规则却留下额度回执时，Scanbot 仍需确认本套激活状态为 `active`、Dev 心跳晚于暂停时间、名单内规则均属于本项目且已启用，才能继续其余发布检查。证据不全或仍有保护时停止。Scanbot 无权清除回执。

若恢复过程在清理前中断，可给管理员巡检 `native_watchdog.py --apply` 加上 `--retire-quota-receipts`。巡检会核实暂停后启动并已完成的 Dev Run、最近 15 分钟内的 Dev 心跳和全部暂停规则的当前状态。仍有额度异常、积压、人工暂停、维护、移交或工作窗口暂停时保留原记录。清理只删除已核实的旧额度回执，保留收尾窗口，不启用规则或补跑任务。输出的 `quota_receipt_retired` 表示本轮是否已确认清理。此选项与 `--recover-backlog` 可独立使用。

### QA 路径、测试账号与自动重试

新版管理员为 dokiworlds/dev 启用派单前部署检查。有容量或部署等待单时，普通派测每轮共用目标分支和测试站版本的检查结果。系统转人工的部署等待单在自动恢复前单独复查。缩写提交还须能唯一解析到目标。未对齐时暂停在线测试，保留已有单，仍可运行只读重构审计。CONTROL 的 `mtw_native_qa_health.deployment_wait` 记录等待的目标或不可用状态，连续 90 分钟未恢复时发出提醒。QAbot 自身的版本检查照常执行。

Scanbot 和 Testbot 在切到已核实的目标版本后运行 [publisher_plan.py](.agents/skills/multica-team-workflow/scripts/publisher_plan.py)。Scan 只在目录有效且无待处理变化时走空闲路径。Test 还要求当前版本最近六小时内有通过的本机检查记录，账本已覆盖或有明确的 QA 专测说明。部署不一致时暂停在线测试，缺少覆盖证据时照常检查。空闲路径不发布，手动专项测试仍执行。实际发布必须重新通过本轮基线、回归和发布检查。

v1 清单和 v2 分文件都保留 `focus`。同一功能有多种前置条件时，Scanbot 可补充 `paths`。每条路径用功能内唯一的稳定 ID，独立记录验收结果。已有 `regression` 的前置条件和证据要求随单下发。

```json
{
  "paths": [
    {"id":"opening","profile":"gameplay","requires":["story_en"],"focus":"从英文剧本开新档","expected":"开场卡完整且使用英文"},
    {"id":"live","profile":"gameplay","requires":["free_call"],"focus":"确认免费后接通视频","expected":"出现首帧，挂断后保持关闭"}
  ]
}
```

支持 `guest`、`gameplay` 和 `creator`。普通路径填 `requires: []`。dokiworlds 的 dev 节点支持 `story_en`、`story_zh`、`free_call`、`free_story`。Dispatch 先匹配节点，QAbot 再核实本次账号的实际权益。

不同前置条件要拆开写。高级模式开启用 `advanced_mode`，远程读缓存及查询计数用 `remote_read_cache`，两者都需要时同时填写。新账号空态用 `fresh_account`，无专用脚本的登录回跳或过户用 `login_flow`，管理员身份用 `admin`，平台写入用 `ops_write`，真实结账或付费用 `paid`。当前节点缺少这些能力，Dispatch 将对应路径列入 `qa_gaps`，不派新单，旧单也不重试或因等待超限转人工。缺口不计为通过。默认关闭状态、普通账号和只读检查可以独立派发。

Dispatch 对 Doki dev 的旧清单和存量单补查已知前置条件，保留显式限制。只有步骤结构和内容匹配时才拆分旧清单，不改写已发工单的验收范围。

固定邮箱按机器分配三个互斥账号。调用 `await qa.story('en')` 或 `await qa.story('zh')`，按返回的标题在作品页试玩。缺失时从指定公开剧本复制私有草稿，核对归属和草稿状态。不要删除、编辑或发布基准草稿。查看 `[...qa.blockedCounts]` 可核对脱敏的请求、原因和次数。只有当前浏览器已验证的零费用回执才能继续对应结算。

仅新 Dispatch 和新 QAbot 配对时启用暂缓。账号忙、缺测试数据、请求保护拦截、免费权益不足分别使用 `wait_account`、`wait_fixture`、`wait_guard`、`wait_benefit`，首次等待 5 分钟、30 分钟、1 小时、6 小时。同因重复时等待翻倍，最长一天。每次再次上报暂缓时核对累计等待。缺测试数据同因第二次、账号等待满两小时、请求保护满六小时或累计满一天仍没有进展时转人工。Dispatch 在到期后的可用巡检中给原单签新票。在途、暂缓和人工接管的同路径不重复建单。单上 `mtw_qa_retry` 记录最近一次暂缓，CONTROL 的 `mtw_native_qa_health` 汇总等待数和能力缺口。旧票据按原结果交接。身份、额外授权、账单异常和验收标准冲突仍需人工核实。

DokiWorlds dev 的玩法测试需要新档且界面提示满档时，先退出游戏回首页，再调用 `await qa.ensureSaveSpace()`。仅限 `openQA` 独占的固定 QA 账号。脚本复核身份、部署和全部语言的存档，仅在纯免费容量用满时按最后保存时间 `savedAt` 删除唯一最旧的一档，提交时校验存档版本，随后回读容量。有空位时不删除。记录账号位、档位、保存时间和剩余容量，刷新后继续开局。清单不全、时间并列、版本变化或结果不明时停下报告，不手动删档或重放请求。

### DokiWorlds dev 隔离补验

Dispatch 与 QA 同时更新后，只有声明 `MTW_NATIVE_QA_ISOLATED 1` 的本项目 QA 节点可以接收 `claim.isolated_case`。调度器核对工单来源、功能和路径。其他需要付费、登录、写管理配置或新账号的路径仍受原限制。旧票因共享环境请求保护而暂缓时，新能力可提前接手一次。账号冷却、免费权益等待、已进入隔离流程的重试和人工标签仍生效。

| 参数 | 范围 | 证据边界 |
| --- | --- | --- |
| `billing` | 结账取消、成功回调、并发及重复回调、钱包刷新 | 测试支付网关和本地订单库，不产生真实交易 |
| `campaign` | 首击、语言切换、倒计时、来电进入剧本、登录及归因 | 本地时间夹具和 PostHog 请求采集，不上传事件 |
| `journey` | 待接取支线、当前目标、切档、刷新、三语标题 | 临时存档和浏览器夹具，不改玩家存档 |
| `transfer` | 游客对话迁移、满档保护、重试、并发认领、回跳 | 本地测试账号与隔离会话 |
| `sessions` | 同键并发、首次查询故障、排队取消、补入请求、缓存和锁 | 仅测试子进程启用 DSH，使用独立的回环 TCP MySQL 和测试身份 |

管理员可在多次 `--case` 中指定需要补验的项目。QA 节点仅执行本票指定的一项。需要本机已有目标提交、GitHub 读取权限、后端测试虚拟环境、前端依赖、Chromium、Python 的 `psutil` 和 DSH 专项所需的 MySQL 8 服务端程序。

```powershell
python "$scripts/isolated_qa.py" --repo-dir "D:/dev/dokiworlds.git" --case billing --case campaign --case journey --case transfer --case sessions
```

脚本对照 dev 部署与目标分支，从已核实的部署提交导出临时副本。完成后再次核对版本。报告和截图在目标仓库忽略目录 `.yunxing/validation/evaluate-scenario/`。仅版本一致、指定用例齐全且无跳过或重试时接受成功结果。隔离报告须与原单的站点实测分列，不能证明真实支付到账、外部平台已收数或共享环境开启了高级模式。脚本本身不修改工单，派单和验收仍由原流程处理。

### DokiWorlds dev 的 QA 测试数据

在当前测试路径内先复用专用样本，或从正常界面创建私有测试数据。已有 V3 框架的复核用 `await qa.reviewDraft('en')` 或 `await qa.reviewDraft('zh')`。脚本按当前独占账号复用或从固定公开模板复制私有草稿，核对所有者、草稿状态和编辑权，在副本中补齐连锁行动并回读编译预览。每个账号每种语言只用一个副本。写入结果不明时只回读，禁止重放。玩法基准稿仍只读。

`tool-copy-review` 同时准备两种语言，按返回的 `title` 和 `from`、`to` 查找工具。已编译的连锁行动使用 `pressOnToolId`。工作台保存重编译不能证明生成弹窗或原始 `pressChain` 的归一化行为。缺编辑控件按产品问题处理。只有准备后仍缺数据才用 `wait_fixture`。

仅确需新生成的路径可按原有零实扣规则生成一次免费短篇。临时稿的文本复核仅允许本轮确认生成的稿件，按账号、请求幂等键、首篇权益绑定和当前复核阶段核对，每阶段最多一次 PATCH。续跑、重新生成和额外素材仍受拦截。

### QA 人工接管后如何恢复

若 QA 返回 `awaiting_deploy`，先检查目标提交的部署流水线。Dispatch 按目标分支 SHA 计时，同一 Run 不重复计数，同一版本连续等待满 90 分钟或第 3 次上报等待时转人工。目标 SHA 变化或旧记录未标注 SHA 时重新计时。当前票据预检通过后清理旧计时。部署结果按每个工作流最新执行判定。部署恢复后，系统会核实原票、归属、标签、Run 和目标版本，再恢复未被接管的原单。因旧计时误报时，可按上文受控解阻恢复自动等待，QA 仍须核实测试站版本。

先看原单最新的置顶「QA 阻塞」。处理人应能从前三项直接知道谁来做什么、如何验证结果、满足哪些条件才能重新派测。涉及账号只写账号位，不贴登录凭据。若能力缺口仍在，保留接管标签。

前置条件满足后，在原单记录复验入口和处理结果。确认没有活动 Run、其他阻塞或未完成交接后，设为 `Todo`，清空负责人，最后移除 `mtw:need-human`。保留 `mtw:type:qa-session`、范围和旧票据。下一轮可用的 QA 巡检会在原单签新票，无需手工启动旧 Run。

### Testbot 与 QAbot 并发提单

同一套工作流的两个 Bot 共用 [finding_intake.py](.agents/skills/multica-team-workflow/scripts/finding_intake.py)。更新管理节点和所有 QA 执行节点，等旧 Run 结束后再启用并发提单。新 QA 票据从 Dispatch 获取 `control_issue`。旧节点直接建单、其他套件及人工建单不参与互斥。

每个 Bot 先对同项目全部未结单做语义查重。提交时，脚本在共享的 CONTROL 上登记独立的 `mtw_finding.<随机值>`，仅有自己登记时才复核快照。已查过的工单关闭或在非终态间流转可继续提交。出现未查过的工单、原先已关闭的工单重开，或未结单标题、描述等查重内容变化时返回 `rescan`。为控制 Windows 命令行长度，快照超过 16000 个字符时改用整体摘要，此时关闭工单也会触发复查。遇到竞争返回 `busy`，与 `rescan` 一样都要重新查重。此机制依赖 Multica 原子写入单个元数据键，并能及时读到其他节点已提交的写入。

若创建响应丢失，脚本按描述中的 `MTW_FINDING <随机值>` 回查创建者和工单。结果不明时保留登记，暂停同套新建单。Dev 巡检按唯一标记、创建人和在途任务核对残留登记，仅确认已创建才释放。新版 Issuebot、QA 和 Testbot 在描述末尾写入随机标记和 `MTW_INTAKE` 摘要。若创建后五分钟仍未补齐来源，且创建者空闲、内容未变化、无分配和执行记录，巡检会尝试在原单补齐范围、类型、尝试次数和来源。找不到唯一原单时保留登记并提醒，禁止重放创建。持续 `busy` 时，管理员应核实对应 Agent 的 Run 已结束、没有在途请求，并按标记检查项目工单（含已关闭）。已创建的只恢复原单，确认写入结果后仅清除对应登记键。无法确认时保持阻塞。

### 验收检查

仅当 `raptoravis/dokiworlds` 的前五条可信命令精确匹配 [检查计划](.agents/skills/multica-team-workflow/scripts/check_runtime.py) 时，后端依赖安装和发布安全测试与前端依赖安装、类型检查及构建并行。两组结束后顺序运行剩余命令。其他命令布局保持串行。每条检查保留原编号、日志和退出码。

首次验收的本机缓存位于状态目录的 `verify-cache/`，有效期 6 小时。环境、工具、依赖清单一致时，同一工单可复用 npm 安装。依赖清单核对文件路径、大小、模式和时间戳，并校验锁文件、关键元数据和执行入口内容。仅接受锁文件声明且指向本仓库指定 SDK 的目录联接。安装生命周期脚本、未知联接或缺失依赖会使复用失效。

完整检查结果仅供配额中断后签发的新票续接。还需核对预检、候选树、评审链、检查配置、前后端依赖、原票据和原始日志摘要。任一项不匹配即重新检查。查看 `run-checks` 返回的 `parallel`、`resumed` 和各项 `reused` 判断实际执行情况。专项验收、交付和合并授权仍独立核验。

每次验收在安装目录的 `verify-cache/` 单独记录成功回执。重新执行会先撤销旧成功记录。提交测试结论前，脚本复核活动 Run、票据、预检、候选、检查配置、树及原始日志。第二阶段每个目标必须在干净的 detached HEAD 依次通过，日志按提交分目录。缺少回执或回执失效不能写入通过结论。命令行只返回统计、复用项、证据目录和失败日志位置。

标准检查、工单验收、原单要修复的失败项、CI、安全和数据完整性检查必须通过。Verify 对额外扩展回归使用相同环境、数据和命令，在隔离的原始 BASE 与每个待验目标上逐项复测。新增或恶化的失败在首次验收用 `reject`，合并后用 `regression`。无法确认、结果波动或证据不足时用 `human`。通过 `--action report-failure --ticket TICKET --outcome RESULT` 回报一次。

仅当扩展失败能在基线稳定复现且不影响本单验收时，Verify 在原单记录版本、命令、环境、对照结果和日志位置，使用 `--action finalize --baseline-report <树外 JSON 文件>`。报告包含 `ticket`、`base`、`command`、`environment`、`baseline` 和 `targets`。`baseline` 以完整用例 ID 为键、脱敏失败特征为值，`targets` 以每个受测 TREE 为键、对应的失败映射为值。保留参数、断言及预期与实际值。原单自身 `MTW_TEST` 要求修复的失败项不可通过基线报告豁免。脚本核对原有检查回执、票据、版本和各项失败特征，优先复用同项目内已覆盖该批用例的未结跟踪单，或在非暂停状态下创建带 `mtw:[bug]` 前缀、写入 `mtw_native_scope` 并贴齐 `mtw:type:bug`、`mtw:attempt:0` 与 `mtw:source:verifybot` 的 `todo` 缺陷单自动进入研发队列（收尾期间的在途工单也可创建，不进入当轮收尾派发，留待下个工作窗口接手）。记录写入 `mtw_baseline_regression`。若返回 `reported=false`，按结果报告失败，禁止去掉报告重试。

第一阶段验收退回达到上限后，原安装管理员或技术负责人可在原单根评论说明复验依据，单独一行写入 `MTW_REVERIFY <完整候选 TREE>`。通过 `general_control.py --unblock` 的原有预览、证据和确认流程，重新派发同一份已审候选。保留已有退回次数，重新执行验收，不能直接标记通过。

### Dev 自测与日志

新工单的工作树和分支共用工单号与短标题。例如，`BMTX-79` 的标题为 `mtw:[bug] 登录页语言切换` 时，目录名为 `bmtx-79-登录页语言切换`，本地分支为 `mtw/bmtx-79-登录页语言切换`，远端分支为 `fix/bmtx-79-登录页语言切换`。名称最多 44 个字符，缺少有效工单号时用 `task-` 加 UUID 末 12 位代替工单号。完整 UUID 仍用于校验归属。

首次登记后，修改标题和返工都复用原目录及分支，旧版 UUID 工作树也保持原名。合并后回归沿用原目录，分支追加 `-after-<PR号>`。已有安装需同步更新 Dispatch、Dev 和 Verify（含独立交付节点）后再使用新命名。

Dev 和 Review 接单先调用 [worker_context.py](.agents/skills/multica-team-workflow/scripts/worker_context.py) 核实身份及活动 Run，读取有限长度的需求、最近讨论预览和候选变化。返工优先处理失败线程和相对上次候选的变化。截断、遗漏或冲突时补读，Review 始终审查完整差异。交接指令只在有唤醒信息时执行一次。

新版 Dev 在本单目录调用 [dev_checks.py](.agents/skills/multica-team-workflow/scripts/dev_checks.py)，从安装目录读取可信 `checks.json`。执行前后核对活动 Run、票据、工作树和候选版本。命令在独立证据目录下输出 `summary.json` 和按序编号的日志，终端只显示范围、通过数、复用数、失败日志和摘要位置。返工时可从 `candidate.rework_paths` 查看相对上次候选的变动。实现者仍需覆盖用户验收条件和原失败项。

仅匹配现有 dokiworlds 命令布局的普通 Bug 可走精简路径。按改动执行对应的后端 pytest、前端类型检查和单测，保留 CLI、SDK 和契约等后续检查。前端依赖指纹单独存放，Dev 不能生成 Verify 的验收凭据。跨范围缺少对应测试、删除文件、敏感路径、CI 修复、版本冲突、未知配置或超过 16 个文件时执行完整计划。Verify 仍独立验收。

### 模型和推理强度对照实验

默认关闭。可在下次管理员套件预览时用 `--model-trial <JSON路径>` 指定[实验配置](.agents/skills/multica-team-workflow/examples/dev-effort.json)。已有实验随套件更新保留，显式传 `--model-trial off` 关闭。一次只调整 dev、review、deliver、merge 中的一个角色，配置变化后统计自动分开。示例固定模型，比较 xhigh 与 high。更换模型时建议固定推理强度。

Dispatch 先筛选权限、机器、工作树、并发和冷却条件，再按项目范围、实验名和工单 ID 稳定分组。高优先级、返工、敏感和非普通 Bug 排除在对照样本外。Review 和交付还要求候选文件清单可核实。两组没有同时可用的节点时记为 `unavailable`，沿用可用节点，不等待实验名额，不修改共享节点。单节点的配置预览无法证明线上两组均可运行。

交付实验中，普通 Verify 只能交付自己验收的版本，只有独立 Deliver 身份可接手其他 Verify 的验收记录。合并实验中，`awaiting_merge` 仅表示等待确认。Dispatch 复核同一票据、发布版本和实际合入结果后，才将该次合并计为成功。

以下命令在技能目录下离线读取本机清单或统计数据，不调用模型。清单路径和结果目录替换为实际状态目录下的路径。

```text
python scripts/model_trial.py examples/dev-effort.json --inventory <local-node-成员.json>
python scripts/model_trial.py examples/dev-effort.json --results <trial-results目录>
```

每张票据保留一条去重记录，记录匿名工单和票据标识、配置的模型与推理强度、实际耗时、用量和结果。比较两组的中位耗时、输入、输出和缓存读取，同时核对成功数、实际模型不符数、下游有结论的样本数及驳回数。缺报不计为零，尚无下游结论的工单不算通过。结果不自动改变分流比例或授权。
