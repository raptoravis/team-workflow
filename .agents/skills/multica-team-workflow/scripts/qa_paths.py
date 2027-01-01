"""Optional, data-only QA paths for both catalog formats. No path grants permissions."""

import json
import re

import project_policy

from native_contract import issue_meta, parse_json_str, parse_ticket


PATH_MARKER = "MTW_NATIVE_QA_PATHS 1"
DOKI_MARKER = "MTW_NATIVE_QA_DOKI 1"
ISOLATED_MARKER = "MTW_NATIVE_QA_ISOLATED 1"
FIXED_MARKER = "MTW_NATIVE_QA_FIXED_PATHS 2"
RETEST_MARKER = "MTW_DOKI_TECHNICAL_RETEST 1"
BROWSER_SESSION_MARKER = "MTW_NATIVE_QA_BROWSER_SESSION 1"
ACCOUNT_PROFILE_MARKER = "MTW_NATIVE_QA_ACCOUNT_PROFILE 1"
LOCKED_APP_CLI_MARKER = "MTW_NATIVE_QA_LOCKED_APP_CLI 1"
ACCOUNT_SWITCH_MARKER = "MTW_NATIVE_QA_ACCOUNT_SWITCH 1"
NPC_PAYOFF_REFRESH_MARKER = "MTW_NATIVE_QA_NPC_PAYOFF_REFRESH 1"
MAP_FARE_EN_MARKER = "MTW_NATIVE_QA_MAP_FARE_EN 1"
CAPACITY_MARKER = "MTW_NATIVE_QA_CAPACITY_MIGRATION 1"
HISTORY_MARKER = "MTW_NATIVE_QA_REVIEWED_HISTORY 1"
ROOM_MARKER = "MTW_NATIVE_QA_ROOM_IDENTITY 1"
D20_MARKER = "MTW_NATIVE_QA_D20_FORMULA 1"
WORLDBOOK_MARKER = "MTW_NATIVE_QA_CONDITIONAL_WORLDBOOK 1"
PRIVATE_PLAYTEST_MARKER = "MTW_NATIVE_QA_PRIVATE_PLAYTEST 1"
CABINET_PUBLIC_CATALOG_MARKER = "MTW_NATIVE_QA_CABINET_PUBLIC_CATALOG 1"
CREATOR_BOT_SKILLS_MARKER = "MTW_NATIVE_QA_CREATOR_BOT_SKILLS 1"
MIGRATION_GUIDANCE_MARKER = "MTW_NATIVE_QA_MIGRATION_GUIDANCE 1"
PACK_SEED_MIGRATION_MARKER = "MTW_NATIVE_QA_PACK_SEED_MIGRATION 1"
DEV_QA_ENV_GATE_MARKER = "MTW_NATIVE_QA_DEV_QA_ENV_GATE 1"
DEV_QA_PAIRED_GRANTS_MARKER = "MTW_NATIVE_QA_DEV_QA_PAIRED_GRANTS 2"
H5_PACKAGE_VALIDATION_MARKER = "MTW_NATIVE_QA_H5_PACKAGE_VALIDATION 1"
H5_PHONE_LOBBY_MARKER = "MTW_NATIVE_QA_H5_PHONE_LOBBY 1"
SUPPLIES_LOCALIZATION_MARKER = "MTW_NATIVE_QA_SUPPLIES_LOCALIZATION 1"
H5_RELEASE_SOD_MARKER = "MTW_NATIVE_QA_H5_RELEASE_SOD 1"
H5_ADVISOR_OFFLINE_PLAYTEST_MARKER = "MTW_NATIVE_QA_H5_ADVISOR_OFFLINE_PLAYTEST 1"
H5_ADVISOR_SOURCE_REVIEW_MARKER = "MTW_NATIVE_QA_H5_ADVISOR_SOURCE_REVIEW 1"
MATRIX_DEPS_MARKER = "MTW_NATIVE_QA_PRIVATE_BACKEND 1"
# Informational only. Dialogue checks never gate dispatch or change retry timing.
DIALOGUE_CONTINUITY_MARKER = "MTW_NATIVE_QA_DIALOGUE_CONTINUITY 1"
CONSENT_MARKER = "MTW_NATIVE_QA_INTERACTION_CONSENT 1"
FIXED_RUNNERS = {
    "interaction-consent",
    "chapter-travel", "legacy-sqlite-migration", "loopback-assets",
    "guest-action-save", "legacy-name", "mobile-pkce-oauth",
}
REPAIR_KEY = "mtw_qa_repair"
RESUME_KEY = "mtw_qa_resume"
RESUME_LIMIT = 3
# These describe observations, never a diagnosis or permission to change the test environment.
RETRY_ACTIONS = {
    "save_read": ("存档列表读取失败，无法验证后续操作。",
                  "请技术负责人在原节点用原测试账号核对存档读取服务和依赖，确认首页和目标剧本都能返回有效列表或明确空态。"),
    "story_load": ("剧本加载未完成，无法进入实测步骤。",
                   "请技术负责人在原节点核对剧本内容服务，确认原版本的完整剧本能加载并出现开局入口。"),
    "version_drift": ("测试期间部署版本变化，关键步骤未在同一版本复验。",
                      "请部署负责人确认可稳定复验的版本和时间段，记录目标提交与测试站版本一致的证据。"),
    "service_timeout": ("必测步骤的请求超时，未取得可验证的结果。",
                        "请环境负责人按本轮续测记录核对服务耗时和依赖，在原节点确认该步骤能在超时前完成。"),
}
DOKI = project_policy.LIVE_DOKI
CAPABILITIES = {"story_en", "story_zh", "free_story", "free_call"}
UNAVAILABLE = {"ops_write", "paid", "advanced_mode", "remote_read_cache", "admin", "fresh_account", "login_flow"}
WAIT_SECONDS = {"wait_account": 300, "wait_fixture": 1800, "wait_guard": 3600, "wait_benefit": 21600}
WAIT_LABELS = {"wait_account": "账号忙", "wait_fixture": "缺剧本或数据", "wait_guard": "请求保护拦截",
               "wait_benefit": "免费权益不足"}
PROFILES = ("guest", "gameplay", "creator")

# Forward only a predefined action to a group notification. The full evidence
# and the concrete decision belong on the issue, never in the notification.
HUMAN_ACTIONS = {
    "environment": "受管运行包、依赖或验证入口缺失。请先由技术修复流程核对节点版本与既有授权，不扩大测试权限。",
    "model": "请测试环境负责人仅对测试账号禁用默认模型，列出可用模型顺序，提供实际使用的模型和零扣费明细的只读查询入口。不要更改共享配置。",
    "art": "请创作测试负责人准备独立可编辑短篇，仅缺封面或核心图，其他发布条件均满足。确认缺图页可选，提供免费恢复原图的办法。不要改基准草稿。",
    "identity": "请账号管理员核对测试账号归属与权限，确认仅使用独占的非管理员测试身份，不要提供个人凭据。",
    "billing": "请计费负责人核对本轮预留与结算，确认无未结费用和重复扣款，明确能否安全重试。",
    "decision": "请产品负责人在原单确认争议场景的预期结果和验收标准，并写明采用哪一项。",
    "access": "请环境负责人确认置顶评论所列操作的授权范围，提供限定测试环境的验证入口或明确拒绝。",
    "scope": "请派单负责人按已测证据缩小剩余验收范围，明确下次只测哪条路径。",
}
QA_RESUME = ("满足置顶评论的验收前提后，在原单记录结果。确认没有活动 Run 和其他阻塞，"
             "设为 Todo、清空负责人，最后移除 mtw:need-human，等 Dispatch 签新票。不要重跑旧 Run。")


def human_hint(metadata, ticket):
    raw = metadata.get("mtw_qa_action")
    action = HUMAN_ACTIONS.get(raw[len(ticket) + 1:]) if (
        ticket and isinstance(raw, str) and raw.startswith(ticket + ":")) else None
    return action or "请技术负责人按原单最新【QA 阻塞】说明落实所需数据、权限或决策，在原单写明处理结果和复验入口。"


def worker_policy(*, doki=False):
    waits = "、".join(f"{WAIT_LABELS[key]} {key}" if doki else key for key in WAIT_SECONDS)
    profiles = ("guest 不登录，gameplay 不生成，creator 按需核实权益。" if doki else
                "按同 SHA 功能清单引用的 .mtw/qa/profiles.json 核实身份和前置条件。")
    return (
        f"{PATH_MARKER}\n有 MTW_QA_PATH 只验指定 id。{profiles}"
        "先检查 requires，路径不授予权限。旧单按原范围，先测独立部分。仅常规任务且 claim.qa_paths=1 时，"
        f"{waits} 可暂缓。先试一次允许的等价入口，仍受限评论【QA 暂缓】附 Run、路径、脱敏证据、"
        "未测项与恢复条件，同因无新证据不重复评论。按原因写回并复核 mtw_result=TICKET:wait_fixture 等，"
        "不关单、不消费、不改派。此规则优先于通用阻塞规则。身份、授权、账单异常或需求冲突仍报 human。"
        "\n网络诊断含资源计时，输出前只留预定义接口类别、方法、状态码和次数，禁贴或截取 URL、路径、标识或异常原文。"
        "按实测版配置与 SDK 用途确认公开项目标识（如 PostHog project token），不得仅凭前缀或前端可见性判定。"
        "误显公开标识或其片段、无关统计被拦截时，脱敏继续原用例，不因此报 human 或 wait_guard。拦截阻断必测项仍按暂缓规则。"
        "权限不明先停采集并核实，禁止试探权限。疑似私密凭据泄露或仍无法排除风险，立即停止相关操作并按凭据保护规则脱敏报 human。"
        "\n报 human 的置顶评论首行写【QA 阻塞】请具体角色完成具体动作。证据前列出「请谁做什么」「完成标准」"
        "「如何恢复」。写明操作入口、作用范围、要提供的测试数据或要决定的选项、如何验证及回填哪些非敏感信息。"
        "不要只说请排查。恢复步骤如下。" + QA_RESUME +
        "仅在适用时，写结果前写并回读 mtw_qa_action=TICKET:CODE，CODE 选 "
        "environment 运行环境、model 模型配置、art 缺图草稿、identity 身份、billing 账单、decision 验收决策、access 授权、scope 拆分范围。"
        "受管运行包未同步、依赖缺失或已授权验证入口在本节点不可用，使用 environment，附节点与版本证据，先交技术修复流程。"
        "access 仅用于确实需要新增授权或改变权限范围的决定，不能用来表示运行包或依赖问题。"
        "缺测试数据可自动暂缓时仍优先 wait_fixture，勿为通知升级人工。"
    )


PROFILE_PATH = ".mtw/qa/profiles.json"
_GENERIC = {"web", "api", "cli", *PROFILES}
_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def catalog_policy():
    return ("保留 focus。多路径功能可补 paths 数组，每项含稳定唯一小写 id、profile、requires、focus、expected。"
            "保留索引 project、priority_keywords、qa_profiles 和 qa_cases 声明，按同 SHA .mtw/qa/profiles.json 选择路径和前置条件。"
            "未声明时普通项目使用 web/api/cli/guest 和空 requires。声明不能授予权限。"
            "有 .mtw/roles/qa.md 时参考其中的项目约定。")


def profile_rules(index, read):
    if "qa_profiles" not in index:
        return None
    if index["qa_profiles"] != PROFILE_PATH:
        raise ValueError("Unexpected QA profile reference")
    doc = read(PROFILE_PATH)
    if (not isinstance(doc, dict) or doc.get("format") != "mtw-qa-profiles-v1"
            or not isinstance(doc.get("profiles"), dict) or not 1 <= len(doc["profiles"]) <= 32):
        raise ValueError("Invalid QA profiles")
    rules = {}
    for name, req in doc["profiles"].items():
        if (not isinstance(name, str) or not _NAME.fullmatch(name) or not isinstance(req, list)
                or len(req) > 32 or not all(isinstance(r, str) and _NAME.fullmatch(r) for r in req)
                or len(set(req)) != len(req)):
            raise ValueError("Invalid QA profile requirements")
        rules[name] = set(req)
    return rules


def validate_paths(feature, *, doki=True, rules=None, marker=False):
    if "paths" not in feature:
        return
    paths = feature["paths"]
    if not isinstance(paths, list) or not 1 <= len(paths) <= 32:
        raise ValueError("Invalid QA paths")
    allowed = rules if rules is not None else (PROFILES if doki else _GENERIC)
    ids = set()
    for path in paths:
        if (not isinstance(path, dict) or set(path) - {"id", "profile", "requires", "focus", "expected"}
                or not isinstance(path.get("id"), str) or not re.fullmatch("[a-z][a-z0-9_-]{0,63}", path["id"])
                or path["id"] in ids or not isinstance(path.get("profile"), str)
                or not _NAME.fullmatch(path["profile"])
                or (not marker and path["profile"] not in allowed)
                or not all(isinstance(path.get(k), str) and path[k].strip() and len(path[k]) <= 2000
                           for k in ("focus", "expected"))):
            raise ValueError("Invalid or duplicate QA path")
        ids.add(path["id"])
        req = path.get("requires")
        if (not isinstance(req, list) or len(req) > 32
                or not all(isinstance(r, str) and _NAME.fullmatch(r) for r in req) or len(set(req)) != len(req)):
            raise ValueError("Invalid QA path requirements")
        if rules is not None and not set(req) <= rules[path["profile"]]:
            raise ValueError("Undeclared QA path requirement")
        if not doki and (rules is not None or marker or path["profile"] not in PROFILES):
            if not marker and req and rules is None:
                raise ValueError("Undeclared QA path requirement")
            continue
        # A repository can constrain the approved adapter, never grant more privileges.
        if (path["profile"] not in PROFILES or not set(req) <= CAPABILITIES | UNAVAILABLE
                or ("story_en" in req and "story_zh" in req)
                or (path["profile"] == "guest" and set(req) & CAPABILITIES)
                or ("free_story" in req and path["profile"] != "creator")
                or (set(req) & {"story_en", "story_zh", "free_call"} and path["profile"] != "gameplay")):
            raise ValueError("Invalid QA path requirements")


# Bridge the original numbered Doki focus lists until Scanbot publishes explicit paths.
_LEGACY = {
    "posthog-batch-telemetry-issue-sync": [
        ("conversion", "gameplay", ["login_flow", "paid"], "付费"),
        ("upstream-unavailable", "gameplay", [], "上游不可达"),
    ],
    "rbac-permissions-admin": [
        ("permissions-admin", "creator", ["admin"], "管理员"),
        ("permissions-denied", "gameplay", [], "普通玩家"),
    ],
    "billing-membership-checkout-ledger": [
        ("ledger", "gameplay", [], "/settings/billing"),
        ("checkout", "gameplay", ["paid"], "结账"),
    ],
    "supplies-bundle-localization-trade": [
        ("localization", "gameplay", [], "/supplies"),
        ("purchase", "gameplay", ["paid"], "库存扣减"),
    ],
    "trust-moderation-appeals": [
        ("moderation", "creator", ["admin", "ops_write"], "审核权限"),
        ("timeout", "gameplay", [], "npcContext"),
        ("appeal", "creator", ["admin"], "人工复审"),
    ],
    "studio-ui-templates-seedream": [
        ("studio-authorized", "creator", ["admin"], "有权限账号"),
        ("studio-denied", "creator", [], "无权限账号"),
        ("seedream-assets", "creator", ["admin", "paid"], "配置素材源"),
        ("seedream-generation", "creator", ["admin", "paid"], "封面预设"),
    ],
    "creator-no-placeholder-art-gate": [
        ("missing-art", "creator", [], "模拟生图失败"),
        ("publish-guard", "creator", [], "发布被阻断"),
        ("regenerate-art", "creator", ["paid"], "补图"),
    ],
    "creator-model-routing-charge-tracking": [
        ("quote", "creator", [], "报价"),
        ("disabled-default", "creator", ["ops_write", "free_story"], "禁用"),
    ],
    "v3-post-action-npc-reaction-english-opening": [
        ("action", "gameplay", ["story_zh"], "NPC"),
        ("input", "gameplay", ["story_zh"], "草稿"),
        ("retry", "gameplay", ["story_zh"], "重试"),
        ("opening", "gameplay", ["story_en"], "英文"),
    ],
    "digital-human-duel-drama": [
        ("consent", "gameplay", [], "授权"),
        ("retry", "gameplay", ["story_en"], "4 秒"),
        ("live", "gameplay", ["story_en", "free_call"], "首帧"),
    ],
}


def _split_dialogue_retry(paths):
    """Bridge the combined retry step until the split Doki catalog reaches dev."""
    if any(p["id"] in {"encounter", "stream-fault"} for p in paths):
        return paths
    for i, path in enumerate(paths):
        if (path["id"] == "retry" and path["profile"] == "gameplay"
                and path["requires"] == ["story_zh"] and "流式台词重试" in path["focus"]
                and "遭遇提案卡" in path["focus"]):
            split = [
                dict(path, focus="仅在当前页模拟 SSE speech_retry_wait 和恢复，不使用 GM 故障命令。",
                     expected="本轮重试次数、倒计时准确，恢复后提示消失，台词只显示一次。标注模拟范围。"),
                dict(path, id="encounter", focus="同轮展示多张 V3 遭遇提案卡，逐张验证。",
                     expected="按 proposalToken 独立展示和选择，换轮不串位。"),
                dict(path, id="stream-fault", requires=["story_zh", "ops_write"],
                     focus="仅在授权 dev 流程中对免费对话执行 dialogue_fail stream。",
                     expected="服务端同一请求流内重试并恢复，台词与结算仅一次。客户端模拟不能替代。"),
            ]
            result = paths[:i] + split + paths[i + 1:]
            validate_paths({"paths": result})
            return result
    return paths


def _catalog_paths(feature, doki, rules):
    validate_paths(feature, doki=doki, rules=rules)
    dialogue = doki and feature["id"] == "v3-post-action-npc-reaction-english-opening" and not feature.get("regression")
    if "paths" in feature:
        return _split_dialogue_retry(feature["paths"]) if dialogue else feature["paths"]
    schema = _LEGACY.get(feature["id"]) if doki and not feature.get("regression") else None
    if schema:
        pieces = re.split(r"(?:^|；|(?<=。))\s*\d+\)\s*", feature["focus"].strip())
        if feature["id"] == "creator-model-routing-charge-tracking" and len(pieces) == 4:
            schema = [*schema, ("generation-cache", "creator", ["ops_write"], "清除阶段完成标记")]
        if len(pieces) == len(schema) + 1 and not pieces[0] and all(
                keyword in part for (*_, keyword), part in zip(schema, pieces[1:])):
            paths = [dict(id=key, profile=profile, requires=req, focus=part, expected=part)
                     for (key, profile, req, _), part in zip(schema, pieces[1:])]
            return _split_dialogue_retry(paths) if dialogue else paths
    return [None]


# Older Doki catalogs and already-created sessions predate environment requirements.
# Only add requirements. A catalog can never grant a capability to a worker.
_DSH = "dsh-advanced-mode-authoring"
_TRIAL = "guest-trial-save-transfer"
_REQUIRED = {
    (_DSH, "session-read-coalescing"): ("advanced_mode", "remote_read_cache"),
    (_DSH, "session-skill-read-isolation"): ("advanced_mode", "remote_read_cache"),
    ("creator-deck-editor-draft-recovery", "embedded-playtest"): ("advanced_mode",),
    ("creator-chapter-room-npc-placement", "chapter-confirm-room-conflict-i18n"): ("paid",),
    ("creator-english-copy-punctuation-closure", "tool-copy-checkpoint"): ("paid",),
    (_TRIAL, "save-transfer"): ("login_flow",),
    ("ops-model-defaults-console", None): ("admin", "ops_write"),
    ("billing-membership-checkout-ledger", None): ("paid",),
    ("ad-landing-launch-promo", None): ("login_flow",),
    (_TRIAL, None): ("login_flow",),
}
_PREREQUISITES = {
    "advanced_mode": r"高级模式已(?:启用|开启)|已(?:启用|开启)高级模式|ADVANCED_MODE_ENABLED=true",
    "remote_read_cache": r"远程(?:数据库)?读缓存",
    "fresh_account": r"用新(?:注册)?账号|零草稿账号",
    "login_flow": r"从创作入口完成邮箱登录|对话后登录|登录过户",
    "admin": r"以管理员访问|有审核权限的账号|有权限账号访问 /studio",
    "ops_write": r"在 /ops 关闭|切换手动与自动策略|禁用当前默认创作模型|清除阶段完成标记",
    "paid": r"结账取消与回调成功|库存扣减|补图/重跑循环片|generation-checkpoint/rewind|回退.{0,12}检查点",
}


def requirements(fid, path, focus, doki, binding=None):
    req = list(path["requires"]) if path else []
    if doki:
        required = binding["prerequisites"] if binding is not None else _REQUIRED
        req.extend(required.get((fid, path["id"] if path else None), ()))
        # An explicit path in a modern catalog has its own requirements.
        # Never infer a purchase solely from prose describing a gameplay inventory change.
        if path and path["id"] != "legacy" and (binding or {}).get("routing", {}).get("text_prerequisites") == "legacy-only":
            return list(dict.fromkeys(req))
        req.extend(key for key, pattern in _PREREQUISITES.items() if re.search(pattern, focus))
        if path and path["profile"] == "guest" and re.search(r"完成(?:邮箱)?登录|提交验证码|登录成功后", focus):
            req.append("login_flow")
        if path and path["profile"] == "creator" and re.search(r"待确认的.{0,24}检查点", focus):
            if re.search(r"(?:另验证|另用).{0,20}剧本", focus):
                req.append("paid")
            elif "free_story" not in req and "paid" not in req:
                req.append("free_story")
    return list(dict.fromkeys(req))


def paths_for(feature, doki, rules=None, binding=None):
    paths = _catalog_paths(feature, doki, rules)
    if not doki:
        if binding and paths != [None]:
            paths = [dict(path, requires=list(dict.fromkeys([*path["requires"],
                     *binding["prerequisites"].get((feature["id"], path["id"]), ())]))) for path in paths]
            validate_paths({"paths": paths}, doki=False, rules=rules)
        return paths
    fid = feature["id"].strip()
    if paths == [None]:
        focus = feature.get("focus", "")
        req = requirements(fid, None, focus, doki, binding)
        if not req:
            return paths
        return [dict(id="legacy", profile="creator", requires=req, focus=focus, expected=focus)]
    result = []
    for path in paths:
        req = requirements(fid, path, path["focus"], doki, binding)
        result.append(dict(path, requires=req))
        if (fid == _DSH and path["id"] == "disabled-creator" and req == ["fresh_account"]
                and "草稿空态" in path["expected"] and "embedded=assistant" in path["focus"]
                and len(paths) < 32 and not any(p["id"] == "disabled-entry" for p in paths)):
            result.append(dict(path, id="disabled-entry", requires=[],
                               focus="普通账号打开创作中心，再直访 /create/dsh?embedded=assistant。",
                               expected="隐藏高级模式入口，嵌入地址显示 404 页面，工作台和助理均不渲染。"))
    validate_paths({"paths": result}, rules=rules)
    return result


def marker(path):
    if not path:
        return ""
    return "MTW_QA_PATH " + json.dumps({k: path[k] for k in ("id", "profile", "requires")}, separators=(",", ":")) + "\n"


def read_marker(issue):
    lines = (issue.get("description") or "").splitlines()
    markers = [i for i, line in enumerate(lines) if line.strip().startswith("MTW_QA_PATH")]
    if not markers:
        return None
    if markers != [1] or not lines[1].startswith("MTW_QA_PATH "):
        raise ValueError("Ambiguous QA path marker")
    data = json.loads(lines[1].removeprefix("MTW_QA_PATH "))
    if not isinstance(data, dict) or set(data) != {"id", "profile", "requires"}:
        raise ValueError("Malformed QA path")
    validate_paths({"paths": [dict(data, focus="-", expected="-")]}, doki=False, marker=True)
    return data


def policy_marker(sha, binding):
    if not binding or "digest" not in binding:
        return ""
    return f"MTW_QA_POLICY {sha} {binding['digest']}\n"


def policy_pin(item):
    rows = [s for s in (item.get("description") or "").splitlines() if s.strip().startswith("MTW_QA_POLICY")]
    if not rows:
        return None
    match = re.fullmatch(r"MTW_QA_POLICY ([a-f0-9]{40}) ([a-f0-9]{64})", rows[0])
    if len(rows) != 1 or not match:
        raise ValueError("Invalid QA policy marker")
    return match.groups()


def worker_binding(repo, item, claim):
    pin = policy_pin(item)
    claim = claim or {}
    if not pin and not claim.get("qa_policy"):
        return None
    if not pin or claim.get("qa_policy") != dict(sha=pin[0], digest=pin[1]):
        raise ValueError("QA ticket policy mismatch")
    from general_delivery import github
    from setup_workflow import repository_id
    if repository_id(repo) != DOKI[0]:
        raise ValueError("QA repository mismatch")
    doc = project_policy.revision(repo, pin[0], project_policy.CASES,
                                  remote=lambda path: github({"repository": DOKI[0]}, path))
    if not doc or project_policy.digest(doc) != pin[1]:
        raise ValueError("QA worker manifest mismatch")
    return case_bindings(doc)


def session_target(item, scope, binding=None):
    """Read the same feature, path and requirements for dispatch and the worker guide."""
    description = item.get("description") or ""
    header = re.match(r"^MTW_QA_SESSION\s+(\S+)\s+(\S+)\s*$", description, re.M)
    features = re.findall(r"^- 功能 ID：`([^`\r\n]+)`", description, re.M)
    if not header or header[1] != scope or len(features) != 1:
        return None
    path = read_marker(item)
    if path:
        validate_paths({"paths": [dict(path, focus="-", expected="-")]}, doki=True)
    focus = description.partition("**实测路径**：")[2].partition("## 通过条件")[0]
    return features[0], path, requirements(features[0], path, focus, True, binding)


_ISOLATED = {
    "character-creation-avatar-upgrade": ("legacy-name", {"legacy-name"}, set()),
    "expo-mobile-app-webview-bridge": ("mobile-pkce-oauth", {"pkce-google-oauth"}, set()),
    "v3-post-action-npc-reaction-english-opening": ("guest-action-save", {"guest-action-save"}, set()),
    "v3-objective-route-recap": ("chapter-travel", {"chapter-travel-scope"}, set()),
    "doki-cli-sdk-authoring": ("loopback-assets", {"loopback-asset-origin"}, set()),
    "creator-auto-publish-playability-gate": ("publish-diagnostics", {"creator-publish-diagnostics"}, set()),
    "billing-membership-checkout-ledger": ("billing", {None, "legacy", "checkout"}, {"paid"}),
    "ad-landing-launch-promo": ("campaign", {None, "legacy"}, {"login_flow"}),
    "home-available-quests-vs-goals": ("journey", {None, "legacy"}, set()),
    _TRIAL: ("transfer", {None, "legacy", "save-transfer"}, {"login_flow"}),
    _DSH: ("sessions", {"session-read-coalescing"}, {"advanced_mode", "remote_read_cache"}),
}


def isolated_case(fid, path, requirements, binding=None):
    """Select a fixed local suite, never advertise payment or other live access."""
    if binding is not None:
        return _bound_case(binding["isolated"], fid, path, requirements)
    if (fid == "v3-post-action-npc-reaction-english-opening" and path
            and path["id"] == "interaction-consent" and path.get("profile") == "gameplay"
            and set(path.get("requires", ())) == set(requirements) == {"story_zh"}):
        return "interaction-consent"
    if fid == _TRIAL and path and path["id"] == "legacy-sqlite-migration" and not requirements:
        return "legacy-sqlite-migration"
    entry = _ISOLATED.get(fid)
    if not entry:
        return None
    case, paths, allowed = entry
    if (path["id"] if path else None) not in paths or set(requirements) - allowed:
        return None
    return case


def execution_gap(fid, path, requirements, capable, binding=None):
    """Known fixed-runner paths must not fall through to a read-only browser."""
    case = isolated_case(fid, path, requirements, binding)
    return ["isolated_qa:" + case] if case in FIXED_RUNNERS and not capable else []


def runner_supported(worker, case):
    if case == "interaction-consent" and not worker.get("interaction_consent_qa"):
        return False
    return bool(worker.get("isolated_qa") and (case not in FIXED_RUNNERS or worker.get("fixed_qa")))


_SUPPLEMENTAL = {
    ("v3-opening-setup-d20-worldbook", "d20-formula-check"): ("d20-formula", set()),
    ("v3-opening-setup-d20-worldbook", "conditional-worldbook"): ("conditional-worldbook", set()),
    ("creator-deck-editor-draft-recovery", "private-playtest"): ("private-playtest", set()),
    ("creator-deck-editor-draft-recovery", "v3-recompile-room-identity"): ("v3-room-identity", set()),
    ("v3-official-reviewed-pack-actions", "historical-release"): ("historical-reviewed-release", set()),
    ("save-manager-resume-layout", "capacity-migration"): ("capacity-migration", set()),
    ("creator-english-copy-punctuation-closure", "npc-payoff-refresh"): ("npc-payoff-refresh", {"story_en"}),
    ("map-travel", "map-fare-en"): ("map-fare-en", {"story_en"}),
    ("character-creation-avatar-upgrade", "editor-account-switch"): ("editor-account-switch", set()),
    ("expo-mobile-app-webview-bridge", "browser-session-exchange"): ("browser-session-exchange", set()),
    ("doki-cli-sdk-authoring", "locked-app-cli-entry"): ("locked-app-cli-entry", set()),
    ("account-settings-privacy", "account-profile"): ("account-profile", set()),
    ("dev-qa-synthetic-identities", "env-gate-and-batch-prepare"): ("dev-qa-env-gate", set()),
    ("dev-h5-first-release-phone-lobby", "submit-review-and-separation-of-duties"): ("h5-release-sod", set()),
    ("dev-h5-advisor-source-and-playtest", "author-consultation-and-source-review"): ("h5-advisor-source-review", set()),
}


DEV_QA_PAIRED_GRANTS = "dev-qa-paired-grants"
_DEV_QA_PAIRED_GRANTS_PATH = ("dev-qa-synthetic-identities", "paired-session-and-h5-grants")
CABINET_PUBLIC_CATALOG = "cabinet-public-catalog"
_CABINET_PUBLIC_CATALOG_PATH = ("platform-action-cabinet-settings", "public-catalog")
CREATOR_BOT_SKILLS = "creator-bot-skills"
_CREATOR_BOT_SKILLS_PATH = ("local-creator-bots-daemon-workbench", "skills-zip-import-and-project-clone")
MIGRATION_GUIDANCE = "remote-migration-guidance"
_MIGRATION_GUIDANCE_PATH = ("backend-startup-migration-guidance", MIGRATION_GUIDANCE)
PACK_SEED_MIGRATION = "pack-seed-migration"
_PACK_SEED_MIGRATION_PATH = ("backend-startup-migration-guidance", PACK_SEED_MIGRATION)
H5_PACKAGE_VALIDATION = "h5-package-validation"
_H5_PACKAGE_VALIDATION_PATH = ("doki-cli-private-h5-preview", "package-validation")
H5_PHONE_LOBBY = "h5-phone-lobby"
SUPPLIES_LOCALIZATION = "supplies-localization"
_SUPPLIES_LOCALIZATION_PATH = ("supplies-bundle-localization-trade", "localization")
_H5_PHONE_LOBBY_PATH = ("dev-h5-first-release-phone-lobby", "audience-phone-lobby-and-revocation")


_OFFLINE_ADVISOR_PATH = ("dev-h5-advisor-source-and-playtest", "sandboxed-offline-playtest")
OFFLINE_ADVISOR_CASE = "h5-advisor-offline-playtest"


def supplemental_case(fid, path, requirements, binding=None):
    """Select a scoped supplemental local suite without altering isolated_case bindings."""
    if path and (fid, path["id"]) == _SUPPLIES_LOCALIZATION_PATH:
        # Only supplement the read-only locale path. Purchase and claim paths keep their own gates.
        if (binding is not None and path.get("profile") == "gameplay"
                and path.get("requires") == [] and not requirements):
            return SUPPLIES_LOCALIZATION
        return None
    if path and (fid, path["id"]) in {_MIGRATION_GUIDANCE_PATH, _PACK_SEED_MIGRATION_PATH}:
        if path.get("profile") == "creator" and not path.get("requires") and not requirements:
            return path["id"]
        return None
    if path and (fid, path["id"]) == _CREATOR_BOT_SKILLS_PATH:
        if path.get("profile") == "creator" and not path.get("requires") and not requirements:
            return CREATOR_BOT_SKILLS
        return None
    if path and (fid, path["id"]) == _CABINET_PUBLIC_CATALOG_PATH:
        # DOKI-800 predates this runner in its pinned target manifest.
        # Keep the reviewed anonymous, read-only path available to that ticket.
        if path.get("profile") == "guest" and not path.get("requires") and not requirements:
            return CABINET_PUBLIC_CATALOG
        return None
    if path and (fid, path["id"]) == _DEV_QA_PAIRED_GRANTS_PATH:
        # The original ticket is policy-pinned, but predates this fixed adapter.
        if binding is not None and path.get("profile") == "creator" and not path.get("requires") and not requirements:
            return DEV_QA_PAIRED_GRANTS
        return None
    if path and (fid, path["id"]) == _H5_PACKAGE_VALIDATION_PATH:
        if binding is not None and path.get("profile") == "creator" and not path.get("requires") and not requirements:
            return H5_PACKAGE_VALIDATION
        return None
    if binding is not None:
        # The pinned Doki manifest predates this adapter.
        if path and (fid, path["id"]) == _H5_PHONE_LOBBY_PATH:
            if path.get("profile") == "creator" and not path.get("requires") and not requirements:
                return H5_PHONE_LOBBY
            return None
        return _bound_case(binding["supplemental"], fid, path, requirements)
    entry = _SUPPLEMENTAL.get((fid, path["id"] if path else None))
    if not entry:
        return None
    case, allowed = entry
    if set(requirements) - allowed:
        return None
    return case


def _bound_case(entries, fid, path, requirements):
    row = entries.get((fid, path["id"] if path else None))
    if row is None or set(requirements) - row[1]:
        return None
    if row[0] == OFFLINE_ADVISOR_CASE and (path.get("profile") != "creator" or path.get("requires")):
        return None
    if row[0] == "interaction-consent" and (
            not path or path.get("profile") != "gameplay"
            or set(path.get("requires", ())) != {"story_zh"} or set(requirements) != {"story_zh"}):
        return None
    return row[0]


def case_rules(index, read):
    """Catalog data may tighten prerequisites but cannot grant an adapter new access."""
    features = project_policy.catalog_capabilities(index, read)
    if "qa_cases" not in index:
        if "qa_cases" in features:
            raise ValueError("Missing declared QA case reference")
        return None
    live = (index.get("repository"), index.get("branch")) == DOKI
    if (index["qa_cases"] != project_policy.CASES
            or (not live or "project" in index) and "qa_cases" not in features):
        raise ValueError("Unexpected QA case reference")
    doc = read(project_policy.CASES)
    if live:
        return case_bindings(doc)
    # Portable projects can define test instructions and prerequisites. Their
    # manifest never names, enables or impersonates an installed live runner.
    if (not isinstance(doc, dict) or doc.get("format") != "mtw-qa-cases-v1"
            or set(doc) - {"format", "guides", "prerequisites"}):
        raise ValueError("Invalid portable QA cases")
    return portable_bindings(doc)


def portable_bindings(doc):
    binding = dict(digest=project_policy.digest(doc), guides={}, prerequisites={}, isolated={}, supplemental={})
    for key in ("guides", "prerequisites"):
        rows = doc.get(key, [])
        if not isinstance(rows, list) or len(rows) > 256:
            raise ValueError("Invalid QA cases")
        field = "instructions" if key == "guides" else "requires"
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"feature", "path", field}
                    or not all(isinstance(row[k], str) and _NAME.fullmatch(row[k]) for k in ("feature", "path"))):
                raise ValueError("Invalid QA case")
            pair, value = (row["feature"], row["path"]), row[field]
            if pair in binding[key]:
                raise ValueError("Duplicate QA case")
            if key == "guides":
                project_policy.guidance(value)
            elif (not isinstance(value, list) or not all(isinstance(v, str) and _NAME.fullmatch(v) for v in value)
                  or len(value) > 32 or len(set(value)) != len(value)):
                raise ValueError("Invalid QA prerequisites")
            binding[key][pair] = value
    return binding


# Only approved adapters may shorten an outstanding wait or recover a blocked case.
# Older tickets retain their original scheduling semantics.
LEGACY_DISPATCH = dict(
    wait_seconds=WAIT_SECONDS,
    backend_only=["chapter-travel", "legacy-sqlite-migration", "guest-action-save"],
    criteria=dict(backend="使用同 SHA 固定隔离入口核对真实后端行为与失败恢复，报告 SQLite 隔离、禁网与禁子进程证据。此纯后端路径无页面，不附加浏览器或 HTTP 验收。",
                  **{"loopback-assets": "在同 SHA 一次性合成私有草稿中，通过真实 Next.js/FastAPI 双端口及 CLI 拉取素材，核对字节、来源回退与恢复、HTTP 状态、匿名拒绝及令牌撤销；此 CLI 路径不要求创作页面交互。"}),
    fixture_retry=["locked-app-cli-entry", "npc-payoff-refresh", "map-fare-en", "capacity-migration",
                   "historical-reviewed-release", "v3-room-identity", "private-playtest",
                   "h5-advisor-source-review", "h5-release-sod", "dev-qa-env-gate", OFFLINE_ADVISOR_CASE,
                   MIGRATION_GUIDANCE],
    guard_retry=["billing", "campaign", "transfer"],
    recovery={"guest-action-save": "guest", "chapter-travel": "gameplay",
              "legacy-sqlite-migration": "gameplay", "loopback-assets": "creator"},
)


def dispatch_policy(binding):
    return (binding or {}).get("dispatch", LEGACY_DISPATCH)


def _dispatch_policy(doc):
    if not isinstance(doc, dict) or doc.keys() != LEGACY_DISPATCH.keys():
        raise ValueError("Invalid QA dispatch policy")
    delays = doc["wait_seconds"]
    if (not isinstance(delays, dict) or delays.keys() != WAIT_SECONDS.keys()
            or any(type(v) is not int or not 60 <= v <= 86400 for v in delays.values())):
        raise ValueError("Invalid QA wait intervals")
    for key in ("backend_only", "fixture_retry", "guard_retry"):
        values = doc[key]
        if (not isinstance(values, list) or not all(v in LEGACY_DISPATCH[key] for v in values)
                or len(values) != len(set(values))):
            raise ValueError("Unapproved QA dispatch adapter")
    recovery, criteria = doc["recovery"], doc["criteria"]
    approved = LEGACY_DISPATCH["recovery"]
    if (not isinstance(recovery, dict) or any(k not in approved or v != approved[k] for k, v in recovery.items())
            or not isinstance(criteria, dict) or criteria.keys() != LEGACY_DISPATCH["criteria"].keys()
            or not all(isinstance(v, str) and 0 < len(v) <= 512 and v.isprintable() for v in criteria.values())):
        raise ValueError("Invalid QA recovery or acceptance rules")
    return doc


def handbook(doc):
    """Reference text only. No templating language, task fields, or capability markers."""
    if (not isinstance(doc, dict) or set(doc) != {"common", "procedures"}
            or not isinstance(doc["common"], list) or not 1 <= len(doc["common"]) <= 64
            or not isinstance(doc["procedures"], list) or not 1 <= len(doc["procedures"]) <= 128):
        raise ValueError("Invalid QA handbook")

    def check(text):
        project_policy.guidance(text)
        if (re.search(r"(?m)^\s*MTW_", text)
                or "{{" in re.sub(r"\{\{(?:repo_json|repo|scripts|helper_json|evidence)\}\}", "", text)):
            raise ValueError("Invalid QA handbook marker or placeholder")
        return text

    common = "\n".join(check(t) for t in doc["common"])
    procedures = {}
    for row in doc["procedures"]:
        if not isinstance(row, dict) or set(row) not in ({"runner", "instructions"}, {"feature", "path", "instructions"}):
            raise ValueError("Invalid QA procedure")
        if not all(isinstance(row[k], str) and _NAME.fullmatch(row[k]) for k in set(row) - {"instructions"}):
            raise ValueError("Invalid QA procedure identifier")
        key = row["runner"] if "runner" in row else (row["feature"], row["path"])
        if key in procedures:
            raise ValueError("Duplicate QA procedure")
        procedures[key] = check(row["instructions"])
    return common, procedures


def case_bindings(doc):
    if not isinstance(doc, dict) or doc.get("format") != "mtw-qa-cases-v1":
        raise ValueError("Invalid QA case manifest")
    approved = {(fid, pid): (runner, allowed) for fid, (runner, ids, allowed) in _ISOLATED.items() for pid in ids}
    approved[("v3-post-action-npc-reaction-english-opening", "interaction-consent")] = ("interaction-consent", {"story_zh"})
    approved[(_TRIAL, "legacy-sqlite-migration")] = ("legacy-sqlite-migration", set())
    result = dict(digest=project_policy.digest(doc), guides=portable_bindings({"guides": doc.get("guides", [])})["guides"])
    if "execution" in doc and not {"routing", "dispatch"} <= doc.keys():
        raise ValueError("Missing QA routing or dispatch policy")
    if "routing" in doc:
        result["routing"] = routing(doc["routing"])
    if "dispatch" in doc:
        result["dispatch"] = _dispatch_policy(doc["dispatch"])
    if "handbook" in doc:
        result["handbook"] = handbook(doc["handbook"])
    # Resolve unprivileged isolated suites by reviewed runner and path. Their
    # feature IDs belong to the catalog. Keep access-bearing routes pinned.
    renameable = {(runner, key[1]): key for key, (runner, allowed) in approved.items()
                  if not allowed and key not in _REQUIRED and key[1] not in (None, "legacy")}
    supplemental = {**_SUPPLEMENTAL, _OFFLINE_ADVISOR_PATH: (OFFLINE_ADVISOR_CASE, set())}
    for group, limits in (("isolated", approved), ("supplemental", supplemental), ("prerequisites", _REQUIRED)):
        consumed = set()
        rows = doc.get(group)
        if not isinstance(rows, list) or len(rows) > 256:
            raise ValueError("Invalid QA bindings")
        entries = result[group] = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("feature"), str) or not _NAME.fullmatch(row["feature"]):
                raise ValueError("Invalid QA feature")
            req = row.get("requires")
            ids = [row.get("path")] if group == "prerequisites" else row.get("paths")
            if (not isinstance(req, list) or not all(isinstance(r, str) and r in CAPABILITIES | UNAVAILABLE for r in req)
                    or len(set(req)) != len(req) or not isinstance(ids, list) or not ids):
                raise ValueError("Invalid QA case conditions")
            for pid in ids:
                if pid is not None and (not isinstance(pid, str) or not _NAME.fullmatch(pid)):
                    raise ValueError("Invalid QA path ID")
                key = row["feature"], pid
                if key in entries:
                    raise ValueError("Duplicate QA case binding")
                approved_key = key
                if group == "isolated" and key not in limits and isinstance(row.get("runner"), str):
                    approved_key = renameable.get((row["runner"], pid))
                if approved_key in consumed:
                    raise ValueError("Repeated QA adapter")
                consumed.add(approved_key)
                if group == "prerequisites":
                    if not set(limits.get(key, ())) <= set(req):
                        raise ValueError("Missing QA prerequisites")
                    entries[key] = tuple(req)
                else:
                    if (approved_key not in limits or row.get("runner") != limits[approved_key][0]
                            or not set(req) <= limits[approved_key][1]):
                        raise ValueError("Unapproved QA runner binding")
                    entries[key] = (row["runner"], set(req))
        required = _SUPPLEMENTAL.keys() if group == "supplemental" else limits.keys()
        if not required <= consumed:
            raise ValueError("Incomplete QA bindings")
    # Existing deployed manifests predate the local-only runner.
    if "routing" not in doc and "execution" not in doc and "dispatch" not in doc:
        result["supplemental"].setdefault(_OFFLINE_ADVISOR_PATH, supplemental[_OFFLINE_ADVISOR_PATH])
    elif _OFFLINE_ADVISOR_PATH not in result["supplemental"] and OFFLINE_ADVISOR_CASE in dispatch_policy(result)["fixture_retry"]:
        raise ValueError("Retry requires an explicitly registered QA runner")
    return result


def supplemental_supported(worker, case):
    if case == SUPPLIES_LOCALIZATION:
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("supplies_localization_qa"))
    if case == MIGRATION_GUIDANCE:
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa")
                    and worker.get("private_backend_qa") and worker.get("migration_guidance_qa"))
    if case == PACK_SEED_MIGRATION:
        return bool(worker.get("private_backend_qa") and worker.get("pack_seed_migration_qa"))
    if case == CREATOR_BOT_SKILLS:
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("creator_bot_skills_qa"))
    if case == CABINET_PUBLIC_CATALOG:
        return bool(worker.get("private_backend_qa") and worker.get("cabinet_public_catalog_qa"))
    if case == DEV_QA_PAIRED_GRANTS:
        return bool(worker.get("private_backend_qa") and worker.get("dev_qa_paired_grants_qa"))
    if case in {"v3-room-identity", "historical-reviewed-release", "capacity-migration", "conditional-worldbook", "private-playtest", "dev-qa-env-gate"} and not worker.get("private_backend_qa"):
        return False
    if case == "d20-formula":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("d20_qa"))
    if case == "conditional-worldbook":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("conditional_worldbook_qa"))
    if case == "private-playtest":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("private_playtest_qa"))
    if case == "v3-room-identity":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("room_identity_qa"))
    if case == "historical-reviewed-release":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("reviewed_history_qa"))
    if case == "capacity-migration":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("capacity_qa"))
    if case == "npc-payoff-refresh":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("npc_payoff_refresh_qa"))
    if case == "map-fare-en":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("map_fare_en_qa"))
    if case == "editor-account-switch":
        return bool(worker.get("isolated_qa") and worker.get("account_switch_qa"))
    if case == "browser-session-exchange":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("browser_session_qa"))
    if case == "locked-app-cli-entry":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("locked_app_cli_qa"))
    if case == "account-profile":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("account_profile_qa"))
    if case == "dev-qa-env-gate":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("dev_qa_env_gate_qa"))
    if case == H5_PACKAGE_VALIDATION:
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("h5_package_validation_qa"))
    if case == H5_PHONE_LOBBY:
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("h5_phone_lobby_qa"))
    if case == "h5-release-sod":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("h5_release_sod_qa"))
    if case == OFFLINE_ADVISOR_CASE:
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("h5_advisor_offline_playtest_qa"))
    if case == "h5-advisor-source-review":
        return bool(worker.get("isolated_qa") and worker.get("fixed_qa") and worker.get("h5_advisor_source_review_qa"))
    return False


def supplemental_gap(fid, path, requirements, capable, binding=None):
    case = supplemental_case(fid, path, requirements, binding)
    return ["isolated_qa:" + case] if case and not capable else []


def repair_pending(item, scope, now):
    meta = item.get("metadata") or {}
    try:
        record = json.loads(meta.get(REPAIR_KEY) or "{}")
        claim = json.loads(meta.get("mtw_native_claim") or "{}")
        return bool(isinstance(record, dict) and isinstance(claim, dict)
                    and record.get("scope") == meta.get("mtw_native_scope") == scope
                    and re.fullmatch("[0-9a-f]{32}", record.get("case", ""))
                    and claim.get("role") == "qa" and claim.get("run_id")
                    and record.get("run") == claim["run_id"]
                    and record.get("ticket") == claim.get("ticket") == meta.get("mtw_ticket")
                    and type(record.get("since")) is int and type(record.get("until")) is int
                    and record["since"] <= now < record["until"] <= record["since"] + 1200)
    except (ValueError, TypeError):
        return False


def supports(worker, path):
    return not path or (worker.get("qa_paths") and set(path["requires"]) <= worker["qa_capabilities"])


def resume_record(item):
    meta = issue_meta(item)
    if RESUME_KEY not in meta:
        return None
    record = parse_json_str(meta[RESUME_KEY])
    ticket = parse_ticket(record.get("ticket")) if isinstance(record, dict) else None
    if (not ticket or ticket["role"] != "qa" or record.get("issue") != item["id"]
            or not all(isinstance(record.get(k), str) and record[k] for k in ("daemon", "run"))
            or type(record.get("count")) is not int or not 1 <= record["count"] <= RESUME_LIMIT):
        raise ValueError("Invalid QA continuation")
    return dict(record, agent=ticket["agent"])


def exhausted_resume(item, *, reviewed_previous_ticket=None):
    """Only the exact completed continuation can enter technical recovery."""
    meta = issue_meta(item)
    claim = parse_json_str(meta.get("mtw_native_claim"))
    try:
        record = resume_record(item)
    except (ValueError, KeyError, TypeError):
        return None
    if (not record or record["count"] != RESUME_LIMIT or not isinstance(claim, dict)
            or claim.get("state") != "assigned" or claim.get("role") != "qa"
            or claim.get("stage") or claim.get("isolated_case") or claim.get("qa_paths") != 1
            or record["run"] != claim.get("run_id") or claim.get("agent") != record["agent"]
            or record["ticket"] != claim.get("ticket") or record["ticket"] != meta.get("mtw_ticket")
            or meta.get("mtw_result") != record["ticket"] + ":retry"
            or (meta.get("mtw_submit_comment") != meta.get("mtw_result")
                and not (reviewed_previous_ticket and parse_ticket(reviewed_previous_ticket)
                         and claim.get("previous_ticket") == reviewed_previous_ticket
                         and meta.get("mtw_submit_comment") == reviewed_previous_ticket + ":retry"))
            or any(k in meta for k in ("mtw_qa_action", "mtw_human_action", "mtw_intake_requests",
                                       "mtw_issue_workspace", "mtw_rsi_project_repair"))):
        return None
    return record


# Maximum privileges for independent restarts. A project can drop paths,
# never enlarge this set or change the identity and read-only proof gates.
_RESTART = {
    "save_read": dict(feature="save-resume", paths=["slot-selection", "save-recover", "save-language", "soul-host"],
                      profile="gameplay", requires=[]),
    "story_load": dict(feature="v3-storyhook-relationships-rapport", paths=["npc-relations", "npc-inventory"],
                       profile="gameplay", requires=["story_zh"]),
}


def routing(value):
    if (not isinstance(value, dict) or set(value) != {"text_prerequisites", "restart", "retest", "save_locales"}
            or value["text_prerequisites"] not in ("legacy-only", "always")
            or not isinstance(value["restart"], dict) or not value["restart"].keys() <= _RESTART.keys()
            or not isinstance(value["retest"], list) or len(value["retest"]) > 32
            or not project_policy.titles(value["save_locales"]) or set(value["save_locales"]) != {"en", "zh-TW"}):
        raise ValueError("Invalid QA routing")
    for reason, row in value["restart"].items():
        approved = _RESTART[reason]
        if (not isinstance(row, dict) or set(row) != set(approved) or not project_policy.titles(row["paths"])
                or not set(row["paths"]) <= set(approved["paths"])
                or any(row[k] != approved[k] for k in ("feature", "profile", "requires"))):
            raise ValueError("Unapproved QA restart")
    return value


def restart_reason(item, rules):
    path = read_marker(item)
    features = re.findall(r"^- 功能 ID：\x60([^\x60\r\n]+)\x60", item.get("description") or "", re.M)
    from qa_history import structured_target
    target = structured_target(item)
    if target and (not path or len(features) != 1 or target != (features[0], path["id"])):
        return None
    for key, row in rules.items():
        if (features == [row["feature"]] and path and path["profile"] == row["profile"]
                and path["id"] in row["paths"] and path["requires"] == row["requires"]):
            return key
    return None


def portable_reason(item):
    reason = restart_reason(item, _RESTART)
    claim = parse_json_str(issue_meta(item).get("mtw_native_claim"))
    if isinstance(claim, dict) and "qa_restart_reason" in claim:
        pin = policy_pin(item)
        if (not pin or claim.get("qa_policy") != dict(sha=pin[0], digest=pin[1])
                or claim["qa_restart_reason"] != reason):
            return None
    return reason


def portable_save(item):
    return portable_reason(item) == "save_read"


def valid_retry(record):
    return (isinstance(record, dict) and isinstance(record.get("ticket"), str) and bool(record["ticket"])
            and isinstance(record.get("reason"), str) and record["reason"] in WAIT_SECONDS
            and type(record.get("count")) is int and record["count"] > 0 and type(record.get("retry_at")) is int)


def retry_record(previous, result, ticket, now, *, release=None, binding=None):
    wait = dispatch_policy(binding)["wait_seconds"][result]
    if valid_retry(previous) and previous["ticket"] == ticket:
        return previous  # interrupted before consumption
    same_reason = valid_retry(previous) and previous["reason"] == result
    count = previous["count"] + 1 if same_reason else 1
    if result == "wait_guard" and count >= 2 and release and previous.get("release") == release:
        # Unchanged static runtime guard: back off one extra step to avoid burning tokens.
        delay = min(86400, wait * 2 ** min(count, 9))
    else:
        delay = min(86400, wait * 2 ** min(count - 1, 9))
    since = previous.get("since", now) if valid_retry(previous) else now
    if type(since) is not int or not 0 < since <= now:
        since = now
    reason_since = previous.get("reason_since", since) if same_reason else now
    if type(reason_since) is not int or not 0 < reason_since <= now:
        reason_since = now
    prior_fixtures = (
        previous.get("fixture_count", previous["count"] if previous["reason"] == "wait_fixture" else 0)
        if valid_retry(previous)
        else 0
    )
    if type(prior_fixtures) is not int or prior_fixtures < 0:
        prior_fixtures = 0
    fixture_count = prior_fixtures + (1 if result == "wait_fixture" else 0)
    rec = dict(
        reason=result,
        ticket=ticket,
        count=count,
        since=since,
        reason_since=reason_since,
        fixture_count=fixture_count,
        retry_at=now + delay,
    )
    if isinstance(release, str) and release:
        rec["release"] = release
    return rec


def retry_exhausted(record, now):
    # Preserve the cumulative 24h clock across alternating reasons while
    # evaluating shorter per-reason caps from reason_since.
    since = record.get("since", now)
    if type(since) is not int or not 0 < since <= now:
        return True
    reason_since = record.get("reason_since", since)
    if type(reason_since) is not int or not 0 < reason_since <= now:
        reason_since = since
    fixture_count = record.get("fixture_count", record["count"] if record.get("reason") == "wait_fixture" else 0)
    if type(fixture_count) is not int or fixture_count < 0:
        return True
    return (now - since >= 86400 or
            (record["reason"] == "wait_fixture" and fixture_count >= 2) or
            (record["reason"] == "wait_account" and now - reason_since >= 7200) or
            (record["reason"] == "wait_guard" and now - reason_since >= 21600))
