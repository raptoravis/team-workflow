# 安装与更新

MTW 安装器管理本机执行节点和项目工作流。管理员负责共享团队配置；成员只安装自己的节点。目标业务代码保留在原仓库，本机套件状态放在项目目录下 `.multica/cache/<仓库代号>`。

## 安装前

确认目标仓库已有可访问的 Git 远端和目标分支，本机可运行 `git`、Python、Multica CLI 及所选 Agent 引擎，并已获得工作区、项目的相应权限。若 CLI 尚未配置服务器，自托管环境先按 Multica CLI 的 `multica setup self-host` 接入；Cloud 由安装器交互引导或显式使用 `--setup-cloud`。登录由 CLI 打开浏览器完成，不要把 Token、密码放进命令行或文档。

安装技能包后，下面的示例在本仓库根目录运行。`<项目目录>` 是 Multica 项目的本地目录，`<目标仓库>` 是要处理的业务仓库。仓库代号由操作者选择，后续更新必须沿用同一个：

```text
python .agents/skills/multica-team-workflow --project-dir <项目目录> --repo-dir <目标仓库> --repo-code <仓库代号> --mode admin --team
```

先阅读预览中的工作区、项目、分支、节点、权限和计划改动。需要明确选择的项目或模型时，安装器会提示；自动化运行可加 `--non-interactive` 取得缺少的选项。确认后在原命令后加 `--apply`。首次安装的共享工作流密码由交互式提示设置，不在命令参数里传递。

成员在本人机器、本人 Multica 账号下使用相同的项目与仓库选择，改用 `--mode member`，不加 `--team`。若管理员限制了 Dispatch 调用权限或成员缺少所需节点权限，按预览提示由管理员处理。

已安装技能包若不在本仓库路径，使用其自身的 `__main__.py` 入口；可以先用 `--project-dir <项目目录> --list-sets` 查看缓存对应的仓库，再选择正确的 `--repo-code`。不要复制另一位成员的本机缓存或登录文件。

## 更新已有套件

沿用原来的项目目录、目标仓库和仓库代号，加 `--reuse` 预览更新。普通更新会保留未显式修改的模型、排班和授权选择；管理员完整更新默认启用项目 RSI，已明确停用的选择会保留。要立即刷新受管节点，可加 `--force`，它要求 `--reuse`，并会备份执行状态、保留在途 Run；仍需 `--apply` 才写入。仅刷新指定角色可用 `--refresh-nodes qa,test,dispatch`，同样先预览。

```text
python .agents/skills/multica-team-workflow --project-dir <项目目录> --repo-dir <目标仓库> --repo-code <仓库代号> --reuse
```

安装器的 `--mode cleanup` 表示卸载受管工作流，不是清理已结工单的工作树。工作树清理见[日常运行](operations.md#清理已结工单)。共享配置改动、密码接管和成员授权应在预览中核对实际范围；当前详细选项以 `wizard.py --help` 为准。

## 选择 QA 与交付权限

网页项目默认使用 `--qa-surface web`；纯 CLI 或技能仓库可设 `--qa-surface cli`，并维护目标仓库的 `.mtw/verify/SKILL.md`，用树外沙盒执行运行态验收。`--test-publish`、`--scan-publish`、`--verify-commit`、`--verify-push`、`--verify-merge` 等选项决定各角色能否提交、推送或合并；首次安装不要把预览中的默认拒绝误解为功能故障。CI 检查由 `--ci-mode` 与必要时的 `--ci-check` 指定，真实检查名以目标仓库为准。
