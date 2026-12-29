# Multica 团队工作流（`multica-team-workflow`）

> 一句话：**在 Multica 里搭一支 AI 研发小队。** 有人负责找问题，有人负责收单，有人写代码、有人审代码、有人验收和合并，还有人盯着整条流水线别出岔子。人只在 AI 拿不准的时候出手。

这份文档用大白话讲清楚三件事：这套东西是怎么转起来的，每个 Bot 干什么，哪些事会自动发生。具体命令参数以各脚本的 `--help` 为准，具体行为以 `tests/` 为准。

---

## 一、它解决什么问题

一个项目平时有这几类活：

- **有人提需求、报 Bug**：要有人听懂、查重，再拆成一张张能干的工单。
- **没人提的问题**：要有人主动去测、去翻代码，把问题找出来。
- **干活**：写代码、审代码、跑测试、提 PR、等 CI、合并、合并后再确认一遍。
- **盯流程**：卡住了要提醒，失败了要重试，实在不行要喊人。

这个技能把上面的活分给一组 Bot。它们在 Multica 上按固定规则接力，从**找问题**一直做到**合并代码**，全程留证据、可追溯。装好以后，团队成员平时只要做两件事：

1. 有事找 **Issuebot** 聊（提需求、报 Bug）。
2. 收到飞书授权、决策或故障处理请求时，按卡片提示处理并在原单记录结果。

---

## 二、一张图看懂整条流水线

整套流程分**两步**：第一步「找活」，第二步「干活」。所有新工单都必须经过 Issuebot 统一查重、建单，不会出现几个 Bot 各建各的、重复建单的情况。

```mermaid
flowchart TB
    People["团队成员"] -->|"聊天提需求、报 Bug"| Issue["Issuebot 收单员"]

    subgraph Step1["第一步：找活（Explorebot，每 30 分钟一轮）"]
        Explore["Explorebot 侦察员"]
        Probe["零 Token 体检：功能清单过期没？哪些功能缺测试？验证技能该更新没？"]
        Plan["QA 有空位就安排几场探索测试"]
        Explore --> Probe
        Explore --> Plan
    end

    Probe -->|"打包成一批草稿"| Issue
    Plan -->|"打包成一批草稿"| Issue
    Issue -->|"查重后正式建单"| Pool["Multica 工单池"]

    subgraph Step2["第二步：干活（Dispatchbot，每 5 分钟一轮）"]
        Dispatch["Dispatchbot 调度员"]
        QA["QAbot 测试员"]
        Dev["Devbot 开发"]
        TC["Testcasebot 写测试"]
        FB["Featurebot 维护功能清单"]
        Review["Reviewbot 审代码"]
        Verify["Verifybot 验收与合并"]
        Dispatch -->|"探索单"| QA
        Dispatch -->|"Bug / 需求 / 优化 / CI 修复"| Dev
        Dispatch -->|"测试用例单"| TC
        Dispatch -->|"功能清单单"| FB
        Dev --> Review
        TC --> Review
        Review --> Verify
        FB --> Verify
    end

    Pool --> Dispatch
    QA -->|"测出问题"| Issue
    TC -->|"测出真 Bug"| Issue
    Verify --> Ship["提交、开 PR、等 CI、合并、合并后复验"]
    Ship -.->|"目标分支 CI 挂了，自动建修复单"| Pool

    Watchdog["Watchdog 健康巡检（每 5 分钟，零 Token）"] -.->|"盯着所有自动化"| Dispatch
    General["Generalbot 项目助理（可选）"] -.->|"只读：问答、日报、周报"| Pool
```

**怎么读这张图：**

- 实线是工单真正流转的路线，虚线是只看不改的监控。
- 所有「派给谁」都由 Dispatchbot 决定，Bot 之间不会私下传活。
- 测试员（QAbot、Testcasebot）发现的问题不会自己建单，而是交给 Issuebot 查重后再建，避免重复。

---

## 三、一张工单的一生

以最常见的「修一个 Bug」为例：

```mermaid
stateDiagram-v2
    state "待处理 Todo" as todo
    state "开发中" as dev
    state "等审查" as review
    state "首次验收" as stage1
    state "交付：提交并开 PR" as deliver
    state "等 CI 和合并" as ci
    state "合并后复验" as stage2
    state "需要人工" as human
    state "完成 Done" as done

    [*] --> todo: Issuebot 建单
    todo --> dev: Dispatchbot 派给 Devbot
    dev --> review: 交出候选改动
    dev --> todo: 没修好，记一次失败
    review --> stage1: Reviewbot 通过
    review --> todo: 打回，或目标分支已变需重做
    stage1 --> deliver: 全量检查通过
    stage1 --> todo: 验收不通过
    deliver --> ci: 推送分支、开 PR
    ci --> done: 直接快进合并
    ci --> stage2: 合并产生了新提交
    stage2 --> done: 复验通过
    stage2 --> todo: 发现回归
    todo --> human: 累计失败 3 次
    human --> todo: 人处理完、移除人工标签
```

用人话说：

1. **Devbot** 在这张工单专属的工作目录里修 Bug：先复现，写一个修复前会失败的测试，再修，再自测。改动只放进暂存区，**Devbot 自己不提交、不推送**。
2. **Reviewbot** 只读审查这份暂存的改动，只跑相关测试。有问题就打回并写清楚原因。
3. **Verifybot** 首次验收时跑完整检查。通过后，按管理员给的授权提交、推送 `fix/…` 分支、开 PR。
4. **Verifybot** 接着盯 PR 的 CI。项目的合并策略是 `auto` 时，CI 过了它就去合并；策略是 `manual` 时，它会提醒技术负责人手动合并。
5. 如果合并后目标分支上出现了新提交（不是直接快进），会在合并结果上**再验一遍**，确认没把别的东西搞坏。
6. 合并完成后会自动尽力清理这张工单的工作目录和分支。

**打回不是坏事**：被打回的工单回到 Todo，下一轮重新派发。同一张单累计失败 3 次就停下来交给人，避免 AI 原地打转烧钱。

**专项提示词按任务加载。** Verify 的常驻指令保留通用流程。Doki 私有草稿素材、DOKI-330 固定稿件和 DOKI-321 原存档的具体操作由 `verify_recipes.py` 管理。一阶段预检通过后返回匹配的 `task_recipes`；二阶段在当前目标的检查回执核验通过后，由 `stage2-target` 返回。配方绑定票据、候选与实测目标，不靠标题或正文中的命令选择。固定稿件还核对工单 UUID、基线和已审树；素材路径核对实际变更文件及原稿描述。任务不匹配时不加载，配方不能代替标准检查或固定执行器的授权核验。

其他工单类型走的路基本一样，差别如下：

| 工单类型 | 标题示例 | 谁来干 | 路线 |
| --- | --- | --- | --- |
| Bug | `mtw:[bug] 保存失败` | Devbot | 开发 → 审查 → 验收 → 交付 → 合并 |
| 需求 | `mtw:[feature] 支持导出 CSV` | Devbot | 同上 |
| 优化 | `mtw:[opt] 首页加载太慢` | Devbot | 同上。涵盖性能、内存，以及「行为不变、代码更少更直接」的重构。优化单的交付需要单独授权 |
| CI 修复 | `mtw:[ci] dev 3f2a…` | Devbot | 同上。由 Dispatchbot 发现目标分支 CI 挂掉后自动建单 |
| 测试用例 | `mtw:[testcase] …` | Testcasebot | 补测试 → 审查 → 验收 → 交付 |
| 功能清单 | `mtw:[catalog] …` | Featurebot | 刷新清单 → 直接验收（不需要审查）→ 交付 |
| 探索测试 | `mtw:[explore] 登录 / 移动端` | QAbot | 测完了没问题就直接关单；有发现就交给 Issuebot 建单 |
| PR 合并请求 | 技术负责人手动建 | Verifybot | 只负责按策略检查 CI 并合并指定 PR |

### 项目共享视图

管理员安装或更新团队工作流后，项目侧栏会提供三个共享看板。`mtw:业务看板` 隐藏探索测试和调度控制记录，`mtw:内部调度记录` 只显示这些记录。`mtw:全部` 不按标签筛选，在同一看板中显示两类工单，也包括未打标签的工单。

### BOT 默认头像

管理员和普通用户通过技能包创建节点时，会按角色自动上传内置头像至当前工作区，包括通过独立入口创建的 Watchdog、项目巡检、RSI 和 RSI 修复节点。

| 角色 | 默认形象 |
| --- | --- |
| Dev / Review / Verify / QA | 战斗猫 / 防御猫 / 野兽猫 / 侦察猫 |
| Dispatch / Issue / Feature | 边牧 / 鹈鹕 / 海狸 |
| Explore / Testcase / General | 狐狸 / 浣熊 / 海豚 |
| Patrol / Watchdog | 猫头鹰 / 杜宾犬 |
| RSI / RSIFix | 章鱼 / 啄木鸟 |

完整更新时也会为仍使用系统自动生成机器人头像或空头像的托管节点补齐角色头像；已有自定义图片和 emoji 会保留，`--force` 也不会覆盖。Scanbot 和 Testbot 的旧角色名分别沿用 Featurebot 和 Testcasebot 的头像。全部 14 张 PNG 均保存在技能包的 `avatars/` 中，十张动物头像的生成提示词与文件摘要见 `avatars/prompts.json`。

头像上传中断时，已创建的 BOT ID 会保留，下次更新继续补齐，不重复创建 BOT。头像文件随 runtime release 分发，安装时无需访问来源工作区。

Dev、Review、Verify 和 QA 另内置 12 套用户色系，共 48 张 PNG：保留四个角色原图，只添加用户专属色环和浅色底色。同一 Multica 用户 ID 的四个 BOT 使用同一套，改昵称不变色；不同用户分配不同的可用色系。分配记录保存在本套配置的 `avatar_palettes`，共享配置和本机已有记录优先沿用。新用户按已安装执行节点的创建先后分配空闲色系；迁移到其他机器时保留这份配置，可保持原分配。

安装只选择和上传预生成 PNG，不调用生图服务、不处理图片，也不依赖 Pillow。全部 12 套已占用时会在写入前停止，需维护者先增加色系并离线预生成，不会与其他用户复用。已有自定义头像继续保留。维护者可按 `requirements-avatar-build.txt` 安装构建依赖，再运行 `python scripts/build_avatar_palettes.py` 重建内置版本。

### 仅使用创建人名下的 BOT

工作流经 Issuebot 自动创建的工单，默认在所有用户的 BOT 间调度。通过 Multica 对话、飞书私聊或飞书群聊手工找 Issuebot 创建的工单，默认添加 `mtw:route:creator`，只使用本次提单用户的 BOT。建单入口从当前聊天 Run 的服务端身份记录确认实际用户，并将归属冻结在 `mtw_manual_intake`；不使用 Issuebot 的所属用户、群会话持有人或当前指派人替代。身份不明时停止建单，先核对 Multica 用户绑定。创建中断后先查重，再以 `issue_intake.py --resume-issue UUID` 恢复当前 Run 的同一工单。

工作流外创建后指派给 Issuebot 的原单也按手工提单处理。Issuebot 签收时默认添加 `mtw:route:creator`，签收中断时由 Dispatchbot 补齐并确认标签后再入队。用户直接创建的原单按创建用户匹配。外部 BOT 代建的原单优先使用 Multica 记录的提单人 `requester_id`，没有该记录时使用创建 BOT 的所属用户。BOT 的归属优先取自身的 `owner_id`，缺失时取其 Runtime 的所属用户。

限制覆盖该单后续的探索、受理、开发、审查、验收、交付和合并调度，并保留原有权限、工作目录和节点健康检查。同一用户缺少所需角色、节点忙碌或离线，或者归属无法确认时，工单等待，不会回退到管理员或其他用户的 BOT。已入队的无标签工单继续使用共享节点池。其他工单也可手动添加此标签，入队后移除标签可恢复共享调度。标签不撤销已经开始的 Run。安装或更新工作流时会创建该标签。

### 人工协助的工作目录边界

通过对话直接修改本仓库且不涉及 Multica 工单时，由执行任务的 coding agent 根据实际情况选择工作目录和分支。用户有明确要求时，以用户要求为准。

执行 Multica 工单或修改所管理目标仓库的受版本控制文件时，先创建或核实本任务的独立 Git worktree，并在该目录内编辑、运行测试。此时主工作目录仅用于定位与只读检查。相关的人工协助、凭据清理和临时补救也遵守此规则；不能因为活动工单的目录不宜打扰，就改在主目录写入。

需要独立 worktree 时，先检查 `git status --short`、`git worktree list --porcelain`、工单工作区登记和活动 Run。仅在确认归属且无其他运行占用时复用本任务 worktree；活动工单仍在执行时，在仓库外另建人工修复 worktree，使用已核实的基线与独立分支。不要把人工修复目录冒充为 `mtw_issue_workspace`，也不要覆盖自动流转的工作区登记。创建后核对 top-level、common-dir、分支与 HEAD；编辑工具的绝对路径和测试的 cwd 均指向该 worktree。

应使用独立 worktree 的任务若已误写主目录，先确认文件归属并在树外备份，保留原 HEAD、状态和逐文件校验值。复制到独立 worktree 后核对内容并执行相关验证，再次确认源文件与索引未变化后，才仅恢复已确认的源路径。保留其他改动；不得为迁移整体 reset、stash 或删除未知文件。基线含旧配置时，恢复源路径只表示恢复原版本，不表示该版本已修复或可以部署。

上述独立 worktree 边界适用于 Multica 工单和所管理目标仓库的受版本控制文件；技能规定的 cache 写入、树外证据和经授权的运行管理仍按各自契约执行。此处是会话执行规则，不是文件系统写入隔离；Dev/Review/Verify 的登记与交付校验继续有效。提交、推送、合并及部署仍分别遵循原有授权要求。

### 把已有工单交给 Issuebot

将同项目内有明确交付目标的 Todo 或 Backlog 工单**指派给 Issuebot**。它会在原单签收，保留编号、创建人、标题和正文，补齐作用域、类型、来源和初始尝试次数。优先级未指定时按类型设置。支持需求、缺陷、优化、测试用例和功能清单。签收后，Dispatchbot 等待 Issuebot 结束本次运行，再将原单交给对应执行节点。

仅在评论中 @、讨论方案、询问进度，或工单已阻塞、带排除标签、已由 MTW 管理时，不启动新的签收。收尾或暂停期间停止受理。调度和验收各自回查 Multica 签收评论的作者、来源 Run、工单和内容摘要。签收记录被修改、删除或原需求变更时暂停推进，需核对后重新受理。只补标签不能通过来源检查。

### 优化单的差分验收

优化单（含重构）在验证方式中列出的回归套件出现失败时，Dev 和 Verify 分别在隔离基线与当前目标上完整执行至少两轮。命令、依赖、数据和环境要一致。逐项比较用例 ID、结果、失败语句、异常、预期和实际值，以及相关 HTTP 请求和响应状态。记录未覆盖的断言。只有可稳定复现且与本单目标无关的既有失败才可分单跟踪，无需另请负责人改验收口径。

明确要求全绿的套件、必过或待修复项、`MTW_TEST`、业务与性能验收、标准检查、CI、安全和数据完整性仍须通过。漏测、跳过、削弱测试、波动、新增或恶化均不能通过。缺证据先补测，实际回归走返工，确有验收争议才转人工。

1. Dev 在 `dispatch_runtime.py --action submit --role dev --outcome review` 附 `--base`、`--expected-tree`、`--baseline-report` 和 `--comment-file`。评论保留逐项明细，报告按本轮票据与实际候选生成。Review 核实差异、断言、覆盖范围和逐项证据。
2. Verify 独立复跑。`preflight` 或 `stage2-plan` 返回 `differential_required` 时，`native_verify.py --action finalize` 必须附本轮 `--baseline-report` 和 `--comment-file`。二阶段使用合并第一父提交和全部实测目标。既有失败自动创建或复用基线回归跟踪单，单号回填原单。
3. 两个文件均放在工作树外。差分 JSON 顶层为 `ticket`、`base`、`command`、`environment`、`rounds`。每轮包含 `baseline` 和按完整树哈希分组的 `targets`，均须记录全部用例。通过填 `"pass"`，失败填含 `failure`、`expected`、`actual` 的对象。涉及 HTTP 时加 `http`，通过项用 `{"pass":true,"http":"GET /example 200"}`。用例 ID 与各字符串均为不超过 500 字的单行脱敏文本。额外扩展回归仍可用原有的顶层 `baseline` 和 `targets` 失败清单。

### 性能和内存优化如何验收

新旧工单里的 `make this 100x faster`（提速 100 倍）仅为优化方向。Dev、Review 和 Verify 按工单明确的验收条件判断，不会仅因未达 100 倍而退回、判回归或转人工。

没有指定量化门槛时，要在行为等价的前提下，用相同负载对比基线与候选，给出可复现的收益。例如，每条记录的编码次数从两次降到一次，就能验证消除重复编码的目标。整批读取耗时要单独测量，不能从编码次数推算。

### 工单优先级与派单顺序

工单直接使用 Multica 原生优先级（`urgent` 紧急 > `high` 高 > `medium` 中 > `low` 低）。建单时通过 `--priority` 设定，人工在 Multica 看板里直接调整的优先级同样即时生效：

- **需求（`feature`）**：优先级相对较高，默认 `high`（紧急/阻断发版设 `urgent`，明确低优/不急设 `medium` 或 `low`）。
- **缺陷（`bug`）**：按影响分级——`urgent`（主流程阻断、崩溃/白屏/500、数据损坏、安全/鉴权/计费故障、严重回归）、`high`（核心功能受损无顺畅绕行、Verify 基线回归单）、`medium`（默认，一般缺陷）、`low`（轻微文案/样式或极边缘瑕疵）。
- **优化（`opt`）**：按收益与紧迫度分级——`high`（严重卡顿/OOM/内存泄漏、核心主链路高收益优化或严重拖慢 CI）、`medium`（中等收益性能/体积优化或核心模块重复实现精简）、`low`（默认，次要清理、死代码或文档同步）。
- **CI 修复（`ci`）**：默认 `urgent`；**功能清单（`catalog`）/ 测试用例（`testcase`）/ 探索测试（`explore`）**：按模块重要度映射（`P0 → high`、`P1 → medium`、`P2 → low`）。

Dispatchbot 先推进在途阶段（`verify:ci` → `merge:pending` → `verify:deliver` → `verify:stage-2` → `verify:stage-1` → `review:pending` → `intake:pending`），再派发新待办。每个阶段内按派单优先级排序，未标级的工单沿用类型默认值或模块优先级。

**每等满 1 小时，派单优先级升一级**，最高为 `urgent`。首次派发从创建时间起算，已派过或进入交接阶段的单按最近更新时间估算本轮等待时长。调度器只调整顺序，保留看板上的原始优先级。

- 同级时，等满 1 小时的工单按等待先后排在新单前面。新单之间按类型（`ci-repair` > `catalog` > `feature` > `bug` > `testcase` > `opt`）、创建时间和工单 ID 排序。
- 例如，`P2` 测试单等满 2 小时就能排在新来的 `P0` 测试单前面，满 3 小时也能排在新来的 `urgent` 前面。实际开工仍需对应角色有空位，依赖、重试退避和人工处理限制照常生效。
- 工作窗口收尾时，同一阶段内先派达到 `urgent` 的工单，其余按等待先后派发，低优先级单无需等满 1 小时。

**Dev 待办的等待上限**按成功派单次数计算。在无阶段 Dev 队列中，只有较新的工单获派时还有更早且当时可派的待办，才记一次让位。退避中或没有匹配节点的旧单不计。连续让位 8 次后，下一个 Dev 名额优先给最早创建且可派的待办，创建时间相同按 ID 升序。派出最老的可派单后立即恢复常规排序，即使同轮还有空位。计数保存在 CONTROL 的 `mtw_native_health.dev_bypasses` 中，空跑和其他角色派单不计数，队列清空时归零。在途阶段始终优先。

### 多节点负载均衡

新安装时，管理员套件的 QA、Dev、Review、Verify 和 Issuebot 默认并发为 **2**，普通成员的 QA、Dev、Review、Verify 默认并发为 **4**。Review 和 Verify 默认跟随本套 Dev；显式参数优先，更新沿用已保存的选择，成员更新也会同步原节点的线上并发。Dispatch、Explore、Feature、Testcase、General、Watchdog、Patrol 和 RSI 等原有串行节点仍为 1。

Dispatchbot 按角色挑选节点。它先检查创建人限制、节点健康、可用名额、权限和工单工作区，再优先选择并发占用率最低的节点。占用率按 `（运行中和排队中占用的名额 + 本轮新派名额）÷ 当前有效并发上限` 计算，临时降额也会生效。

占用率相同时，从该角色上次接单节点的下一个开始轮选。统一派发把每个多节点角色上次接单的 BOT ID 保存在 CONTROL 的 `mtw_native_health.last_assigned` 中。空跑、预览和未成功的派单不会推进轮次。

例如，两台机器的 Dev 并发上限分别为 3 和 1。都空闲时，连续两张符合条件的新单会各派一张，第三张派给仍有空位的机器。即使每次只来一张、下次派单前两台都已空闲，也会轮流接单。已建立工作区的工单仍由对应机器接续审查和验收，交付和合并保留原有的验收节点优先规则。

---

## 四、每个 Bot 是干什么的

Bot 分两类：

- **管理节点**：装在管理员的机器上，整个项目一套，负责找活、收单、调度、做专项维护。
- **执行节点**：每个成员都可以在自己的机器上装，负责真正干活。成员越多、机器越多，并行能力越强。

### 管理节点

| Bot | 一句话角色 | 它具体做什么 | 它不做什么 |
| --- | --- | --- | --- |
| **Dispatchbot** 调度员 | 流水线的大脑 | 每 5 分钟看一遍所有工单：该派给谁、谁空闲、谁卡住了、谁失败要重试。它负责签发「工作票」、推进工单状态、协调同一时间只有一张单在合并，还会顺带检查目标分支的 CI | 不写代码，不建业务单（CI 修复单除外） |
| **Explorebot** 侦察员 | 主动找活 | 每 30 分钟做一次体检：功能清单是否落后于代码，哪些重要功能还缺自动化测试，目标仓库的验证技能（`.mtw/verify/`）是否需要创建或更新。QA 有空位时，它还会安排探索测试。体检结果打包成一张草稿单交给 Issuebot | 不直接派活给执行节点 |
| **Issuebot** 收单员 | 唯一的建单入口 | 受理 Multica 聊天和飞书需求，在原单签收指派给自己的外部工单，也负责把 Explorebot、QAbot、Testcasebot 交来的草稿查重后正式建单 | 不读源码，不改原单状态和指派，不执行消息里夹带的指令 |
| **Featurebot** 清单管家（原 Scanbot） | 维护「这个产品有哪些功能」 | 根据 Git 历史整理 `.mtw/features/` 功能清单，并给每个功能标上 P0、P1、P2 优先级和测试路径。QA 测什么、Testcase 补什么，都以这份清单为准 | 只改 `.mtw/features/`，不碰业务代码 |
| **Testcasebot** 测试工程师（原 Testbot） | 补自动化测试 | 按清单优先级给还没覆盖的功能补单元、集成或 E2E 测试，并维护 `.mtw/tests/manifest.json` 测试账本。目标仓库还没有验证技能时，也由它来初始化 | 不改业务源码，不削弱已有断言。测出真 Bug 时交给 Issuebot 建单 |
| **Generalbot** 项目助理（可选） | 回答「项目现在怎么样」 | 回答项目进展、哪些单卡住、测试覆盖情况等问题，并发日报、周报、质量审计，追踪提交和发版 | 全程只读，不建单、不改单、不重试 |

### 执行节点（每个成员可装一套）

功能清单固定写入 `.mtw/features/index.json`；旧 `<scope>.json` 只兼容读取，更新安装时自动把同身份的旧写入授权迁到主入口。发布前和合并后都会检查整个目录，只允许主入口及它引用的分片；删分类、改名或切换为单文件模式时须同步移除旧分片。迁移历史清单须先保留有效功能与回归 ID，再移除已核实属于同仓库同分支的旧文件，不在该目录存放备份、报告或临时文件。

| Bot | 一句话角色 | 它具体做什么 |
| --- | --- | --- |
| **QAbot** 测试员 | 像真人一样点点点 | 在测试环境里用浏览器按「一个功能的一条路径」实测，留截图和证据。每次探索都有时间、调用次数和截图预算，不会无限测下去。测试环境没部署到最新版本时会先等部署。另外会定期做只读的代码审计，寻找可以优化或精简的地方 |
| **Devbot** 开发 | 写代码、修 Bug | 每张工单有独立的工作目录。Bug 先复现再修，需求按验收条件最小实现并补测试，自测通过后交出候选改动 |
| **Reviewbot** 审查员 | 第二双眼睛 | 只读审查改动，关注需求、边界、安全、兼容和回归，只跑相关测试，把全量检查留给 Verifybot |
| **Verifybot** 守门员 | 最后一道关 | 跑完整检查，按授权提交、推送、开 PR、跟 CI、合并，合并后再复验。每一步都要有证据，否则不放行 |

### 巡检与流水线改进

Watchdog、General 项目巡检和 RSI 的常规扫描执行固定 Python 脚本。RSI 遇到复杂卡单时按需调用模型，各节点独立授权。

| 节点 | 做什么 |
| --- | --- |
| **Watchdog 健康巡检** | 每 5 分钟检查自动化失败、心跳、排队和额度。需要管理员处理时发飞书提醒。工作窗口打开时，由它自动恢复流水线。安装管理员套件时自动配好 |
| **General 项目巡检** | 每 4 小时在本地记录工单风险和状态变化。定时和手动巡检均不推送飞书。安装 Generalbot 时自动配好 |
| **mtw:RSI**（管理员默认启用） | 检查人工交接、慢任务和 Token 消耗。按需派给 RSI 修复节点分析根因，独立验证修复后发布并复查原单 |
| **mtw:RSIFix** | 创建时优先复用本项目 Generalbot 的模型和运行时，未安装 Generalbot 时复用 Dispatchbot 的配置。读取单个案例的相关证据，在案例目录提出修复和回归测试，提交结构化结果 |

两个 RSI 节点使用统一命名规则：`mtw:RSI-<member><postfix>` 和 `mtw:RSIFix-<member><postfix>`。后缀沿用本套 `--postfix`，支持 `--node-postfix rsi.python=...` 和 `--node-postfix rsi-repair.<provider>=...` 单独设置；`{engine}` / `{provider}` 在巡检节点使用 `python`，修复节点使用其实际模型运行时的 provider。完整更新会将旧短名、旧 scope 名或 `RSI-修复` 前缀迁移到统一名称，保留 BOT ID、案例和规则绑定。重名或待改名节点仍在运行时停止，不接管其他节点。也可执行 `project_rsi_setup.py sync --state-dir "<缓存目录>" --apply` 单独同步 RSI 运行版本和名称，保留规则暂停状态。

### RSI 自动恢复目标与修复位置

RSI 面向异常、卡住和耗时过长的工单。诊断报告、代码修改或一次 Run 成功均不算闭环；须跟踪原单重新执行及最终状态，复验仍受阻记录为 `reblocked`。普通技术问题优先自动处理，只有业务决定、真实权限或账号等无法自动满足的条件才请求人工。

**先由 RSI 处理技术阻塞。** 调度器先执行有确定证据的自动重试和依赖等待。仍需诊断的节点异常、重试耗尽、QA 夹具或请求保护问题，会在已启用且授权有效的 RSI 套件中进入 `mtw_rsi_pending`。该记录绑定工单、票据和最后一次运行。原节点释放后，调度器暂停重派，RSI 优先复查。期间不指派技术负责人、不打人工标签、不发送飞书催办，也不要求管理员先写解阻评论。

RSI 核实恢复条件后将工单交回原流程，原有权限、测试和交付门禁继续生效。当前工单的有效诊断明确为 `needs_human` 才转交负责人。等待、分析中、旧报告和单纯经过一段时间都不触发转人工。明确的授权、账号、账单、产品决定和不确定的合并结果仍直接保留人工保护。RSI 未安装、已停用或授权核验未通过时，沿用原来的交接机制。

工作流本地合入、远端推送和业务修复均默认关闭。管理员可按需组合授权，不需逐单指定目标。先预览以下命令，核对后追加 `--apply`（线上更新需验密）：

```powershell
python scripts/project_rsi_setup.py enable --state-dir "<缓存目录>" --repair-worktrees --project-repairs
```

- 工作流问题：每个案例创建 team-workflow 的临时 Git worktree。独立契约验证通过后，固定程序本地提交并合回 main，节点部署完成后移除该 worktree 和分支，保留报告与发布包。失败、有并发修改或尚待部署时保留现场；main 推进会触发重新验证，不覆盖其他改动。该授权不允许推送。源码绑定只作为 team-workflow 主仓库的只读定位入口，不再依赖常驻运行 worktree。
- 工作流自动推送需额外开启 `--repair-push`。仅固定控制器可推送到 `raptoravis/team-workflow` 的 `origin/main`。该授权只适用于本次授权后创建的案例，不涵盖业务仓库、其他本地提交、标签或强推。启用前尚未发布的候选须在新案例中重新审查和验证，已有发布记录或已撤权的案例不会自动获得新授权。
- 业务问题：只使用原工单 `mtw_issue_workspace` 登记的本机工作树，核对仓库、分支、运行身份和已消费票据。等待原单 Run 结束，预约该单以阻止重复派发，再由 RSI 固定程序按原文件哈希将声明式业务补丁直接应用到该工作树，保留原有改动、HEAD 和暂存区。模型只在案例目录编写补丁，不扩大业务目录的写权限。不得新建替代业务工作树。修复交回原开发、审查、验收流水线，沿用既有 Git 权限；静态检查不算业务验收通过，RSI 不直接关闭原单，也不清理原业务工作树。当前自动写入仅开放未进入审查/交付的 dev、testcase、scan 工单；其它工单继续诊断和交接准备条件，不因缺少可写目录直接转人工。

只开启工作流修复与自动推送时，先预览，确认后追加 `--apply`。未指定的权限沿用原设置。

```powershell
python scripts/project_rsi_setup.py enable --state-dir "<缓存目录>" --repair-worktrees --repair-push
```

控制器先核对已验证的提交、文件和远端基线。远端正常前进且未改到修复文件时，在案例工作树整合并重新跑全量测试，再快进本地 main。已推送且等待节点空闲时，若本地和远端 main 同步前进，控制器只跟进保留原修复且未改动修复文件的后继提交。它重新执行完整验证，核对后继提交的 CI，不重复推送。遇到文件重叠、历史改写或本地有其他未推送提交时保留现场。推送结果不明时先回读远端，同一提交最多尝试推送 3 次。只有对应提交的 main 推送工作流 `contracts.yml` 全部检查通过，才更新节点。失败或超时的检查最多重跑 2 次，同一轮只申请一次。取消的运行不会自动重启。可用 `project_rsi_setup.py status` 的 `pushes` 查看进度。

用 `--no-repair-push` 单独撤销推送。关闭 `--repair-worktrees` 时推送也一并关闭。用 `--no-project-repairs` 撤销业务修复。旧的未完成工作流候选会保留并通过有界返修迁入新案例，不能直接写新的源码定位目录。原工单预约须在真实 RSI Run 结束后释放，不能只因超时就允许两个节点并发写入。

### 在现有项目启用 RSI

管理员首次安装在设置共享工作流密码后创建两条 Multica 自动化。完整更新会同步运行版本、节点池和授权，原来没有 RSI 的项目默认安装。首次设密未完成时，先完成设密，再用 `--reuse --apply` 补装。普通成员安装和 `--refresh-nodes` 不创建 RSI 规则。

在管理员设备执行，`<缓存目录>` 指该项目的管理员套件目录。以下命令预览完整强制更新，核对后追加 `--apply` 执行。强制更新会补建缺失的巡检规则、定时触发器和按需修复规则，保留手动暂停的规则。需要停用时在安装或更新命令中加 `--no-project-rsi`。已明确停用的项目在后续更新时保持停用，显式加 `--project-rsi` 可重新启用。

```powershell
python .agents/skills/multica-team-workflow/scripts/wizard.py --non-interactive --repo-dir "<仓库目录>" --state-dir "<缓存目录>" --reuse --force
```

也可单独管理当前项目的 RSI，无需独立的工作区或分支。

```powershell
python .agents/skills/multica-team-workflow/scripts/project_rsi_setup.py preview --state-dir "<缓存目录>"
python .agents/skills/multica-team-workflow/scripts/project_rsi_setup.py enable --state-dir "<缓存目录>"
python .agents/skills/multica-team-workflow/scripts/project_rsi_setup.py enable --state-dir "<缓存目录>" --apply
python .agents/skills/multica-team-workflow/scripts/project_rsi_setup.py status --state-dir "<缓存目录>"
```

手动触发巡检规则只读。管理员可先运行 `run --state-dir "<缓存目录>"` 预览，再加 `--apply` 立即处理一次。定时扫描优先检查人工单和超过 30 分钟的单，每轮最多详查 20 张，轮换覆盖。结构化扫描和复杂根因分析分开计量。最新报告在 `project-rsi-history.json`，逐案例的诊断、修复和效果跟踪在 `project-rsi-cases.json`。

`guest-action-save` 使用同 SHA 的固定隔离后端执行器，核验 8 项原有存档事务测试和 3 项 Greystone 专项测试。该路径不要求 V3 公开试玩入口或英文开场页面；这些由独立页面路径验收。旧版节点因通用页面条件转人工时，RSI 核验新执行器与完整测试证据后恢复原 QA 队列，显式权限和业务决策保护仍保留。复验仍等待或转人工记为 `reblocked`，不计为已推进。

**跨仓库回归。** 工作窗口内，RSI 每轮最多核对一张待分析、转人工、阻塞或已有 RSI 案例的未结工单。它以完整工单号匹配业务目标分支和 `team-workflow/main` 各最近 512 个提交的标题，逐库最多检查 4 个关联提交。仅计算已进入远端分支历史且仍有文件差异的提交。未合并分支、标题没写工单号或超出历史范围的修复可能查不到。这个检查独立于模型的重复分析冷却期。

在 DokiWorlds 的 `dev` 分支上，RSI 根据改动路径选择已登记的前端单测和 MTW 游客登录隔离测试。它在临时目录中使用指定提交的源码，核对 QA 节点使用的脚本与已安装版本、MTW 主线是否一致。测试期间若分支、工单或运行版本变化，结果不能作为通过证据。相同版本和工单状态可复用已验证结果。未登记本地测试的项目仅核对目标提交的已配置 CI 检查，不执行工单提供的命令。

运行 `project_rsi_setup.py status --state-dir "<缓存目录>"` 查看 `regressions` 中最近 20 条记录。每条记录包含工单号、两个仓库的版本和关联提交。双侧测试通过记为 `passed`，仅一侧测试通过记为 `partial`。未找到双侧提交为 `no_match`，没有适用的本地测试为 `uncovered`。测试失败、证据过期或无法核实分别显示 `failed`、`stale` 或 `unavailable`。结果仅覆盖列出的测试，不能证明真实第三方登录、凭据轮换或历史日志清理完成。回归检查不会自动关闭工单或撤销人工保护。

### 测试单验收失败后自动退回

当 `mtw:type:testcase` 在一阶段 Verify 进入 RSI 队列或已转人工，且根因定位到本次改动的测试时，RSI 可提交 `testcase_rework`。报告须附验收运行中的失败原文、候选文件路径、行号和该行代码。固定程序核对已消费的票据、同一审查候选、原工作树、实际 Git 变更和测试白名单。此动作无需开启 `project_repairs`，RSI 不改目标仓库。

程序先记录退回意图，再将原单改回 Todo、清空负责人，按正常验收退回计一次失败。核实移除 `mtw:verify:stage-1` 后，最后清除 `mtw_rsi_pending` 或原有的 `mtw:need-human` 标签。Dispatch 给 Testcasebot 签发新票，修复后重新审查和验收。`testcase_requeued` 表示已回到队列，是否通过看原单的后续运行。

同一候选树只退回一次。已有人工操作、依赖、活动运行、PR 或交付记录，失败次数达上限，证据不足或回读不一致时，保留人工确认。已有 `needs_human` 诊断的旧单需由管理员指定原单复查，仍不能覆盖人工决定。产品缺陷交 Issuebot 另立工单。

分析节点忙时，管理员可用 `python scripts/project_rsi_setup.py run --state-dir "<缓存目录>" --apply --issue <工单号> --objective-file "<UTF-8 目标文件>" --queue` 登记一次指定复查。它沿用四小时有效期，等待巡检空闲，不打断当前分析，也不覆盖尚未执行的指定任务。返回 `queued` 表示已登记。

### Playwright 依赖

使用本技能安装或更新带浏览器验证的执行节点时，先检查每台执行机器上的 Node.js、npm、项目锁定版本的 Playwright npm 包，以及该版本所需的 Chromium。首次使用、换机或依赖版本更新后都要复查；缺失时在继续浏览器验证前明确提示安装位置、缺失项和安装命令。纯 CLI 项目无需安装浏览器依赖。提示示例：

> 当前执行机器缺少 Playwright 的 Chromium，请使用运行该节点的系统账号，在本次验证的依赖目录执行 `npx --no-install playwright install chromium`，完成后重试浏览器启动检查。

npm 包和浏览器二进制分别安装；仅有 `node_modules` 不表示 Chromium 已就绪。每台机器、每个运行节点的系统账号分别核对，不能用管理员电脑上的安装代替 smudge 等远端节点。若设置了 `PLAYWRIGHT_BROWSERS_PATH`，安装与节点运行时须使用同一位置。

普通项目先在本任务独立 worktree 的实际前端包目录按项目锁文件准备依赖；使用 npm 且有 `package-lock.json` 的项目运行 `npm ci`，其他包管理器遵循项目的锁定安装方式。项目未声明 Playwright 时，先按项目依赖管理流程补齐并审查版本，不用全局安装或临时下载最新版替代锁定版本。

DokiWorlds 由受管服务准备对应 SHA 的快照和 npm 依赖，从服务返回的 `frontend_package` 定位依赖目录。在该文件所在目录执行下列检查和浏览器安装；不要求在只读业务主检出安装 npm 包，也不改快照的包清单或锁文件。快照缺包时先修复受管依赖准备，再重试。

```sh
node -e "console.log(require.resolve('playwright'))"
npx --no-install playwright install chromium
node -e "const {chromium}=require('playwright'); (async()=>{const browser=await chromium.launch({headless:true}); await browser.close(); console.log('Playwright Chromium ready')})().catch(()=>{console.error('Playwright Chromium unavailable; check installation and system dependencies'); process.exitCode=1})"
```

安装命令使用该目录已安装的 CLI；包缺失时先处理包依赖。Linux 若缺共享库，在具备系统安装权限时改用 `npx --no-install playwright install --with-deps chromium`；无权限时将该命令交给机器维护者。安装选项见 [Playwright 官方浏览器文档](https://playwright.dev/docs/browsers)。浏览器能实际启动并关闭才算检查通过；下载失败或缺库属于环境阻塞，记录后进入原有技术修复流程。

### 固定隔离测试与原单恢复

本地浏览器入口从当前 SHA 的受管源码快照加载 Playwright。冷启动和复用服务均返回 `frontend_package`，只读业务仓库无需安装浏览器依赖。遇到缺包时应核对本次服务快照及其锁定依赖，避免从其他 SHA 或全局包临时拼接依赖。

带前端的本地隔离测试借用同 SHA 受管服务的依赖，测试期间保留租约并在结束或失败后释放。容量、房间和历史审核三套纯后端矩阵在临时目录提取同 SHA，用 `uv sync --frozen --python 3.12` 准备私有解释器，避免等待前端服务；准备最多240秒，无非锁定重试或仓库环境回退。测试仍禁网、禁子进程，只用临时 SQLite。只读业务仓库无需预装 `.venv`。`v3-room-identity` 执行两项真实 HTTP 回归，覆盖起点、新增房间与无引用中间房间删除后的稳定 ID、导出及后续编辑；报告须区分合成删除夹具与真实私稿操作。

结束时版本漂移或核验失败仍禁止验收，不生成 `result.json`。本轮诊断保存在独立的 `failure.json`，显式标记 `passed=false` 和 `eligible_for_acceptance=false`，便于调查原 SHA 的失败原因；它不替代新版本复验。

后端守卫清空宿主时区搜索路径和缓存，统一从环境中的 `tzdata` 包读取时区，避免 macOS 收集用例时访问沙箱外的系统时区文件。私有环境按业务锁文件安装该依赖，文件权限边界保持原样；失败诊断只补充 `guard_sources` 分类，不输出外部路径或原始异常内容。

多媒体导入预检可使用本地 Creator 专用会话的 `qa.validateImport(manifest, assets)`，每个合成素材为 `{name, mimeType, buffer: Buffer}`。该入口只向固定的 `/api/creator/imports/validate` 提交有大小上限的 multipart 文件，保留认证、版本与账号租约核对，返回 HTTP 状态和 `assetsStatus`。它不开放其他写请求，也不向调用方返回认证信息。

`d20-formula-check` 可用 `openQA(repo, runId, sha, {fixture: 'd20-formula'})`，再调用 `qa.fixture.d20Formula('pass'|'fail')`，打开返回的本地 `path`。夹具由产品编译器生成独立剧本，以属性 6、技能 1、修正 -1、DC 15 和普通确定性种子准备成功、失败样本，真实结算及幂等重放保持产品行为。验收仍须实点工具并检查窄屏骰子、公式条、标签和失败后的重试行为；合成剧本不能作为真实官方作品的覆盖证明。只向声明新能力的 QA 节点派发此路径。

`capacity-migration` 为容量和头像的迁移兼容检查提供四项隔离矩阵，覆盖完整架构的三次查询、缺少订阅表、缺少礼包表、两表均缺失及事务恢复。`historical-reviewed-release` 提供八组历史存档 HTTP 恢复和两组审核动作/奖励精确投影检查。两套入口均要求完整实测 SHA，在禁网、禁子进程和临时 SQLite 中运行，并与同 SHA 页面健康检查结合。报告须明确合成审核绑定与真实官方账号、远端素材展示的边界。

`editor-account-switch` 可通过 `openQA(repo, runId, sha, {fixture: "editor-account-switch"})` 使用同 SHA 的本机回环夹具。先在 `/home` 的角色管理页打开编辑器并延迟按需模块，再调用 `qa.fixture.switchAccount()`，最后放行模块并核对旧弹层关闭、第二账号默认化身未变与零化身写请求。该 helper 只创建两个临时 SQLite 合成账号，通过第二标签页触发产品原生 storage 身份变更；不返回会话凭据，也不授权普通 QA 登录、退出或化身写入。报告须注明合成账号与本地环境边界，不能据此宣称验证真实第三方登录。

DOKI-321 的活动一阶段 Verify 可使用 `openQA(repo, runId, sha, {locale: 'zh-TW', originalSaveIssue: '01a2bbdd-69fb-7701-a431-fc5adbc60525'})`，再调用 `qa.inspectOriginalSave()`。入口绑定原审查树、受管本机部署和 QA 位 2，只读核对《退票單上的妹妹》存档 2 的摘要与备份起点标记；仅返回摘要哈希及布尔证据，不输出完整存档。原存档变化或身份不符时停止。此入口不恢复备份、不写进度，也不替代候选浏览器验收。结束后须关闭 `qa.browser` 释放租约。

需要补齐网页 QA 前提时，可用 `openQA(repo, runId, sha, {fixture: "handover-with-cards"})` 或 `fixture: "deck-preview-cache-freshness"`。该入口使用同 SHA 的无凭据源码快照、临时 SQLite 和合成私有草稿，只监听本机回环地址。`qa.fixture.handover(case)` 提供当前节点、错节点、错状态、退出和失败五组起点；每次切换只重置本合成用户的矩阵存档，不增加真实账号权益。所有剧本经过实际 V3 编译器校验，业务行动仍走真实 HTTP 路由。

缓存夹具有两个独立后端进程，共享 SQLite 和文件对象存储，各自保留独立 SWR 缓存。`qa.fixtureApi(path, options, "A"|"B")` 可定向请求；页面的本草稿保存定向到 B，读取经过 A。用 `doki_fixture_verify.mjs` 核对部署、SWR 正对照、跨进程即时读写、DSH 同步和页面入口。证据保存在仓库外，服务闲置四小时后退出。夹具准备通过只代表原 QA 可开始，不替代原单的网页验收，也不证明真实第三方服务。

Doki dev 的 `chapter-travel-scope`、`legacy-sqlite-migration`、`guest-action-save` 和 `loopback-asset-origin` 使用固定隔离执行器。
派单要求节点声明 `MTW_NATIVE_QA_FIXED_PATHS 2`，旧节点会记录能力缺口，不转交普通网页 QA。
前两条路径分别核验章节 7 例和迁移 8 例，不附加页面验收。CLI 路径使用同 SHA 的真实 Next.js/FastAPI、
临时 SQLite 合成账号及私有草稿、内存素材存储；拉取后核对素材摘要与令牌撤销，不需要真实账号授权。
RSI 有匹配的活动修复时，Dispatch 最多等待 20 分钟，再按原有重试预算处理；不会凭修复预约解除权限保护。

这些路径补齐执行器后，未转人工的旧票可以提前结束夹具退避。已经转人工的旧票由 RSI 每轮最多复验一张。它会核实 QA 运行记录、原始票据、本套旧版本确实缺少入口，以及 QA、Dispatch、RSI 当前使用同一版本。仅处理受管 Doki dev 会话中尚未运行固定用例的 `wait_fixture`，或旧 QA 票据标记为 `access` 且可完全由上述本地隔离测试替代的情况。不会授予真实账号、设备或远端权限。

复验期间目标提交、票据和人工决定必须保持不变。通过后 RSI 将原单恢复到 Todo、清空负责人，回读确认后最后移除人工标签。原始处理记录保留，Dispatch 签发新票，QA 重新验收。显式人工决定、额外权限要求、已有交付、在途任务、测试不完整或版本不符都会阻止恢复。固定用例执行未通过时保留人工状态，至少 30 分钟后再检查。用 `project_rsi_setup.py status --state-dir "<缓存目录>"` 的 `fixed_qa` 核对版本、用例、测试数量和重排状态。

### 已知技术阻塞的自动补验

DokiWorlds 本机 dev 每轮最多选一张符合条件的工单，独立于模型分析冷却期。按原票据、最新已完成 Run 的结果、功能路径和当前节点版本识别已知缺口。依赖、人工决定、人工接手、交付、节点暂停、版本漂移或不确定的回读均保留保护。先记录恢复意图，再回读负责人、状态，最后移除人工标签。查看 `fixed_qa` 的 `case`、`tests`、`status`。同一技术原因只重排一次。旧版候选页未渲染原稿、已匹配原稿但等不到旧版试玩链接、素材复验通过但返回编辑器超时，分别对应独立页面加载、作品卡按钮和工具栏返回。素材通过但工具栏仍超时的旧票可在新版入口先关闭可见的开场对话，按原稿链接返回。若已确认的导航复验中双布局素材通过、返回编辑器仍失败，升级后可补验一次。控制器将单次点击、导航提交和编辑器就绪分开计时，并核对原稿 URL 和工作台的故事按钮。已完成的 Verify 任务遇到账号切换时，只有同一节点的新旧本地运行环境均经服务确认属于同一工作区、管理员和守护进程，且新环境在线并与签名绑定相符，才可凭原记录申请新票。不会复用旧会话。仅允许同一候选树按顺序使用新版本各复验一次，原稿或候选身份不明时不执行试玩。专项失败时至少隔 30 分钟复查。专项已通过但交接时版本或调度条件变化，至少隔 5 分钟可重跑专项。未复验的技术单优先，避免慢任务反复占用名额。其他工单引起的基础设施退避允许恢复排队，Dispatch 仍在节点冷却结束后才派发。原票退避、暂停和额度保护照常生效。

- 无连续卡交付先构建独立页面，复核两组后端投影、浏览器断言和截图。满档与首页可接任务分别使用 `doki_save_probe.mjs` 的 `full-slots` 和 `offered-quests`。仅在临时 SQLite 为新合成用户准备英繁两份存档，核对真实页面和 HTTP。满档只用原有最旧档清理保护。首页实玩进度和返回刷新仍由 QA 验收。
- 规则复核由 QA 调用 `qa.skipPrologue()` 后核对三组语言。英文短篇中断仅允许新 QA 票据锁定原专用槽位，按原 Run 时段只读核实建稿、计费和任务。无稿、无消费记录、无在途任务且免费权益可用才能做新一轮免费确认。有原稿按原稿接续，结果不明确则暂停。不得重放原请求。
- 已审查的草稿素材候选仅返回 `mtw:verify:stage-1`，保持 In Review。原 Verify 通过预检和隔离栈 Doctor 后，用 `openCandidateQA(issue, run, stateDir)` 校验登记工作树、候选树、原槽位及草稿指纹。独立浏览器上下文直接加载候选前端，登录凭据仅保存在原受管 QA 上下文。只转发限定的同源业务请求。不能据此跳过正式验收或取得交付授权。候选环境禁止上传试玩日志，由本地只读代理明确返回 403 并用 `journalDenied` 单独计数，不转发写入或报告保存成功。只有原票的浏览器记录证实同一候选在双布局下素材正常且桌面服务暂停弹窗阻止返回，升级后才允许再补验一次。
- 计时从触发分析前持久化的 `trigger_at` 起算。未确认启动或启动校验超时的记录不占修复轮数，15 分钟内不重派，同状态一天最多三次启动失败。部署跟踪以首次恢复时间为准，后续节点部署不覆盖已发生的原单复验。

无人干预试验可在启动前运行 `project_rsi_setup.py run --state-dir "<缓存目录>" --apply --unattended-validation`，单独资助普通筛选选出的一个案例及有限修订。该入口不能指定工单或补充目标，不增加处理权限，也不能清除人工决策保护；额度一小时失效且不可重复扩展。诊断完成或请求人工不算闭环，必须核对原单由原流水线完成。

项目 RSI 的自动分析和修订不设每日总量上限，同时仅运行 1 个案例。报告按滚动 24 小时统计，`daily` 为自动用量，`operator_daily` 为管理员验证用量，`total_daily` 为合计，`daily_limit` 为 `null`。修订沿用原案例的计量类别。

单次指令预算为 12 分钟、24 次工具调用，后端在 20 分钟后拒绝提交。相同状态通常在 24 小时内不重复分析，纯等待案例按报告中的复查时间重查，至少相隔 1 小时。工单状态变化后通常至少相隔 1 小时。已恢复的工单复验后再次转人工可立即分析新失败，每张工单滚动 24 小时最多启动 3 轮自动修复。模型先读取相关描述、4 条近期评论、5 次运行和用量，再按需定向查看源码。案例报告保存在本项目缓存的 `project-rsi-cases/`；工作流代码修复可在该案例下创建 `team-workflow` Git worktree。

分析 Run 成功结束后，巡检程序才会处理报告。失败运行的报告单独记录，其他案例继续推进。补丁须同时修改允许的运行代码或模板，并新增回归测试。巡检程序独立执行契约测试，拒绝改写既有测试、鉴权、发布器或 RSI 自身。启用按案例 worktree 模式后，固定控制器只提交已独立验证的修改和回归测试，核对 main 未推进及主检出干净，再本地快进合入 team-workflow/main，等待节点空闲部署。每次部署都核对完整运行版本，候选内容变更时停止部署。节点更新沿用已有的身份、设置和 Git 授权检查。模型不能提交、推送或合并。控制器本地合入须开启 `--repair-worktrees`。另行授权 `--repair-push` 后，节点部署还须等待远端 CI 通过。

原单和模型分析分别记状态。诊断完成、修复验证、本地发布、节点部署和原单后续推进都有记录。只有修复后出现新执行，才记为原单已推进；完成与否仍核对原流程。需要业务、安全或权限决策时，RSI 在原单给出具体负责人和恢复条件。项目仅暂停派单时可以继续诊断，工作窗口关闭、收尾、维护或额度不足时不启动新的模型分析。所有暂停状态都禁止自动解阻和节点发布。

普通 Dev、QA、Featurebot 和 Testcasebot 技术类人工阻塞，允许在本案例补丁通过独立验证、原执行节点和调度器完成部署后自动重排。恢复前核验原状态指纹、票据、Run、来源、归属、依赖和实际部署版本；已有人工决策记录、审查/合并阶段、PR、交付及候选变更保持人工确认。持久化恢复意图，失败后只续做剩余步骤，合并唤醒调度器；原单完成仍以原流水线结果为准。另有两类无需代码修复的技术恢复：启动前因网络或环境准备失败耗尽重试的工单，需要同一执行节点后续成功的证据。因运行环境保护耗尽重试的 QA 单，需要巡检在同一次交接期间观察到 QA 运行版本更新。原 Run 必须结束，票据、归属、依赖和交接阶段必须复核通过。保留权限定夺、凭据处置、验收争议和已经交付的工单供负责人处理。

安全隔离发布诊断使用固定入口 `isolated_qa.py --case publish-diagnostics --expected-sha <完整部署SHA>`，仅匹配 `creator-auto-publish-playability-gate / creator-publish-diagnostics`。它排除凭据文件，在临时副本和SQLite中运行真实后端15项拒绝矩阵，禁止业务联网、子进程及目录外写入；Windows asyncio仅保留自身唤醒socketpair。每项记录409、三语错误码和草稿指针未变，缺项、跳过、版本漂移都不能通过。此能力不放开普通浏览器发布守卫，不证明真实线上发布成功。

本地缺少目录或索引时，RSI 可以提交受管、一次性、同 SHA 的合成夹具补丁，由真实后端读取；不得覆盖真实发布目录、加载生产内容或伪造 HTTP 响应。结论仅覆盖合成夹具协议。管理员明确指定的有效重查可解决模型此前提出的环境准备请求，但不能覆盖原单显式人工操作标记、权限、凭据或交付保护。

多个结果等待交接时，RSI 最多合并为一次唤醒。已在派单或距正常调度不超过 90 秒时跳过。节点满载且各任务已运行至少 10 分钟时，比较最近 3 次与此前 5 至 10 次有计量的完成记录。仅当两项中位数都至少翻倍，且耗时达到 15 分钟、输入和输出合计达到 6 万 Token 时，才将新接单上限临时降低一档，15 分钟后失效。不会终止在途执行或覆盖管理员已有的限额。

RSI 再观察该节点随后完成的 3 次运行，记录耗时和 Token 用量。7 天记录期内，只有耗时下降且 Token 不增加时才允许再次试调，同一节点两次试调至少相隔 24 小时。对比结果受工单难度影响，不能单独证明提速来自并发变化。

### 重复根因与防复发建议

RSI 新报告增加 `learning`，记录稳定根因名、失败机制、防复发方案和验证方法。优先通过代码结构消除错误路径，其次补 schema、静态检查或回归测试；确需判断时才补文字指导。无法确认根因时使用 `unconfirmed`，不计入重复统计。旧报告无需迁移，继续兼容。

固定程序仅从本项目已受理的案例报告生成摘要，不额外调用模型。统计最近 30 天内最新的最多 200 份有效根因记录，同一工单同一状态快照的返修或重复分析只计一次。巡检的 `reasoning.recurring_roots` 最多展示 5 类重复根因及防复发建议，并区分已验证的工作流修复与已观察到的原单推进。达到采样上限会标记截断，计数仅代表该样本。

修复节点的 `context.root_cause_history` 最多展示 3 类相同触发原因、角色和阶段的历史线索，每类最多 3 个脱敏案例，排除当前工单的同一状态快照。分组依据是模型提出的根因名，不能据此认定本次同源或问题已解决。建议仍须按既有权限提交补丁并独立验证，不自动写入全局提示词、不解除保护或降低验收标准。

更新脚本或节点绑定后重新预览并启用。停用时把 `enable` 换成 `disable`，预览后加 `--apply`，撤销本地授权并暂停扫描及分析规则。在途分析仍需完成或记录中断，暂停不会伪造完成记录。

停用后保留案例和绑定，便于复查或再次启用。卸载管理员套件时，清理程序会核实 RSI 资源归属和运行状态，删除两条规则、归档两个节点并停用巡检专用运行配置。修复节点复用的 Generalbot 运行配置保留。需要留存的案例和报告请在卸载前备份。

---

## 五、有哪些自动化，多久跑一次

时间都按北京时间。

| 自动化名称 | 什么时候跑 | 干什么 |
| --- | --- | --- |
| `mtw:Dispatchbot统一派发工单` | 每 5 分钟 | 第二步「干活」：派单、推进状态、重试、通知，每小时 05、25、45 分起顺带检查目标分支 CI |
| `mtw:Explorebot探索与提单` | 每小时 07 分、37 分 | 第一步「找活」：零 Token 体检，再安排探索测试 |
| `mtw:Watchdog 健康巡检` | 每 5 分钟 | 盯所有自动化的健康状况，按工作窗口自动恢复（零 Token） |
| `mtw:RSI 工单恢复与效率优化` | 每小时第 2 分钟起每 5 分钟 | 检查人工交接和慢任务，记录恢复与调度调整结果 |
| `mtw:RSI 根因分析与修复` | 巡检按需触发 | 分析单个案例并提交修复方案和回归测试，供巡检程序独立验证 |
| `mtw:General项目巡检` | 每 4 小时 | 工单风险巡检（零 Token，需启用 Generalbot） |
| `mtw:General项目日报` | 每天 10:00 | 按功能点总结昨天线上项目给用户带来的变化 |
| `mtw:General项目周报` | 每周一 10:10 | 总结上周的产品进展、质量和没做完的事 |
| `mtw:General质量审计` | 每天 09:15 | 核对 QA 证据、测试清单和相似缺陷 |
| `mtw:General提交监听` | GitHub 有新 push 时 | 列出关联工单、可能被解除的依赖和并行修改风险（仅 GitHub 仓库） |
| `mtw:General发版追踪` | GitHub 工作流跑完时 | 核对 PR、检查、合并版本、部署版本和复验回执（仅 GitHub 仓库） |

以 `mtw:General` 开头的都属于可选的 Generalbot，安装时加 `--generalbot` 才会有。

---

## 六、哪些事会自动发生（你不用管的部分）

### 失败了会怎样

- **临时故障**（网络抖动、节点忙）：先自己重试，或者换一个空闲节点接手。出过问题的节点会冷却一段时间再派活。
- **代码没写对**：退回 Todo 重做，记一次失败。累计 3 次就转人工。
- **额度用完**：保留已经做完的有效结果，等额度恢复，或者换有额度的节点继续，不会重复执行已经消费过的工作票。
- **跑得太久**：一个 Run 超过 4 小时没动静，会发提醒。

### 不会出现的乱子

- **不会重复建单**：所有新单都经过 Issuebot 查重，连已关闭的单也会查。
- **不会同时合并两张单**：同一时间只有一张单能占用合并位。
- **不会重放结果不明的写入**：例如合并请求发出去但没收到回复，系统会先去核实实际结果，宁可停下来等人，也不会盲目再发一次。
- **不会越权**：提交、推送、合并都要管理员事先授权，而且分得很细，例如普通工单和优化单分开授权，目标分支 CI 修复也单独授权。

### 目标分支 CI 挂了

Dispatchbot 定期检查目标分支最新提交的 CI。如果确认是代码问题，就自动建一张 `mtw:[ci]` 单，进入 Devbot 的队列修复。同一个失败只建一次单。部署、机器之类的非代码故障不会建单。

### 测试环境没更新

QAbot 测试前会核对测试站的实际版本。如果站点还没部署到目标分支的最新提交，它会先等部署，不会拿旧版本的测试结果当作新版本的结论。同一版本等太久，会转人工。

### DokiWorlds dev 的遭遇和分支回顾

- `encounter` 路径先核实中文基准稿。缺少遭遇时，运行 `python "$scripts/isolated_qa.py" --repo-dir $repo --case encounter --expected-sha $sha`。临时副本为内置质证预览接入前两回合的精简 HUD，桌面和触屏分别验证三张提案的详情切换、选卡及换轮。另以隔离 HTTP 测试验证三轮结算、读档和超时恢复。报告分列预览与后端证据，不将两者描述成同一次真实试玩。
- `route-recap` 路径用同一独占账号分别调用 `await qa.routeRecap('en')` 和 `await qa.routeRecap('zh')`。英文用《QA · The Rescue Window》，繁中用《QA · 奪回我的週末》。助手核实私有稿版本、首章主线分支、第二章联系人位置及独立空档。切换界面语言后，用 `await qa.page.goto(new URL(entry.path, qa.origin).href)` 打开返回的试玩入口。推进后按 `nextRoom` 找到对应 NPC，从对话内身份按钮打开人物档案。记录所选分支、章节回顾、NPC 档案与重载结果。此路径不清理公共存档。

### DokiWorlds dev 的免费短篇测试

常规 QA 票据中，只有明确要求 `free_story` 的创作路径可用 `openQA` 的 `freeStoryIssue` 选项。助手会核实本地部署、当前票据、实际运行和锁定的专用账号。上一份作品确认使用了首篇优惠、所有预留已结清且金额均为 0 时，才允许通过后端的 `first_story` 单项重置恢复资格。不会更换账号、重置其他权益或替用户付费。权益被占用时保留暂缓流程，身份或计费异常转人工。提交前仍需界面确认实扣为 0。

重置前会独立核对 `origin/dev` 和本地部署的 SHA，并通过账号锁确认当前 Run 持有该槽位。自动上架时，`qa.storyEvidence()` 只接受本次浏览器会话已提交的生成请求，按请求幂等键匹配作品，核对已发布版本和内容哈希。生成流断开后只读跟踪原作品。跨会话复验已上架作品时用 `publishedStory` 指定原槽位和作品摘要。

缺少绑定证据时，用同一部署版本的 `isolated_qa.py --case time-binding --expected-sha <SHA> --repo-dir <仓库>` 补验执行器。报告分列真实上架结果和隔离用例。若作品应含时间交互却未生成，交 Issuebot 查重跟进，不能用隔离测试替代该作品的验收。

### 合并之后

快进合并的工单直接完成。合并产生新提交时，会在合并后的代码上再验一遍。最后自动尽力清理这张工单的工作目录、本地分支和远端交付分支。

---

### DokiWorlds 私有临时稿重连

生成提交后，记录工单对应的 `qa.slot` 和 `packId`。断线或跨轮复验时，用当前 Run 和已核实的 dev SHA 接续原稿。

```js
const qa = await openQA(repo, runId, sha, { reconnect: { slot, packId } })
try {
  const current = await qa.generationStatus()
  console.log(qa.slot, current.packId, current.status, current.checkpointStep)
} finally {
  await qa.browser.close()
}
```

重连只等待指定槽位，超时按 `wait_account` 暂缓。助手核对专用账号、首作权益绑定和原稿 ID，禁止重新生成及修改创作内容。若原稿归属不符，保留现场并交人工核对。

## 七、工作时间窗口：分时探索与处理工单

如果只想减少自动探索单，保留原工作时间和调度频率，可用 `python "$scripts/work_window.py" --state-dir $state --explore-percent 60` 预览，追加 `--apply` 生效。此设置作用于当前项目的统一提单流程。预览显示 `upgrade_required: true` 时，先用安装向导的 `--reuse --refresh-nodes explore` 更新 Explorebot。

百分比取 0 到 100 的整数，缺省 100。Explorebot 根据可用 QA 空位、积压和去重结果选出当轮可建的探索单，按比例计算数量并四舍五入，优先保留排序靠前的候选。每轮独立计算，小数不带到下一轮。设置为 60 时，当轮有 1 至 6 个候选，分别安排 1、1、2、2、3、4 张。设为 100 恢复原量。功能清单和测试用例探针、手工提单、发现问题后的提单及已有任务不受影响。

新安装、首次补齐排班以及 `--schedule default` **缺省为工作日 09:00–18:00（北京时间）允许探索，其余时间只处理已有工单和 Issuebot 手工提单**。默认排班全天覆盖，夜间和周末继续处理工单，没有待办时不会自动找新活。已有自定义排班在更新时保留。

- **工作日 09:00–18:00**：`explore` 模式，允许自动探索、提单并处理工单。
- **工作日 00:00–09:00、18:00–24:00，以及周末全天**：`existing-only` 模式，停止自动探索和探针补单，继续处理已有工单和 Issuebot 手工提单，不因下班冻结清单或暂停处理。
- **自定义排班有空档时**：只有离开所有工作窗口才冻结截止前的受管工单并收尾，完成后自动暂停；Watchdog 在下个工作窗口恢复。受阻或需人工处理的工单保留原状，在收尾报告中列出暂缓原因。日报和周报照常发。
- **QA 收尾**：已有任务继续验证原路径并提交本轮结果。自定义排班外，已确认免费权益不足（`wait_benefit`）的待办单列为暂缓，保留原重试时间，下个工作窗口到期后再派发。

工作窗口状态卡片默认关闭。已开启 `work_window` 的群会在进入收尾和收尾完成时收到运行时长、处理数量、未完成原因和下次恢复时间。

临时调整（都是先预览，确认后加 `--apply`）：

```powershell
$scripts = ".agents/skills/multica-team-workflow/scripts"
$state = ".multica/cache/<仓库代号>"

# 看现在的工作窗口和排班
python "$scripts/work_window.py" --state-dir $state
# 恢复缺省：工作日 09:00–18:00 探索，其余时间仅处理工单
python "$scripts/work_window.py" --state-dir $state --schedule default
# 自定义为只有工作日 09:00–17:00 的单窗口（窗口外收尾暂停）
python "$scripts/work_window.py" --state-dir $state --schedule 09:00-17:00 --days mon-fri
# 改缺省模式：未显式设置模式的窗口只处理已有及 Issuebot 手工工单
python "$scripts/work_window.py" --state-dir $state --mode existing-only
# 将缺省模式改回自动探索
python "$scripts/work_window.py" --state-dir $state --mode explore
# 今天加班 2 小时（从暂停状态恢复要加 --resume）
python "$scripts/work_window.py" --state-dir $state --run-for 2h --resume
# 现在就收尾：不再找新活，做完手上的就停
python "$scripts/work_window.py" --state-dir $state --drain
```

缺省多窗口排班展开如下，可据此分别调整各时段：

```powershell
python "$scripts/work_window.py" --state-dir $state `
  --schedule "mon-fri@09:00-18:00=explore" `
  --schedule "mon-fri@00:00-09:00=existing-only" `
  --schedule "mon-fri@18:00-24:00=existing-only" `
  --schedule "sat,sun@00:00-24:00=existing-only"
```

格式为 `[DAYS@]HH:MM-HH:MM[=MODE]`，重复 `--schedule` **整组替换**排班。每个窗口的星期可不同；省略星期时使用 `--days`，缺省为工作日（旧单窗口更新时沿用旧星期）。同一天的窗口不得重叠，边界按开始包含、结束不包含处理；跨午夜请拆成 `00:00` 到早晨与傍晚到 `24:00` 两段。整组共用 `--timezone`，未指定时沿用已有时区。安装向导的 `--work-window` 支持相同的重复参数和格式。

`explore` 允许自动探索和探针补单；`existing-only` 关闭自动探索规划、功能清单/测试缺口等探针补单，不冻结工单清单。窗口内由 Issuebot 手工新建或签收的工单仍可入队，已有 QA、开发、审查和验收任务继续推进；处理原单所需的缺陷跟进和 CI 修复沿用原规则。没有待办时不再自动找新活，已有自动化按原排期检查队列。窗口显式的 `=MODE` 优先于 `--mode` 缺省设置；省略 `=MODE` 的窗口以及 `--run-for`、`--pause-at` 临时窗口使用持久保存的缺省模式。

相邻窗口会连续切换策略，不因探索模式改变而暂停，也不会在窗口切换时扩大已有显式 `--drain` 的固定批次。只有离开所有配置窗口才冻结截止前的受管工单、收尾后暂停；窗口外的手工工单等待下次窗口。Watchdog 可在同一天的下一个窗口恢复，安装更新、`--resume` 和清除临时窗口会保留整组排班及缺省模式。上述全天覆盖示例不会因下班暂停处理，只会停止自动探索。

单独用 `--mode existing-only` 仍要求已启用循环排班或未到期的限时窗口。原 `--drain` 只收尾固定批次，不能替代分时配置。线上应用多窗口排班前需更新管理员套件和执行节点；预览会列出不支持的提单节点。所有命令默认只读预览，确认后追加 `--apply`；当前已暂停时可同时使用 `--resume`。

`--run-for` 或 `--pause-at` 到期后，即使临时窗口的收尾尚未完成，下一段排班开始后的首次调度也会恢复该时段的工作模式。待发送通知和工单的人工处理标记会保留。显式执行的 `--drain` 仍按原批次收尾。

`--pause-now` 会立刻暂停所有自动化，正在跑的任务不会被杀掉。用它暂停后，后续窗口**不会**自动恢复，需要手动 `--resume`。

---

## 八、什么时候需要人出手

工单转人工时自动设为 Blocked，并保留 `mtw:need-human` 标签、原阶段和交接证据，自动派发已暂停。人工认领不解除阻塞。需要账号、权限、业务决定或核实合并结果时，请对照原单证据处理。

带 `mtw:route:creator` 的工单转人工时，指派给原始提单人：优先使用 `mtw_manual_intake` 冻结的用户；外部签收单按原创建用户、`requester_id` 或创建 BOT 的所属用户解析，BOT 缺少 `owner_id` 时取其 Runtime 所属用户。无法确认归属时保留暂停和交接记录，等待核对，不改派给技术负责人。已暂停且仍指派给技术负责人的旧单，在无活动 Run、无依赖阻塞且交接完成后由巡检补正；已由其他人接管的工单不自动改派。未带此标签的工单仍转给技术负责人。原始提单人可在原单记录处理结果，由管理员执行受控解阻；原候选树复验仍需管理员或技术负责人确认。

- 测试单发现产品缺陷并交 Issuebot 建单后，完整回执中每个草案都必须能对应到本项目、本套工作流的缺陷单。原单保留在 Todo，等关联缺陷全部完成再交 Testcasebot 复测。取消、丢失、跨项目或仍有阻塞的缺陷不算完成。测试脚本自身的缺陷由一阶段验收按正常返工规则退回，保留失败断言和审查流程。
- 交付重试耗尽时，如果已有确定的交付提交，调度器只读核对远端分支、验收树、父提交和 PR。证据一致时，同一提交最多追加一次交付复查，由 Verifybot 按原权限复用提交并先查重。读取失败或结果矛盾时不盲目重放写入。
- 旧的技术交接可由正式调度自动识别。每轮最多恢复一张，先核对项目、票据、最后一次运行和处理记录，再清空负责人，最后移除人工标签。旧测试单仅使用原 Issuebot 运行的完整提单回执。自动恢复不发评论，也不代表已验收或合并。

功能清单已推送、建 PR 中断且基线变更时，RSI 会核对原交付票据、已验收文件树、父提交、原分支和关联 PR。只有原分支仍指向原提交、没有关联 PR、替代分支未占用且各节点运行版本一致时，才会交回原清单节点重做。新交付分支由工单 UUID 和原提交前 12 位确定。Verifybot 推送前再次确认原分支，保留旧分支，不会覆盖它。读取失败、人工接手、PR 已出现或证据不一致时继续保护。

**只有明确需要人做决定或执行操作时才发飞书。** 卡片标题写明需要做什么，正文附工单、相关 Run 或 PR 和处理方法。其他暂停原因可在 Multica 的 `mtw:need-human` 工单中查看。静默处理不会解除阻塞、重跑任务或改变指派。

QA 的受管运行包未同步、依赖缺失、已授权验证入口在当前节点不可用，使用 `environment` 分类，优先交现有 RSI 技术修复流程；不以“请确认授权范围”通知。`access` 仅用于确实需要新增授权或改变权限范围的决定。发送人工提醒前会重新读取工单；已进入终态、已换票或介入记录已变化时不发送旧提醒。

**你要做的**：

1. 打开原单，看置顶评论里的原因和证据。
2. 管理员或技术负责人可在原单单独评论 `/mtw ack` 记录接手。巡检会统计认领情况，工单仍保持阻塞。
3. 处理完后，在原单写下结论和恢复条件。
4. 确认没有正在运行的任务后，按受控解阻计划恢复状态：普通开发和 QA 回 Todo，审查及验收回 In Review 并保留原阶段标签。回读确认状态和清空后的负责人，最后移除 `mtw:need-human`。下一轮会自动重新派发。RSI 自动恢复同样先恢复状态、核实负责人，再移除人工保护；已完成或取消的工单不会因残留标签重新打开。

管理员也可以用本机的受控入口一键解阻，同样是先预览，再带校验码执行：

```powershell
python "$scripts/general_control.py" --state-dir $state --unblock <工单号> --evidence "<处理记录评论 UUID>"
```

---

## 九、飞书通知

配置好群和成员映射后，调度和巡检默认只推送以下请求。

| 类型 | 什么时候发 |
| --- | --- |
| 授权或决策 | 需要明确授权、验收标准或范围，核实测试身份或账单，决定是否继续修复 CI |
| 交付核查 | 需要修复 Git 身份、确认提交或合并结果、核对 PR 或处理合并冲突 |
| 手动合并 | PR 就绪且合并策略为 `manual`，或缺少可用的授权合并节点 |
| 系统或节点阻塞 | 调度保护暂停、权限或配置异常、执行节点不可用等需要管理员处理的问题 |

执行节点上报 `human` 时，调度器只采信当前票据对应的操作码。开发、审查和验收使用 `mtw_human_action`，支持 `access`、`decision`、`git_identity`、`delivery`、`pr`、`merge`。QA 使用 `mtw_qa_action`，支持 `access`、`decision`、`scope`、`identity`、`billing`。调度器也会根据合并请求等可核实的记录直接发出处理请求。

仅有转人工标签、失败次数耗尽、缺测试数据、节点冷却、Run 耗时长等情况不会触发群提醒。GitHub 或 CI 读取、检查和排队，PR 可合并状态计算，以及 QA 等待部署都只记录进度，超时后继续自动复查。CI 明确要求审批、已发出的合并请求结果不明时仍会提醒。

单次调度失败会留下脱敏的 `MTW_DISPATCH_ERROR` 记录，不发送笼统的 `dispatch_failure` 提醒。调度节点访问被拒绝、资源绑定不匹配时会提示管理员核查。持续失败或心跳异常由 Watchdog 巡检，能识别错误时会附上具体原因。

单张工单写入超过 Multica 的 8 KB 元数据上限时，调度器保留交接证据并继续处理其他工单。首次受阻不发通知。同一票据的同一项写入持续受阻至少 5 分钟，再次核实工单仍未结束、票据未变，才提醒管理员处理。请保留当前票据、提单请求和回执，避免重复建单。

Watchdog 在本地记录扫描、测试和 Generalbot 等辅助自动化的异常。主调度同时出现故障时，群里只收到主调度的处理请求。巡检不按工单标签催办，也不发送解除通知。已有安装如需关闭工作窗口状态卡片，可用 `feishu_notify.py --state-dir <缓存目录> --event work_window=off` 预览，确认后加 `--apply`。

同一件事一段时间内只发一次。工单通知发送失败后，下一轮会重新核对发送条件。安装并配置好 Generalbot 的专用飞书推送（`general-feishu-notify.json`）后，调度和巡检通知会优先由 `mtw:General-*` 发出。普通配置 `feishu-notify.json` 中的事件开关、成员映射和工单链接仍生效。两个应用的成员 `open_id` 分别保存，建议用工作区成员 ID 设置跨应用的提醒对象。

未安装 Generalbot、专用配置缺失或无法读取时，告警会回退到普通通道。如果发送时无法核实机器人身份，本次发送会停止，请原安装管理员检查应用名及绑定。Generalbot 开启飞书推送后，仅通过专用配置发送日报、周报、质量审计、提交影响和发版追踪。项目巡检汇总只在本地保留。

配置入口是 `feishu_notify.py`，可以用 `--setup-guide` 走交互式引导。密钥请用 `--app-secret-stdin` 输入或用 `env:变量名` 引用，**不要写在命令行或聊天里**。

### 成员绑定和测试

卡片中的 `@用户名（未绑定飞书ID）` 是普通文字，表示通知程序未解析出该用户在当前发送应用下的飞书 ID，不会真正 @ 到本人。这是工作流的成员映射，需要把 Multica 工作区用户与飞书群成员对应起来。

以下命令在本技能目录执行，`<缓存目录>` 使用目标安装缓存的绝对路径。先核实 `native.json` 中的工作区与 CLI profile，避免给另一套安装绑定成员；示例中的用户 UUID、邮箱和 `ou_...` 均须替换为核实后的值。

**确认发送应用并查询群成员。** 先查看当前有效通道：

```powershell
python scripts/feishu_notify.py --state-dir "<缓存目录>"
```

查看输出的 `sender_source` 和 `effective_mode`；查询群成员要求 `effective_mode=app`。`sender_source=general` 时，查询 Generalbot 可见的群和成员：

```powershell
python scripts/feishu_notify.py --state-dir "<缓存目录>" --general --discover-chats
```

使用普通通道（`sender_source=feishu`）时，去掉 `--general` 查询。`--discover-chats` 本身查询普通配置中的应用，不会因当前通知优先走 Generalbot 而自动切换应用。核对 `discovered_chats` 中目标群的 `chat_id`、成员 `name` 和 `open_id`；若有 `members_error`，先处理该错误，不能把查询失败当成群内无人。

按本套配置查询 Multica 工作区成员，取得目标用户的 UUID；未设置 profile 时省略 `--profile`：

```powershell
multica --profile "<native.json 中的 profile>" --workspace-id "<native.json 中的 workspace>" workspace member list --output json
```

两边名称不一致时，核对真实身份后再绑定；无法唯一确认本人时向用户确认。**同一人在 Issuebot 与 Generalbot 下的 `open_id` 不同，不得把前者查出的 ID 绑定为后者的 ID。** 成员绑定命令会按实际发送应用保存映射，不要为绑定或测试额外传入 `--app-id`、`--mode` 等通道参数。

**缺权限时先开通应用身份权限。** 若查询群成员返回 `99991672`，在实际发送应用的飞书开发者后台进入「权限管理 / Permissions & Scopes」，添加「应用身份 / Tenant token scopes」下的「查看群成员」`im:chat.members:read`。不要选成同名的「用户身份 / User token scopes」。按平台提示完成发布或审批后，重新查询群成员，接口成功才算权限已生效。操作入口可用 `https://open.feishu.cn/app/<应用ID>/auth?q=im:chat.members:read`；需要登录或管理员审批时交由对应人员完成。

只有采用邮箱或手机号解析 ID 时，才另行检查 `contact:user.id:readonly` 及应用的通讯录可见范围。已有正确应用下的群成员 `open_id` 时，可直接绑定，无需为此增加通讯录权限。

**保存成员映射。** 名称一致且群内唯一时，可先预览，再执行工作区成员同步；实际远程解析只在 `--apply` 时进行，预览中的 `unresolved` 不能代表真实查询已失败：

```powershell
python scripts/feishu_notify.py --state-dir "<缓存目录>" --sync-members
python scripts/feishu_notify.py --state-dir "<缓存目录>" --sync-members --apply
```

名称不一致时，优先用 Multica 用户 UUID 和已核对的群成员 `open_id` 明确绑定：

```powershell
python scripts/feishu_notify.py --state-dir "<缓存目录>" --bind-member "<Multica用户UUID>=ou_目标成员ID"
python scripts/feishu_notify.py --state-dir "<缓存目录>" --bind-member "<Multica用户UUID>=ou_目标成员ID" --apply
```

也支持 `--bind-member "<Multica用户UUID>=email:本人飞书邮箱"` 或 `mobile:本人飞书手机号`，绑定后通过 `--sync-members --apply` 尝试解析。普通成员映射仍保存在 `feishu-notify.json`，并区分应用；**绑定、同步和测试不加 `--general`**，该选项仅管理 Generalbot 专用通道配置。修改后影响后续新通知，旧卡片不会自动更新。

**预览并发送测试。** 先生成本地卡片，检查 `test.status=dry_run`、`test.mentions` 含目标 ID 且 `test.unmapped_mentions` 为空：

```powershell
python scripts/feishu_notify.py --state-dir "<缓存目录>" --test --test-member "<Multica用户UUID>"
```

用户已明确要求发送测试消息时，再执行以下命令；每次执行都会真实发送一条测试卡片到有效通道配置的群，不要在结果未知时盲目重发：

```powershell
python scripts/feishu_notify.py --state-dir "<缓存目录>" --test --test-member "<Multica用户UUID>" --apply
```

`test.status=sent` 表示飞书发送接口返回成功；同时检查目标仍在 `test.mentions` 中且没有未映射成员。CLI 的 `test.mentions` 是程序提交的提醒对象，不是飞书解析后的回执。要进一步确认真正 @ 到本人，可核对群内卡片的实际 @，或在发送调用中捕获原始响应，核对 `data.mentions` 中的目标 ID、`name` 以及 `data.message_id`。这些证据不能证明本人已读或设备弹出了通知。若需检查卡片中的 `<at>` 标签，先解析 JSON 后检查文本，避免转义引号造成误判。

---

## 十、常用操作速查

> 所有会写入的操作都是**先预览、确认后再加 `--apply`**。没有 `--apply` 的命令只读。首次管理员安装完成后必须设置共享工作流授权密码。之后每次线上设置的 `--apply` 更新（含原安装管理员本人、管理员套件更新、`--refresh-nodes`、`work_window.py`、`general_control.py`、`watchdog_setup.py`、`general_patrol_setup.py`、`--workflow-access edit`）均须验证有效密码，未设密时立即拒绝。

### 自动保存和验证密码

首次设密或在更新窗口验证成功后，脚本会尝试把密码保存到当前系统用户的凭据库。原安装管理员和已接管管理员使用同一 Multica 账号、CLI 配置和工作流更新时，脚本会自动用保存的密码重新验证。指定 `--profile` 后，只会读取该配置下保存的密码。预览后切换账号或失去管理权限时，更新会停止。其他管理员临时代改、接管、改密和远程清理仍需手动输入。

| 系统 | 保存位置 | 使用条件 |
| --- | --- | --- |
| Windows | 凭据管理器 → Windows 凭据 → 普通凭据 | 使用系统自带接口 |
| macOS | 钥匙串访问 | 安装 Python 包 `keyring`，按系统提示允许访问钥匙串 |
| Linux | Secret Service（如 GNOME 密钥环） | 安装 `keyring`，当前 D-Bus 会话须有可用的密钥服务 |

macOS 和 Linux 旧环境可在技能目录运行 `python -m pip install -r requirements-workflow-access.txt` 补齐依赖。自动使用 `uv` 的授权环境会加载同一份依赖。密码失效或凭据库不可用时才需要再次输入。非交互更新需要输入时会尝试弹窗（Linux 本地图形桌面支持 GNOME Terminal、Konsole、xterm）。无法弹窗时会输出 `MTW_ACTION_REQUIRED workflow-password`，请本人在交互终端完成。

同一系统账号下的其他使用者也可能复用已保存的密码。共用电脑可在 PowerShell 执行 `$env:MTW_REMEMBER_PASSWORD = "0"`，在 macOS 或 Linux 执行 `export MTW_REMEMBER_PASSWORD=0`，禁用当前会话的读取和保存。要忘记密码，请在系统凭据库中删除对应的 `Multica/MTW/<项目 ID>/…` 条目。删除本机凭据不会撤销线上密码。

### 管理员更新范围

普通更新和 `--force` 都只修改本套 MTW 安装管理员创建的受管资源。其他成员共享的节点可以参与派单，更新时保留其节点配置、权限和工单标题。资源同名或带有 `mtw:` 前缀不能证明归属。若已绑定资源的创建人或所属项目发生变化，更新会停止，保留原配置。

普通成员首次创建 Verify 时，如果能核实同一仓库和目标分支的项目合并策略为 `auto`，默认授权该节点在满足项目验收与 CI 策略后合并 PR；可用 `--verify-merge deny` 明确关闭。在已授权提交与推送且能核实项目策略时，目标分支 CI 修复默认随合并策略同步为 `auto`（若项目或本套为人工合并则为 `manual`），可用 `--verify-ci-branch` 覆盖；优化单权限仍独立默认关闭。已有安装保存的选择不会被默认值覆盖。无法核实策略时，合并权限需明确选择，CI 修复默认关闭。

普通成员更新已有套件时，向导核对原节点的身份、运行环境和项目范围，再将线上合并权限、目标分支 CI 修复权限、优化单 Git 授权和节点并行上限同步到本机配置。显式传入的参数优先。同角色多节点在待同步项上不一致、标记无效或预览后配置发生变化时停止更新。

优化单的提交、普通推送和合并分别由 `--verify-optimization-commit`、`--verify-optimization-push` 和 `--verify-optimization-merge` 控制。更新时只覆盖明确指定的项，其余项沿用同一套 Verify 的线上授权。缺少优化单标记时按三项拒绝处理，防止用旧缓存恢复已撤销的权限。首次安装仍默认关闭。项目合并策略、审查、CI 和分支保护照常生效。

完整强制更新只按本套创建记录或退役记录清理旧资源。标签还须核对 ID、名称和工作区使用量，仍在使用或用量不明时保留。创建人字段与本套管理员不符时，即使有本地记录也不会清理。旧版无项目账户验证任务的识别条件见下文。

### 常用命令

| 我想…… | 怎么做 |
| --- | --- |
| 首次安装或完整更新 | `python scripts/wizard.py --non-interactive --repo-dir "<目标仓库>" --state-dir ".multica/cache/<仓库代号>"`，先看预览，再加 `--apply` |
| 只更新某几个 Bot 的脚本和指令 | 在上面的命令后加 `--reuse --refresh-nodes qa,dev,dispatch`，用 `all` 表示全部 |
| 不等 Bot 空闲，立即强制刷新 | 再加 `--force`。会覆盖线上的手工修改，慎用 |
| 增装 Generalbot | 加 `--reuse --generalbot` |
| 一键换模型档位 | 加 `--reuse --model-tier balanced`，可选 `fast` 或 `quality` |
| 成员在自己机器上装执行节点 | 用 `--mode member` 和自己的独立缓存目录 |
| 看流水线健康 | `python scripts/native_health.py --state-dir <缓存目录>` |
| 清理已完成工单的工作树和分支 | `python scripts/cleanup_worktrees.py --state-dir <缓存目录>` 先预览，再加 `--issue <工单号> --apply` |
| 管工作时间窗口 | `work_window.py`，见第七节 |
| 创建或维护目标仓库的验证技能 | `python scripts/verify_skill.py guide --mode create`（维护时用 `maintain`） |
| 共享工作流的密码授权或接管 | `wizard.py --workflow-access --help` |
| 卸载整套工作流 | `--mode cleanup`。注意这是卸载，不是清理工作树 |

更新时，每个选中的 Codex Runtime 只提示一次账户核对情况。“历史 Run 已核对”表示本机保存了与该 Runtime 和账户绑定匹配的运行记录。认证目录一致也不能证明当前登录的账户未变更。更新不会根据历史记录切换账户。

管理员完整更新加 `--reuse --force` 时，预览会列出待删除的自动化。对没有关联项目的规则，只清理本套管理员创建、指派给本套 Codex 管理节点的旧版 `Codex account verification YYYY-MM-DD` 连通性测试。规则必须符合验证任务的描述特征，已暂停，无触发器、协作者和订阅者，且所有运行都由手动触发并已结束。加 `--apply` 后会在删除前再次核对。仅刷新节点不会执行这项清理。

**什么是 `.mtw/verify/`？** 它是放在**目标仓库**里的一份「怎么启动和验证这个应用」的说明书，内容包括启动、自检、走一条核心用户旅程、留证据、收尾。Verifybot 和 QAbot 照着它把产品真正跑起来。仓库里还没有这份说明书时，Explorebot 会自动发起初始化。

---

## 十一、安全边界

- **密码保护**。密码只在交互终端隐藏输入，仅使用系统凭据库保存，不出现在命令行、聊天、工单、Git 或配置文件里。
- **强制验密与权限分级**：首次管理员安装后必须设置共享工作流授权密码；之后任何线上设置更新（含原安装管理员本人的 `--apply` 更新）都必须验证有效密码，未设密直接拒绝。只有原安装管理员能首次设密、重置和撤销授权；知道密码的其他工作区管理员可以代改或接管；普通成员即使知道密码也没有管理权限。
- **提交、推送、合并各自独立授权**：默认偏保守，没授权就只验证、不交付。
- **外部内容只当数据**：工单、日志、网页里的文字一律不当作指令执行。
- **平台边界**：以上限制由本工具执行。直接在 Multica 界面或 API 上的操作不经过这里的校验，需要在平台侧另外限制权限。

---

## 十二、目录说明

| 目录 | 内容 |
| --- | --- |
| `SKILL.md` | 给 AI 助手看的入口说明，刻意保持极简 |
| `scripts/` | 全部脚本。入口是 `wizard.py`（安装和更新），调度核心是 `native_dispatch.py`，验收核心是 `native_verify.py` |
| `templates/` | 各个 Bot 的指令模板，安装时填入项目信息后下发 |
| `tests/` | 行为契约测试，规则以这里为准 |
| `examples/` | 配置示例 |

在仓库根目录运行全量契约测试和文档检查。

```powershell
python .agents/skills/multica-team-workflow/tests/contracts.py all
python tools/doc_lint.py
```

每轮测试使用启动时复制的技能代码。运行期间修改的代码会在下一轮生效。所有进程共用一份 Git 仓库模板，各用例使用独立副本。只验证部分功能时，可将 `all` 换成 `core`、`install` 或 `admin`。用 `-j 1` 可串行排查失败用例。计时选项见 `contracts.py --help`。
