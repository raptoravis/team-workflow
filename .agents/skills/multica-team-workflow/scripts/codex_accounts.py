"""Inspect or change one installation-scoped Codex account. Preview by default.

Use --account EMAIL_OR_ORCA_ID, or --codex-home PATH outside Orca. The selected
account must answer the account API and have ordinary usage available before bind.
Only this installation's private Runtime pin changes; daemon defaults stay intact.
After binding, recover old quota protection with wizard.py --reuse --resume-native.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import uuid

import multica_api as api
from codex_binding import read_limits
from installation_lock import installation_lock
from resources import save


def checked_home(path):
    path = Path(path).expanduser().absolute()
    if not path.is_dir() or path.resolve() != path:
        raise ValueError("Codex home 不存在或被重定向")
    return path


def account_selection(account=None, codex_home=None):
    if bool(account) == bool(codex_home):
        raise ValueError("指定 --account 或 --codex-home 其中一项")
    if codex_home:
        return dict(home=str(checked_home(codex_home)))
    command = os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca" if sys.platform == "win32" else "orca-ide")
    if not command:
        raise ValueError("未找到 Orca CLI；可显式指定 --codex-home")
    result = subprocess.run([command, "account", "list", "--json"], capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=30)
    if result.returncode:
        raise ValueError("Orca 账户查询失败；未改动绑定")
    payload = json.loads(result.stdout)
    if payload.get("ok") is not True:
        raise ValueError("Orca 账户查询未确认成功")
    rows = payload.get("result", {}).get("codex", {}).get("accounts", [])
    selected = [r for r in rows if r.get("id") == account or str(r.get("email", "")).casefold() == account.casefold()]
    if len(selected) != 1 or selected[0].get("managedHomeRuntime") != "host":
        raise ValueError("需唯一的本机 Orca Codex 账户；跨主机账户请在对应主机操作")
    row = selected[0]
    if not re.fullmatch(r"[A-Za-z0-9-]+", row["id"]) or not row.get("providerAccountId"):
        raise ValueError("Orca 账户身份不完整")
    if sys.platform == "win32":
        root = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "orca"
    elif sys.platform == "darwin":
        root = Path.home() / "Library/Application Support/orca"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "orca"
    return dict(home=str(checked_home(root / "codex-accounts" / row["id"] / "home")),
                account=row.get("email") or row["id"],
                expected_fingerprint=hashlib.sha256(row["providerAccountId"].encode()).hexdigest()[:16])


def account_proof(home, *, expected=None, require_usage=True):
    home = checked_home(home)
    limits = read_limits(str(home))
    account = limits.get("accountId")
    if not isinstance(account, str) or not account:
        raise ValueError("Codex API 未提供账户身份；未改动绑定")
    fingerprint = hashlib.sha256(account.encode()).hexdigest()[:16]
    if expected and fingerprint != expected:
        raise ValueError("Codex API 账户与所选账户不一致；未改动绑定")
    if require_usage and limits.get("ordinaryUsageAllowed") is not True:
        raise ValueError("所选 Codex 账户额度不可用或无法确认；未改动绑定")
    return dict(home=str(home), account_fingerprint=fingerprint,
                ordinary_usage_allowed=limits.get("ordinaryUsageAllowed") is True,
                api_verified=True, verified_at=datetime.now(timezone.utc).isoformat())


def private_pin(home, state, runtime, cli):
    """Recognize only the exact profile and pin owned by this installation."""
    root = Path(home) / "account-runtime"
    runner = root / "codex_account.py"
    if runtime.get("provider") != "codex" or not runtime.get("profile_id"):
        return None
    profiles = cli("runtime", "profile", "list")
    matches = [p for p in profiles if p.get("id") == runtime["profile_id"]]
    if len(matches) != 1 or matches[0].get("fixed_args") != [str(runner)]:
        return None
    pinfile = root / "binding.json"
    if (root.resolve() != root or runner.resolve() != runner or pinfile.resolve() != pinfile
            or not runner.is_file() or not pinfile.is_file()):
        raise ValueError("本套 Codex 账户入口缺失或被重定向")
    pin = api.load(pinfile)
    if (runtime.get("owner_id") != state["owner"] or runtime.get("workspace_id") != state["workspace"]
            or pin.get("owner") != state["owner"] or pin.get("workspace") != state["workspace"]
            or not re.fullmatch(r"[a-f0-9]{16}", str(pin.get("account_fingerprint", "")))
            or not isinstance(pin.get("agent_ids"), list) or not pin["agent_ids"]
            or any(not isinstance(aid, str) or not aid for aid in pin["agent_ids"])
            or len(pin["agent_ids"]) != len(set(pin["agent_ids"]))):
        raise ValueError("Codex 账户绑定不属于当前安装")
    return pin


def runtime_account(home, state, runtime, cli):
    pin = private_pin(home, state, runtime, cli)
    if pin is None:
        return None
    proof = account_proof(pin["codex_home"], expected=pin["account_fingerprint"])
    return dict(proof, runtime_id=runtime["id"], epoch=pin.get("epoch", pin["account_fingerprint"]),
                agent_ids=pin["agent_ids"])


def preflight(home, state, runtimes, selected, cli):
    for runtime in runtimes:
        if runtime["id"] not in selected or runtime.get("provider") != "codex":
            continue
        proof = runtime_account(home, state, runtime, cli)
        if proof:
            print("Codex 实际固定账户", proof["home"], proof["account_fingerprint"], "实时额度可用")


def bind(home, *, account=None, codex_home=None, runtime_id=None, apply=False, cli=api.cli):
    from native import native_state
    from password_gate import require_update_authorization
    from workflow_admin import check_project
    home = Path(home).expanduser().absolute()
    if home.resolve() != home:
        raise ValueError("安装目录被重定向")
    state = native_state(home)
    api.profile.set(state.get("profile"))
    api.workspace_id.set(state["workspace"])
    check_project(cli, state, state, state["owner"])
    selected = account_selection(account, codex_home)
    proof = account_proof(selected["home"], expected=selected.get("expected_fingerprint"))
    runtimes = cli("runtime", "list")
    bound = set(state.get("bindings", {}).values())
    for path in home.glob("local-node-*.json"):
        if path.resolve() != path:
            raise ValueError("本机节点清单被重定向")
        bound.update(api.load(path).get("bindings", {}).values())
    candidates = [r for r in runtimes if r["id"] in bound and r.get("provider") == "codex"
                  and (runtime_id is None or r["id"] == runtime_id)]
    if len(candidates) != 1:
        raise ValueError("需唯一的已安装 Codex Runtime；多账户时指定 --runtime")
    runtime = candidates[0]
    pin = private_pin(home, state, runtime, cli)
    if pin is None:
        raise ValueError("此入口只修改本套独立账户 Runtime，不能修改共享 daemon 的认证来源")
    if runtime.get("status") != "online":
        raise ValueError("所选 Codex Runtime 离线")
    agents = api.parallel_reads({aid: lambda aid=aid: cli("agent", "get", aid) for aid in pin["agent_ids"]})
    if any(a.get("owner_id") != state["owner"] or a.get("workspace_id") != state["workspace"]
           or a.get("runtime_id") != runtime["id"] for a in agents.values()):
        raise ValueError("固定账户的节点范围发生变化")
    result = dict(apply=apply, runtime_id=runtime["id"], account=selected.get("account"), **proof,
                  previous_home=pin["codex_home"], nodes=[a["name"] for a in agents.values()])
    if not apply:
        return result
    require_update_authorization(home, interactive=False, purpose="codex-account-bind", expected_actor=state["owner"])
    with installation_lock(home, "Codex account binding"):
        if cli("user", "profile", "get")["id"] != state["owner"]:
            raise ValueError("当前账号不是安装管理员")
        fresh = private_pin(home, state, runtime, cli)
        current = api.parallel_reads({aid: lambda aid=aid: cli("agent", "get", aid) for aid in agents})
        if fresh != pin or any(a.get("status") != "idle" or any(a.get(k) != agents[aid].get(k)
                          for k in ("id", "owner_id", "workspace_id", "runtime_id")) for aid, a in current.items()):
            raise ValueError("绑定变化或节点仍在运行；等待空闲后重试，不中止在途 Run")
        proof = account_proof(selected["home"], expected=proof["account_fingerprint"])
        # Stage the reusable launcher before the atomic pin replacement.
        root = home / "account-runtime"
        source = Path(__file__).with_name("codex_account_runtime.py")
        staging = root / "codex_account.py.new"
        if staging.is_symlink() or staging.resolve() != staging:
            raise ValueError("账户入口暂存路径被重定向")
        staging.write_bytes(source.read_bytes())
        staging.replace(root / "codex_account.py")
        changed = dict(pin, codex_home=proof["home"], account_fingerprint=proof["account_fingerprint"], epoch=uuid.uuid4().hex)
        save(root / "binding.json", changed)
        if api.load(root / "binding.json") != changed:
            raise ValueError("账户绑定回读失败")
        current_state = api.load(home / "native.json")
        if current_state.pop("quota_recovery", None) is not None:
            save(home / "native.json", current_state)
        result.update(proof, epoch=changed["epoch"])
        save(root / "account-switch.json", result)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--account", help="本机 Orca Codex 账户邮箱或 ID；不按安装会话猜测")
    group.add_argument("--codex-home", type=Path, help="非 Orca 场景显式指定已有认证目录；仅通过账户 API 核实身份")
    parser.add_argument("--runtime", help="已有安装中需要改绑的独立 Codex Runtime UUID")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(bind(args.state_dir, account=args.account, codex_home=args.codex_home,
                              runtime_id=args.runtime, apply=args.apply), ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        # Provider/CLI stderr may contain credentials. Report only local validation messages.
        print(str(error) if isinstance(error, ValueError) else f"账户操作失败：{type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
