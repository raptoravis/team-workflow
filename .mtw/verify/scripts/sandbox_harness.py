"""Hermetic offline verification sandbox harness for team-workflow (multica-team-workflow).

Guarantees:
- Never touches real Multica servers, GitHub APIs, or ~/.multica user credentials.
- Enforces that both --sandbox-dir and --evidence-dir live strictly outside the target repo.
- Exercises runtime_bundle snapshot release, doc_lint, verify_skill --strict, wizard.py CLI-surface
  admin preview, Explorebot mtw-scoped module discovery/probes, and work-window contracts.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

SANDBOX_MAGIC = "mtw-verify-sandbox-v1"
MOCK_WORKSPACE_ID = "11111111-1111-1111-1111-111111111111"
MOCK_PROJECT_ID = "22222222-2222-2222-2222-222222222222"
MOCK_USER_ID = "33333333-3333-3333-3333-333333333333"
MOCK_RUNTIME_ID = "44444444-4444-4444-4444-444444444444"
MOCK_DAEMON_ID = "daemon-sandbox-local"
MOCK_WORKFLOW_ID = "55555555-5555-5555-5555-555555555555"


def _ensure_outside_repo(repo_dir: Path, target: Path, label: str) -> Path:
    repo_resolved = repo_dir.resolve()
    raw = target.expanduser().absolute()
    target_resolved = raw.resolve()
    if raw != target_resolved or raw.is_symlink() or getattr(raw, "is_junction", lambda: False)():
        raise ValueError(f"{label} 不允许使用重定向目录：{raw}")
    if target_resolved.is_relative_to(repo_resolved) or repo_resolved.is_relative_to(target_resolved):
        raise ValueError(f"{label} must be strictly outside the repository ({repo_resolved}): {target_resolved}")
    return target_resolved


def _sandbox_paths(sandbox: Path) -> dict[str, Path]:
    return {
        "seed_repo": sandbox / "seed-repo",
        "worktrees_dir": sandbox / "worktrees",
        "state_dir": sandbox / "state",
        "mock_platform": sandbox / "mock_platform.json",
        "multica_config_root": sandbox / "multica-config",
    }


def _rmtree_force(target: Path) -> None:
    def _onerror(func, path, _exc_info):
        try:
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            func(path)
        except OSError:
            pass

    shutil.rmtree(target, onerror=_onerror)
    if target.exists():
        raise OSError(f"沙盒清理不完整：{target}")


def _offline_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in ("PATH", "PATHEXT", "SystemRoot", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR",
                                     "COMSPEC", "LANG", "LC_ALL") if k in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
    return env


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_offline_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )
    return proc.stdout.strip()


def _default_mock_platform() -> dict[str, Any]:
    states = [
        {"id": f"st-{idx}", "name": name, "type": stype, "position": idx}
        for idx, (name, stype) in enumerate(
            [
                ("Backlog", "backlog"),
                ("Todo", "unstarted"),
                ("In Progress", "started"),
                ("In Review", "started"),
                ("Blocked", "started"),
                ("Done", "completed"),
                ("Cancelled", "canceled"),
            ],
            1,
        )
    ]
    return {
        "writes": 0,
        "user": {
            "id": MOCK_USER_ID,
            "name": "Sandbox Admin",
            "email": "sandbox@localhost",
            "github_login": "sandboxadmin",
        },
        "workspaces": [
            {
                "id": MOCK_WORKSPACE_ID,
                "name": "MTW RSI Sandbox",
                "slug": "mtw-rsi-sandbox",
                "role": "owner",
            }
        ],
        "members": [
            {
                "id": MOCK_USER_ID,
                "user_id": MOCK_USER_ID,
                "name": "Sandbox Admin",
                "email": "sandbox@localhost",
                "role": "owner",
            }
        ],
        "projects": [
            {
                "id": MOCK_PROJECT_ID,
                "workspace_id": MOCK_WORKSPACE_ID,
                "title": "team-workflow (Sandbox)",
                "status": "in_progress",
                "workflow_id": MOCK_WORKFLOW_ID,
            }
        ],
        "workflows": [
            {
                "id": MOCK_WORKFLOW_ID,
                "name": "Default Workflow",
                "is_default": True,
                "states": states,
                "steps": states,
            }
        ],
        "runtimes": [
            {
                "id": MOCK_RUNTIME_ID,
                "workspace_id": MOCK_WORKSPACE_ID,
                "owner_id": MOCK_USER_ID,
                "name": "sandbox-host · Codex",
                "provider": "codex",
                "status": "online",
                "daemon_id": MOCK_DAEMON_ID,
                "device_info": "sandbox-host · Windows",
            }
        ],
        "runtime_profiles": [],
        "agents": [],
        "autopilots": [],
        "labels": [],
        "views": [],
        "issues": [],
    }


class MockMulticaBackend:
    """In-memory deterministic Multica CLI backend backed by sandbox mock_platform.json."""

    def __init__(self, state_path: Path):
        self.state_path = state_path
        self.data = json.loads(state_path.read_text(encoding="utf-8"))

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")

    def cli(self, *args: str, stdin: str | None = None, json_output: bool = True) -> Any:
        tup = tuple(args)
        if tup == ("workspace", "list"):
            return list(self.data["workspaces"])
        if tup[:2] == ("workspace", "get"):
            return dict(self.data["workspaces"][0])
        if tup == ("workspace", "member", "list"):
            return list(self.data["members"])
        if tup == ("user", "profile", "get"):
            return dict(self.data["user"])
        if tup == ("project", "list"):
            return list(self.data["projects"])
        if tup[:2] == ("project", "get"):
            return dict(self.data["projects"][0])
        if tup[:3] == ("project", "workflow", "get"):
            return {"uses_default": True, "workflow": dict(self.data["workflows"][0])}
        if tup == ("workflow", "list"):
            return list(self.data["workflows"])
        if tup[:2] == ("workflow", "get"):
            return dict(self.data["workflows"][0])
        if tup == ("runtime", "list"):
            return list(self.data["runtimes"])
        if tup == ("runtime", "profile", "list"):
            return list(self.data["runtime_profiles"])
        if tup == ("agent", "list"):
            return list(self.data["agents"])
        if tup == ("autopilot", "list"):
            rows = list(self.data["autopilots"])
            return {"autopilots": rows, "total": len(rows)}
        if tup == ("label", "list"):
            return list(self.data["labels"])
        if tup == ("view", "list"):
            return list(self.data["views"])
        if tup[:2] == ("issue", "list"):
            rows = list(self.data["issues"])
            return {"issues": rows, "total": len(rows), "has_more": False}
        if "--dry-run" in tup:
            return {"dry_run": True}
        # Any write command increments writes counter so preview tests can assert writes == 0.
        self.data["writes"] = int(self.data.get("writes", 0)) + 1
        self.save()
        raise RuntimeError(f"Sandbox preview unexpectedly attempted platform mutation: {tup}")


def cmd_launch(args: argparse.Namespace) -> int:
    repo = Path(args.repo_dir).expanduser().resolve()
    sandbox = _ensure_outside_repo(repo, Path(args.sandbox_dir), "--sandbox-dir")
    if sandbox.exists() and any(sandbox.iterdir()):
        _load_sandbox(repo, args.sandbox_dir)
        _rmtree_force(sandbox)

    sandbox.mkdir(parents=True, exist_ok=True)
    paths = _sandbox_paths(sandbox)
    bare = sandbox / "origin.git"
    work_init = sandbox / "_seed_init"
    seed_repo = paths["seed_repo"]
    state_dir = paths["state_dir"]
    for folder in (work_init, paths["worktrees_dir"], state_dir, paths["multica_config_root"]):
        folder.mkdir(parents=True, exist_ok=True)

    _git(sandbox, "init", "--bare", "--initial-branch=rsi", str(bare))
    _git(sandbox, "init", "--initial-branch=rsi", str(work_init))
    _git(work_init, "config", "user.name", "Sandbox Fixture")
    _git(work_init, "config", "user.email", "sandbox@localhost")
    (work_init / ".gitignore").write_text(".multica/\n__pycache__/\n", encoding="utf-8")
    (work_init / "README.md").write_text("# Sandbox RSI Seed\n", encoding="utf-8")
    # Copy minimal verify skill into seed repo so verify_skill bootstrap probes see a valid target repo.
    v_src = repo / ".mtw" / "verify"
    if v_src.is_dir():
        shutil.copytree(v_src, work_init / ".mtw" / "verify")
    _git(work_init, "add", ".")
    _git(work_init, "commit", "-m", "chore: initialize sandbox rsi branch")
    _git(work_init, "push", str(bare), "HEAD:refs/heads/rsi")
    _rmtree_force(work_init)

    _git(sandbox, "clone", "--branch", "rsi", str(bare), str(seed_repo))
    seed_sha = _git(seed_repo, "rev-parse", "HEAD")

    checks_spec = {
        "executor": "host",
        "commands": [
            [sys.executable, "tools/doc_lint.py"],
        ],
    }
    (state_dir / "checks.json").write_text(json.dumps(checks_spec, indent=2), encoding="utf-8")
    platform_path = paths["mock_platform"]
    platform_path.write_text(json.dumps(_default_mock_platform(), indent=2, ensure_ascii=False), encoding="utf-8")

    meta = {
        "magic": SANDBOX_MAGIC,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "repo_dir": str(repo),
        "sandbox_dir": str(sandbox),
        "seed_sha": seed_sha,
        **{key: str(path) for key, path in paths.items()},
    }
    (sandbox / "sandbox.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"status": "launched", **meta}, ensure_ascii=False, indent=2))
    return 0


def _load_sandbox(repo: Path, sandbox_raw: str) -> tuple[Path, dict[str, Any]]:
    sandbox = _ensure_outside_repo(repo, Path(sandbox_raw), "--sandbox-dir")
    marker_file = sandbox / "sandbox.json"
    if not marker_file.is_file() or marker_file.is_symlink() or marker_file.resolve() != marker_file:
        raise ValueError(f"Sandbox not initialized (missing sandbox.json): {sandbox}")
    meta = json.loads(marker_file.read_text(encoding="utf-8"))
    if (not isinstance(meta, dict) or meta.get("magic") != SANDBOX_MAGIC
            or meta.get("sandbox_dir") != str(sandbox) or meta.get("repo_dir") != str(repo.resolve())):
        raise ValueError(f"Invalid sandbox marker in {marker_file}")
    for key, path in _sandbox_paths(sandbox).items():
        if meta.get(key) != str(path) or path.resolve() != path or path.is_symlink():
            raise ValueError(f"沙盒路径与登记不符：{key}")
    return sandbox, meta


def cmd_doctor(args: argparse.Namespace) -> int:
    repo = Path(args.repo_dir).expanduser().resolve()
    sandbox, meta = _load_sandbox(repo, args.sandbox_dir)
    mtw_root = repo / ".agents" / "skills" / "multica-team-workflow"
    scripts_dir = mtw_root / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))

    import runtime_bundle
    import verify_skill as vs

    checks: list[dict[str, Any]] = []

    # 1. Mock platform isolation check
    backend = MockMulticaBackend(Path(meta["mock_platform"]))
    ws_rows = backend.cli("workspace", "list")
    checks.append({
        "name": "hermetic_mock_platform",
        "ok": len(ws_rows) == 1 and ws_rows[0]["id"] == MOCK_WORKSPACE_ID,
        "workspace_id": ws_rows[0]["id"] if ws_rows else None,
    })

    # 2. Runtime snapshot compile + undefined-symbol + isolated 25-module import check
    t0 = time.perf_counter()
    published_scripts = runtime_bundle.runtime_scripts(Path(meta["state_dir"]), apply=True, source=mtw_root)
    release_id = published_scripts.parent.name
    checks.append({
        "name": "runtime_bundle_snapshot",
        "ok": published_scripts.is_dir() and len(release_id) == 24,
        "release": release_id,
        "seconds": round(time.perf_counter() - t0, 3),
    })

    # 3. Repository doc_lint check
    dl_proc = subprocess.run(
        [sys.executable, str(repo / "tools" / "doc_lint.py"), str(repo)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    checks.append({
        "name": "doc_lint",
        "ok": dl_proc.returncode == 0,
        "output": (dl_proc.stdout or dl_proc.stderr).strip()[:300],
    })

    # 4. Target-repo .mtw/verify strict validation
    vs_report = vs.inspect_repo(repo, strict=True)
    checks.append({
        "name": "verify_skill_strict",
        "ok": bool(vs_report.get("valid")),
        "errors": vs_report.get("errors", []),
    })

    all_ok = all(item["ok"] for item in checks)
    print(json.dumps({"status": "ok" if all_ok else "failed", "ok": all_ok, "checks": checks}, ensure_ascii=False, indent=2))
    return 0 if all_ok else 1


@contextlib.contextmanager
def _offline_preview(meta: dict[str, Any]):
    """Only the seed repo's local, read-only Git probes may start a process."""
    seed = Path(meta["seed_repo"])
    env = _offline_env()
    home = meta["multica_config_root"]
    env.update(HOME=home, USERPROFILE=home, CODEX_HOME=str(Path(home) / ".codex"),
               MULTICA_DAEMON_ID=MOCK_DAEMON_ID, MULTICA_TASK_CONFIG_ROOT=home)
    popen = subprocess.Popen
    allowed = {"rev-parse", "check-ref-format", "cat-file", "ls-tree", "show", "merge-base",
               "rev-list", "diff", "log", "branch"}
    rejected = []

    def local_git(cmd, *args, **kwargs):
        if (not isinstance(cmd, (list, tuple)) or len(cmd) < 2 or cmd[0] != "git"
                or kwargs.get("shell") or kwargs.get("executable")
                or (cmd[1] not in allowed and list(cmd[1:]) != ["remote", "get-url", "origin"])
                or Path(kwargs.get("cwd") or ".").resolve() != seed):
            rejected.append(True)
            raise RuntimeError("离线预览拒绝未登记的子进程")
        kwargs["env"] = env
        return popen(cmd, *args, **kwargs)

    with patch.dict(os.environ, env, clear=True), patch.object(subprocess, "Popen", local_git):
        yield
    if rejected:
        raise RuntimeError("离线预览检测到未登记的子进程")


def _run_journey_wizard_preview(repo: Path, meta: dict[str, Any], mtw_scripts: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    if str(mtw_scripts) not in sys.path:
        sys.path.insert(0, str(mtw_scripts))
    import multica_api
    import model_settings
    import wizard

    backend = MockMulticaBackend(Path(meta["mock_platform"]))
    fake_tools_ok = {
        "ok": True,
        "tools": [
            {"name": "ego-browser", "ok": True, "installed": True, "on_path": True, "version": "2.3.1", "reason": "ok", "message": "ok"},
            {"name": "cua-driver", "ok": True, "installed": True, "on_path": True, "version": "0.73.7", "reason": "ok", "message": "ok"},
        ],
    }
    argv = [
        "--non-interactive",
        "--mode", "admin",
        "--repo-dir", meta["seed_repo"],
        "--state-dir", meta["state_dir"],
        "--worktree-root", meta["worktrees_dir"],
        "--workspace", MOCK_WORKSPACE_ID,
        "--project", MOCK_PROJECT_ID,
        "--member", "sandboxadmin",
        "--machine", "sandbox",
        "--postfix=-{machine}-{engine}",
        "--branch", "rsi",
        "--tech-lead", MOCK_USER_ID,
        "--roles", "qa=codex dev=codex review=codex verify=codex",
        "--dispatch-engine", "codex",
        "--model-tier", "balanced",
        "--issue-workspace",
        "--qa-surface", "cli",
        "--audit-module", ".agents/skills/multica-team-workflow/scripts",
        "--audit-module", ".agents/skills/multica-team-workflow/templates",
        "--audit-module", ".agents/skills/multica-team-workflow/tests",
        "--audit-module", "tools",
        "--scan-publish", "split",
        "--test-publish", "allow",
        "--generalbot",
        "--ci-mode", "verify-only",
        "--merge-policy", "auto",
        "--verify-commit", "allow",
        "--verify-push", "allow",
        "--verify-merge", "allow",
        "--verify-optimization-commit", "allow",
        "--verify-optimization-push", "allow",
        "--verify-optimization-merge", "allow",
        "--verify-ci-branch", "auto",
    ]

    buf = io.StringIO()
    models = [dict(slug=model_settings.CODEX_DISPATCH_MODEL, priority=1, visibility="list",
                   supported_reasoning_levels=[{"effort": e} for e in ("low", "medium", "high", "xhigh")])]
    with _offline_preview(meta):
        with patch.object(multica_api, "cli", side_effect=backend.cli), \
                patch.object(wizard, "cli", side_effect=backend.cli), \
                patch.object(wizard, "ensure_local_tools", return_value=fake_tools_ok), \
                patch.object(wizard, "device_binding", return_value=None), \
                patch("native.device_binding", return_value=None), \
                patch.object(model_settings, "codex_catalog", return_value=models), \
                patch("feature_catalog.remote_tip", return_value=meta["seed_sha"]), \
                patch("native.cli", side_effect=backend.cli), \
                patch("provision.cli", side_effect=backend.cli), \
                patch("provision.check_account", return_value=None), \
                patch("native.saved_auth_context", return_value={
                    "provider": "codex",
                    "installer_home": str(Path(meta["multica_config_root"]) / ".codex"),
                    "default_home": str(Path(meta["multica_config_root"]) / ".codex"),
                    "installer_uses_default_home": True,
                    "runtime_account_verified": False,
                }), \
                patch("workflow_admin.project_issues", return_value=[]), \
                contextlib.redirect_stdout(buf):
            wizard.main(argv)

    out = buf.getvalue()
    saved_after = json.loads(Path(meta["mock_platform"]).read_text(encoding="utf-8"))
    ok = (
        "仅预览，未修改项目或节点。" in out
        and "Native Autopilot" in out
        and int(saved_after.get("writes", 0)) == 0
    )
    return {
        "journey": "wizard-preview",
        "ok": ok,
        "platform_writes": int(saved_after.get("writes", 0)),
        "seconds": round(time.perf_counter() - t0, 3),
        "excerpt": out.splitlines()[-15:],
    }


def _run_journey_explore_audit(repo: Path, meta: dict[str, Any], mtw_scripts: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    if str(mtw_scripts) not in sys.path:
        sys.path.insert(0, str(mtw_scripts))
    import native_dispatch as nd

    fake_tree = {
        "tree": [
            {"path": ".agents", "type": "tree", "sha": "1" * 40},
            {"path": ".agents/skills/multica-team-workflow/scripts", "type": "tree", "sha": "2" * 40},
            {"path": ".agents/skills/multica-team-workflow/templates", "type": "tree", "sha": "3" * 40},
            {"path": ".agents/skills/multica-team-workflow/tests", "type": "tree", "sha": "4" * 40},
            {"path": ".agents/skills/orca-team-workflow/scripts", "type": "tree", "sha": "5" * 40},
            {"path": "tools", "type": "tree", "sha": "6" * 40},
        ]
    }

    class SandboxDispatcher:
        repo = "raptoravis/team-workflow"
        scope = "sandboxscope"
        repository = "github.com/raptoravis/team-workflow"
        branch = "rsi"
        _gh_list_code_modules = nd.NativeDispatcher._gh_list_code_modules

        def __init__(self, cfg):
            self.config = cfg
            self.io = types.SimpleNamespace(gh=lambda *a, **kw: fake_tree)

    rsi_disp = SandboxDispatcher({
        "qa_surface": "cli",
        "audit_modules": [
            ".agents/skills/multica-team-workflow/scripts",
            ".agents/skills/multica-team-workflow/templates",
            ".agents/skills/multica-team-workflow/tests",
            "tools",
        ],
    })
    mods = rsi_disp._gh_list_code_modules(meta["seed_sha"])
    target = nd.NativeDispatcher._select_next_refactor_target(rsi_disp, meta["seed_sha"], [])
    prior_refactors = [
        {
            "status": "done",
            "created_at": f"2026-12-25T0{index}:00:00Z",
            "title": f"mtw:[explore] refactor:tools-{lens_id}",
            "description": f"重构目标 ID：`tools-{lens_id}`\n`tools`\n{lens_id}",
        }
        for index, (lens_id, _, _) in enumerate(nd.REFACTOR_LENSES, 1)
    ]
    cli_target = nd.NativeDispatcher._select_next_refactor_target(rsi_disp, meta["seed_sha"], prior_refactors)
    normal = SandboxDispatcher({})
    normal_mods = normal._gh_list_code_modules(meta["seed_sha"])

    ok = (
        ".agents/skills/multica-team-workflow/scripts" in mods
        and all("orca-team-workflow" not in m for m in mods)
        and all(not m.startswith(".agents") for m in normal_mods)
        and target is not None
        and not target["target_id"].startswith(".")
        and target["priority"] == "P0"
        and cli_target is not None
        and cli_target["lens_id"] == "workflow-prompt-efficiency"
    )
    return {
        "journey": "explore-audit",
        "ok": ok,
        "rsi_modules": mods,
        "normal_repo_modules": normal_mods,
        "first_refactor_target": target,
        "cli_refactor_target": cli_target,
        "seconds": round(time.perf_counter() - t0, 3),
    }


def _run_journey_work_window(repo: Path, meta: dict[str, Any], mtw_scripts: Path) -> dict[str, Any]:
    t0 = time.perf_counter()
    if str(mtw_scripts) not in sys.path:
        sys.path.insert(0, str(mtw_scripts))
    import native_contract as contract
    import setup_workflow as sw

    sched = contract.build_work_schedule("09:00-17:00", days="mon-fri", timezone_name="Asia/Shanghai")
    open_dt = datetime(2026, 12, 25, 2, 0, 0, tzinfo=timezone.utc)  # Friday 10:00 Asia/Shanghai
    closed_dt = datetime(2026, 12, 25, 11, 0, 0, tzinfo=timezone.utc)  # Friday 19:00 Asia/Shanghai
    st_open = contract.work_schedule_state(sched, now=open_dt)
    st_closed = contract.work_schedule_state(sched, now=closed_dt)

    scope_cli = dict(
        workspace=MOCK_WORKSPACE_ID,
        project=MOCK_PROJECT_ID,
        repository="github.com/raptoravis/team-workflow",
        branch="rsi",
        tech_lead=MOCK_USER_ID,
        workflow_version=sw.WORKFLOW_VERSION,
        qa_surface="cli",
    )
    qa_cli, _ = sw.render_worker(
        scope_cli,
        "qa",
        "mtw:qa-sandbox-codex",
        Path(meta["worktrees_dir"]) / "wt-qa",
        2,
        Path(meta["seed_repo"]),
        Path(meta["state_dir"]),
        mtw_scripts,
        Path(meta["worktrees_dir"]),
        None,
    )
    ok = (
        st_open["in_window"] is True
        and st_closed["in_window"] is False
        and contract.QA_SURFACE_CLI_MARKER in qa_cli
        and "/api/deploy-info" not in qa_cli
    )
    return {
        "journey": "work-window",
        "ok": ok,
        "in_window_10am": st_open["in_window"],
        "in_window_7pm": st_closed["in_window"],
        "qa_cli_marker_present": contract.QA_SURFACE_CLI_MARKER in qa_cli,
        "seconds": round(time.perf_counter() - t0, 3),
    }


def cmd_drive(args: argparse.Namespace) -> int:
    repo = Path(args.repo_dir).expanduser().resolve()
    sandbox, meta = _load_sandbox(repo, args.sandbox_dir)
    evidence = _ensure_outside_repo(repo, Path(args.evidence_dir), "--evidence-dir")
    if evidence == sandbox or evidence.is_relative_to(sandbox) or sandbox.is_relative_to(evidence):
        raise ValueError("--evidence-dir must be separate from --sandbox-dir so evidence survives cleanup")
    evidence.mkdir(parents=True, exist_ok=True)

    mtw_root = repo / ".agents" / "skills" / "multica-team-workflow"
    if str(mtw_root / "scripts") not in sys.path:
        sys.path.insert(0, str(mtw_root / "scripts"))
    import runtime_bundle

    published_scripts = runtime_bundle.runtime_scripts(Path(meta["state_dir"]), apply=True, source=mtw_root)
    runners = {
        "wizard-preview": _run_journey_wizard_preview,
        "explore-audit": _run_journey_explore_audit,
        "work-window": _run_journey_work_window,
    }
    selected = list(runners.keys()) if args.journey == "all" else [args.journey]
    results = []
    for name in selected:
        res = runners[name](repo, meta, published_scripts)
        (evidence / f"journey-{name}.json").write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
        results.append(res)

    head_sha = _git(repo, "rev-parse", "HEAD") if (repo / ".git").exists() else None
    summary = {
        "format": "mtw-verify-evidence-v1",
        "ok": all(r["ok"] for r in results),
        "verified_at": datetime.now(timezone.utc).isoformat(),
        "repo_head": head_sha,
        "runtime_release": published_scripts.parent.name,
        "journeys": results,
    }
    summary_path = evidence / "verify-summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"status": "ok" if summary["ok"] else "failed", "summary_file": str(summary_path), **summary}, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


def _summary_bytes(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file() or path.resolve() != path:
        raise ValueError("Expected a regular external verify-summary.json")
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("Cannot read verification summary") from error
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise ValueError("Verification did not succeed")
    return raw


def cmd_cleanup(args: argparse.Namespace) -> int:
    repo = Path(args.repo_dir).expanduser().resolve()
    sandbox = _ensure_outside_repo(repo, Path(args.sandbox_dir), "--sandbox-dir")
    if args.evidence_dir is not None:
        ev = _ensure_outside_repo(repo, Path(args.evidence_dir), "--evidence-dir")
        if ev.is_relative_to(sandbox) or sandbox.is_relative_to(ev):
            raise ValueError("证据目录与沙盒目录必须彼此独立")
        summary = ev / "verify-summary.json"
        before = _summary_bytes(summary)
    if sandbox.exists():
        _load_sandbox(repo, args.sandbox_dir)
        _rmtree_force(sandbox)

    evidence_intact = None
    if args.evidence_dir is not None:
        if _summary_bytes(summary) != before:
            raise ValueError("Verification summary changed during cleanup")
        evidence_intact = True

    print(json.dumps({
        "status": "cleaned",
        "sandbox_removed": not sandbox.exists(),
        "evidence_intact": evidence_intact,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    repo = Path(args.repo_dir).expanduser().resolve()
    sandbox = _ensure_outside_repo(repo, Path(args.sandbox_dir), "--sandbox-dir")
    evidence = _ensure_outside_repo(repo, Path(args.evidence_dir), "--evidence-dir")
    if sandbox.is_relative_to(evidence) or evidence.is_relative_to(sandbox):
        raise ValueError("证据目录与沙盒目录必须彼此独立")
    for directory in (sandbox, evidence):
        if directory.exists() and any(directory.iterdir()):
            raise ValueError("check requires fresh sandbox and evidence directories")
    for step in (cmd_launch, cmd_doctor, cmd_drive):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = step(args)
        if code:
            print(output.getvalue(), end="")
            return code
    return cmd_cleanup(args)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="subcommand", required=True)

    check = sub.add_parser("check", help="Run the full offline lifecycle in two new, separate external directories.")
    check.add_argument("--repo-dir", default=".")
    check.add_argument("--sandbox-dir", required=True)
    check.add_argument("--evidence-dir", required=True)
    check.set_defaults(func=cmd_check, journey="all")

    p_launch = sub.add_parser("launch", help="Initialize an offline sandbox outside the repository.")
    p_launch.add_argument("--repo-dir", default=".")
    p_launch.add_argument("--sandbox-dir", required=True)
    p_launch.set_defaults(func=cmd_launch)

    p_doc = sub.add_parser("doctor", help="Run read-only sandbox & runtime snapshot diagnostics.")
    p_doc.add_argument("--repo-dir", default=".")
    p_doc.add_argument("--sandbox-dir", required=True)
    p_doc.set_defaults(func=cmd_doctor)

    p_drive = sub.add_parser("drive", help="Drive end-to-end offline CLI verification journeys.")
    p_drive.add_argument("--repo-dir", default=".")
    p_drive.add_argument("--sandbox-dir", required=True)
    p_drive.add_argument("--evidence-dir", required=True)
    p_drive.add_argument("--journey", choices=("all", "wizard-preview", "explore-audit", "work-window"), default="all")
    p_drive.set_defaults(func=cmd_drive)

    p_clean = sub.add_parser("cleanup", help="Destroy the sandbox and verify external evidence remains intact.")
    p_clean.add_argument("--repo-dir", default=".")
    p_clean.add_argument("--sandbox-dir", required=True)
    p_clean.add_argument("--evidence-dir")
    p_clean.set_defaults(func=cmd_cleanup)

    parsed = parser.parse_args(argv)
    return parsed.func(parsed)


if __name__ == "__main__":
    raise SystemExit(main())
