"""Installed task recipes. Selection is guidance, never execution authorization."""
from pathlib import Path
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter

import project_policy as policy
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


PUBLIC_IMAGE_FILES = frozenset({
    "frontend/src/free-roam/ui/image-cache.ts",
    "frontend/src/free-roam/ui/image-delivery.tsx",
})
PUBLIC_IMAGE_FIXTURE = (
    "公开剧本匿名图片 CORS 一阶段复验。标准检查照常执行，先读 Dev 提审评论的夹具、公开映射来源和复建步骤。"
    "在原登记候选工作树使用零 dotenv 的 Mode A，在首次浏览器复现前核对 Doctor 与发行夹具。"
    "仅在本轮临时 SQLite 登记 public Pack 和 published PackVersion，核对剧本 ID、内容版本及 contentHash，"
    "参照 backend/tests/test_launch_promo.py 的 game 夹具，用 content_repository.remember_version 装入同版内容及公开素材映射。"
    "只有 pack.json 或 Doctor 就绪仍可能缺发行记录。用授权范围内的同版公开映射，缺失时记录具体缺项。"
    "用全新匿名浏览器按原条件验证进场、动作目录（若为本单验收项）、原失败图片解码及其请求和控制台。"
    "保留实际媒体请求和响应，记录独立的传输失败类别，结束后清理本轮隔离资源。"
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


H5_STORAGE = (
    '在原候选的受管隔离环境导入 __SCRIPTS__/h5_storage_matrix.py 的 cases/evaluate，'
    '用同一份 144 例矩阵对照 BASE 与候选，分别接入旧收件、新私稿和送审实际筛查入口。'
    'allow 仅代表静态准入，deny_or_review 不得放行；全部执行并一次汇总所有不符项，'
    '把历次退回样例累计进入产品参数化测试。补禁存储实玩、重开、更新及账号/作品隔离；'
    '静态矩阵不代替 HTTP 与浏览器验收，也不授权修改发布或隔离策略。')


def historical():
    """Frozen authorizations and offline fallback for candidates predating the manifest."""
    import isolated_qa as q
    return dict(format="mtw-verify-recipes-v1", pinned=[
        dict(name=q.DOKI_315_CASE, identifier="DOKI-315", tree=q.DOKI_315_TREE, test=q.DOKI_315_TEST, stages=["manual"]),
        dict(name="doki-321-original-play", identifier=q.DOKI_321_IDENTIFIER, issue=q.DOKI_321_ISSUE,
             base=q.DOKI_321_BASE, tree=q.DOKI_321_TREE, slot=q.DOKI_321_SLOT, save_slot=q.DOKI_321_SAVE_SLOT,
             title=q.DOKI_321_TITLE, files=list(q.DOKI_321_CHANGED_FILES), stages=[1], instructions=ORIGINAL),
        dict(name=q.DOKI_330_CASE, identifier=q.DOKI_330_IDENTIFIER, issue=q.DOKI_330_ISSUE,
             base=q.DOKI_330_BASE, tree=q.DOKI_330_TREE, slot=q.DOKI_330_SLOT, pack=q.DOKI_330_PACK_ID,
             version=q.DOKI_330_VERSION_ID, stages=[1, 2], instructions=PINNED),
        dict(name="doki-mobile-portrait", identifier="DOKI-521", issue=PORTRAIT_ISSUE, base=PORTRAIT_BASE,
             tree=PORTRAIT_TREE, files=list(PORTRAIT_FILES), stages=[1], instructions=PORTRAIT),
    ], changes=[
        dict(name="h5-storage-matrix", any=["frontend/internal-worlds/worlds.py",
             "backend/app/authoring_cli/h5_upload.py", "backend/app/authoring_cli/h5_release.py"], instructions=H5_STORAGE),
        dict(name="doki-candidate-media", all=["frontend/src/app/ui/playtest-media/route.ts",
             "frontend/src/lib/playtest-media.ts"], instructions=MEDIA),
    ])


def _description(row):
    return policy.guidance(row.get("instructions"))


def _protected(row):
    return {k: v for k, v in row.items() if k != "instructions"}


def _paths(paths):
    return (isinstance(paths, list) and 1 <= len(paths) <= 64
            and all(isinstance(p, str) and re.fullmatch(r"(?:[\w-]+/)*[\w-]+(?:\.[\w-]+)+", p)
                    for p in paths) and len(set(paths)) == len(paths))


def portable(doc, stage, paths):
    if (not isinstance(doc, dict) or doc.get("format") != "mtw-verify-recipes-v1" or doc.get("pinned")
            or not isinstance(doc.get("changes"), list) or len(doc["changes"]) > 32):
        raise ValueError("Invalid project Verify recipes")
    result, names = [], set()
    for row in doc["changes"]:
        if (not isinstance(row, dict) or not isinstance(row.get("name"), str)
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", row["name"]) or row["name"] in names
                or set(row) not in ({"name", "any", "instructions"}, {"name", "all", "instructions"})):
            raise ValueError("Invalid project Verify recipe")
        names.add(row["name"])
        field = "any" if "any" in row else "all"
        if not _paths(row[field]):
            raise ValueError("Invalid project Verify paths")
        instructions = _description(row)
        matched = set(row[field]) <= set(paths) if field == "all" else bool(set(paths).intersection(row[field]))
        if matched and stage == "mtw:verify:stage-1":
            result.append(dict(name="project-" + row["name"], version=1, instructions=instructions))
    return result


def validate(doc):
    if not isinstance(doc, dict) or doc.get("format") != "mtw-verify-recipes-v1":
        raise ValueError("Invalid Verify recipe format")
    approved = historical()
    # Repository data cannot retarget a live account, an old ticket or an approved tree.
    for group in ("pinned", "changes"):
        rows = doc.get(group)
        if (not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
                or [r.get("name") for r in rows] != [r["name"] for r in approved[group]]):
            raise ValueError("Invalid Verify recipe registry")
        for row, prior in zip(rows, approved[group]):
            if group == "pinned":
                if "instructions" in prior:
                    _description(row)
                if set(row) != set(prior) or policy.digest(_protected(row)) != policy.digest(_protected(prior)):
                    raise ValueError("Changed protected Verify replay")
            else:
                field = "any" if "any" in prior else "all"
                paths = row.get(field)
                _description(row)
                if set(row) != set(prior) or not _paths(paths) or not set(prior[field]) <= set(paths):
                    raise ValueError("Unsafe Verify path selector")
    return doc


def registry(repo, revision):
    doc = policy.revision(repo, revision, policy.RECIPES)
    if doc is None and repo and (Path(repo) / ".git").exists():
        # Historical reviewed trees are immutable. Only consult the trusted tracking
        # branch for their records, and re-check every pinned authorization.
        from setup_workflow import git
        try:
            tip = git(repo, "--no-replace-objects", "rev-parse", "--verify", "refs/remotes/origin/" + policy.LIVE_DOKI[1] + "^{commit}")
        except RuntimeError:
            tip = None
        if tip and revision in {v for r in historical()["pinned"] for v in (r.get("base"), r["tree"])}:
            doc = policy.revision(repo, tip, policy.RECIPES)
    return validate(doc) if doc is not None else historical()


def select(repository, branch, issue, stage, candidate, *, paths=(), repo=None):
    """Read trusted base data only after Verify gates. Adapters independently authorize execution."""
    if not isinstance(candidate, dict) or not all(valid_sha(candidate.get(k)) for k in ("base", "tree")):
        return []
    if (repository, branch) != policy.LIVE_DOKI:
        if not policy.enabled(repo, candidate["base"], repository, branch, "verify_recipes"):
            return []
        return portable(policy.revision(repo, candidate["base"], policy.RECIPES), stage, paths)
    data = registry(repo, candidate["base"])
    number = {"mtw:verify:stage-1": 1, "mtw:verify:stage-2": 2}.get(stage)
    chosen = None
    for row in data["pinned"]:
        if not row.get("issue") or row["issue"] != issue.get("id"):
            continue
        if (number not in row["stages"] or candidate["base"] != row["base"] or candidate["tree"] != row["tree"]
                or (row["name"] == "doki-mobile-portrait" and not portrait_candidate(issue, candidate, paths))):
            return []
        chosen = row
        break
    else:
        if number == 1:
            files = set(paths)
            for row in data["changes"]:
                if row["name"] == "h5-storage-matrix" and files.intersection(row["any"]):
                    chosen = row
                if row["name"] == "doki-candidate-media":
                    media = set(row["all"])
                    if (media <= files and all(p in media or re.fullmatch(
                            r"frontend/(?:src/(?:components|free-roam/ui)|tests/unit)/[\w/-]+(?:\.test)?\.tsx?", p)
                            for p in files)
                            and len(re.findall(r"私有草稿「(QA · [^」\r\n]{1,80})」（槽位 ([123])，稿件指纹前十位 `([a-f0-9]{10})`）",
                                               issue.get("description") or "")) == 1):
                        chosen = row
    if chosen is None and number == 1 and PUBLIC_IMAGE_FILES.intersection(paths):
        description = ((issue.get("title") or "") + "\n" + (issue.get("description") or "")).lower()
        if ("匿名" in description and "cors" in description
                and any(term in description for term in ("public-catalog", "公开剧本"))
                and any(term in description for term in ("图片", "立绘"))):
            chosen = dict(name="doki-public-image-fixture", instructions=PUBLIC_IMAGE_FIXTURE)
    if not chosen:
        return []
    content = chosen["instructions"].replace("__SCRIPTS__", Path(__file__).resolve().parent.as_posix())
    return [dict(name=chosen["name"], version=1, instructions=content)]


_TEST_NODE = re.compile(r"(?:[\w-]+/)*test_[\w-]+\.py(?:::[\w]+)*", re.ASCII)
_FAILURE_TYPES = (AssertionError, KeyError, TimeoutError, ImportError, ModuleNotFoundError,
                  OSError, RuntimeError, TypeError, ValueError, json.JSONDecodeError)


def _pytest_receipt(path, nodes):
    """Run in the child process. Keep diagnostic text out of the receipt."""
    import pytest

    class Results:
        collected = 0
        collection_errors = 0

        def __init__(self):
            self.rows = []
            self.by_item = {}

        def pytest_collection_finish(self, session):
            occurrences = Counter()
            self.collected = len(session.items)
            for item in session.items:
                # Parameter IDs may contain raw fixture values. Use an ordinal instead.
                name = item.nodeid.partition("[")[0]
                if not _TEST_NODE.fullmatch(name):
                    name = "case"
                occurrences[name] += 1
                case = name
                if hasattr(item, "callspec") or name == "case" or occurrences[name] > 1:
                    case = f"{name}#{occurrences[name]}"
                row = dict(case=case, status="not_run", failures=[])
                self.rows.append(row)
                self.by_item[item] = row

        def pytest_collectreport(self, report):
            self.collection_errors += int(report.failed)

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            outcome = yield
            report = outcome.get_result()
            row = self.by_item[item]
            if report.failed:
                kind = call.excinfo.type if call.excinfo is not None else None
                error = kind.__name__ if kind in _FAILURE_TYPES else "OtherFailure"
                row["status"] = "failed"
                row["failures"].append(dict(phase=report.when, type=error))
            elif row["status"] != "failed":
                if report.skipped:
                    row["status"] = "xfailed" if hasattr(report, "wasxfail") else "skipped"
                elif report.when == "call":
                    row["status"] = "xpassed" if hasattr(report, "wasxfail") else "passed"

    results = Results()
    # Keep project config, timeout plugins, and test assertions. Do not create
    # diagnostic artifacts containing full node IDs, tracebacks, or captured streams.
    sys.path.insert(0, str(Path.cwd()))
    code = int(pytest.main(["-p", "no:cacheprovider", "-p", "no:junitxml",
                            "-o", "log_file=", "-o", "log_cli=false", *nodes], plugins=[results]))
    counts = dict(Counter(row["status"] for row in results.rows))
    if code == 0 and (not results.rows or counts.get("not_run") or counts.get("failed")):
        code = 3
    data = dict(exit_code=code, collected=results.collected, counts=counts,
                collection_errors=results.collection_errors, cases=results.rows)
    path.write_text(json.dumps(data), encoding="utf-8")
    return code


def _supplement_cli(args):
    # Select reviewed files or static test names. No pytest options or parameter
    # values enter the managed command or its diagnostic output.
    if not args or not all(_TEST_NODE.fullmatch(node) for node in args):
        print(json.dumps(dict(exit_code=4, error="expected_relative_test_files_or_names")))
        return 4
    data = None
    try:
        tmp = tempfile.TemporaryDirectory(prefix="mtw-verify-pytest-")
    except OSError:
        data = dict(exit_code=3, error="pytest_receipt_unavailable")
    else:
        try:
            receipt = Path(tmp.name) / "receipt.json"
            child = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "_pytest-child", str(receipt), *args],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=900, check=False,
            )
            data = (json.loads(receipt.read_text(encoding="utf-8")) if receipt.is_file()
                    else dict(exit_code=child.returncode or 3, error="pytest_receipt_missing"))
        except subprocess.TimeoutExpired:
            # The child can write its receipt and then hang during interpreter shutdown.
            data = dict(exit_code=124, error="pytest_timeout")
        except (OSError, ValueError):
            data = dict(exit_code=3, error="pytest_receipt_unavailable")
        finally:
            try:
                tmp.cleanup()
            except OSError:
                pass
    print(json.dumps(data, separators=(",", ":")))
    return data["exit_code"]


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["_pytest-child"]:
        raise SystemExit(_pytest_receipt(Path(args[1]), args[2:]))
    if args[:1] == ["pytest-supplement"]:
        raise SystemExit(_supplement_cli(args[1:]))
    raise SystemExit("Usage: verify_recipes.py pytest-supplement tests/test_FILE.py [tests/test_OTHER.py::test_CASE ...]")
