"""Shared workflow password gate for administrator bootstrap and online updates.

Try the current user's system credential store before prompting in a real terminal.
Passwords are never accepted from arguments, environment variables or chat.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import multica_api
from multica_api import load

ACTION_MARKER = "MTW_ACTION_REQUIRED workflow-password"
WAIT_SECONDS = 600
SCRIPTS = Path(__file__).resolve().parent
WIZARD = SCRIPTS / "wizard.py"
REQUIREMENTS = SCRIPTS.parent / "requirements-workflow-access.txt"
REFUSED = "未通过共享工作流授权密码验证，已拒绝更新线上设置"
MISSING_MSG = "尚未设置有效的共享工作流授权密码，已拒绝更新线上设置"

_WIN_CMD_META = frozenset(' \t"&()|<>^;,\'$`')
_POSIX_CMD_META = frozenset(' \t"\'&()|<>;$`\\!*?[]{}~#')


def quote_cmd_arg(value, *, windows=None):
    if windows is None:
        windows = os.name == "nt"
    text = str(value)
    if windows:
        if not text or any(c in _WIN_CMD_META for c in text):
            escaped = text.replace("`", "``").replace('"', '`"').replace("$", "`$")
            return f'"{escaped}"'
        return text
    if not text or any(c in _POSIX_CMD_META for c in text):
        return shlex.quote(text)
    return text


def format_cmd(parts, *, windows=None):
    if windows is None:
        windows = os.name == "nt"
    formatted = [quote_cmd_arg(p, windows=windows) for p in parts]
    if windows and formatted and formatted[0].startswith('"'):
        return "& " + " ".join(formatted)
    return " ".join(formatted)


def has_crypto():
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: F401
        return True
    except ImportError:
        return False


def crypto_prefix():
    """Python command able to run password operations, or None."""
    if has_crypto():
        return [sys.executable or "python"]
    uv = shutil.which("uv")
    if uv and REQUIREMENTS.is_file():
        return [uv, "run", "--no-project", "--python", "3.12", "--with-requirements", str(REQUIREMENTS), "python"]
    return None


def access_cmd(prefix, action, home, *extra, profile=None, expected_actor=None):
    selected = [f"--profile={profile}"] if profile is not None else []
    if expected_actor is not None:
        selected.append(f"--expected-actor={expected_actor}")
    return [*prefix, str(WIZARD), "--workflow-access", action, "--state-dir", str(home), *selected, *extra]


def manual_command(home, *, profile=None):
    prefix = crypto_prefix() or [sys.executable or "python"]
    if len(prefix) > 1 and prefix[0] == shutil.which("uv"):
        prefix = ["uv", *prefix[1:]]
    return access_cmd(prefix, "authorize", home, profile=profile)


def print_required(home, reason, *, show_setup_cmd=True, profile=None):
    """Stable marker for agents: stop and ask the human; never type or collect the password."""
    print(ACTION_MARKER)
    print(f"【必须操作】{reason}")
    if show_setup_cmd:
        print("请安装管理员本人在自己的终端运行以下命令（密码只在终端隐藏输入，切勿发到聊天或命令参数里）：")
        if crypto_prefix() is None and REQUIREMENTS.is_file():
            print(" ", format_cmd([sys.executable or "python", "-m", "pip", "install", "-r", str(REQUIREMENTS)]))
        print(" ", format_cmd(manual_command(home, profile=profile)))
    else:
        print("请安装管理员本人在自己的交互终端重新运行本次更新命令（不要加 --non-interactive），按提示输入密码（切勿发到聊天或命令参数里）。")


def _utf8_env():
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    return env


def native_config(home, *, profile=None):
    raw = Path(home).expanduser()
    if raw.is_symlink() or getattr(raw, "is_junction", lambda: False)():
        raise ValueError("未找到可信的 native.json，无法核验共享工作流授权密码")
    path = raw.resolve() / "native.json"
    if not path.is_file() or path.is_symlink() or path.resolve() != path:
        raise ValueError("未找到可信的 native.json，无法核验共享工作流授权密码")
    config = load(path)
    if profile is not None:
        config["profile"] = profile or None
    return config


@contextmanager
def native_context(config):
    ws_val = None
    try:
        ws_val = str(uuid.UUID(str(config.get("workspace"))))
    except (ValueError, TypeError):
        pass
    prof_token = multica_api.profile.set(config.get("profile") or None)
    ws_token = multica_api.workspace_id.set(ws_val)
    try:
        with multica_api.uncached_reads():
            multica_api.check_scope(config)
            yield
    finally:
        multica_api.workspace_id.reset(ws_token)
        multica_api.profile.reset(prof_token)


def password_enabled(home):
    """True/False from the live CONTROL records; None when it cannot be checked."""
    try:
        config = native_config(home)
        import workflow_access
        try:
            with native_context(config):
                return bool(workflow_access.manage(config, "status", api=multica_api.cli).get("enabled"))
        except ImportError:
            prefix = crypto_prefix()
            if prefix is None:
                raise
            proc = subprocess.run(
                access_cmd(prefix, "status", Path(home).expanduser().resolve()),
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=_utf8_env(), check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(detail or "status check failed")
            data = json.loads(proc.stdout)
            return bool(isinstance(data, dict) and data.get("enabled"))
    except (ImportError, ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        print(f"无法核实共享工作流授权密码状态：{exc}")
        return None


def check_valid_password(home, prefix, challenge, proof_file, *, profile=None, expected_actor=None):
    """Check live permissions before prompting and try to sign without opening a terminal."""
    import workflow_access
    if has_crypto():
        config = native_config(home, profile=profile)
        with native_context(config):
            return workflow_access.sign_update(config, challenge, proof_file, api=multica_api.cli,
                                               saved_only=True, expected_actor=expected_actor)["signed"]
    proc = subprocess.run(
        access_cmd(prefix, "authorize", home, "--saved-only", "--challenge", challenge, "--out", str(proof_file),
                   profile=profile, expected_actor=expected_actor),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=_utf8_env(), check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ValueError(f"{REFUSED}：{detail}" if detail else REFUSED)
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise ValueError(f"{REFUSED}：{exc}") from None
    if not isinstance(data, dict) or type(data.get("signed")) is not bool:
        raise ValueError(REFUSED)
    if data.get("enabled") is False:
        raise workflow_access.MissingPasswordError(MISSING_MSG)
    return data["signed"]


def popup_disabled():
    return os.environ.get("MTW_PASSWORD_POPUP", "").strip().lower() in ("0", "off", "false", "no")


def launch_window(cmd):
    """Open a visible terminal window for the human. Returns a handle, or None when impossible."""
    if popup_disabled():
        return None
    try:
        if sys.platform == "win32":
            return subprocess.Popen(cmd, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10))
        if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
            return None
        if sys.platform == "linux" and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            # Keep the launcher alive until the prompt exits so wait_for can detect cancellation.
            for terminal, flags in (("gnome-terminal", ("--wait", "--")), ("konsole", ("--separate", "-e")),
                                    ("xterm", ("-e",))):
                path = shutil.which(terminal)
                if path and (terminal != "xterm" or os.environ.get("DISPLAY")):
                    return subprocess.Popen([path, *flags, *cmd])
        if sys.platform == "darwin":
            # Terminal.app starts its own login shell and may not inherit the caller's opt-out.
            import workflow_credentials
            if not workflow_credentials.enabled():
                cmd = ["env", "MTW_REMEMBER_PASSWORD=0", *cmd]
            line = " ".join(shlex.quote(str(c)) for c in cmd)
            script = line.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(["osascript", "-e", f'tell application "Terminal" to do script "{script}"',
                            "-e", 'tell application "Terminal" to activate'],
                           check=True, capture_output=True, timeout=30)
            return "launched"
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def wait_for(handle, done, *, status_file=None, timeout=WAIT_SECONDS, interval=2.0, poll_interval=None):
    deadline = time.monotonic() + timeout
    next_done = 0.0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if poll_interval is None or now >= next_done:
            if done():
                return True
            if poll_interval is not None:
                next_done = now + poll_interval
        if status_file is not None and Path(status_file).is_file():
            return done()
        if hasattr(handle, "poll") and handle.poll() is not None:
            return done()
        time.sleep(interval)
    if hasattr(handle, "terminate") and handle.poll() is None:
        handle.terminate()
    return done()


def run_in_terminal(cmd, *, interactive, done, status_file=None, interval=2.0, poll_interval=None):
    """Run a password prompt here when interactive, else in a new window. False if no terminal is reachable."""
    if interactive:
        try:
            subprocess.run(cmd, check=False)
        except KeyboardInterrupt:
            print()
        return True
    popup_cmd = [*cmd, *(["--status-file", str(status_file)] if status_file is not None else []), "--pause"]
    handle = launch_window(popup_cmd)
    if handle is None:
        return False
    print(f"已弹出密码窗口，请在新窗口中输入共享工作流授权密码（最多等待 {WAIT_SECONDS // 60} 分钟）…", flush=True)
    wait_for(handle, done, status_file=status_file, interval=interval, poll_interval=poll_interval)
    return True


def ensure_configured(home, *, interactive):
    """Mandatory password right after the first administrator bootstrap."""
    home = Path(home)
    if password_enabled(home):
        print("共享工作流授权密码已配置。")
        return dict(status="already_set")
    prefix = crypto_prefix()
    pending = "安装已完成，但尚未设置共享工作流授权密码；设置之前，所有线上设置更新都会被拒绝。"
    if prefix is None:
        print("当前 Python 环境未安装 cryptography，且未检测到 uv，无法设置共享工作流授权密码。")
        print_required(home, pending)
        return dict(status="pending", reason="missing_crypto")
    print("首次管理员安装：必须设置共享工作流授权密码。")
    with tempfile.TemporaryDirectory(prefix="mtw-pw-") as tmp:
        status_file = Path(tmp) / "status.json"
        reached = run_in_terminal(
            access_cmd(prefix, "authorize", home),
            interactive=interactive,
            done=lambda: password_enabled(home) is True,
            status_file=status_file,
            interval=2.0,
            poll_interval=20.0,
        )
    if password_enabled(home):
        print("共享工作流授权密码已设置。")
        return dict(status="configured")
    print_required(home, pending)
    return dict(status="pending", reason="not_set" if reached else "no_terminal")


def _verify(home, prefix, challenge, proof_file, *, profile=None):
    if has_crypto():
        import workflow_access
        config = native_config(home, profile=profile)
        with native_context(config):
            result = workflow_access.verify_update(config, challenge, json.loads(proof_file.read_text(encoding="utf-8")),
                                                   api=multica_api.cli)
            return result["actor"]
    proc = subprocess.run(access_cmd(prefix, "verify-update", home, "--challenge", challenge,
                                     "--proof-file", str(proof_file), profile=profile),
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=_utf8_env(), check=False)
    try:
        result = json.loads(proc.stdout)
    except ValueError:
        result = None
    if proc.returncode or not isinstance(result, dict) or result.get("valid") is not True:
        raise ValueError(f"{REFUSED}：{(proc.stderr or proc.stdout or '').strip()}")
    return result.get("actor")


def require_update_authorization(home, *, interactive, purpose, profile=None, expected_actor=None):
    """Require a freshly verified signature for this update, even when the password is saved."""
    # None follows native.json. An explicit empty string selects the CLI default.
    config = native_config(home, profile=profile)
    profile = config.get("profile") or ""
    home = Path(home).expanduser().resolve()
    prefix = crypto_prefix()
    if prefix is None:
        raise ValueError(f"{REFUSED}：当前环境缺少 cryptography 且未安装 uv，请先运行 "
                         + format_cmd([sys.executable or "python", "-m", "pip", "install", "-r", str(REQUIREMENTS)]))
    import workflow_access
    challenge = workflow_access.update_challenge(purpose)
    with tempfile.TemporaryDirectory(prefix="mtw-auth-") as tmp:
        proof_file = Path(tmp) / "proof.json"
        try:
            signed = check_valid_password(home, prefix, challenge, proof_file, profile=profile,
                                          expected_actor=expected_actor)
        except workflow_access.MissingPasswordError:
            print_required(home, f"{MISSING_MSG}。请先设置共享工作流授权密码，再重新执行更新。", profile=profile)
            raise
        if not signed:
            print("更新线上设置前，请验证共享工作流授权密码。", flush=True)
            cmd = access_cmd(prefix, "authorize", home, "--challenge", challenge, "--out", str(proof_file),
                             profile=profile, expected_actor=expected_actor)
            if not run_in_terminal(cmd, interactive=interactive, done=proof_file.is_file,
                                   status_file=Path(tmp) / "status.json"):
                print_required(home, "本次线上更新需要输入共享工作流授权密码，但当前无法打开终端窗口。", show_setup_cmd=False)
                raise ValueError(f"{REFUSED}：当前无法打开密码窗口，请在自己的交互终端重新运行本次命令（不要加 --non-interactive）")
        if not proof_file.is_file():
            detail = "未完成密码验证" if interactive else "未在密码窗口完成验证"
            raise ValueError(f"{REFUSED}：{detail}")
        actor = _verify(home, prefix, challenge, proof_file, profile=profile)
        if expected_actor is not None and actor != expected_actor:
            raise ValueError(f"{REFUSED}：当前账号与预览账号不一致，请重新预览")
    print("已使用本机保存的共享工作流授权密码验证通过。" if signed else "共享工作流授权密码验证通过。")
    return True
