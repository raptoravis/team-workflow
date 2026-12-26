# Multica 自托管（yunxing.ccwu.cc）成员接入指南

本指南面向需要加入自托管 Multica（`https://yunxing.ccwu.cc`）项目并使用 **Multica Desktop**（以及可选命令行 CLI / `mtw`）的团队成员。

---

## 开始前确认

- **先由管理员邀请**：请先向管理员提供你的登录邮箱，由管理员在目标工作区的 **Settings → Members → Invite** 中发出邀请。
  > 当前实例开放个人邮箱注册，但限制仅管理员可创建工作区；接受邀请后即可看到对应的工作区和项目。
- **网页端备用**：任何时候都可以直接在浏览器访问 `https://yunxing.ccwu.cc`（如果本机同时需要用 Multica Cloud，可一个用桌面端、一个用浏览器）。

---

## 一、配置并使用 Multica Desktop（必做，3 步完成）

### 第 1 步：安装 Multica Desktop

打开 `https://yunxing.ccwu.cc`，在登录页底部点击 **Download**（或前往 [Multica Releases](https://github.com/multica-ai/multica/releases)）下载并安装对应系统（Windows / macOS）的客户端。

### 第 2 步：写入客户端配置文件 `~/.multica/desktop.json`

Multica Desktop 通过用户目录下的 `.multica/desktop.json` 决定连接的服务器地址。请按自己的操作系统在终端复制执行对应命令：

#### Windows（PowerShell）

```powershell
$dir = Join-Path $HOME ".multica"
New-Item -ItemType Directory -Force -Path $dir | Out-Null
[IO.File]::WriteAllText((Join-Path $dir "desktop.json"), '{"schemaVersion":1,"apiUrl":"https://yunxing.ccwu.cc","wsUrl":"wss://yunxing.ccwu.cc/ws","appUrl":"https://yunxing.ccwu.cc"}')
```

> 说明：不要用 Windows PowerShell 5.1 的 `Set-Content -Encoding UTF8` 直接写入，它会附带 UTF-8 BOM 导致桌面端解析 JSON 失败；上面命令会写入标准的无 BOM UTF-8 文件。

#### macOS / Linux（Terminal）

```bash
mkdir -p ~/.multica
cat > ~/.multica/desktop.json <<'EOF'
{
  "schemaVersion": 1,
  "apiUrl": "https://yunxing.ccwu.cc",
  "wsUrl": "wss://yunxing.ccwu.cc/ws",
  "appUrl": "https://yunxing.ccwu.cc"
}
EOF
```

### 第 3 步：重启 Multica Desktop 并登录

1. 如果 Multica Desktop 已经打开，请**完全退出**（Windows 需右键右下角系统托盘图标点退出；macOS 按 `Cmd + Q` 退出），再重新启动。
2. 输入你的邮箱，点击继续，前往邮箱查收一次性登录验证码完成注册/登录。
3. 登录后接受管理员发送的工作区邀请，即可进入对应 Project。

---

## 二、在本机运行 AI Agent（Runtime）

- 如果你需要在自己电脑上运行 AI Agent，先按需安装对应的本机 CLI（例如 `claude`、`codex`、`agy` 等）并确保命令在 `PATH` 中可用。
- 登录 Multica Desktop 后，桌面端会自动拉起专属的后台 daemon（隔离在 `~/.multica/profiles/desktop-yunxing.ccwu.cc/`），自动检测本机已安装的 Agent CLI 并将你的电脑注册到工作区的 **Team → Runtimes**。
- **仅使用 Multica Desktop 时，不需要再手动安装或执行 `multica setup self-host`。**

---

## 三、可选：使用 `multica` CLI 或接入 `mtw` 工作流

仅当你需要在命令行调用 `multica`，或作为成员安装 `mtw`（`multica-team-workflow`）套件时，才执行本节步骤。

### 1. 安装 `multica` CLI

- **macOS / Linux**：
  ```bash
  brew install multica-ai/tap/multica
  ```
- **Windows（PowerShell）**：
  ```powershell
  irm https://raw.githubusercontent.com/multica-ai/multica/main/scripts/install.ps1 | iex
  ```

### 2. 接入自托管服务器

如果你本机**同时使用 Multica Cloud**，建议用独立 `--profile yunxing` 隔离配置（只用自托管则可省略 `--profile yunxing`）：

```bash
multica setup self-host --profile yunxing --server-url https://yunxing.ccwu.cc --app-url https://yunxing.ccwu.cc
```

### 3. 避免与 Multica Desktop 重复运行 Daemon

`multica setup self-host` 会自动启动一个 CLI daemon。如果你同时在使用连到 `yunxing.ccwu.cc` 的 Multica Desktop，建议停掉这个 CLI daemon，统一由 Desktop 内置的 daemon 承接任务：

```bash
multica --profile yunxing daemon stop
```

> 停掉该 daemon 后，`multica --profile yunxing ...` 与 `mtw` 的 API 调用依然完全正常。
>
> **管理员套件特别注意**：
> - `mtw` 管理员套件会自动装配零 Token 的 `mtw:Patrol-*` 与 `mtw:Watchdog-*` 自定义 Runtime Profile，它们绑定在安装时对应的 `daemon_id` 下。本机请只保留**一个**连接目标 `yunxing.ccwu.cc` 的 daemon（不要同时运行默认 profile、CLI `--profile yunxing` 与 Desktop 多个重复 daemon 争抢同一个 Runtime）。
> - 在 Windows 上若需手动启动/重启常驻 daemon，请确保进程使用持久化用户临时目录（`%LOCALAPPDATA%\Temp`），不要在会随会话销毁的临时目录环境（如 Agent harness 的 `acp-temp`）中直接拉起常驻 daemon（通过 `wizard.py` 或 `general_patrol_setup.py` / `watchdog_setup.py` 启动/重启时会自动清洗为持久临时目录）。

### 4. 接入 `mtw` 成员模式（如项目使用）

在本地克隆目标代码仓库后，按管理员提供的参数以成员模式预览并安装（先预览，确认无误后再加 `--apply`）：

```bash
python .agents/skills/multica-team-workflow/scripts/wizard.py \
  --non-interactive \
  --mode member \
  --profile yunxing \
  --repo-dir "<本地目标仓库路径>" \
  --state-dir "<本地缓存目录>"
```

安装完成后，`profile: "yunxing"` 会保存在缓存目录中，后续 `--reuse` 更新或清理 worktree 会自动沿用该 profile。

---

## 四、常见问题

### 1. 如何切回 Multica Cloud？
将 `~/.multica/desktop.json` 改名（例如改为 `desktop.json.yunxing`）或删除，然后完全退出并重启 Multica Desktop，即可恢复连接官方 Multica Cloud（`https://multica.ai`）。

### 2. 需要同时查看 Multica Cloud 和 `yunxing.ccwu.cc` 怎么办？
Multica Desktop 同一时刻只能连接一个服务端。推荐组合：
- **Multica Desktop** 连接其中一个常用环境；
- **浏览器**（Chrome / Edge，也可使用“将此站点安装为应用”独立窗口）打开另一个环境。

### 3. 收不到登录验证码邮件怎么办？
- 先检查邮箱的**垃圾邮件 / 广告邮件**文件夹；
- 若几分钟仍未收到，联系管理员查看服务端发信日志。

### 4. 登录后提示无法创建工作区？
这是正常限制（仅管理员可建工作区）。请联系管理员在目标工作区的 **Settings → Members** 中向你的登录邮箱发送邀请，刷新页面接受即可。

### 5. Desktop 启动报 `Invalid desktop.json`？
检查 `~/.multica/desktop.json` 是否为合法 JSON 且保存为 **UTF-8（无 BOM）**，或者重新执行本文“第 2 步”的命令覆盖生成。

### 6. `wizard.py --reuse` 报找不到已缓存的 Workspace / Project？
通常是因为默认 `multica` 配置切换到了另一个服务端，而旧缓存未显式保存 `profile`。先运行 `multica config show` 核对当前服务端，再显式传入 `--profile <名称>`（如 `--profile desktop-api.multica.ai` 或 `--profile yunxing`）重试。

### 7. 管理员如何配置飞书群聊提醒与 General 专用飞书推送？
请由原安装管理员在对应工作区执行配置。切换应用后，运行 `feishu_notify.py --state-dir "<缓存目录>" --sync-members --apply` 可同步当前应用的成员映射，原应用的绑定会保留。若提示机器人身份校验失败，请核对本套 Generalbot 的名称与飞书应用名。

- **General 专用飞书推送（推荐优先配置）**：先用 `wizard.py --reuse --general-notify --apply` 开启开关，再运行 `python .agents/skills/multica-team-workflow/scripts/feishu_notify.py --state-dir "<缓存目录>" --general --enable --app-id <cli_...> --app-secret-stdin --chat-id <oc_...> --apply`（Windows 下自动使用 DPAPI 加密凭据并校验机器人应用名与 `mtw:General-*` 一致）。配置启用后，Dispatchbot 与 Watchdog 的人工介入、阻塞告警与阻塞解除通知也会自动优先由 `mtw:General-*` 机器人身份发出（并自动解析该应用的成员 `open_id` 映射），让 `mtw:Issue-*` 专注收单对话。
- **人工干预群聊提醒（成员映射、事件开关或无 Generalbot 时的回退通道）**：运行 `python .agents/skills/multica-team-workflow/scripts/feishu_notify.py --state-dir "<缓存目录>" --setup-guide`（或传入 `--app-secret-stdin` 避免凭据出现在命令行）。
