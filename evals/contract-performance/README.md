# 技能包测试

在仓库根目录运行完整 Python 契约测试：

```sh
python .agents/skills/multica-team-workflow/tests/contracts.py all --timings
```

性能预算为 180 秒，以 `Total including setup and cleanup` 为准，包含源文件快照、运行时校验、测试发现、执行及临时目录清理。默认使用最多 28 个工作进程；可通过 `-j N` 调整，`-j 1` 用于串行排查，`--progress` 显示已完成用例。具体耗时受机器资源影响。

2026-12-31 单机实测：Windows、Python 3.15.2、28 个工作进程，在已提交基线应用测试优化后，2518 项全部通过，无跳过，总耗时 103.84 秒。

`contract_costs.json` 保存全量实测的每类用例平均耗时，单位为秒。它只影响调度：较慢的用例先执行，已知轻量类每批最多 8 例，新增类默认逐例执行；同等成本交错安排。全部选中用例仍会执行，并核对数量。安装夹具在每个进程中复用一次真实的本机工具探测，每次渲染获得独立副本；工具发现和环境变化仍由 `test_execution_environment.py` 与 `test_wizard.WorkerEnvironmentRendering` 单独验证。

`core`、`install`、`admin` 为互不重叠的 Python 子集。Node 测试与仓库级审计、文档检查沿用 `.github/workflows/contracts.yml` 中的独立步骤。
