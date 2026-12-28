"""Describe installer auth paths without reading or copying provider credentials."""

import copy
import json
import os
import re
import subprocess
from pathlib import Path


def codex_auth_context(environ=None, user_home=None):
    env = os.environ if environ is None else environ
    default = (Path(user_home) if user_home is not None else Path.home()) / ".codex"
    selected = Path(env.get("CODEX_HOME") or default).expanduser().resolve()
    default = default.resolve()
    return {
        "provider": "codex",
        "installer_home": str(selected),
        "default_home": str(default),
        "installer_uses_default_home": selected == default,
        # A desktop daemon is a different process. Its inherited environment,
        # per-run auth source and selected account cannot be inferred here.
        "runtime_account_verified": False,
    }


def auth_context_message(context, *, verified_home=None):
    expected = context.get("expected_runtime")
    proof = context.get("last_verified_run") or {}
    if (expected and isinstance(proof, dict) and proof.get("run_id") and proof.get("account_fingerprint")
            and proof["account_fingerprint"] == expected.get("account_fingerprint")):
        verified_home = expected["codex_home"]
    message = f"Codex 安装会话的认证目录：{context['installer_home']}。"
    if verified_home:
        message += " 历史 Run 已核对 Runtime 账户，本次未实时复核。"
        if Path(context["installer_home"]) == Path(verified_home):
            message += " 历史认证目录与安装会话一致。"
        elif not expected:
            message += " 历史认证目录与安装会话不同，请核对实际 Run 来源。"
    else:
        message += " Runtime 账户尚未核对。"
        if not context["installer_uses_default_home"]:
            message += " 当前 CODEX_HOME 与默认 ~/.codex 不同，桌面 daemon 不一定使用此账户。"
    if expected:
        message += f" 已保存该 Runtime 的期望认证目录：{expected['codex_home']}；重跑沿用此绑定，不按安装会话改选账户。"
        if Path(context["installer_home"]) != Path(expected["codex_home"]):
            message += " 安装会话目录与期望目录不同，须核对实际 Run 来源。"
    return message


def _record(path):
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return data if isinstance(data, dict) else {}


def _profile_verified_home(home, runtime, cli):
    """Display-only history. Never turn a custom profile into a daemon binding."""
    root = Path(home) / "account-runtime"
    runner = root / "codex_account.py"
    if not runtime.get("profile_id"):
        return None
    try:
        if not runner.is_file() or runner.resolve() != runner:
            return None
        profiles = cli("runtime", "profile", "list")
        if not any(isinstance(p, dict) and p.get("id") == runtime["profile_id"] and p.get("fixed_args") == [str(runner)]
                   for p in profiles):
            return None

        pin = _record(root / "binding.json")
        if (not pin.get("owner") or pin["owner"] != runtime.get("owner_id")
                or not pin.get("workspace") or pin["workspace"] != runtime.get("workspace_id")
                or not isinstance(pin.get("agent_ids"), list)
                or not re.fullmatch(r"[a-f0-9]{16}", pin.get("account_fingerprint", ""))):
            return None

        restart = root / "restart-verification.json"
        proof = _record(restart if restart.exists() or restart.is_symlink() else root / "real-run-verification.json")
        api_verified = proof.get("actual_account_api_verified") is True or (
            proof.get("auth_link_verified_at_launch") is True and proof.get("launch_account_source_api_verified") is True
        )
        source = Path(pin.get("codex_home", ""))
        if (api_verified and proof.get("runtime_id") == runtime["id"] and proof.get("run_id")
                and proof.get("agent_id") and proof["agent_id"] in pin["agent_ids"]
                and proof.get("status") == "completed" and proof.get("runtime_run_verified") is True
                and proof.get("account_fingerprint") == pin["account_fingerprint"]
                and source.is_absolute() and Path(proof.get("auth_resolved_path", "")) == source / "auth.json"):
            return source
    except (OSError, ValueError, TypeError, RuntimeError, subprocess.SubprocessError):
        # Optional historical evidence must not block an installation.
        return None
    return None


def report_codex_accounts(home, rows, runtime_ids, cli, *, contexts=None):
    for runtime in rows:
        if runtime["id"] not in runtime_ids or runtime["provider"].lower() != "codex":
            continue
        context = (contexts or {}).get(runtime["id"]) or codex_auth_context()
        verified_home = _profile_verified_home(home, runtime, cli)
        print(runtime.get("name") or runtime["id"], auth_context_message(context, verified_home=verified_home))


def persistent_auth_context(previous, runtime_id, source_change=None, *, environ=None, user_home=None):
    """Preserve an authorized binding, never infer daemon identity from this process."""
    context = codex_auth_context(environ, user_home)
    expected = previous.get("expected_runtime", {})
    if expected.get("runtime_id") == runtime_id and expected.get("codex_home"):
        context["expected_runtime"] = copy.deepcopy(expected)
        if previous.get("last_verified_run"):
            context["last_verified_run"] = copy.deepcopy(previous["last_verified_run"])
        return context
    record = source_change or {}
    proof = record.get("verification") or {}
    # Migrate only an explicitly authorized binding proven by an actual Run.
    if (record.get("runtime_id") == runtime_id and record.get("user_authorized") is True
            and record.get("runtime_run_verified") is True and proof.get("runtime_id") == runtime_id
            and proof.get("run_id") and proof.get("matches_selected_orca") is True
            and record.get("selected_home") and record.get("selected_account_fingerprint")
            and record["selected_account_fingerprint"] == proof.get("account_fingerprint")
            and Path(proof.get("auth_resolved_path", "")).parent == Path(record["selected_home"])):
        context["expected_runtime"] = dict(
            runtime_id=runtime_id, codex_home=record["selected_home"],
            account_fingerprint=record["selected_account_fingerprint"],
            daemon_id=record.get("daemon_id"), daemon_profile=record.get("daemon_profile"),
        )
        context["last_verified_run"] = {key: proof[key] for key in
            ("run_id", "task_id", "verified_at", "account_fingerprint") if key in proof}
    return context


def saved_auth_context(home, previous, runtime_id):
    source_file = Path(home) / "runtime-source-change.json"
    if source_file.is_symlink() or source_file.resolve() != source_file:
        raise ValueError("Redirected Runtime source record")
    record = json.loads(source_file.read_text(encoding="utf-8-sig")) if source_file.exists() else None
    return persistent_auth_context(previous, runtime_id, record)


def quota_block_message():
    return ("Native activation remains quota_blocked：历史 Run 返回 usage limit，"
            "不代表当前所选账户没有额度。先核对该 Runtime 的实际认证来源与账户；"
            "确认绑定正确且获准恢复后使用 --resume-native。")
