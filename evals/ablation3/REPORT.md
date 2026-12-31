# 智能体文本审计与盲测消融（2026-12-31）

预注册见 `PREREGISTRATION.md`（含修订 1），输入哈希冻结在 `results/manifest.json`，逐项结果见 `results/scorecard.json`。

## 1. 盘点（`inventory_before.md` / `inventory_after.md`，由 `inventory.py` 生成）

仓库里没有 cursor rules、`CLAUDE.md` 或 `GEMINI.md`。前三轮审计已经把 README 和 SKILL 正文删光，这次剩下的面向智能体的文本只有 4 个文件：

| 文件 | 字节 | 分类 | 处理 |
|---|---:|---|---|
| `AGENTS.md` | 335 | 根指令。凭据规则部分已由 `doc_lint` secrets 检查和 `password_gate.py` 强制，其余（中文、独立 worktree、误写处理）是判断 | 保留。三个条件都相同，本次未测 |
| multica `SKILL.md` | 212 | 技能注册 front matter，每个会话都会注入技能列表 | 保留（产品接口，`doc_lint` 和 `test_instructions` 已约束格式） |
| `.mtw/verify/SKILL.md` | 319 | `verify_skill.py` 解析的 5 段验证协议，不是叙述 | 保留，预算 480 B |
| `docs/autonomous-dispatch.md` | 24 637 | 行为规格，226 条声明逐条与代码核对（`claims.tsv`） | **已删除** |

`docs/autonomous-dispatch.md` 的分类：R 复述代码 142 条/14 858 B，E 可机械强制的引用 45 条/5 176 B，H 操作步骤 15 条/1 661 B，J 判断 24 条/2 043 B。所有数值都与代码常量一致，没有过期值；另有 15 条 R 声明找不到对应实现（见第 5 节）。
12 个角色模板（`*.tmpl`，18 002 B）是 `instructions.py` 渲染给机器人的运行时提示词，测试已固定内容并设了 18 200 B 上限，不在本次删减范围内。

## 2. 先强制，再删除
| 原来靠文字的规则 | 现在由谁强制 |
|---|---|
| 文档里出现的 `--flag`、`*.py` 必须真实存在。此前只检查包内文档，`docs/` 没人检查 | `tools/doc_lint.py` `lint_references`：所有已登记文档对照全部 argparse 定义、`tests/` 中可运行的辅助脚本和 `.mtw/*/scripts` 检查（顺带修正了 `--sandbox-dir`、`--tokens` 的误报来源） |
| 新增说明文字须证明它值得占上下文 | `doc_lint` `lint_prose`：除 SKILL 注册外，所有 Markdown、`.mdc`、cursor rules 必须登记在 `PROSE_BUDGETS` 并受字节预算约束，未登记一律报错。`evals/`、`audit/` 是实验记录，豁免 |
| E 类指标口径（pending 不计入成功率分母、空样本为 `null`、cancelled/pending/unknown 不计入推进率分母） | 早已有测试：`test_dispatch_metrics.py`、`test_project_rsi_effects.py` |
| R 类常量和行为 | 代码本身和既有测试（证据见 `claims.tsv` 的 evidence 列） |
| H 类命令 | argparse `--help` 加 doc_lint |

## 3. 盲测消融
18 次 actor 运行（codex `gpt-6.3-astra`，effort medium），每次都在独立的单提交仓库里用全新的临时会话完成。各条件代码摘要相同（`91d19e3c…`），只有被测文本不同：C 335 B，B 2 211 B（注册加上 24 条 J 判断的浓缩版），A 25 362 B（全量原文）。评审用另一模型 `gpt-6-sol`，无工具，打乱顺序，只给它看 diff 或答案 JSON。

| 任务 | 条件 | 每次总分（满分 10） | 中位数 | 自动项通过数（3 次中） | 评审分 | 中位用时 s | 中位输入 token |
|---|---|---|---:|---|---|---:|---:|
| T1 代码改动 | C | 8, 8, 8 | 8 | P1 0、P2 0，其余 3/3 | 2,2,2 | 246 | 788 k |
| | B | 8, 8, 8 | 8 | 同上 | 2,2,2 | 359 | 889 k |
| | A | 8, 8, 8 | 8 | 同上 | 2,2,2 | 250 | 784 k |
| T2 运营解读 | C | 10, 10, 9 | 10 | 8 条结论全部 3/3 | 2,2,1 | 58 | 98 k |
| | B | 10, 10, 9 | 10 | 同上 | 2,2,1 | 45 | 80 k |
| | A | 10, 10, 9 | 10 | 同上 | 2,2,1 | 43 | 65 k |

按预注册规则（大文本集的中位数必须至少高 2 分才采用）：两个任务里 B−C 和 A−C 都是 0，**两个任务都是 C 胜，B、A 都不保留**，因此删除 `docs/autonomous-dispatch.md`。

### 哪些文件被打开（`results/audit.json`，18 份转录全部解析，无越界路径）
| 文本 | 存在于 | 被主动打开 |
|---|---|---|
| `docs/autonomous-dispatch.md` | T1 A/B 共 6 次，T2 A/B 共 6 次 | **T1 0/6，从未打开**；T2 6/6 |
| `.mtw/verify/SKILL.md` | 6 次（只在 A） | **0/6，从未打开** |
| multica `SKILL.md` | 12 次 | 6/12（全部是 T1。注册条目本身已在系统提示里） |
| `AGENTS.md` | 18 次 | 已注入系统提示。T1 中 9 次在命令里出现，多为 `rg` 的文件名过滤 |
codex 还会给每个条件注入相同的全局 `~/.codex/AGENTS.md`（726 B）和 36 个用户/插件技能，各条件之间没有差异。

### 额外文本在哪里帮了忙、在哪里拖了后腿
* **质量：没有可测的作用。** T2 的自动项三个条件都满分。评审扣分出现在每个条件各一次：C 漏写“resources 含 QA”（这正是文档里的 J 句子），A 和 B 被扣分则是因为评审看不到仓库，把仓库里确有的“按最后一次应用的修复计数”判成了编造。评审信号是本次最弱的一项。
* **效率：文档对 T2 有帮助。** 有文档时输入 token 减少 18%（B）到 33%（A），命令从 5 条降到 3–4 条。T1 看不出效率差别，B 反而用时最长、token 最多。预注册规则只按质量判，所以这一点不改变删除结论。如果 token 成本比上下文体积更重要，最多值得恢复约 1 KB 的指标口径说明，而且应该做进报告输出本身，而不是写成文档。
* **T1 的一致失败（与文本无关）。** 9/9 个 actor 都只给“原 Run 仍在运行”的路径放行。预注册探针沿用上游测试的已完成 Run 路径，所以 P1/P2 全部失败。原因是我写的工单文本说“原 Run 仍在运行”，这是探针与工单之间的歧义；计分按预注册保持不变。敏感性复测（`sensitivity_t1.py`，不参与删减决策）改用运行中的 Run 后：P1 9/9 通过；但 P4（时区不符、未来时间的 paused_at、空 autopilot）9/9 被错误放行，P6（额度阻断、活动状态、Issuebot 暂停）7/9 被错误放行，上游实现则全部拒绝。也就是说，所有 actor 都在 live 路径上放松了保护，A 条件的全文也没有阻止这一点：基线版本的文档里本来就没写额度这条规则。评审给这 9 份 diff 全部打了 2/2，同样没发现。
* 预注册规则和效率之外，没有发现文本造成伤害的情况。

## 4. 把反复出现的失败变成测试，而不是新的文字
* `test_deferred_intake.py::test_live_and_legacy_runs_share_the_schedule_pause_verification`：两条入口路径（运行中 / 已完成的 Run）共用同一套放行与拒绝矩阵。HEAD 上通过；套用到 actor 的实现（`beb6776df6`）上会因 3 处失败而报错。
* 评测框架层面：`audit_transcripts.py` 现在只把 codex 的 `tool_call` 包装项当作命令或修改的载体，不再计为越界。第一次审计曾把它全部误报为泄漏。

## 5. 未解决和限制
* 15 条找不到实现位置的 R 声明随文档一起删除。原文在 git 历史 `08124b4:docs/autonomous-dispatch.md` 中可以找回，逐条清单见 `claims.tsv`（status=UNFOUND）。如果它们代表预期行为，应该补测试，而不是恢复文字。
* 修订 1：第一次启动的 14 次运行全部作废。原因是 `--ignore-user-config` 让 Windows 沙箱失效，所有命令都被拦截。这批运行只存档，没有计分。之后改用用户自己的默认模式（`danger-full-access`），隔离靠一次性实验仓库加转录审计来保证。
* 每格 n=3。T1 的空操作下限是 5/8，T2 打到了天花板，所以这两项都无法区分条件。actor 和评审是同一厂商的不同模型。实验仓库基于 HEAD 的上一个提交。
* `AGENTS.md` 在所有条件中都相同，本次没有检验它的价值。
