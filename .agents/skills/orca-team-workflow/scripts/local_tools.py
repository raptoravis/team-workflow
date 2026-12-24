"""Verify local host browser & QA automation tools (ego-browser, cua-driver, and Playwright Test Agents >= 1.56)."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

MIN_PLAYWRIGHT_VERSION = (1, 56, 0)
SUPPORTED_PLAYWRIGHT_LOOPS = {
    "claude": "claude",
    "codex": "codex",
    "vscode": "vscode",
    "opencode": "opencode",
}


def parse_semver(text: Any) -> tuple[int, int, int] | None:
    if not isinstance(text, str):
        return None
    m = re.search(r"\b([0-9]+)\.([0-9]+)(?:\.([0-9]+))?\b", text)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def version_supported(version_text: Any) -> bool:
    parsed = parse_semver(version_text)
    return parsed is not None and parsed >= MIN_PLAYWRIGHT_VERSION


def playwright_loop_for_engine(engine: str | None) -> str | None:
    if not isinstance(engine, str):
        return None
    return SUPPORTED_PLAYWRIGHT_LOOPS.get(engine.strip().lower())


def find_playwright_package_dir(repo_dir: str | Path | None, *, playwright_root: str = "") -> str | None:
    if not repo_dir:
        return None
    base = Path(repo_dir)
    if not base.is_dir():
        return None
    candidates: list[Path] = []
    if playwright_root.strip():
        candidates.append(base / playwright_root.strip().strip("/"))
    candidates.extend([base, base / "frontend", base / "e2e", base / "web", base / "apps" / "web"])
    seen: set[Path] = set()
    for directory in candidates:
        if not directory.is_dir():
            continue
        resolved = directory.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        pkg = directory / "package.json"
        if not pkg.is_file():
            continue
        try:
            data = json.loads(pkg.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        deps: dict[str, Any] = {}
        for section in ("devDependencies", "dependencies"):
            blk = data.get(section)
            if isinstance(blk, dict):
                deps.update(blk)
        if "@playwright/test" in deps or "playwright" in deps:
            return str(resolved)
    return None


def _fallback_candidates(name: str, *, platform_name: str, home: Path, env: Any) -> list[Path]:
    if platform_name.startswith("win"):
        local_app = env.get("LOCALAPPDATA")
        if name == "ego-browser":
            paths = [
                home / ".local" / "share" / "ego" / "active_version_dir" / "ego-browser.exe",
                home / ".local" / "share" / "ego" / "active_version" / "ego-browser.exe",
            ]
            if local_app:
                paths.append(Path(local_app) / "Citro Labs" / "ego lite" / "Application" / "ego-browser.exe")
            return paths
        if name == "cua-driver":
            paths = []
            if local_app:
                paths.append(Path(local_app) / "Programs" / "Cua" / "cua-driver" / "bin" / "cua-driver.exe")
            paths.append(home / ".local" / "bin" / "cua-driver.exe")
            paths.append(home / ".cua-driver" / "bin" / "cua-driver.exe")
            return paths
        return []
    if name == "ego-browser":
        return [home / ".local" / "bin" / "ego-browser"]
    if name == "cua-driver":
        return [
            home / ".local" / "bin" / "cua-driver",
            Path("/usr/local/bin/cua-driver"),
            home / ".cua-driver" / "bin" / "cua-driver",
        ]
    return []


def find_executable(
    name: str,
    *,
    platform_name: str | None = None,
    home: Path | None = None,
    env: Any = None,
    which: Any = None,
) -> tuple[str | None, bool]:
    plat = platform_name or sys.platform
    home_dir = Path.home() if home is None else Path(home)
    env_map = os.environ if env is None else env
    which_fn = shutil.which if which is None else which
    found = which_fn(name)
    if found:
        return str(found), True
    for cand in _fallback_candidates(name, platform_name=plat, home=home_dir, env=env_map):
        if cand.is_file() and (plat.startswith("win") or os.access(cand, os.X_OK)):
            return str(cand), False
    return None, False


def _run_cmd(cmd: list[str], *, runner: Any = None, timeout: int = 15, cwd: str | Path | None = None) -> tuple[int, str, str]:
    run_fn = subprocess.run if runner is None else runner
    try:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
        }
        if cwd is not None:
            kwargs["cwd"] = str(cwd)
        res = run_fn(cmd, **kwargs)
        return res.returncode, res.stdout or "", res.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


def _snippet(stdout: str, stderr: str) -> str:
    text = (stderr or stdout or "").strip()
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return " | ".join(lines[:3])[:240]


def check_ego_browser(*, runner=None, platform_name=None, home=None, env=None, which=None) -> dict[str, Any]:
    plat = platform_name or sys.platform
    exe, on_path = find_executable("ego-browser", platform_name=plat, home=home, env=env, which=which)
    if not exe:
        return {
            "name": "ego-browser",
            "ok": False,
            "installed": False,
            "path": None,
            "on_path": False,
            "reason": "missing",
            "message": "未检测到 ego-browser 命令",
            "hint": "从 https://lite.ego.app/ 安装 ego lite 并完成首次 GUI onboarding 后重试",
        }
    code, stdout, stderr = _run_cmd([exe, "skill"], runner=runner, timeout=15)
    if code != 0 or "[ego-browser:skill]" not in stdout or not stdout.strip():
        return {
            "name": "ego-browser",
            "ok": False,
            "installed": True,
            "path": exe,
            "on_path": on_path,
            "reason": "skill_failed" if code != 0 else "unexpected_output",
            "message": f"`ego-browser skill` 检查未通过（exit {code}）：{_snippet(stdout, stderr)}",
            "hint": "请确认已完成 ego lite 首次 GUI onboarding 后重试 `ego-browser skill`",
        }
    first_line = next((ln.strip() for ln in stdout.splitlines() if ln.strip()), "")
    vm = re.search(r"\bv([0-9]+(?:\.[0-9]+)+)\b", first_line)
    version = vm.group(1) if vm else None
    out: dict[str, Any] = {
        "name": "ego-browser",
        "ok": True,
        "installed": True,
        "path": exe,
        "on_path": on_path,
        "version": version,
        "reason": "ok",
        "message": "ego-browser 已就绪" + (f" (v{version})" if version else ""),
    }
    if not on_path:
        out["note"] = f"ego-browser 当前未在 PATH 中，已从 {exe} 验证通过；请确认 Orca 运行环境可读取更新后的 PATH"
    return out


def check_cua_driver(*, runner=None, platform_name=None, home=None, env=None, which=None) -> dict[str, Any]:
    plat = platform_name or sys.platform
    exe, on_path = find_executable("cua-driver", platform_name=plat, home=home, env=env, which=which)
    install_hint = (
        "在 PowerShell 执行：irm https://cua.ai/driver/install.ps1 | iex"
        if plat.startswith("win")
        else '在终端执行：/bin/bash -c "$(curl -fsSL https://cua.ai/driver/install.sh)"'
    )
    if not exe:
        return {
            "name": "cua-driver",
            "ok": False,
            "installed": False,
            "path": None,
            "on_path": False,
            "reason": "missing",
            "message": "未检测到 cua-driver 命令",
            "hint": install_hint,
        }
    v_code, v_stdout, v_stderr = _run_cmd([exe, "--version"], runner=runner, timeout=15)
    if v_code != 0:
        return {
            "name": "cua-driver",
            "ok": False,
            "installed": True,
            "path": exe,
            "on_path": on_path,
            "reason": "version_failed",
            "message": f"`cua-driver --version` 检查失败（exit {v_code}）：{_snippet(v_stdout, v_stderr)}",
            "hint": install_hint,
        }
    version = (v_stdout.strip().splitlines()[0] if v_stdout.strip() else "").strip() or None
    d_code, d_stdout, d_stderr = _run_cmd([exe, "doctor", "--json"], runner=runner, timeout=20)
    combined = f"{d_stdout}\n{d_stderr}"
    if d_code != 0 and re.search(r"unknown (?:flag|option)|unexpected argument|unrecognized", combined, re.I):
        d_code, d_stdout, d_stderr = _run_cmd([exe, "doctor"], runner=runner, timeout=20)
        parsed = None
    else:
        try:
            parsed = json.loads(d_stdout) if d_stdout.strip() else None
        except json.JSONDecodeError:
            parsed = None
    doctor_ok = d_code == 0 and (not isinstance(parsed, dict) or parsed.get("ok") is not False)
    if not doctor_ok:
        return {
            "name": "cua-driver",
            "ok": False,
            "installed": True,
            "path": exe,
            "on_path": on_path,
            "version": version,
            "reason": "doctor_failed",
            "message": f"`cua-driver doctor` 未通过（exit {d_code}）：{_snippet(d_stdout, d_stderr)}",
            "hint": "请运行 `cua-driver doctor` 排查环境与权限",
        }
    out: dict[str, Any] = {
        "name": "cua-driver",
        "ok": True,
        "installed": True,
        "path": exe,
        "on_path": on_path,
        "version": version,
        "reason": "ok",
        "message": "cua-driver 已就绪" + (f" ({version})" if version else ""),
    }
    if not on_path:
        out["note"] = f"cua-driver 当前未在 PATH 中，已从 {exe} 验证通过；请确认 Orca 运行环境可读取更新后的 PATH"
    return out


def check_playwright_agents(
    *,
    repo_dir: str | Path | None = None,
    playwright_root: str = "",
    test_engine: str | None = None,
    runner=None,
    platform_name=None,
    which=None,
) -> dict[str, Any]:
    plat = platform_name or sys.platform
    which_fn = shutil.which if which is None else which
    node_exe = which_fn("node")
    npx_name = "npx.cmd" if plat.startswith("win") else "npx"
    npx_exe = which_fn(npx_name) or (which_fn("npx") if npx_name != "npx" else None)
    loop = playwright_loop_for_engine(test_engine) if test_engine else None
    init_cmd = f"npx playwright init-agents --loop={loop or 'claude'}"
    if not node_exe or not npx_exe:
        return {
            "name": "playwright-test-agents",
            "ok": False,
            "installed": False,
            "path": node_exe or npx_exe,
            "on_path": bool(node_exe and npx_exe),
            "loop": loop,
            "reason": "missing_node",
            "message": "未检测到 node / npx，无法运行 Playwright Test Agents",
            "hint": "请安装 Node.js 20+ 并执行 `npm install -D @playwright/test@latest && npx playwright install chromium`",
        }
    pkg_dir = find_playwright_package_dir(repo_dir, playwright_root=playwright_root) if repo_dir else None
    code, stdout, stderr = _run_cmd(
        [npx_exe, "--no-install", "playwright", "--version"],
        runner=runner,
        timeout=20,
        cwd=pkg_dir or (str(repo_dir) if repo_dir else None),
    )
    if code != 0:
        return {
            "name": "playwright-test-agents",
            "ok": False,
            "installed": False,
            "path": npx_exe,
            "on_path": True,
            "package_dir": pkg_dir,
            "loop": loop,
            "reason": "missing_playwright",
            "message": f"未检测到已安装的 `@playwright/test`：{_snippet(stdout, stderr)}",
            "hint": f"请在项目目录安装 `@playwright/test@latest` 并执行 `{init_cmd}`",
        }
    version_line = (stdout.strip().splitlines()[0] if stdout.strip() else "").strip()
    parsed = parse_semver(version_line)
    if not version_supported(version_line):
        min_ver = ".".join(str(x) for x in MIN_PLAYWRIGHT_VERSION)
        return {
            "name": "playwright-test-agents",
            "ok": False,
            "installed": True,
            "path": npx_exe,
            "on_path": True,
            "package_dir": pkg_dir,
            "version": ".".join(str(x) for x in parsed) if parsed else version_line,
            "loop": loop,
            "reason": "outdated_playwright",
            "message": f"当前 Playwright 版本过低（{version_line}），需要 >= {min_ver}",
            "hint": f"请升级至 `@playwright/test >= {min_ver}` 并执行 `{init_cmd}`",
        }
    ver_str = ".".join(str(x) for x in (parsed or MIN_PLAYWRIGHT_VERSION))
    return {
        "name": "playwright-test-agents",
        "ok": True,
        "installed": True,
        "path": npx_exe,
        "on_path": True,
        "package_dir": pkg_dir,
        "version": ver_str,
        "loop": loop,
        "reason": "ok",
        "message": f"Playwright Test Agents 已就绪 (v{ver_str}" + (f", loop={loop})" if loop else ", mcp_embedded)"),
    }


def check_local_tools(
    *,
    runner=None,
    platform_name=None,
    home=None,
    env=None,
    which=None,
    include_playwright: bool = False,
    repo_dir: str | Path | None = None,
    playwright_root: str = "",
    test_engine: str | None = None,
) -> dict[str, Any]:
    plat = platform_name or sys.platform
    jobs = [
        lambda: check_ego_browser(runner=runner, platform_name=plat, home=home, env=env, which=which),
        lambda: check_cua_driver(runner=runner, platform_name=plat, home=home, env=env, which=which),
    ]
    if include_playwright:
        jobs.append(
            lambda: check_playwright_agents(
                repo_dir=repo_dir,
                playwright_root=playwright_root,
                test_engine=test_engine,
                runner=runner,
                platform_name=plat,
                which=which,
            )
        )
    if runner is not None:
        tools = [job() for job in jobs]
    else:
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            tools = [fut.result() for fut in (pool.submit(j) for j in jobs)]
    return {"ok": all(t["ok"] for t in tools), "tools": tools}


def ensure_local_tools(**kwargs: Any) -> dict[str, Any]:
    report = check_local_tools(**kwargs)
    if not report["ok"]:
        failing = [f"- {t['name']}: {t['message']}" for t in report["tools"] if not t["ok"]]
        raise RuntimeError("本机缺少或未就绪必需工具：\n" + "\n".join(failing))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify local host QA/browser tools for OTW.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report")
    parser.add_argument("--playwright", action="store_true", help="Also check Playwright Test Agents (>= 1.56)")
    parser.add_argument("--repo-dir", help="Target repository path for local @playwright/test check")
    parser.add_argument("--playwright-root", default="", help="Optional repo-relative Playwright root (e.g. frontend)")
    parser.add_argument("--test-engine", help="Target Testbot coding engine")
    args = parser.parse_args(argv)
    report = check_local_tools(
        include_playwright=args.playwright,
        repo_dir=args.repo_dir,
        playwright_root=args.playwright_root,
        test_engine=args.test_engine,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for item in report["tools"]:
            tag = "OK" if item["ok"] else "MISSING"
            print(f"[{tag}] {item['name']}: {item['message']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
