---
name: verify-team-workflow
description: 在树外隔离离线沙盒中验证 multica-team-workflow 的安装预览、运行时快照、探索审计与工作窗口契约。
---

# Verify Team Workflow (Offline CLI Sandbox)

本技能面向 `team-workflow` 仓库自身的端到端运行态验证（`surface: cli`）。全程在**仓库目录之外**的离线沙盒中运行，拦截所有 `multica` 与 `gh` 平台调用至本地内存/JSON 状态桩，**严禁触碰任何真实线上 Multica 工作区、GitHub 远端或本机凭据**。

## Launch

在树外创建两个互不嵌套的临时目录（一个作为 `SANDBOX_DIR` 沙盒工作区，一个作为 `EVIDENCE_DIR` 持久取证目录），然后初始化离线沙盒（含本地 Git 裸仓 `origin.git`、引导克隆仓 `seed-repo`、工作树池 `worktrees`、状态目录 `state` 与离线平台状态库 `mock_platform.json`）：

```bash
python .mtw/verify/scripts/sandbox_harness.py launch --repo-dir . --sandbox-dir "$SANDBOX_DIR"
```

确认退出码为 `0` 且输出 JSON 中 `"status": "launched"`。

再次启动会清空同一仓库登记的原沙盒。重建和清理都会核对沙盒标记、仓库及目录路径，切勿在沙盒中存放需要保留的文件。引导仓的远端始终指向本地裸仓，安装预览使用沙盒分支快照和模拟模型目录。

## Doctor

执行只读自检，确认沙盒位于代码仓库外部、`multica-team-workflow` 运行时快照（`runtime_bundle.py`）通过全量 AST 编译与未定义全局符号检查及 25 个核心模块隔离进程导入自检，同时校验 `tools/doc_lint.py` 与 `.mtw/verify/` 自身严格规范：

```bash
python .mtw/verify/scripts/sandbox_harness.py doctor --repo-dir . --sandbox-dir "$SANDBOX_DIR"
```

若任何子项失败，退出码为非零并在 JSON `checks` 字段定位失败阶段，严禁跳过自检直接交付。

## Drive

在隔离沙盒中真实驱动端到端 CLI 核心旅程（不访问外网、不读取个人 `~/.multica`）：

```bash
python .mtw/verify/scripts/sandbox_harness.py drive --repo-dir . --sandbox-dir "$SANDBOX_DIR" --evidence-dir "$EVIDENCE_DIR" --journey all
```

`--journey all` 依次覆盖三条核心旅程（也可单独指定其中一条复测）：
1. `wizard-preview`：在离线假平台桩下运行 `wizard.py --non-interactive --mode admin --qa-surface cli` 全套管理员套件只读安装预览，核验 10 个角色与 Watchdog 计划生成及预览零远端写入契约。
2. `explore-audit`：基于已发布的不可变快照驱动 `Explorebot` 模块发现、零 Token 探针与第 5 重构视角（`workflow-prompt-efficiency`），确认仅审计 `multica-team-workflow` 与 `tools` 且对常规 Web/`dokiworlds` 项目保持零污染隔离。
3. `work-window`：验证工作时间窗口排班、`drain` 收尾状态编码以及 CLI 形态 QAbot 指令无 `/api/deploy-info` 阻塞契约。

### 安装复用、局部刷新与模型档位

验证 `reuse-refresh-and-tiers` 时，先完成 `wizard-preview` 并核对 `platform_writes=0`。使用完整的树外 Git 快照，核对 `git rev-parse HEAD` 与实测 SHA。Windows 沙盒需提供短路径的临时目录并创建隔离的 `%LOCALAPPDATA%\Temp`。在快照根目录执行以下命令，将输出保存到树外证据目录。

```bash
python -B .agents/skills/multica-team-workflow/tests/contracts.py install -j 4 --progress --timings
```

此入口先完整预检一次运行时，再分批运行安装测试，包括 `test_wizard`、`test_node_refresh`、`test_model_settings`。逐批核对运行数、跳过数和结果，记录进程退出码。故障注入应覆盖断线和落盘失败后重试、第二节点忙碌、回读不一致、设置未生效及在途任务拦截。中断时保留已完成的批次记录。

## Evidence

取证文件统一保存在树外独立的 `$EVIDENCE_DIR`（不得放在代码仓库内或 `$SANDBOX_DIR` 内部）：
- `$EVIDENCE_DIR/verify-summary.json`：汇总所有旅程的通过状态、耗时、测试基线 SHA 与快照版本哈希。
- `$EVIDENCE_DIR/journey-*.json`：每条旅程的脱敏命令轨迹、断言明细与退出码。

## Cleanup

销毁本次 `$SANDBOX_DIR` 沙盒目录（含只读 Git pack 对象文件），并核实树外 `$EVIDENCE_DIR/verify-summary.json` 证据在清理后依然完整留存：

```bash
python .mtw/verify/scripts/sandbox_harness.py cleanup --repo-dir . --sandbox-dir "$SANDBOX_DIR" --evidence-dir "$EVIDENCE_DIR"
```

## Helpers

- `.mtw/verify/scripts/sandbox_harness.py`：零凭据离线沙盒生命周期与端到端 CLI 旅程驱动脚本（支持 `launch`、`doctor`、`drive`、`cleanup` 四个子命令）。

## Features

功能 ID 以 `.mtw/features/index.json` 索引的分片为准。

- `wizard-admin-member-provisioning`（`setup/part-install`）：`wizard-preview` 核验 CLI 管理员预览与零平台写入，安装契约补充复用、局部刷新与模型档位。
- `explore-zero-token-probes-and-qa-rotation`（`qa/part-explore`）：`explore-audit` 核验 `audit_modules` 白名单、重构目标和常规项目隔离。
- `immutable-runtime-bundle-release`（`setup/part-install`）：Doctor 核验运行时快照的静态符号检查与隔离进程导入。
- `work-window-drain-and-auto-resume`（`ops/part-supervision`）：`work-window` 核验排班开闭和 CLI 形态 QA 指令，安装契约覆盖收尾状态。
