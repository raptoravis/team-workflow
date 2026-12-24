"""Optional, data-only QA paths and recoverable wait/backoff policy for OTW feature catalogs."""

from __future__ import annotations

import json
import re
from typing import Any

from contracts import canonical_repo

PATH_MARKER = "OTW_NATIVE_QA_PATHS 1"
DOKI_MARKER = "OTW_NATIVE_QA_DOKI 1"
ISOLATED_MARKER = "OTW_NATIVE_QA_ISOLATED 1"
DOKI_REPO = "raptoravis/dokiworlds"
DOKI_BRANCH = "dev"

CAPABILITIES = {"story_en", "story_zh", "free_story", "free_call"}
UNAVAILABLE = {"ops_write", "paid", "advanced_mode", "remote_read_cache", "admin", "fresh_account", "login_flow"}
WAIT_SECONDS = {
    "wait_account": 300,
    "wait_fixture": 1800,
    "wait_guard": 3600,
    "wait_benefit": 21600,
}
WAIT_LABELS = {
    "wait_account": "账号忙",
    "wait_fixture": "缺剧本或数据",
    "wait_guard": "请求保护拦截",
    "wait_benefit": "免费权益不足",
}
PROFILES = ("guest", "gameplay", "creator")

HUMAN_ACTIONS = {
    "model": "请测试环境负责人仅对测试账号禁用默认模型，列出可用模型顺序，提供实际使用的模型和零扣费明细的只读查询入口。不要更改共享配置。",
    "art": "请创作测试负责人准备独立可编辑短篇，仅缺封面或核心图，其他发布条件均满足。确认缺图页可选，提供免费恢复原图的办法。不要改基准草稿。",
    "identity": "请账号管理员核对测试账号归属与权限，确认仅使用独占的非管理员测试身份，不要提供个人凭据。",
    "billing": "请计费负责人核对本轮预留与结算，确认无未结费用和重复扣款，明确能否安全重试。",
    "decision": "请产品负责人在原单确认争议场景的预期结果和验收标准，并写明采用哪一项。",
    "access": "请环境负责人确认评论所列操作的授权范围，提供限定测试环境的验证入口或明确拒绝。",
    "scope": "请派单负责人按已测证据缩小剩余验收范围，明确下次只测哪条路径。",
}

QA_RESUME = (
    "满足验收前提后，在原单记录结果。确认没有活动 Worker 和其他阻塞，"
    "确保保留 otw:stage:todo，最后移除 otw:need-human，等待 Dispatch 签新票。不要重跑旧票。"
)


def is_doki_target(repository: str | None, branch: str | None) -> bool:
    if not repository or branch != DOKI_BRANCH:
        return False
    try:
        return canonical_repo(repository).casefold() == DOKI_REPO
    except ValueError:
        return False


def human_hint(qa_action_code: str | None) -> str:
    if isinstance(qa_action_code, str):
        code = qa_action_code.strip().lower()
        if ":" in code:
            code = code.rsplit(":", 1)[-1]
        if code in HUMAN_ACTIONS:
            return HUMAN_ACTIONS[code]
    return "请技术负责人按原单最新【QA 阻塞】说明落实所需数据、权限或决策，在原单写明处理结果和复验入口。"


def worker_policy() -> str:
    waits = "、".join(f"{WAIT_LABELS[key]} {key}" for key in WAIT_SECONDS)
    return (
        f"{PATH_MARKER}\n有 OTW_QA_PATH（或兼容 MTW_QA_PATH）时只验指定 id，guest 不登录，gameplay 不生成，creator 按需核实权益。"
        "先检查 requires，路径不授予权限。旧单按原范围，先测独立部分。"
        f"{waits} 可暂缓：先试一次允许的等价入口，仍受限则评论【QA 暂缓】附票据、路径、脱敏证据、"
        "未测项与恢复条件，同因无新证据不重复评论，通过 worker_submit.py --outcome wait_* 交接，不关单、不消费。"
        "身份、授权、账单异常或需求冲突仍报 human，首行写【QA 阻塞】并在需要时传 --qa-action "
        "(model/art/identity/billing/decision/access/scope)。"
        + QA_RESUME
    )


def catalog_policy() -> str:
    example = {"id": "opening", "profile": "gameplay", "requires": ["story_en"], "focus": "英文开档", "expected": "英文开场卡完整"}
    return (
        "保留 focus 兼容旧目录。多路径或前置不同的功能补 paths 数组，每项独立可验，例 "
        + json.dumps(example, ensure_ascii=False)
        + "。功能内稳定唯一小写短 ID，profile 仅 "
        + "/".join(PROFILES)
        + "。requires 通常 []，仅 dokiworlds dev 用 "
        + "/".join(sorted(CAPABILITIES))
        + "，登录回跳 login_flow、新账号空态 fresh_account、管理身份 admin、平台写 ops_write、"
        "结账或付费 paid、高级模式 advanced_mode、远程读缓存 remote_read_cache 分别标注并与普通路径拆开。"
    )


def validate_paths(feature: dict[str, Any]) -> None:
    if not isinstance(feature, dict) or "paths" not in feature:
        return
    paths = feature["paths"]
    if not isinstance(paths, list) or not (1 <= len(paths) <= 32):
        raise ValueError("Invalid QA paths")
    ids: set[str] = set()
    for path in paths:
        if (
            not isinstance(path, dict)
            or set(path) - {"id", "profile", "requires", "focus", "expected"}
            or not isinstance(path.get("id"), str)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", path["id"])
            or path["id"] in ids
            or path.get("profile") not in PROFILES
            or not all(
                isinstance(path.get(k), str) and path[k].strip() and len(path[k]) <= 2000
                for k in ("focus", "expected")
            )
        ):
            raise ValueError("Invalid or duplicate QA path")
        ids.add(path["id"])
        req = path.get("requires")
        if (
            not isinstance(req, list)
            or not all(isinstance(r, str) and r in (CAPABILITIES | UNAVAILABLE) for r in req)
            or len(set(req)) != len(req)
            or ("story_en" in req and "story_zh" in req)
            or (path["profile"] == "guest" and bool(set(req) & CAPABILITIES))
            or ("free_story" in req and path["profile"] != "creator")
            or (bool(set(req) & {"story_en", "story_zh", "free_call"}) and path["profile"] != "gameplay")
        ):
            raise ValueError("Invalid QA path requirements")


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


def _split_dialogue_retry(paths: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if any(p["id"] in {"encounter", "stream-fault"} for p in paths):
        return paths
    for i, path in enumerate(paths):
        if (
            path["id"] == "retry"
            and path["profile"] == "gameplay"
            and path["requires"] == ["story_zh"]
            and "流式台词重试" in path["focus"]
            and "遭遇提案卡" in path["focus"]
        ):
            split = [
                dict(
                    path,
                    focus="仅在当前页模拟 SSE speech_retry_wait 和恢复，不使用 GM 故障命令。",
                    expected="本轮重试次数、倒计时准确，恢复后提示消失，台词只显示一次。标注模拟范围。",
                ),
                dict(
                    path,
                    id="encounter",
                    focus="同轮展示多张 V3 遭遇提案卡，逐张验证。",
                    expected="按 proposalToken 独立展示和选择，换轮不串位。",
                ),
                dict(
                    path,
                    id="stream-fault",
                    requires=["story_zh", "ops_write"],
                    focus="仅在授权 dev 流程中对免费对话执行 dialogue_fail stream。",
                    expected="服务端同一请求流内重试并恢复，台词与结算仅一次。客户端模拟不能替代。",
                ),
            ]
            result = paths[:i] + split + paths[i + 1 :]
            validate_paths({"paths": result})
            return result
    return paths


def _catalog_paths(feature: dict[str, Any], doki: bool) -> list[dict[str, Any] | None]:
    validate_paths(feature)
    dialogue = doki and feature.get("id") == "v3-post-action-npc-reaction-english-opening" and not feature.get("regression")
    if "paths" in feature:
        return _split_dialogue_retry(feature["paths"]) if dialogue else list(feature["paths"])
    schema = _LEGACY.get(str(feature.get("id") or "")) if doki and not feature.get("regression") else None
    if schema:
        pieces = re.split(r"(?:^|；|(?<=。))\s*\d+\)\s*", str(feature.get("focus") or "").strip())
        if feature.get("id") == "creator-model-routing-charge-tracking" and len(pieces) == 4:
            schema = [*schema, ("generation-cache", "creator", ["ops_write"], "清除阶段完成标记")]
        if len(pieces) == len(schema) + 1 and not pieces[0] and all(
            keyword in part for (*_, keyword), part in zip(schema, pieces[1:])
        ):
            paths = [
                {"id": key, "profile": profile, "requires": list(req), "focus": part, "expected": part}
                for (key, profile, req, _), part in zip(schema, pieces[1:])
            ]
            return _split_dialogue_retry(paths) if dialogue else paths
    return [None]


_DSH = "dsh-advanced-mode-authoring"
_TRIAL = "guest-trial-save-transfer"
_REQUIRED: dict[tuple[str, str | None], tuple[str, ...]] = {
    (_DSH, "session-read-coalescing"): ("advanced_mode", "remote_read_cache"),
    (_DSH, "session-skill-read-isolation"): ("advanced_mode", "remote_read_cache"),
    ("creator-deck-editor-draft-recovery", "embedded-playtest"): ("advanced_mode",),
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
    "paid": r"结账取消与回调成功|库存扣减|补图/重跑循环片",
}


def requirements(fid: str, path: dict[str, Any] | None, focus: str, doki: bool) -> list[str]:
    req = list(path["requires"]) if path else []
    if doki:
        req.extend(_REQUIRED.get((fid, path["id"] if path else None), ()))
        req.extend(key for key, pattern in _PREREQUISITES.items() if re.search(pattern, focus))
        if path and path["profile"] == "guest" and re.search(r"完成(?:邮箱)?登录|提交验证码|登录成功后", focus):
            req.append("login_flow")
    return list(dict.fromkeys(req))


def paths_for(feature: dict[str, Any], doki: bool = False) -> list[dict[str, Any] | None]:
    paths = _catalog_paths(feature, doki)
    if not doki:
        return paths
    fid = str(feature.get("id") or "").strip()
    if paths == [None]:
        focus = str(feature.get("focus") or "")
        req = requirements(fid, None, focus, doki)
        if not req:
            return paths
        return [{"id": "legacy", "profile": "creator", "requires": req, "focus": focus, "expected": focus}]
    result: list[dict[str, Any]] = []
    for path in paths:
        if path is None:
            continue
        req = requirements(fid, path, path["focus"], doki)
        result.append(dict(path, requires=req))
        if (
            fid == _DSH
            and path["id"] == "disabled-creator"
            and req == ["fresh_account"]
            and "草稿空态" in path["expected"]
            and "embedded=assistant" in path["focus"]
            and len(paths) < 32
            and not any(p and p["id"] == "disabled-entry" for p in paths)
        ):
            result.append(
                dict(
                    path,
                    id="disabled-entry",
                    requires=[],
                    focus="普通账号打开创作中心，再直访 /create/dsh?embedded=assistant。",
                    expected="隐藏高级模式入口，嵌入地址显示 404 页面，工作台和助理均不渲染。",
                )
            )
    validate_paths({"paths": result})
    return result


def marker(path: dict[str, Any] | None) -> str:
    if not path:
        return ""
    payload = json.dumps({k: path[k] for k in ("id", "profile", "requires")}, separators=(",", ":"))
    return f"OTW_QA_PATH {payload}\n"


def read_marker(issue_or_body: dict[str, Any] | str | None) -> dict[str, Any] | None:
    if isinstance(issue_or_body, dict):
        text = str(issue_or_body.get("body") or issue_or_body.get("description") or "")
    else:
        text = str(issue_or_body or "")
    lines = text.splitlines()
    matches: list[tuple[str, str]] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith(("OTW_QA_PATH", "MTW_QA_PATH")):
            if line != stripped or not (line.startswith("OTW_QA_PATH ") or line.startswith("MTW_QA_PATH ")):
                raise ValueError("Ambiguous QA path marker")
            prefix = "OTW_QA_PATH " if line.startswith("OTW_QA_PATH ") else "MTW_QA_PATH "
            matches.append((prefix, line[len(prefix) :]))
    if not matches:
        return None
    if len(matches) > 1:
        raise ValueError("Ambiguous QA path marker")
    data = json.loads(matches[0][1])
    if not isinstance(data, dict) or set(data) != {"id", "profile", "requires"}:
        raise ValueError("Malformed QA path")
    validate_paths({"paths": [dict(data, focus="-", expected="-")]})
    return data


_ISOLATED: dict[str, tuple[str, set[str | None], set[str]]] = {
    "billing-membership-checkout-ledger": ("billing", {None, "legacy", "checkout"}, {"paid"}),
    "ad-landing-launch-promo": ("campaign", {None, "legacy"}, {"login_flow"}),
    "home-available-quests-vs-goals": ("journey", {None, "legacy"}, set()),
    _TRIAL: ("transfer", {None, "legacy", "save-transfer"}, {"login_flow"}),
    (_DSH): ("sessions", {"session-read-coalescing"}, {"advanced_mode", "remote_read_cache"}),
}


def isolated_case(fid: str, path: dict[str, Any] | None, reqs: list[str] | set[str]) -> str | None:
    """Select a fixed local isolated suite without granting live payment or admin privileges."""
    entry = _ISOLATED.get(fid)
    if not entry:
        return None
    case, allowed_paths, allowed_reqs = entry
    if (path["id"] if path else None) not in allowed_paths or (set(reqs) - allowed_reqs):
        return None
    return case


def supports(qa_capabilities: set[str] | frozenset[str], path: dict[str, Any] | None, *, qa_paths_enabled: bool = True) -> bool:
    if not path:
        return True
    return bool(qa_paths_enabled and set(path["requires"]) <= set(qa_capabilities))


def valid_retry(record: Any) -> bool:
    return (
        isinstance(record, dict)
        and isinstance(record.get("ticket"), str)
        and bool(record["ticket"])
        and isinstance(record.get("reason"), str)
        and record["reason"] in WAIT_SECONDS
        and type(record.get("count")) is int
        and record["count"] > 0
        and type(record.get("retry_at")) is int
    )


def retry_record(
    previous: dict[str, Any] | None,
    result: str,
    ticket: str,
    now: int,
    *,
    release: str | None = None,
) -> dict[str, Any]:
    if valid_retry(previous) and previous["ticket"] == ticket:  # type: ignore[index]
        return previous  # type: ignore[return-value]
    same_reason = valid_retry(previous) and previous["reason"] == result  # type: ignore[index]
    count = (previous["count"] + 1) if same_reason else 1  # type: ignore[index]
    if result == "wait_guard" and count >= 2 and release and isinstance(previous, dict) and previous.get("release") == release:
        # Unchanged runtime release hit the same static guard: back off one extra tier to save tokens.
        delay = min(86400, WAIT_SECONDS[result] * (2 ** min(count, 9)))
    else:
        delay = min(86400, WAIT_SECONDS[result] * (2 ** min(count - 1, 9)))
    since = previous.get("since", now) if (valid_retry(previous) and isinstance(previous, dict)) else now
    if type(since) is not int or not (0 < since <= now):
        since = now
    reason_since = previous.get("reason_since", since) if (same_reason and isinstance(previous, dict)) else now
    if type(reason_since) is not int or not (0 < reason_since <= now):
        reason_since = now
    prior_fixtures = (
        previous.get("fixture_count", previous["count"] if previous["reason"] == "wait_fixture" else 0)
        if (valid_retry(previous) and isinstance(previous, dict))
        else 0
    )
    if type(prior_fixtures) is not int or prior_fixtures < 0:
        prior_fixtures = 0
    fixture_count = prior_fixtures + (1 if result == "wait_fixture" else 0)
    rec: dict[str, Any] = {
        "reason": result,
        "ticket": ticket,
        "count": count,
        "since": since,
        "reason_since": reason_since,
        "fixture_count": fixture_count,
        "retry_at": now + delay,
    }
    if isinstance(release, str) and release:
        rec["release"] = release
    return rec


def retry_exhausted(record: dict[str, Any], now: int) -> bool:
    since = record.get("since", now)
    if type(since) is not int or not (0 < since <= now):
        return True
    reason_since = record.get("reason_since", since)
    if type(reason_since) is not int or not (0 < reason_since <= now):
        reason_since = since
    fixture_count = record.get("fixture_count", record.get("count") if record.get("reason") == "wait_fixture" else 0)
    if type(fixture_count) is not int or fixture_count < 0:
        return True
    return bool(
        now - since >= 86400
        or (record.get("reason") == "wait_fixture" and fixture_count >= 2)
        or (record.get("reason") == "wait_account" and now - reason_since >= 7200)
        or (record.get("reason") == "wait_guard" and now - reason_since >= 21600)
    )
