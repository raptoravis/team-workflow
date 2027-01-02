# 安装与更新

MTW 安装器管理本机执行节点和项目工作流。管理员负责共享团队配置；成员只安装自己的节点。目标业务代码保留在原仓库，本机套件状态放在项目目录下 `.multica/cache/<仓库代号>`。

## 安装前

确认目标仓库已有可访问的 Git 远端和目标分支，本机可运行 `git`、Python、Multica CLI 及所选 Agent 引擎，并已获得工作区、项目的相应权限。若 CLI 尚未配置服务器，自托管环境先按[自托管成员接入](yunxing-onboarding.md)配置；Cloud 由安装器交互引导或显式使用 `--setup-cloud`。登录由 CLI 打开浏览器完成，不要把 Token、密码放进命令行或文档。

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

### 成员节点的旧运行包

同步成员节点时，安装器先核对新包和节点指令，再按同一套件的发布回执检查历史绑定。仅当节点空闲、近期任务均已结束、旧包归属和文件摘要一致时，才解除已替换的运行包绑定。忙碌时保留旧包，等下一次空闲同步再检查。其他技能、工作区中的运行包原件和本机工作树都会保留。缺少历史回执的旧绑定需要单独核实。

### 成员节点的实际执行验收

同步回读只证明服务器上的包与绑定一致。需要确认远端实际加载新包时，使用 `member_acceptance.py`，由原安装管理员选择独立的证据目录，先预览：

```text
python .agents/skills/multica-team-workflow/scripts/member_acceptance.py start --state-dir <套件状态目录> --evidence-dir <本次证据目录>
```

默认选择当前签名登记的全部成员节点；重复加 `--agent UUID` 可限定节点。脚本从发布回执读取实际 release、解释器和技能包，核对在线、空闲、节点设置、附件与完整包摘要。目前支持受管 POSIX 成员节点，不硬编码机器、角色数量、发布版本或文件数。明确授权本次远端执行后，在同一命令后加 `--apply`，验密后为每节点创建并触发一次无定时器的 `run_only` 验收，不改变业务票据、节点指令或排班。

```text
python .agents/skills/multica-team-workflow/scripts/member_acceptance.py status --state-dir <套件状态目录> --evidence-dir <本次证据目录>
python .agents/skills/multica-team-workflow/scripts/member_acceptance.py finish --state-dir <套件状态目录> --evidence-dir <本次证据目录>
```

`status` 只读取服务，按序号保存增量工具证据。`finish` 默认预览。所有节点都已结束或确认未触发后，执行 `finish --apply` 会自动暂停并删除本次验收的临时自动化。脚本逐条核对规则归属、触发器和运行记录，遇到活动 Run、来源不明或规则被改动时停止清理。其他会话的规则和正式排班保持不变。

清理后，Multica 保留运行历史。证据目录中的 `acceptance.json` 记录各节点的验收结果、规则 ID 和清理状态。`deleted: true` 表示已确认规则从列表移除。已结束的失败验收也会清理，失败证据保留，退出码为 2。

如果收尾中断或删除结果未确认，沿用原证据目录运行 `status`，再执行 `finish --apply`。脚本会先回读删除结果，跳过已清理的规则。不要重新执行 `start` 或更换目录重试，以免重复触发验收。

成员包和管理员探针逐字节相同时，验收命令只携带预期摘要。节点先核对实际文件路径、大小和摘要，再执行刚核验的内容。旧包缺少同版探针时，使用带引号 heredoc 携带透明的管理员探针全文。两条路径执行相同检查。运行中尚无完整回执时继续记录进度，任务退出最近一页后按游标查找。已请求触发但暂时查不到任务时，保留现场，后续只回查同一会话。

通过条件包括真实节点、Runtime 与任务身份一致，bootstrap 成功，固定探针来自完整不可变 release，被测模块摘要一致，工具命令及成功退出证据完整，没有额外执行或截断。模型总结、附件一致、空检查集或单独的 completed 状态均不能代替这些证据。固定探针以合成数据检查容量中间峰值、真实交接和已消费恢复 dry-run、排障指引选择及补测指引路径，不调用平台 I/O，也不代表业务工单重新验收或真实平台交接。报告中的物理主机指纹用于区分节点数与主机数。

节点收到透明探针全文，使用带引号的 heredoc 执行；验收器逐字核对源码，仍拒绝追加命令、改写断言或未加引号的分隔符。控制端已核验授权和规则归属，节点无需再次读取自动化配置；额外查询及截断输出仍会使本轮验收失败，必须保留失败报告并收尾后再查证重测。

身份以控制端读取的真实任务、节点和 Runtime 绑定为准，配合本轮 challenge 和工具输出交叉核验。探针不读取或输出环境中的身份标识，也不读取其他环境变量；这不会放宽节点既有凭据保护规则。回执中的 `agent` 来自控制端参数，不能单独当作身份已核验的证据。

## 选择 QA 与交付权限

网页项目默认使用 `--qa-surface web`；纯 CLI 或技能仓库可设 `--qa-surface cli`，并维护目标仓库的 `.mtw/verify/SKILL.md`，用树外沙盒执行运行态验收。`--test-publish`、`--scan-publish`、`--verify-commit`、`--verify-push`、`--verify-merge` 等选项决定各角色能否提交、推送或合并；首次安装不要把预览中的默认拒绝误解为功能故障。CI 检查由 `--ci-mode` 与必要时的 `--ci-check` 指定，真实检查名以目标仓库为准。

### 为其他仓库启用受管 QA

仓库管理员在目标分支提交以下配置。示例使用 `github.com/example/app` 的 `staging` 分支。仓库身份和分支必须与安装记录一致。

在 `.mtw/project.json` 中声明项目能力，已有项目保留其他仍在使用的能力。

```json
{
  "format": "mtw-project-v1",
  "repository": "github.com/example/app",
  "branch": "staging",
  "capabilities": ["qa_cases", "checks"]
}
```

在 `.mtw/qa/adapter.json` 中登记项目测试。每个用例按顺序执行 1 至 12 步，`timeout` 单位是秒。用例名使用字母、数字、下划线或连字符。项目的功能清单若已声明 `qa_cases` 能力，需要在 `.mtw/features/index.json` 中引用 `"project": ".mtw/project.json"` 和 `"qa_cases": ".mtw/qa/cases.json"`。在后者的 `guides` 中按功能和路径说明何时使用该用例。

```json
{
  "format": "mtw-qa-adapter-v1",
  "repository": "github.com/example/app",
  "branch": "staging",
  "adapter": "project",
  "mode": "managed",
  "cases": {
    "smoke": [
      {"argv": ["node", "--test", "tests/smoke.test.mjs"], "timeout": 90}
    ]
  }
}
```

安装管理员在运行节点的受信任 `checks.json` 中使用 `executor: host`，把逐项核准的参数数组加入 `allowed_commands`，例如 `[["node", "--test", "tests/smoke.test.mjs"]]`。保留已有的必跑检查。只批准可信仓库的命令，测试代码继承运行节点的操作系统权限，临时目录不提供网络或系统级隔离。

QA 根据接单指引核实远端分支 SHA，再用受管入口执行指定用例。入口在独立临时目录导出该提交，排除环境文件、私钥文件和本地未提交内容。执行前逐条核对授权，结束后复查分支与授权。项目检查不使用 Doki 登录态，结果仅证明该版本的源码检查。真实部署验收仍须遵循项目验证指南。
