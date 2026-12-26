仓库：Multica 团队工作流技能包（`.agents/skills/multica-team-workflow`），面向用户的文本用中文。
- 验证：`python .agents/skills/multica-team-workflow/tests/contracts.py all`（也可单跑 `core|install|admin`，默认按 CPU 并行，`-j 1` 串行、`--timings` 看最慢分片）。
- 脚本的参数与行为以代码和 `--help` 为准，不要凭记忆；改了行为就改测试。
- 不得披露任何凭据；密码不得出现在命令行或聊天里；提交、推送、合并分别需要用户授权。
