# 自托管 Multica 成员接入

这页恢复原来的 `yunxing.ccwu.cc` 接入指南，面向**加入已有自托管实例的成员**。`https://yunxing.ccwu.cc` 是历史配置示例；实例是否仍在线、是否开放注册以及当前 API / Web 地址，应先向工作区管理员确认。下文用 `<API地址>`、`<网页地址>` 表示管理员确认的值；两者可能相同，也可能分属不同域名。此页不负责部署服务端，服务端安装见 [Multica 官方自托管指南](https://github.com/multica-ai/multica/blob/main/SELF_HOSTING.md)。

## 先获得工作区访问权

向管理员提供自己的登录邮箱，请管理员邀请你加入目标工作区，并确认要使用的项目、仓库和分支。登录后看不到项目时，先检查是否接受了邀请以及当前打开的实例地址；不要通过新建同名工作区替代邀请。

## 使用 Multica Desktop

从管理员给出的网页入口或 [Multica Releases](https://github.com/multica-ai/multica/releases) 安装 Desktop。Desktop 的服务器配置是用户目录下的 `.multica/desktop.json`，与 CLI 的 profile 配置分开。最少只需 `schemaVersion` 和后端 `apiUrl`；如果网页、WebSocket 地址不能由 API 地址推导，再显式添加 `appUrl` 和 `wsUrl`。配置格式见 [Desktop 官方说明](https://github.com/multica-ai/multica/blob/main/apps/docs/content/docs/desktop-app.mdx#connecting-to-a-self-hosted-instance)。

Windows PowerShell 示例（用管理员确认的后端地址替换占位符）：

```powershell
$dir = Join-Path $env:USERPROFILE '.multica'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$json = '{"schemaVersion":1,"apiUrl":"<API地址>"}'
[System.IO.File]::WriteAllText((Join-Path $dir 'desktop.json'), $json)
```

macOS / Linux 可在 `~/.multica/desktop.json` 写入同样的 JSON。若沿用历史单域名实例，`apiUrl` 的历史值为 `https://yunxing.ccwu.cc`，但应先用管理员确认的现行地址替换。保存为无 BOM 的 UTF-8，完全退出并重启 Desktop，再登录并接受邀请。Desktop 找不到文件时会连接默认 Cloud；文件格式错误时会显示配置错误。要切回 Cloud，移走该文件并重启 Desktop。

只需网页或 Desktop 访问时，到这里即可。若要在本机运行 Agent，先安装并登录所选 Agent CLI，在 Multica 的 **Team → Runtimes** 检查本机 Runtime。Desktop 管理自己的 daemon profile；如果还要运行独立 CLI daemon，先核对目标实例和 Runtime，避免把同一套工作流错误地绑定到另一个 profile。

## 使用 Multica CLI

需要命令行或在本机安装 MTW 成员节点时，先按 [CLI 安装说明](https://github.com/multica-ai/multica/blob/main/CLI_INSTALL.md)安装 CLI。以下命令为自托管实例配置单独的 `yunxing` profile；`<API地址>` 与 `<网页地址>` 由管理员提供：

```text
multica setup self-host --profile yunxing --server-url <API地址> --app-url <网页地址>
multica --profile yunxing auth status
multica --profile yunxing daemon status
```

`setup self-host` 会保存地址、引导登录并启动 CLI daemon。若 Desktop 已经在同一实例提供所需 Runtime，先核对两个 profile 的节点归属，再决定是否保留 CLI daemon。CLI 已配置正确地址但登录失效时，按 [CLI 官方说明](https://github.com/multica-ai/multica/blob/main/CLI_INSTALL.md#step-3-connect-to-multica)重新登录。不要把一次性验证码或 Token 写入工单、配置样例和命令参数。

## 安装 MTW 成员节点

在本人账号下取得目标仓库，在仓库内的技能包入口预览成员安装。下例从本仓库根目录运行；`<项目目录>`、`<目标仓库>`、`<仓库代号>` 由管理员按这套安装提供，后续更新沿用同一代号：

```text
python .agents/skills/multica-team-workflow --project-dir <项目目录> --repo-dir <目标仓库> --repo-code <仓库代号> --mode member --profile yunxing
```

确认预览指向正确的工作区、项目、分支、账号和本机 Runtime 后，才追加 `--apply`。更新时沿用这些参数并加 `--reuse`。当前缓存套件可用技能包入口的 `--project-dir <项目目录> --list-sets` 查询。管理员安装与权限选项见[安装与更新](setup.md)。

如果预览提示找不到项目，先用 `multica --profile yunxing auth status` 核对登录实例，再检查邀请和项目权限。若 Desktop 报配置错误，核对 `desktop.json` 的文件名、编码及 API 地址；网页可登录但 CLI 失败时，分别检查 CLI profile 的 API / Web 地址，不要用 Desktop 配置代替 CLI 配置。

## 可选：管理员配置飞书提醒

飞书群提醒属于 MTW 安装范围，由当前套件管理员在正确的 `<状态目录>` 下预览配置。`feishu_notify.py --state-dir <状态目录> --setup-guide` 提供引导；应用配置须显式加 `--apply`。若已启用 Generalbot，可用 `--general` 配置其专用推送，并用 `--sync-members` 核对工作区成员映射。当前参数、凭据输入方式和事件开关以 `feishu_notify.py --help` 为准；不要把应用密钥放进文档或命令行。
