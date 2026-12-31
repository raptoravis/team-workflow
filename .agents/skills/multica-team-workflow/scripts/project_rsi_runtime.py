"""Fixed private Multica runner. Manual triggers only preview."""
import json
import os
from pathlib import Path
import sys

TITLE = "mtw:RSI 工单恢复与效率优化"
BINDING = "project-rsi-binding.json"
KEYS = ("workspace", "project", "owner", "control_issue", "repository", "branch", "set_id", "autopilot_id")
ENTRY = "project_rsi_runtime.py"


class GrantScopeChanged(ValueError):
    """The administrator must synchronize and sign the current installation."""


def agent_name(binding, *, repair=False):
    node = binding.get("engineer", {}) if repair else binding
    if node.get("agent_name"):
        return node["agent_name"]
    base = "mtw:RSI-修复" if repair else "mtw:RSI"
    return f"{base}-{binding['scope']}" if binding.get("scoped_names") else base


def signing_input(binding):
    from workflow_access import canonical
    payload = {k: v for k, v in binding.items() if k != "signature"}
    return canonical(dict(purpose="mtw-project-rsi-v1", binding=payload)).encode()


def check_grant(state, binding, api):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from native_contract import scope_digest
    from project_rsi import require
    from workflow_access import roots

    if binding.get("repair_push"):
        require(binding["repair_push"] is True and binding.get("repair_worktrees") is True
                and isinstance(binding.get("repair_push_epoch"), str) and binding["repair_push_epoch"],
                "自动推送缺少独立的工作树授权")
    scope = binding["workflow_scope"]
    if not (binding.get("signature") and state.get("installation_mode") == "admin"
            and all(binding[k] == state[k] for k in KEYS)
            and all(scope[k] == state[k] for k in ("workspace", "project", "owner"))
            and scope["control"] == state["control_issue"]
            and scope["native"] == binding["scope"] == scope_digest(state)
            and binding["workers"] == state["embedded"]["pools"]
            and binding["dispatcher"] == state["embedded"]["dispatcher_agent"]
            and binding["lead"] == state["tech_lead"]):
        raise GrantScopeChanged("RSI 授权范围发生变化，请管理员执行 project_rsi_setup.py sync")
    keys = roots(api, scope)
    require(len(keys) == 1 and keys[0]["id"] == binding["key_id"], "RSI 授权已失效")
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(keys[0]["public"])).verify(
        bytes.fromhex(binding["signature"]), signing_input(binding))


def run_once():
    try:
        import multica_api as api
        from installation_lock import installation_lock
        from native import native_state
        from project_rsi import scan, require
        from runtime_bundle import installed_home, _version, _release_files
        from zero_token_runner import load_installed_runner_binding, runner_fixed_args, verify_runner_binding
        from datetime import datetime, timezone

        home = installed_home(__file__)
        state = native_state(home)
        binding = load_installed_runner_binding(home, state, filename=BINDING, caller_file=__file__,
                                               label="RSI", title=TITLE, state_keys=KEYS)
        folder = Path(__file__).resolve().parent
        require(binding["fixed_args"] == runner_fixed_args(folder, ENTRY)
                and binding["command_name"] == sys.executable
                and _version(_release_files(folder.parent)) == binding["release"], "运行版本已变化")
        run, _ = verify_runner_binding(binding, os.environ, api.cli, label="RSI", title=TITLE,
                                       allowed_sources=("manual", "schedule"))
        api.check_scope(dict(state, profile=None))
        check_grant(state, binding, api.cli)

        def authorize():
            require(api.load(home / BINDING) == binding and native_state(home) == state, "RSI 绑定已变化")
            current, _ = verify_runner_binding(binding, os.environ, api.cli, label="RSI", title=TITLE)
            require(current["id"] == run["id"], "RSI Run 已变化")
            members = api.cli("workspace", "member", "list")
            require([m["role"] for m in members if m["user_id"] == state["owner"]] in (["owner"], ["admin"]),
                    "安装管理员身份已变化")
            check_grant(state, binding, api.cli)

        with installation_lock(home / "project-rsi", "RSI pass"):
            observed_open = set()
            report = scan(home, state, api.cli, datetime.now(timezone.utc), scheduled=run["source"] == "schedule",
                          authorize=authorize, observed_open=observed_open)
            from project_rsi_cases import reconcile
            solutions = {}
            report["reasoning"] = reconcile(home, state, binding, api.cli, report, datetime.now(timezone.utc),
                                             scheduled=run["source"] == "schedule", authorize=authorize,
                                             observed_open=observed_open, solutions=solutions)
            if run["source"] == "schedule":
                import dispatch_feedback
                from resources import save
                log = api.load(home / "project-rsi-history.json")
                if not report.get("hold"):
                    log["feedback"] = dispatch_feedback.refresh(home, binding["scope"], state["control_issue"],
                                                                datetime.now(timezone.utc), log.get("feedback"))
                    report["feedback"] = dispatch_feedback.report(log["feedback"])
                log["last"] = report
                log["solutions"] = solutions
                save(home / "project-rsi-history.json", log)
        return 0, json.dumps(report, ensure_ascii=False, separators=(",", ":"))
    except Exception as exc:
        trace = exc.__traceback__
        steps = []
        while trace:
            code = trace.tb_frame.f_code
            if Path(code.co_filename).parent == Path(__file__).parent:
                steps.append(f"{Path(code.co_filename).stem}.{code.co_name}:{trace.tb_lineno}")
            trace = trace.tb_next
        if isinstance(exc, GrantScopeChanged):
            steps.append("action=project_rsi_setup.py:sync")
        return 1, " ".join(["MTW_PROJECT_RSI_ERROR", type(exc).__name__, *steps[-4:]])


if __name__ == "__main__":
    if sys.argv[1:] == ["--version"]:
        print("MTW Project RSI 1.0")
        raise SystemExit(0)
    if not sys.flags.isolated:
        raise SystemExit(2)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from zero_token_runner import run_stream_json_runtime
    raise SystemExit(run_stream_json_runtime("MTW Project RSI 1.0", run_once))

