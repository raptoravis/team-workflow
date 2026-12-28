仓库：Multica 团队工作流技能包（`.agents/skills/multica-team-workflow`），面向用户的文本用中文。
- 验证：`python .agents/skills/multica-team-workflow/tests/contracts.py all`（也可单跑 `core|install|admin`，默认按 CPU 并行，`-j 1` 串行、`--timings` 看最慢分片）。
- 脚本的参数与行为以代码和 `--help` 为准，不要凭记忆；改了行为就改测试。
- 不得披露任何凭据；密码不得出现在命令行或聊天里；提交、推送、合并分别需要用户授权。
- 通过对话直接修改本仓库且不涉及 Multica 工单时，由执行任务的 coding agent 根据实际情况选择工作目录和分支。用户有明确要求时，以用户要求为准。
- 执行 Multica 工单或修改所管理目标仓库的受版本控制文件时，先创建或核实本任务的独立 Git worktree，并在该目录内编辑、运行测试。此时主工作目录仅用于定位与只读检查。相关的人工协助、凭据清理和临时补救也遵守此规则。不得借用活动工单 worktree，需另建人工修复 worktree。
- 已有误写须先确认归属、备份并校验迁移，禁止整体 reset、stash 或清理未知改动。
