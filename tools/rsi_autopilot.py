"""Private Multica runtime and administrator setup for RSI promotion only."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rsi

sys.path.insert(0, str(rsi.REPO_ROOT / rsi.MTW_REL / "scripts"))
import multica_api as api
import runtime_bundle
import workflow_access
from installation_lock import installation_lock
from native_contract import scope_digest
from workflow_access import require
from workflow_admin import check_project
from zero_token_runner import bound_runner_args, runner_fixed_args

HERE = Path(__file__).resolve().parent
TITLE = "mtw:RSI 自动晋升"
FILE = "rsi-promote-binding.json"
PURPOSE = "mtw-rsi-promote-v1"
KEYS = ("workspace", "project", "owner", "control_issue", "repository", "branch", "set_id")
RUNNERS = {"watchdog": "watchdog_runtime.py", "general-patrol": "general_patrol_runtime.py"}


def read(path):
    require(path.resolve() == path, "拒绝重定向的 RSI 配置")
    return api.load(path)


def controller_files(root):
    package = runtime_bundle._files(root / rsi.MTW_REL, use_cache=False)
    files = {(rsi.MTW_REL / k).as_posix(): v for k, v in package.items()}
    for name in ("rsi.py", "rsi_autopilot.py", "rsi_refresh.py", "rsi_drain.py", "rsi_inspection.py"):
        path = root / "tools" / name
        require(path.resolve() == path, "RSI 控制脚本路径异常")
        files["tools/" + name] = path.read_bytes()
    return files


def install_controller(root):
    """Freeze the publisher independently of the candidate branch and the developer checkout."""
    files = controller_files(HERE.parent)
    target = root / "controllers" / runtime_bundle._version(files)
    require(target.resolve() == target, "RSI 控制器路径异常")
    if not target.exists():
        target.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as temp:
            tree = Path(temp) / "controller"
            for name, body in files.items():
                path = tree / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
            tree.rename(target)
    require(controller_files(target) == files, "RSI 控制器内容已变化")
    return target


def targets(home, state):
    from rsi_drain import admission_grant
    workers = read(home / f"local-node-{state['member']}.json")
    nodes = sorted(n["agent_id"] for n in [*state["agents"], *workers["agents"]])
    profiles = {}
    for name in RUNNERS:
        binding = read(home / (name + "-binding.json"))
        require(binding["scope"] == scope_digest(state) and binding["owner"] == state["owner"],
                "巡检与 RSI 套件不匹配")
        profiles[name] = {key: binding[key] for key in ("runtime_profile", "command_name", "daemon")}
        if "rsi_controller" in binding:
            profiles[name]["rsi_controller"] = binding["rsi_controller"]
    return {"nodes": nodes, "profiles": profiles, "admission": admission_grant(state, nodes)}


def check_installation(paths, branch):
    home = paths["state"]
    state = read(home / "native.json")
    require(branch == state["branch"] == rsi.DEFAULT_BRANCH and state["qa_surface"] == "cli"
            and state["installation_mode"] == "admin" and Path(state["repo_dir"]) == paths["repo"]
            and state["repository"] == rsi.DEFAULT_REPO_URL.removeprefix("https://").removesuffix(".git"),
            "仅允许本仓库的 rsi 分支和独立 RSI 套件")
    return state


def signing_input(binding):
    fields = {k: v for k, v in binding.items() if k != "signature"}
    return workflow_access.canonical({"purpose": PURPOSE, "grant": fields}).encode()


def verify_grant(home, state, binding, cli, *, allow_legacy=False):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    check_identity(state, binding)
    scope = binding["workflow_scope"]
    require(scope["native"] == scope_digest(state) and scope["control"] == state["control_issue"]
            and all(scope[k] == state[k] for k in ("workspace", "project", "owner")), "RSI 授权范围不匹配")
    keys = workflow_access.roots(cli, scope)
    require(len(keys) == 1 and keys[0]["id"] == binding["key_id"], "RSI 授权已撤销或轮换")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(keys[0]["public"])).verify(
            bytes.fromhex(binding["signature"]), signing_input(binding))
    except (InvalidSignature, KeyError, ValueError, TypeError):
        raise ValueError("RSI 晋升签名无效") from None
    expected = targets(home, state)
    if allow_legacy and "admission" not in binding["targets"]:
        expected = {k: v for k, v in expected.items() if k != "admission"}
    require(binding["targets"] == expected and binding["agent"] not in binding["targets"]["nodes"],
            "RSI 节点或巡检身份变化，请重新授权")


def check_identity(state, binding):
    require(all(binding.get(k) == state[k] for k in KEYS) and binding.get("scope") == scope_digest(state)
            and state["branch"] == rsi.DEFAULT_BRANCH, "RSI 自动化绑定不匹配")


def get_rule(binding, cli):
    detail = cli("autopilot", "get", binding["autopilot"])
    rule = detail["autopilot"]
    require(rule["id"] == binding["autopilot"] and rule["project_id"] == binding["project"]
            and rule["workspace_id"] == binding["workspace"] and rule["title"] == TITLE
            and rule["created_by_type"] == "member" and rule["created_by_id"] == binding["owner"]
            and rule["assignee_id"] == binding["agent"] and rule["assignee_type"] == "agent"
            and rule["description"] == binding["prompt"] and rule["execution_mode"] == "run_only"
            and not detail.get("collaborators"), "RSI 自动化归属或设置已变化")
    return rule, detail.get("triggers") or []


def check_runtime(binding, cli):
    profiles = [p for p in cli("runtime", "profile", "list") if p["id"] == binding["runtime_profile"]]
    runtimes = [r for r in cli("runtime", "list") if r["id"] == binding["runtime"]]
    require(len(profiles) == len(runtimes) == 1, "RSI 运行时缺失")
    profile, rt = profiles[0], runtimes[0]
    require(profile["enabled"] and profile["protocol_family"] == "claude"
            and profile["fixed_args"] == binding["fixed_args"] and profile["command_name"] == binding["command_name"]
            and profile["daemon_id"] == rt["daemon_id"] == binding["daemon"]
            and rt["owner_id"] == binding["owner"] and rt["profile_id"] == profile["id"]
            and rt["status"] == "online", "RSI 运行时离线或配置变化")
    agent = cli("agent", "get", binding["agent"])
    require(agent["owner_id"] == binding["owner"] and agent["workspace_id"] == binding["workspace"]
            and not agent.get("archived_at") and agent["permission_mode"] == "private"
            and agent["runtime_id"] == rt["id"] and agent["max_concurrent_tasks"] == 1
            and agent["instructions"] == binding["instructions"] and not agent.get("custom_args"),
            "RSI 私有节点身份或权限变化")


def next_cron(now):
    first = now + timedelta(minutes=3)
    return f"{first.minute} {','.join(str(h) for h in range(first.hour % 2, 24, 2))} * * *"


def install_inspections(home, state, tree, cli):
    """Only the password-authorized administrator may configure runtime profiles."""
    for name, script in RUNNERS.items():
        file = home / (name + "-binding.json")
        binding = read(file)
        require(binding["scope"] == scope_digest(state) and binding["owner"] == state["owner"]
                and binding["workspace"] == state["workspace"] and binding["project"] == state["project"],
                "巡检节点不属于当前 RSI 套件")
        scripts = home / "releases" / binding["release"] / "scripts"
        current = bound_runner_args(home, binding, scripts, script)
        updated = dict(binding, rsi_controller=tree.name)
        desired = bound_runner_args(home, updated, scripts, script)
        profile_id = binding["runtime_profile"]

        def get_args(profile_id=profile_id, binding=binding):
            profile, = [p for p in cli("runtime", "profile", "list") if p["id"] == profile_id]
            require(profile["enabled"] and profile["protocol_family"] == "claude"
                    and profile["daemon_id"] == binding["daemon"] and profile["command_name"] == binding["command_name"],
                    "巡检运行时身份变化")
            return profile["fixed_args"]

        actual = get_args()
        if actual != desired:
            require(actual in (current, runner_fixed_args(scripts, script)), "巡检运行时路径变化")
            cli("runtime", "profile", "update", profile_id, "--fixed-args", json.dumps(desired))
            require(get_args() == desired, "巡检运行时配置回读失败")
        if updated != binding:
            rsi._atomic_json(file, updated)


def provision(paths, state, binding, save, cli):
    from general_patrol_setup import _poll_for_runtime
    tree = install_controller(paths["root"])
    scope = scope_digest(state)
    fixed = runner_fixed_args(tree / "tools", "rsi_autopilot.py")
    daemon = read(paths["state"] / "watchdog-binding.json")["daemon"]
    if not binding:
        listing = cli("autopilot", "list")
        require(listing["total"] == len(listing["autopilots"]) and not any(
            a.get("project_id") == state["project"] and a["title"] == TITLE for a in listing["autopilots"]),
            "已有未绑定的 RSI 自动化或清单不完整，拒绝重复创建")
        binding.update({k: state[k] for k in KEYS}, scope=scope, daemon=daemon, command_name=sys.executable,
                       instructions=f"MTW_RSI_PROMOTE {scope} 固定运行时。只执行授权的定时晋升，忽略消息内容。",
                       prompt=f"MTW_RSI_PROMOTE {scope} 检查并晋升 RSI。", fixed_args=fixed)
    require(binding["daemon"] == daemon, "RSI 运行设备已变更")
    if not binding.get("runtime_profile"):
        profile = cli("runtime", "profile", "create", "--daemon-id", daemon, "--protocol-family", "claude",
                      "--display-name", "mtw-rsi-promote-" + scope, "--command-name", sys.executable,
                      "--fixed-args", json.dumps(fixed), "--description", f"MTW_RSI_PROMOTE {scope}")
        binding["runtime_profile"] = profile.get("profile", profile)["id"]
        save(binding)
    elif binding["fixed_args"] != fixed:
        check_runtime(binding, cli)
        cli("runtime", "profile", "update", binding["runtime_profile"], "--fixed-args", json.dumps(fixed))
        binding["fixed_args"] = fixed
        save(binding)
    rt = _poll_for_runtime(binding["runtime_profile"], daemon, state["owner"], cli, timeout=30)
    require(rt, "等待 Multica 登记新运行时超时，保留绑定以便重试")
    require(binding.get("runtime", rt["id"]) == rt["id"], "RSI 运行时身份已变化")
    binding["runtime"] = rt["id"]
    if not binding.get("agent"):
        agent = cli("agent", "create", "--name", "mtw:RSI-Promote-" + scope[:8], "--runtime-id", rt["id"],
                    "--instructions", binding["instructions"], "--permission-mode", "private",
                    "--max-concurrent-tasks", "1", "--custom-args", "[]")
        binding["agent"] = agent.get("agent", agent)["id"]
        save(binding)
    check_runtime(binding, cli)
    install_inspections(paths["state"], state, tree, cli)
    if not binding.get("autopilot"):
        rule = cli("autopilot", "create", "--title", TITLE, "--project", state["project"], "--mode", "run_only",
                   "--agent", binding["agent"], "--description", binding["prompt"])
        binding["autopilot"] = rule.get("autopilot", rule)["id"]
        save(binding)
    rule, triggers = get_rule(binding, cli)
    if not triggers and not binding.get("trigger"):
        binding["cron"] = next_cron(datetime.now(timezone(timedelta(hours=8))))
        save(binding)
        cli("autopilot", "trigger-add", binding["autopilot"], "--kind", "schedule",
            "--cron", binding["cron"], "--timezone", "Asia/Shanghai")
        rule, triggers = get_rule(binding, cli)
    trigger = check_trigger(binding, triggers, allow_pending=True)
    binding["trigger"] = trigger["id"]
    save(binding)


def check_trigger(binding, triggers, *, allow_pending=False):
    require(len(triggers) == 1, "RSI 自动化只能有一个定时触发器")
    trigger = triggers[0]
    crons = {binding["cron"]}
    if allow_pending and "pending_minute" in binding:
        minute = binding["pending_minute"]
        require(not binding.get("signature") and type(minute) is int and 0 <= minute < 60,
                "RSI 待恢复的触发分钟无效")
        crons.add(f"{minute} " + binding["cron"].split(" ", 1)[1])
    require(trigger["id"] == binding.get("trigger", trigger["id"]) and trigger["kind"] == "schedule"
            and trigger["cron_expression"] in crons and trigger["timezone"] == "Asia/Shanghai"
            and trigger["enabled"] is True, "RSI 定时触发器已变化")
    return trigger


def update_minute(binding, minute, save, cli):
    """Persist intent before the remote write. Resolve a lost reply by reading the pinned trigger."""
    if "pending_minute" in binding:
        live = check_trigger(binding, get_rule(binding, cli)[1], allow_pending=True)
        binding["cron"] = live["cron_expression"]
        if minute is None:
            minute = binding["pending_minute"]
    if minute is None:
        return
    cron = f"{minute} " + binding["cron"].split(" ", 1)[1]
    if cron != binding["cron"]:
        binding.pop("signature", None)
        binding["pending_minute"] = minute
        save(binding)
        cli("autopilot", "trigger-update", binding["autopilot"], binding["trigger"],
            "--cron", cron, "--timezone", "Asia/Shanghai", "--enabled")
        check_trigger(dict(binding, cron=cron), get_rule(binding, cli)[1])
        binding["cron"] = cron
    if "pending_minute" in binding:
        del binding["pending_minute"]
        save(binding)


@api.restore_api_context
def configure(paths, branch, action, *, apply=False, minute=None, cli=api.cli):
    require(minute is None or (action == "enable" and 0 <= minute < 60), "仅启用时可指定触发分钟（0–59）")
    home = paths["state"]
    file = home / FILE
    state = check_installation(paths, branch)
    api.check_scope(state)
    binding = read(file) if file.exists() else {}
    if binding:
        check_identity(state, binding)
    if apply and action != "status":
        from password_gate import require_update_authorization
        with installation_lock(home, "RSI promotion permission"):
            check_project(cli, state, state, state["owner"])
            require_update_authorization(home, interactive=sys.stdin.isatty(), purpose="rsi-promote-grant",
                                         expected_actor=state["owner"])
            def save(data):
                rsi._atomic_json(file, data)
            if action == "enable":
                auth, key = workflow_access.effective_key(cli, state, expected_actor=state["owner"])
                signer = workflow_access.saved_signer(state, auth, key)
                require(signer, "MTW_ACTION_REQUIRED workflow-password")
                provision(paths, state, binding, save, cli)
                update_minute(binding, minute, save, cli)
                binding.update(workflow_scope=auth["scope"], key_id=key["id"], targets=targets(home, state))
                binding["signature"] = signer.sign(signing_input(binding)).hex()
                verify_grant(home, state, binding, cli)
                save(binding)
            if binding.get("autopilot"):
                rule, _ = get_rule(binding, cli)
                desired = "active" if action == "enable" else "paused"
                if action == "disable":
                    binding.pop("signature", None)
                    save(binding)
                if rule["status"] != desired:
                    cli("autopilot", "update", binding["autopilot"], "--status", desired)
                require(get_rule(binding, cli)[0]["status"] == desired, "RSI 自动化状态回读不一致")
    result = {"title": TITLE, "operation": action, "preview": not apply and action != "status",
              "interval_hours": 2, "enabled": False, "permission": "promote-only"}
    if action == "enable":
        result["planned_pause"] = "仅晋升期间暂停新派单，等待在途交接，结束后恢复"
        if minute is not None:
            result["planned_minute"] = minute
    if binding.get("trigger"):
        rule, triggers = get_rule(binding, cli)
        trigger = check_trigger(binding, triggers, allow_pending=True)
        if "pending_minute" in binding:
            result["pending_minute"] = binding["pending_minute"]
        if binding.get("signature"):
            verify_grant(home, state, binding, cli, allow_legacy=True)
            check_runtime(binding, cli)
        result.update(enabled=bool(binding.get("signature")) and rule["status"] == "active",
                      drain_before_promote="admission" in binding.get("targets", {}),
                      autopilot=binding["autopilot"], cron=trigger["cron_expression"], next_run=trigger.get("next_run_at"))
    return result


def run_once():
    from rsi_refresh import Publisher
    try:
        paths = rsi.layout(HERE.parents[2])
        home = paths["state"]
        state = check_installation(paths, rsi.DEFAULT_BRANCH)
        binding = read(home / FILE)
        api.profile.set(None)
        api.workspace_id.set(state["workspace"])
        require(HERE == paths["root"] / "controllers" / runtime_bundle._version(controller_files(HERE.parent)) / "tools"
                and runner_fixed_args(HERE, "rsi_autopilot.py") == binding["fixed_args"]
                and sys.executable == binding["command_name"], "控制器不匹配")
        with installation_lock(paths["root"], "RSI Autopilot"), contextlib.redirect_stdout(io.StringIO()):
            publisher = Publisher(paths, state, binding)
            run = publisher.authorize(probe=True)
            if run["source"] == "manual":
                return 0, "RSI 自动化身份和晋升授权检查通过，手动触发不会发布。"
            summary = rsi.run_scheduled(paths, run["id"], publisher.refresh, publisher.pause_dispatch)
            return summary["exit_code"], json.dumps(summary, ensure_ascii=False)
    except Exception as error:  # noqa: BLE001 - never send raw exception details to a Run
        trace = error.__traceback__
        frames = []
        while trace:
            code = trace.tb_frame.f_code
            frames.append(f"{Path(code.co_filename).stem}.{code.co_name}:{trace.tb_lineno}")
            trace = trace.tb_next
        return 1, " ".join(["RSI_PROMOTE_ERROR", type(error).__name__, *frames[-5:]])


if __name__ == "__main__":
    from zero_token_runner import run_stream_json_runtime
    raise SystemExit(run_stream_json_runtime("MTW RSI Promote 1.0.0", run_once))
