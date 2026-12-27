# MTW RSI（递归自我进化）日常操作与同步指南

> 一句话看懂：**RSI 是一条跑在 `EuropaMatrix / mtw` 项目里的独立流水线，专门用 `multica-team-workflow`（`mtw`）来测试、挑刺、瘦身和提速 `mtw` 自己。**
> 它只在独立分支 `origin/rsi` 和本机隔离目录 `D:\dev\mtw-rsi` 里折腾，**绝不碰你日常开发的 `D:\dev\team-workflow` 主线，也不会擅自改动 `dokiworlds` 等线上项目**。

---

## 一、先看一张图：RSI 平时怎么转、成果怎么回到线上项目

```mermaid
flowchart LR
    Run["1. 流水线自动运转\nExplorebot 找优化/补测试\nDevbot 改 mtw 代码\nVerifybot 自动合并进 origin/rsi"]
    Check["2. 你随时看一眼\nrsi.py status / generalbot 效率\n确认有没有好优化"]
    Promote["3. 升级 RSI 自己（吃自己的狗粮）\nrsi.py promote --apply\n让 RSI 流水线用上刚进化出的新版本"]
    MergeMain["4. 挑成熟成果合回 main\nGitHub PR: rsi → main\nD:\\dev\\team-workflow 同步最新 main"]
    SyncBiz["5. 同步回正常业务项目\nwizard.py --reuse --refresh-nodes all --apply\n让 dokiworlds 等项目享受提速与修复"]

    Run --> Check
    Check -->|"RSI 自己先用上新版本"| Promote
    Promote -->|"继续下一轮更强进化"| Run
    Check -->|"攒够一批高质量优化"| MergeMain
    MergeMain --> SyncBiz
```

记住这个核心分层：
- **每天自动干活**：PR 自动合进 **`origin/rsi`**（不会动 `main`）。
- **让 RSI 自己变强**：运行 `tools/rsi.py promote`（把 `origin/rsi` 的新脚本/新模板热刷到 RSI 自己的 Bot 上）。
- **让业务项目（如 `dokiworlds`）变强**：先把 `rsi` 的好改动合回 **`main`**，再对 `dokiworlds-yunxing` 跑一次 `wizard.py --reuse --refresh-nodes all --apply`。

---

## 二、怎么查询当前状态？（全部只读，随时放心跑）

在仓库根目录 `D:\dev\team-workflow` 打开 PowerShell：

### 1. 看 RSI 自己有没有落后于最新进化代码
```powershell
python tools/rsi.py status
```
重点看这 4 个字段：
- `active_runtime_release`：线上 RSI 正在跑的快照版本哈希；
- `seed_behind_remote_commits`：`origin/rsi` 比本机引导仓多合入了几个新提交；
- `needs_promotion`：**如果是 `true`，说明 `origin/rsi` 已经有了新代码，可以准备给 RSI 自己升级了**；
- `rollback_available`：是否已存有上一版健康快照（可一键回滚）。

### 2. 看流水线健不健康、有没有卡住或报错
```powershell
python .agents/skills/multica-team-workflow/scripts/native_health.py --state-dir D:\dev\mtw-rsi\state
```
重点看：`status`（`healthy` 为正常）、`blockers`（空数组为无阻塞）、`work_window`（当前窗口剩多久）、各 `lanes` 的 `heartbeat_state` 是否为 `fresh`。

### 3. 看项目整体进度、风险单和运行效率
```powershell
# 今日概览（在做哪些单、完成了哪些单）
python .agents/skills/multica-team-workflow/scripts/generalbot.py --state-dir D:\dev\mtw-rsi\state --mode overview

# 风险巡检（哪些单转人工、阻塞或久未推进）
python .agents/skills/multica-team-workflow/scripts/generalbot.py --state-dir D:\dev\mtw-rsi\state --mode patrol

# 近 7 天效率统计（平均耗时、打回率、并发利用率、调度建议）
python .agents/skills/multica-team-workflow/scripts/generalbot.py --state-dir D:\dev\mtw-rsi\state --mode efficiency

# 测试覆盖与质量审计
python .agents/skills/multica-team-workflow/scripts/generalbot.py --state-dir D:\dev\mtw-rsi\state --mode quality
```
> 偷懒办法：也可以直接在 Multica Desktop 打开 `EuropaMatrix / mtw`，聊天里直接问 **`mtw:General-raptoravis-pc-work-agy`**（比如「目前完成了哪些优化」「近 7 天效率怎么样」）。

### 4. 看工作时间窗口和排班
```powershell
python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir D:\dev\mtw-rsi\state
```

---

## 三、怎么知道 RSI 到底产出了「更优化的工作流」？

不要只看「关了多少单」，用下面 **4 个硬指标**判断这批进化值不值得收进 `main`：

1. **看合并了哪些 PR（干了什么活）**
   ```powershell
   gh pr list --base rsi --state merged --limit 20
   ```
   重点关注标题前缀：
   - `mtw:[opt]`：代码瘦身、架构简化、去重复、调度提速、Prompt 轮次压缩（**最有价值的进化成果**）；
   - `mtw:[bug]` / `mtw:[ci]`：修掉的状态机边界漏洞与跨平台坑；
   - `mtw:[testcase]`：新补齐的防回归契约单测。

2. **看相对 `main` 到底改了哪些核心文件、是变瘦了还是变胖了**
   ```powershell
   git fetch origin rsi
   git log --oneline main..origin/rsi
   git diff --stat main..origin/rsi -- .agents/skills/multica-team-workflow/
   ```
   好的演进通常会看到：`scripts/` 行数净减少或拆得更清晰、`templates/` 与 `instructions.py` 更精炼、`tests/` 覆盖更密。

3. **看硬门禁速度与全绿情况**
   在 `D:\dev\mtw-rsi\repo` 跑一次带耗时的全量契约测试，对比迭代前后的总耗时与最慢分片：
   ```powershell
   python D:\dev\mtw-rsi\repo\.agents\skills\multica-team-workflow\tests\contracts.py all --timings
   ```

4. **看真实运转效率指标有没有提升**
   定期跑 `generalbot.py --state-dir D:\dev\mtw-rsi\state --mode efficiency`，对比前一周和本周：
   - 单张工单平均完成时间是否变短？
   - Review / Verify 一次通过率是否升高、被打回次数是否下降？
   - 无故触发 `mtw:need-human` 的次数是否变少？

---

## 四、平时怎么操作与控制 RSI？

> 规则提醒：所有带 `--apply` 的线上设置修改都会自动弹出密码框，需要你本人在终端窗口输入共享工作流密码。

### 1. 控制开关机与排班（`work_window.py`）
默认排班是 **工作日 `09:00–17:00`** 自动开机、17:00 后做完在途单自动休眠。

```powershell
# 临时开跑 3 小时（例如周末或晚上试跑，到期自动收尾）
python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir D:\dev\mtw-rsi\state --run-for 3h --resume --apply

# 现在提前收工：不再找新活，把正在跑的单子做完就停
python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir D:\dev\mtw-rsi\state --drain --apply

# 立刻硬暂停（不杀在途任务；暂停后不会自动恢复，需手动 --resume）
python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir D:\dev\mtw-rsi\state --pause-now --apply

# 改成 7×24 全天自动跑
python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir D:\dev\mtw-rsi\state --schedule off --apply

# 改回工作日 09:00-17:00
python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir D:\dev\mtw-rsi\state --schedule 09:00-17:00 --days mon-fri --apply
```

### 2. 主动给 RSI 塞你的优化想法
打开 Multica Desktop 切到 `EuropaMatrix / mtw`，直接找 **`mtw:Issue-raptoravis-pc-work-agy`** 聊天说你想优化什么（例如「拆简 `native_dispatch.py` 里重复的元数据读写」或「减少 Verifybot 接单时的冗余命令」），它会自动查重、建单，剩下的开发、审查、测试、合并全自动完成。

### 3. 遇到 `mtw:need-human`（红灯转人工）怎么处理
1. 打开原单，看最新评论写明的阻塞原因和证据；
2. 解决问题后，在原单补一条处理结论评论；
3. 确认该单已无正在跑的 Run 后，按顺序：**把状态改回 `Todo` → 清空负责人（Unassign）→ 最后移除 `mtw:need-human` 标签**（若卡在 `mtw:verify:ci` 需要重做则同时移除 `mtw:verify:ci`）。下一轮 `Dispatchbot` 会自动重新派发。

### 4. 定期清理已结工单的本地 worktree（按需）
```powershell
# 先只读预览可清理项
python .agents/skills/multica-team-workflow/scripts/cleanup_worktrees.py --state-dir D:\dev\mtw-rsi\state

# 确认后清理指定已结工单
python .agents/skills/multica-team-workflow/scripts/cleanup_worktrees.py --state-dir D:\dev\mtw-rsi\state --issue ERMT-12 --apply
```

### 5. （可选）接入飞书群通知
如果想在转人工、收尾暂停时收到飞书卡片提醒：
```powershell
python .agents/skills/multica-team-workflow/scripts/feishu_notify.py --state-dir D:\dev\mtw-rsi\state --setup-guide
```

---

## 五、怎么提升 RSI 自己？（金丝雀晋升与一键回滚）

当 `python tools/rsi.py status` 显示 **`needs_promotion: true`**，说明 `origin/rsi` 上已经合入了 `mtw` 的 `scripts/` 或 `templates/` 改动——此时代码已经在 `origin/rsi` 里了，但正在运行的 RSI 节点还在用旧快照。

建议在**每天收尾空闲时**执行一次晋升，让 RSI 吃上自己刚写出的新引擎：

### 第 1 步：跑三道金丝雀预检（只读，不改线上）
```powershell
python tools/rsi.py promote
```
它会在临时隔离 worktree 里自动完成 3 件事：
1. 跑全量 `contracts.py all` + `doc_lint.py` + `tools` 单测 + `verify_skill --strict`；
2. 跑 `runtime_bundle` 静态编译、未定义符号与 25 个核心模块隔离导入检查；
3. 用新代码对现有 `D:\dev\mtw-rsi\state` 干跑一次只读兼容性预览（自动识别该走轻量 `--refresh-nodes all` 还是全量 `--reuse` 迁移）。

### 第 2 步：预检全绿后，验密热升级
```powershell
python tools/rsi.py promote --apply
```
在弹出的密码窗口输入密码，几秒钟内会把 RSI 的 10 个节点及 Watchdog/Patrol 统一升级到新快照，并把上一版健康快照记进 `D:\dev\mtw-rsi\state\promotion-ledger.json`。

> 若个别节点当时正忙且你想强制立刻刷新，可加 `--force`（不会杀掉在途 Run）。

### 第 3 步：万一升级后跑出毛病，一键回滚
```powershell
# 先预览回滚目标
python tools/rsi.py rollback

# 确认后验密秒切回上一版健康快照
python tools/rsi.py rollback --apply
```

---

## 六、最关键：怎么把进化好的工作流同步回 `main` 和正常业务项目（如 `dokiworlds`）？

当你在 `origin/rsi` 上跑了一段时间，通过上面的指标确认这批优化已经稳定且高质量，按下面 **3 步**把成果同步回去：

### 第 1 步：把 `origin/rsi` 的优秀成果合回 `main`
在 GitHub 上发起一个从 **`rsi` → `main`** 的 Pull Request（或在本地 `D:\dev\team-workflow` 审阅合并）：
```powershell
# 在 D:\dev\team-workflow 查看全部差异，确认满意
git fetch origin
git log --oneline main..origin/rsi
git diff --stat main..origin/rsi
```
> **小提示**：
> - **双向合并时保留整份功能清单。** 本仓库的 `main` 和 `rsi` 在同一 Multica 工作区、同一项目下可共享 `.mtw/features/index.json` 的 v2 分片清单。合并或快进时无需改写 `branch`、`scope` 或 `head`。若有冲突，核对双方功能变更，并让所有分片的 `scope` 与索引一致。
> - 读取只使用目标分支上的文件。索引的 `branch` 必须是 `main` 或 `rsi`，`scope` 必须属于该工作区和项目的这两个分支之一。旧版合并留下的 `branch=main` 搭配 `rsi` 的 `scope` 也可以读取。清单基线落后时仍需增量扫描。其他仓库、分支、v1 清单和旧路径不共享。
> - **发布和测试证据仍按分支隔离。** Featurebot 发布时将索引的 `branch`、索引和全部分片的 `scope` 写为当前目标分支的值。授权、工单和 `.mtw/tests/` 覆盖记录只对原分支生效。已安装的节点需更新运行时和指令后才能使用共享规则。
> - 合并进 `main` 后，记得在 `D:\dev\team-workflow` 拉取最新主线：
>   ```powershell
>   git checkout main
>   git pull origin main
>   ```
> - 拉完顺手跑一次本机全检兜底：
>   ```powershell
>   python .agents/skills/multica-team-workflow/tests/contracts.py all
>   python tools/doc_lint.py
>   python audit/current/check.py
>   ```

### 第 2 步：用安装/更新命令把新版 `mtw` 同步到 `dokiworlds`（或任何已有业务项目）

进入 `D:\dev\team-workflow`（此时已是含进化成果的最新 `main`），**永远先不带 `--apply` 预览，确认无误再加 `--apply` 验密执行**。

#### 情况 A：常规升级（绝大多数情况——更新脚本和 Bot 指令，保留原有模型、排班、飞书和授权）
以你本机现有的 **`dokiworlds-yunxing`** 为例：
```powershell
# 1. 先只读预览（确认只改了预期节点、没有任何 CLI/RSI 提示词混入）
python .agents/skills/multica-team-workflow/scripts/wizard.py `
  --non-interactive --reuse --refresh-nodes all `
  --repo-dir "D:\dev\dokiworlds.git" `
  --state-dir "D:\dev\team-workflow\.multica\cache\dokiworlds-yunxing"

# 2. 确认预览无误后，加 --apply 并输入 dokiworlds 的共享工作流密码生效
python .agents/skills/multica-team-workflow/scripts/wizard.py `
  --reuse --refresh-nodes all `
  --repo-dir "D:\dev\dokiworlds.git" `
  --state-dir "D:\dev\team-workflow\.multica\cache\dokiworlds-yunxing" `
  --apply
```
> 若提示节点正在忙、不等它空闲直接刷新，可追加 `--force`（会立即刷新指令，不会中止在途 Run）。

#### 情况 B：结构性大升级（当 `WORKFLOW_VERSION` 升级或新增了 Autopilot 规则时）
如果情况 A 提示 `Rule migration requires full update` 或 `Installation changed or full update pending`，去掉 `--refresh-nodes all` 走完整 `--reuse` 对账即可：
```powershell
# 1. 先只读预览
python .agents/skills/multica-team-workflow/scripts/wizard.py `
  --non-interactive --reuse `
  --repo-dir "D:\dev\dokiworlds.git" `
  --state-dir "D:\dev\team-workflow\.multica\cache\dokiworlds-yunxing"

# 2. 确认后加 --apply 并输密码生效
python .agents/skills/multica-team-workflow/scripts/wizard.py `
  --reuse `
  --repo-dir "D:\dev\dokiworlds.git" `
  --state-dir "D:\dev\team-workflow\.multica\cache\dokiworlds-yunxing" `
  --apply
```

#### 情况 C：给一个全新的其他项目安装这套进化后的工作流
```powershell
# 1. 先只读预览（交互式或补全缺省参数）
python .agents/skills/multica-team-workflow/scripts/wizard.py `
  --non-interactive `
  --repo-dir "<目标项目本地仓库路径>" `
  --state-dir "D:\dev\team-workflow\.multica\cache\<项目代号>"

# 2. 确认后加 --apply 正式安装（首次管理员安装需在终端设置共享工作流密码）
python .agents/skills/multica-team-workflow/scripts/wizard.py `
  --repo-dir "<目标项目本地仓库路径>" `
  --state-dir "D:\dev\team-workflow\.multica\cache\<项目代号>" `
  --apply
```

### 第 3 步：同步完验证一下 `dokiworlds` 是否健康
```powershell
python .agents/skills/multica-team-workflow/scripts/native_health.py --state-dir "D:\dev\team-workflow\.multica\cache\dokiworlds-yunxing"
```
看到各通道心跳 `fresh`、零新增 `blockers`，即代表进化后的新版 `mtw` 已经平滑上线到你的正式业务项目！

---

## 七、一页纸速查表（贴在手边）

| 我想干什么 | 敲什么命令（在 `D:\dev\team-workflow` 执行） |
| --- | --- |
| 看 RSI 有没有进化出新代码 | `python tools/rsi.py status` |
| 看 RSI 流水线健不健康 | `python .agents/skills/multica-team-workflow/scripts/native_health.py --state-dir D:\dev\mtw-rsi\state` |
| 看 RSI 效率和完成了哪些单 | `python .agents/skills/multica-team-workflow/scripts/generalbot.py --state-dir D:\dev\mtw-rsi\state --mode efficiency` |
| 看 RSI 合并了哪些优化 PR | `gh pr list --base rsi --state merged --limit 20` |
| 临时试跑 / 加班 3 小时 | `python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir D:\dev\mtw-rsi\state --run-for 3h --resume --apply` |
| 让 RSI 做完手头单就收工 | `python .agents/skills/multica-team-workflow/scripts/work_window.py --state-dir D:\dev\mtw-rsi\state --drain --apply` |
| 预检并升级 RSI 自己到最新版 | `python tools/rsi.py promote` → 通过后 `python tools/rsi.py promote --apply` |
| RSI 升级出问题一键回滚 | `python tools/rsi.py rollback --apply` |
| 把 `main` 的进化版同步给 `dokiworlds` | `python .agents/skills/multica-team-workflow/scripts/wizard.py --reuse --refresh-nodes all --repo-dir "D:\dev\dokiworlds.git" --state-dir "D:\dev\team-workflow\.multica\cache\dokiworlds-yunxing" --apply`（先不带 `--apply` 预览） |
