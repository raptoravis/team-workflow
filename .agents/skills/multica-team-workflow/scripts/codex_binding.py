"""Opt-in, machine-local Codex account checks for built-in Multica runtimes."""

from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from threading import Timer

from multica_api import cli, profile


def device_binding(runtime):
    """A device can have a different runtime UUID in every workspace."""
    device = runtime.get("daemon_id") or ""
    if (runtime.get("provider", "").lower() != "codex" or runtime.get("profile_id")
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", device)):
        return None
    owner = runtime.get("owner_id") or ""
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", owner):
        raise ValueError("Codex Runtime 缺少有效的归属")
    root = Path.home() / ".multica" / "codex-accounts"
    scoped = root / (device + "." + owner + ".json")
    file = scoped if scoped.exists() or scoped.is_symlink() else root / (device + ".json")
    if file.is_symlink() or file.resolve() != file:
        raise ValueError("Codex 账户绑定文件被重定向")
    if not file.exists():
        return None
    saved = json.loads(file.read_text(encoding="utf-8-sig"))
    if (not isinstance(saved, dict) or saved.get("daemon_id") != device
            or not runtime.get("owner_id") or saved.get("owner_id") != runtime["owner_id"]
            or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", saved.get("daemon_profile", ""))
            or not re.fullmatch(r"[a-f0-9]{16}", saved.get("account_fingerprint", ""))
            or not Path(saved.get("codex_home", "")).is_absolute()
            or not Path(saved["codex_home"]).is_dir()):
        raise ValueError("本机 Codex 账户绑定无效或与 Runtime 归属不符")
    return dict(runtime_id=runtime["id"], **{k: saved[k] for k in
                ("daemon_id", "daemon_profile", "codex_home", "account_fingerprint")})


def daemon_home(runtime, binding):
    # The CLI used to provision agents may be logged in under another profile.
    token = profile.set(binding["daemon_profile"])
    try:
        state = cli("daemon", "status")
    finally:
        profile.reset(token)
    if (state.get("status") != "running" or state.get("daemon_id") != binding["daemon_id"]
            or not state.get("pid") or not any(
                ws["id"] == runtime["workspace_id"] and runtime["id"] in ws["runtimes"]
                for ws in state.get("workspaces", []))):
        raise ValueError("无法确认所选工作区的 Codex Runtime 已在绑定的 daemon 上运行")
    try:
        import psutil
    except ImportError:
        raise ValueError("已固定 Codex 账户，需要 psutil 核对 daemon 的 CODEX_HOME") from None
    try:
        process = psutil.Process(state["pid"])
        if process.name().lower() not in ("multica.exe", "multica"):
            raise ValueError("Multica daemon 进程身份不符")
        env = process.environ()
        if env.get("CODEX_HOME"):
            return env["CODEX_HOME"]
        # The installer and the daemon may run under different OS accounts.
        home = env.get("USERPROFILE" if sys.platform == "win32" else "HOME")
        if not home or not Path(home).is_absolute():
            raise ValueError("无法从 Multica daemon 进程环境确认默认 CODEX_HOME")
        return str(Path(home) / ".codex")
    except psutil.Error:
        raise ValueError("无法核对 Multica daemon 进程环境") from None


def read_limits(home):
    """Query the authenticated Codex app-server without starting a model turn."""
    exe = shutil.which("codex")
    if not exe:
        raise ValueError("找不到 Codex CLI")
    with subprocess.Popen([exe, "app-server"], env=dict(os.environ, CODEX_HOME=home),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding="utf-8") as proc:
        # Keep stdin open until the asynchronous response arrives. EOF cancels
        # pending requests, including the quota lookup.
        timer = Timer(25, proc.kill)
        timer.start()
        try:
            def send(method, params, request_id=None):
                msg = dict(method=method, params=params)
                if request_id is not None:
                    msg["id"] = request_id
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()

            send("initialize", {"clientInfo": {"name": "multica-preflight", "version": "1"}}, 1)
            for line in proc.stdout:
                stripped = line.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    message = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if message.get("id") == 1 and "result" in message:
                    send("initialized", {})
                    send("account/rateLimits/read", None, 2)
                elif message.get("id") == 2 and isinstance(message.get("result"), dict):
                    return message["result"]
                elif "error" in message:
                    break
        finally:
            timer.cancel()
            with suppress(OSError):
                proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    raise ValueError("Codex 未返回额度信息，未创建或改绑 bot")


def check_account(runtime):
    binding = device_binding(runtime)
    if not binding:
        return
    home = daemon_home(runtime, binding)
    if not home or Path(home) != Path(binding["codex_home"]):
        raise ValueError("daemon 的 CODEX_HOME 与已固定账户不符，请从受管入口重启 Multica Desktop")
    limits = read_limits(home)
    account = limits.get("accountId")
    if not account or hashlib.sha256(account.encode()).hexdigest()[:16] != binding["account_fingerprint"]:
        raise ValueError("Codex 实际账户与固定账户不符或无法核实，未创建或改绑 bot")
    if limits.get("ordinaryUsageAllowed") is not True:
        raise ValueError("Codex 当前额度不可用或未能确认，未创建或改绑 bot")
    print("已核对 Codex daemon、账户指纹和可用额度", binding["account_fingerprint"])
