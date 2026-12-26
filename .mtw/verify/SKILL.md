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

## Evidence

取证文件统一保存在树外独立的 `$EVIDENCE_DIR`（不得放在代码仓库内或 `$SANDBOX_DIR` 内部）：
- `$EVIDENCE_DIR/verify-summary.json`：汇总所有旅程的通过状态、耗时、测试基线 SHA 与快照版本哈希。
- `$EVIDENCE_DIR/journey-*.json`：每条旅程的通过状态、耗时和观测结果，包括预览平台写入数、模块发现结果或工作窗口状态。

## Cleanup

销毁本次 `$SANDBOX_DIR` 沙盒目录（含只读 Git pack 对象文件），并核实树外 `$EVIDENCE_DIR/verify-summary.json` 证据在清理后依然完整留存：

```bash
python .mtw/verify/scripts/sandbox_harness.py cleanup --repo-dir . --sandbox-dir "$SANDBOX_DIR" --evidence-dir "$EVIDENCE_DIR"
```

## Helpers

- `.mtw/verify/scripts/sandbox_harness.py`：零凭据离线沙盒生命周期与端到端 CLI 旅程驱动脚本（支持 `launch`、`doctor`、`drive`、`cleanup` 四个子命令）。

## Features

功能 ID 以 [功能目录索引](../features/index.json) 及其分片为准。

- [安装装配与权限门禁](../features/setup/part-install.json) 中的 `wizard-admin-member-provisioning`、`cli-qa-surface-and-zero-pollution` 和 `immutable-runtime-bundle-release` 对应管理员安装预览、CLI 形态适配和运行时快照自检。
- [探索测试与质量审计](../features/qa/part-explore.json) 中的 `explore-zero-token-probes-and-qa-rotation` 对应探索审计。
- [巡检守护与飞书通知](../features/ops/part-supervision.json) 中的 `work-window-drain-and-auto-resume` 对应工作窗口契约。
- [独立工作流与契约工具](../features/tools/part-rsi.json) 中的 `hermetic-offline-verify-sandbox` 对应沙盒生命周期和证据保留。
