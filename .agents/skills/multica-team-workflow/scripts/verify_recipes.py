"""Installed task recipes. Selection is guidance, never execution authorization."""
from pathlib import Path
import re

import qa_paths
from native_contract import valid_sha

PORTRAIT_ISSUE = "01a2c15d-8663-7663-865a-ab804be54ab1"
PORTRAIT_BASE = "ce8450cc91293e773ec56c4893e931e76ff5ef49"
PORTRAIT_TREE = "e2885d0cb6ccbde65d26f5ae6aa3d9c21887dde1"
PORTRAIT_FILES = ("frontend/src/free-roam/mobile/MobilePortrait.tsx",
                  "frontend/tests/unit/components/SceneCharacterVideo.test.tsx")
PORTRAIT = (
    "仅 DOKI-521 一阶段原作品复验。先完成标准检查，在登记候选工作树启动 Verify Skill 隔离栈并核对 Doctor。"
    "从 __SCRIPTS__/doki_candidate.mjs 导入 openCandidateQA，执行 "
    "const qa=await openCandidateQA(工单UUID,本次Run的UUID,隔离栈的绝对stateDir)。"
    "入口独占原 QA 槽位 1。使用 qa.page，设置 390×844，const card=await qa.openWorks()，"
    "执行 await qa.playOriginal(card) 进入 QA · Escape from Manhattan，跳过序章，进入 Floor 81。"
    "在 Richard Vance 的对话画面记录头脸参照，点 Scene 回到舞台。"
    "待画面稳定后调用 await qa.capturePortrait('scene')，切换简中并关闭设置后调用 'zh'，刷新并恢复舞台后调用 'reload'。"
    "同一浏览器调整到 320×568，恢复英文，重新打开对话返回 Scene，重复上述三步。"
    "每步保存返回的测量值和当前页面截图，对照对话逐图独立审查头顶、眼口及操作区，"
    "用 await qa.check() 复核六组证据和候选身份。任一缺证不得通过。"
    "禁止改稿、发布、改存档或改用其他作品和模拟立绘。finally 关闭 qa.browser 并清理隔离栈。"
)


def portrait_candidate(issue, candidate, paths):
    return (issue.get("id") == PORTRAIT_ISSUE and issue.get("identifier") == "DOKI-521"
            and candidate.get("base") == PORTRAIT_BASE and candidate.get("tree") == PORTRAIT_TREE
            and sorted(paths) == sorted(PORTRAIT_FILES))

MEDIA = (
    '仅 DokiWorlds dev 一阶段私有草稿素材 CORS 候选，标准检查照常执行。'
    '在原登记工作树启动 Verify Skill 隔离栈，核实 Doctor，使用已启动的前端回环地址。'
    '通过 __SCRIPTS__/doki_candidate.mjs 导入 openCandidateQA，执行 const qa=await openCandidateQA(工单UUID,本次Run的UUID,隔离栈的绝对 state-dir)。'
    '先设定 qa.page 的竖屏尺寸，执行 const card=await qa.openWorks()。'
    '入口按原稿指纹和编辑链接唯一匹配作品卡。'
    '执行 await qa.playOriginal(card) 点击作品卡的 Play 按钮并核对目标稿件，勿自行等待旧版链接或重放点击。'
    '390×844 Continue 后同页切到 1440×900，检查素材渲染、播放与控制台，先记录 await qa.check() 媒体证据，再执行 await qa.returnToEditor() 等待桌面布局、关闭遮挡后用键盘打开 Playtest 工具栏并回到原稿，核对编辑器。'
    '失败时记录脱敏失败阶段。'
    '勿手拼嵌套 details 选择器。'
    '记录 await qa.check() 的候选树、媒体响应和异常，单列统计。'
    'finally 关闭 qa.browser 并清理隔离栈。'
    '不得将账号凭据交给候选服务，不得用其他草稿或仅单测替代。'
)

PINNED = (
    '仅 DOKI-330（私有草稿 proj_dbf8560c00d89294 固定版本 pv_566deca815bd47a7a736d2e45660d28a，已审树 dd33ad550c698fc467d50189423e61e08ea007a8）一、二阶段复验：二阶段逐个执行 stage2-target 指定的专项回放，核对 verifiedMergedCommit 与 merged、verifiedTarget 与 target、verifiedTree 与 tree。'
    '完成标准预检与门禁后，用当前 Run UUID 与 testbot_deploy.py --qa-repo 返回的完整本地部署 SHA，通过 __SCRIPTS__/doki_qa.mjs 导入 verifyDoki330PinnedDraft，执行 const proof=await verifyDoki330PinnedDraft(仓库路径, runId, sha)。'
    '入口独占锁定 QA 槽位 1，以受管只读方式通过真实后端与正式 UI 核验所有权、版本清单与 baseline/contentHash 哈希，在一次性隔离目录对照复现基线 422，再用本阶段目标（一阶段已审候选树，二阶段当前实测提交）完成工具文案保存、NPC/场景/关系/标题保留、NPC 字段省略与显式清空、409/422 守卫及四类读回面验证，最后复核真实私稿未变。'
    '勿用 reconnect、doki_candidate.mjs 或手写无鉴权 fetch，不得输出凭据或私稿原文。'
)

ORIGINAL = (
    '仅 DOKI-321（原审查树 ec7402d51601924fd755185388606af52171b6c8，独占 QA 槽位 2《退票單上的妹妹》存档 2）一阶段复验：保留原只读入口 originalSaveIssue/inspectOriginalSave，完成标准预检与门禁后，在原登记工作树启动 Verify Skill 隔离栈并核实 Doctor，用当前 Run UUID、testbot_deploy.py --qa-repo 返回的完整本地部署 SHA 与隔离栈绝对 state-dir，通过 __SCRIPTS__/doki_qa.mjs 导入 openDoki321CandidatePlay，执行 const qa=await openDoki321CandidatePlay(仓库路径, runId, sha, stateDir)。'
    '入口仅对白名单同源业务请求代发真实 QA 槽位 2 凭据，候选前端仅持随机占位 session；'
    '先记录 await qa.readOriginalSaveSummary()，在 qa.page 访问 `${qa.origin}/home` 选回《退票單上的妹妹》存档 2 进入游戏，在既有正常 QA 游戏范围内执行真实 POST /api/game/action 推进至下一条目标，使用浏览器返回 `/home` 并重选同一存档 2，确认旅程卡无需手动刷新即显示新目标且无横向溢出，再核对 await qa.readOriginalSaveSummary()、qa.actionReceipts() 与 qa.blocked 统计，finally 关闭 qa.browser 并清理隔离栈。'
    '禁止删档、恢复或覆盖备份、私稿编辑、发布、付费、换合成存档或以静态单测替代实玩目标推进，不得输出凭据。'
)


def select(repository, branch, issue, stage, candidate, *, paths=()):
    """Called only after native Verify gates; fixed adapters still reauthorize."""
    if ((repository, branch) != qa_paths.DOKI or not isinstance(candidate, dict)
            or not all(valid_sha(candidate.get(k)) for k in ("base", "tree"))):
        return []
    from isolated_qa import DOKI_321_ISSUE, DOKI_321_BASE, DOKI_321_TREE
    from isolated_qa import DOKI_330_ISSUE, DOKI_330_BASE, DOKI_330_TREE, DOKI_330_CASE

    identity = (issue.get("id"), candidate["base"], candidate["tree"])
    chosen = None
    if issue.get("id") == PORTRAIT_ISSUE:
        if stage == "mtw:verify:stage-1" and portrait_candidate(issue, candidate, paths):
            chosen = ("doki-mobile-portrait", PORTRAIT)
    elif issue.get("id") == DOKI_330_ISSUE:
        if (identity == (DOKI_330_ISSUE, DOKI_330_BASE, DOKI_330_TREE)
                and stage in ("mtw:verify:stage-1", "mtw:verify:stage-2")):
            chosen = (DOKI_330_CASE, PINNED)
    elif issue.get("id") == DOKI_321_ISSUE:
        if identity == (DOKI_321_ISSUE, DOKI_321_BASE, DOKI_321_TREE) and stage == "mtw:verify:stage-1":
            chosen = ("doki-321-original-play", ORIGINAL)
    elif stage == "mtw:verify:stage-1":
        files = set(paths)
        if files & {"frontend/internal-worlds/worlds.py", "backend/app/authoring_cli/h5_upload.py",
                    "backend/app/authoring_cli/h5_release.py"}:
            chosen = ("h5-storage-matrix", (
                '在原候选的受管隔离环境导入 __SCRIPTS__/h5_storage_matrix.py 的 cases/evaluate，'
                '用同一份 144 例矩阵对照 BASE 与候选，分别接入旧收件、新私稿和送审实际筛查入口。'
                'allow 仅代表静态准入，deny_or_review 不得放行；全部执行并一次汇总所有不符项，'
                '把历次退回样例累计进入产品参数化测试。补禁存储实玩、重开、更新及账号/作品隔离；'
                '静态矩阵不代替 HTTP 与浏览器验收，也不授权修改发布或隔离策略。'))
        media = {"frontend/src/app/ui/playtest-media/route.ts", "frontend/src/lib/playtest-media.ts"}
        if (media <= files and all(p in media or re.fullmatch(
                r"frontend/(?:src/(?:components|free-roam/ui)|tests/unit)/[\w/-]+(?:\.test)?\.tsx?", p)
                for p in files)
                and len(re.findall(r"私有草稿「(QA · [^」\r\n]{1,80})」（槽位 ([123])，稿件指纹前十位 `([a-f0-9]{10})`）",
                                   issue.get("description") or "")) == 1):
            chosen = ("doki-candidate-media", MEDIA)
    if not chosen:
        return []
    name, content = chosen
    return [dict(name=name, version=1, instructions=content.replace("__SCRIPTS__", Path(__file__).resolve().parent.as_posix()))]
