# 技能包测试

在仓库根目录运行完整 Python 契约测试：

```sh
python .agents/skills/multica-team-workflow/tests/contracts.py all --timings
```

性能目标为 60 秒，以 `Total including setup and cleanup` 为准，包含源文件快照、运行时校验、测试发现、执行及临时目录清理。默认使用最多 28 个工作进程；可通过 `-j N` 调整，`-j 1` 用于串行排查，`--progress` 显示已完成用例及失败详情。具体耗时受机器资源影响。

2026-12-31 单机实测：Windows、Python 3.15.2、28 个工作进程，本轮优化前 2589 项全部通过，总耗时 206.31 秒；优化后使用上述日常入口，2591 项全部通过，无跳过，总耗时 105.57 秒，减少约 49%；启用 `--progress` 的实测为 103.46 秒。当前尚未达到 60 秒目标。56 个进程的对照实验为 117.57 秒，因此保留默认 28 个进程。

`contract_costs.json` 保存每类用例平均耗时及明显较慢的单例耗时，单位为秒。它只影响调度：较慢的用例先执行，已知轻量用例每批最多 8 例，慢例单独执行，新增类默认逐例执行；同等成本交错安排。全部选中用例仍会执行，并核对数量。

安装、服务配置和清理策略测试使用各自目录中的最小有效运行时夹具，保留真实版本哈希、发布标记及清理校验；显式指定源码的调用仍走真实发布器。完整源码的冷发布、隔离导入、实际运行和清理由 `test_runtime_bundle.py`、`test_runtime_release.py` 和 `test_workflow.py` 覆盖。发布失败矩阵使用小型可导入包，真实执行语法、未定义名称、子进程导入和旧版本完整性检查。

安装夹具在每个进程中复用一次真实的本机工具探测，每次渲染获得独立副本；工具发现和环境变化仍由 `test_execution_environment.py` 与 `test_wizard.WorkerEnvironmentRendering` 单独验证。原生安装夹具每次更新使用与向导一致的 API session，更新之间重新读取。全量入口使用临时 Git 配置和空模板，关闭后台维护及临时仓库的持久化刷盘，退出后恢复进程环境；配置不写入开发者的 Git 设置。

`core`、`install`、`admin` 为互不重叠的 Python 子集。Node 测试与仓库级审计、文档检查沿用 `.github/workflows/contracts.yml` 中的独立步骤。

Worker 上下文另有离线基准，均不访问线上工单或模型：

```sh
python .agents/skills/multica-team-workflow/tests/benchmark_issue_flow.py
python .agents/skills/multica-team-workflow/tests/benchmark_autonomy.py
```

`text.worker_evidence` 对比同一审查票据的重复证据与无损引用；默认单位为字符，安装可选 `tiktoken` 后加 `--tokens` 使用 `o200k_base` 计数，不能将字符减少比例当作线上 token 节省比例。`preview_peak` 对比旧版全量分行与按需分行的峰值内存，保留相同脱敏规则和输出。2026-12-31 本机对 2,300,011 字符、显示 20 字符的样本实测，峰值内存由 7,102,137 降至 3,101 字节；九次耗时中位数由 3.4012 ms 降至 0.0038 ms。该收益仅对应大段多行文本的预览，不代表调度或修复全流程提速。

`test_autonomy_efficiency.py` 覆盖并发权限变更时双方读取必须重新取数、置顶诊断不被新 bot 状态挤掉、已采纳回答不在末尾两条时最多扩读至 16 条，以及扩读失败仍保留最近证据。无法取到答案时明确标记缺口；工单原始证据保持完整，`metadata_refs` 只压缩展示。四项针对既有代码的回归验证均在修改前失败、修改后通过。
