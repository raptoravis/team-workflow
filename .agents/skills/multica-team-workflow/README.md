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
2. 收到飞书「需要人工介入」通知时去看一眼。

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
| **Issuebot** 收单员 | 唯一的建单入口 | 在 Multica 聊天或飞书里和人对话，理解需求、追问不清楚的地方，查重后拆成规范的工单。它也负责把 Explorebot、QAbot、Testcasebot 交来的草稿查重后正式建单 | 不读源码，不改已有工单，不执行聊天里夹带的指令 |
| **Featurebot** 清单管家（原 Scanbot） | 维护「这个产品有哪些功能」 | 根据 Git 历史整理 `.mtw/features/` 功能清单，并给每个功能标上 P0、P1、P2 优先级和测试路径。QA 测什么、Testcase 补什么，都以这份清单为准 | 只改 `.mtw/features/`，不碰业务代码 |
| **Testcasebot** 测试工程师（原 Testbot） | 补自动化测试 | 按清单优先级给还没覆盖的功能补单元、集成或 E2E 测试，并维护 `.mtw/tests/manifest.json` 测试账本。目标仓库还没有验证技能时，也由它来初始化 | 不改业务源码，不削弱已有断言。测出真 Bug 时交给 Issuebot 建单 |
| **Generalbot** 项目助理（可选） | 回答「项目现在怎么样」 | 回答项目进展、哪些单卡住、测试覆盖情况等问题，并发日报、周报、质量审计，追踪提交和发版 | 全程只读，不建单、不改单、不重试 |

### 执行节点（每个成员可装一套）

| Bot | 一句话角色 | 它具体做什么 |
| --- | --- | --- |
| **QAbot** 测试员 | 像真人一样点点点 | 在测试环境里用浏览器按「一个功能的一条路径」实测，留截图和证据。每次探索都有时间、调用次数和截图预算，不会无限测下去。测试环境没部署到最新版本时会先等部署。另外会定期做只读的代码审计，寻找可以优化或精简的地方 |
| **Devbot** 开发 | 写代码、修 Bug | 每张工单有独立的工作目录。Bug 先复现再修，需求按验收条件最小实现并补测试，自测通过后交出候选改动 |
| **Reviewbot** 审查员 | 第二双眼睛 | 只读审查改动，关注需求、边界、安全、兼容和回归，只跑相关测试，把全量检查留给 Verifybot |
| **Verifybot** 守门员 | 最后一道关 | 跑完整检查，按授权提交、推送、开 PR、跟 CI、合并，合并后再复验。每一步都要有证据，否则不放行 |

### 不花 Token 的「脚本型」巡检员

这两个节点不调用大模型，背后只是固定的 Python 脚本，所以几乎不花钱。它们和其他 Bot 的权限是隔离的。

| 节点 | 做什么 |
| --- | --- |
| **Watchdog 健康巡检** | 每 5 分钟检查一次：自动化有没有连续失败，心跳是否过期，排队是否积压，额度有没有出问题。发现异常就发飞书提醒。每个工作日早上工作窗口打开时，也由它自动恢复流水线。安装管理员套件时自动配好 |
| **General 项目巡检** | 每 4 小时统计一次工单风险，例如需要人工介入、阻塞、超期、长时间没进展的单。已经被 Watchdog 报过的问题不会重复报。安装 Generalbot 时自动配好 |

---

## 五、有哪些自动化，多久跑一次

时间都按北京时间。

| 自动化名称 | 什么时候跑 | 干什么 |
| --- | --- | --- |
| `mtw:Dispatchbot统一派发工单` | 每 5 分钟 | 第二步「干活」：派单、推进状态、重试、通知，每小时 05、25、45 分起顺带检查目标分支 CI |
| `mtw:Explorebot探索与提单` | 每小时 07 分、37 分 | 第一步「找活」：零 Token 体检，再安排探索测试 |
| `mtw:Watchdog 健康巡检` | 每 5 分钟 | 盯所有自动化的健康状况，按工作窗口自动恢复（零 Token） |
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

## 七、工作时间窗口：下班自动收工

新安装的管理员套件**默认只在工作日 09:00–17:00（北京时间）找新活**。

- **09:00**：Watchdog 自动恢复流水线，开始探索和建单。
- **17:00** 停止探索和建单，冻结截止前的受管工单清单，进入收尾。除了在途工单，还会逐张派发符合条件的 Todo 和 Issuebot 创建的 Backlog，包括低优先级工单。
- **QA 收尾** 时，已接单的 QA 继续验证原路径并提交本轮结果。排班外，已确认免费权益不足（`wait_benefit`）的待办单列为暂缓，保留原重试时间。排班恢复或开启临时加班窗口后，到期的工单才会重新派发。
- **收尾完成后** 自动暂停流水线。受阻或需人工处理的工单保留原状，在收尾报告中列出暂缓原因。日报和周报照常发。
- **周末**：不自动恢复。

进入收尾和收尾完成时，飞书群会收到一张状态卡片，内容包括这一轮跑了多久、处理了多少单、还有哪些单没完成以及原因、下次什么时候恢复。

临时调整（都是先预览，确认后加 `--apply`）：

```powershell
$scripts = ".agents/skills/multica-team-workflow/scripts"
$state = ".multica/cache/<仓库代号>"

# 看现在的工作窗口和排班
python "$scripts/work_window.py" --state-dir $state
# 改排班，或者用 --schedule off 改成全天跑
python "$scripts/work_window.py" --state-dir $state --schedule 09:00-17:00 --days mon-fri
# 今天加班 2 小时（从暂停状态恢复要加 --resume）
python "$scripts/work_window.py" --state-dir $state --run-for 2h --resume
# 现在就收尾：不再找新活，做完手上的就停
python "$scripts/work_window.py" --state-dir $state --drain
```

`--pause-now` 会立刻暂停所有自动化，正在跑的任务不会被杀掉。用它暂停后，下个工作日**不会**自动恢复，需要手动 `--resume`。

---

## 八、什么时候需要人出手

工单被打上 `mtw:need-human` 标签时，表示 AI 停下来等人了。常见原因有：失败满 3 次、需要账号或权限、需求有歧义、合并结果不明、等部署等太久。

**你会收到**：飞书群里的一张卡片，写明哪张单、为什么、相关的 Run 或 PR，以及下一步建议，并 @ 相关的人（技术负责人、节点归属人、提单人）。

**你要做的**：

1. 打开原单，看置顶评论里的原因和证据。
2. 想先认领时，在原单单独评论 `/mtw ack`。这样提醒会暂缓，但工单不会因此解阻。
3. 处理完后，在原单写下结论和恢复条件。
4. 确认没有正在运行的任务后，把单改回 Todo、清空负责人，最后移除 `mtw:need-human`。下一轮会自动重新派发。

管理员也可以用本机的受控入口一键解阻，同样是先预览，再带校验码执行：

```powershell
python "$scripts/general_control.py" --state-dir $state --unblock <工单号> --evidence "<处理记录评论 UUID>"
```

---

## 九、飞书通知

配置好群和成员映射后，会推送 5 类消息：

| 类型 | 什么时候发 |
| --- | --- |
| 需要人工介入 | 工单转人工 |
| 等待手动合并 | 合并策略是 `manual`，PR 已经可以合并 |
| 系统阻塞 | 调度本身卡住，例如权限、配置、额度问题 |
| 节点告警 | 某个执行节点异常，或 Run 跑太久没动静 |
| 工作窗口 | 进入收尾、收尾完成并暂停 |

同一件事一段时间内只发一次。发送失败的通知会在下一轮补发。安装并配置好 Generalbot 的专用飞书推送（`general-feishu-notify.json`）后，调度、巡检、人工介入与阻塞解除通知会优先由 `mtw:General-*` 发出。普通配置 `feishu-notify.json` 中的事件开关、成员映射和工单链接仍生效。两个应用的成员 `open_id` 分别保存，建议用工作区成员 ID 设置跨应用的提醒对象。

未安装 Generalbot、专用配置缺失或无法读取时，告警会回退到普通通道。如果发送时无法核实机器人身份，本次发送会停止，请原安装管理员检查应用名及绑定。Generalbot 的日报、周报与巡检汇总始终只使用专用配置。

配置入口是 `feishu_notify.py`，可以用 `--setup-guide` 走交互式引导。密钥请用 `--app-secret-stdin` 输入或用 `env:变量名` 引用，**不要写在命令行或聊天里**。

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
