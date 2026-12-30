"""Recursive Self-Improvement (RSI) provisioner, status inspector, canary promoter, and rollback tool for multica-team-workflow.

Architecture:
- Isolates the RSI environment in a dedicated root (default: <parent>/mtw-rsi)
  with separate `repo/` (clean clone), `worktrees/`, and `state/` directories so the
  developer's working checkout (`D:/dev/team-workflow`) is never touched or polluted.
- Targets only `multica-team-workflow` (`mtw`) + `tools`, never `orca-team-workflow` (`otw`).
- Uses `--qa-surface cli` so Web/Doki workflows suffer zero prompt bloat or behavior drift.
- Separates per-issue Git PR merges (`origin/rsi`) from live pipeline upgrades via a
  3-stage canary `promote` check and instant `rollback` ledger, honoring `password_gate.py`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
MTW_REL = Path(".agents/skills/multica-team-workflow")
DEFAULT_BRANCH = "rsi"
DEFAULT_PROFILE = "yunxing"
DEFAULT_PROJECT_TITLE = "team-workflow (MTW RSI)"
DEFAULT_REPO_URL = "https://github.com/raptoravis/team-workflow.git"
DEFAULT_CI_CHECKS = ("contracts",)
DEFAULT_AUDIT_MODULES = (
    ".agents/skills/multica-team-workflow/scripts",
    ".agents/skills/multica-team-workflow/templates",
    ".agents/skills/multica-team-workflow/tests",
    "tools",
)
LEDGER_FILENAME = "promotion-ledger.json"
AUTO_RESULT = "auto-promote.json"
RELEASE_RE = re.compile(r"releases[/\\]([0-9a-f]{24})[/\\]scripts")
GIT_CHOICES = {
    **{f"verify_{prefix}{action}": ("deny", "allow")
       for prefix in ("", "optimization_") for action in ("commit", "push", "merge")},
    "verify_ci_branch": ("deny", "manual", "auto"),
    "scan_publish": ("deny", "allow", "split"),
    "test_publish": ("deny", "allow", "skip"),
}


def default_rsi_root(source_repo: Path = REPO_ROOT) -> Path:
    return source_repo.resolve().parent / "mtw-rsi"


def layout(root: Path) -> dict[str, Path]:
    resolved = Path(root).expanduser().resolve()
    return {
        "root": resolved,
        "repo": resolved / "repo",
        "worktrees": resolved / "worktrees",
        "state": resolved / "state",
        "checks": resolved / "state" / "checks.json",
        "ledger": resolved / "state" / LEDGER_FILENAME,
    }


def build_mtw_checks_spec(python_cmd: str = "python") -> dict[str, Any]:
    """Trusted host checks strictly scoped to multica-team-workflow, tools, and .mtw/verify."""
    return {
        "executor": "host",
        "diff_whitespace_check": True,
        "commands": [
            [python_cmd, ".agents/skills/multica-team-workflow/tests/contracts.py", "all"],
            [python_cmd, "tools/doc_lint.py"],
            [python_cmd, "-m", "unittest", "discover", "-s", "tools"],
            [
                python_cmd,
                ".agents/skills/multica-team-workflow/scripts/verify_skill.py",
                "validate",
                "--strict",
                "--repo-dir",
                ".",
            ],
        ],
    }


def _run(cmd: list[str], *, cwd: Path | None = None, check: bool = True, capture: bool = True,
         timeout: int | None = 300, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL if capture else None,
        timeout=timeout,
        check=check,
    )


def _multica_json(args: list[str], *, profile: str | None = None, workspace_id: str | None = None, runner=_run) -> Any:
    cmd = ["multica"]
    if profile:
        cmd.extend(["--profile", profile])
    if workspace_id:
        cmd.extend(["--workspace-id", workspace_id])
    cmd.extend([*args, "--output", "json"])
    proc = runner(cmd, check=True, capture=True, timeout=60)
    out = (proc.stdout or "").strip()
    return json.loads(out) if out else None


@contextmanager
def candidate_environment():
    """Keep the task session and the operator's CLI profiles out of candidate processes."""
    with tempfile.TemporaryDirectory(prefix="mtw-offline-") as home:
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC",
            "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "PROGRAMFILES", "PROGRAMFILES(X86)",
        }}
        env.update(HOME=home, USERPROFILE=home, LOCALAPPDATA=home, APPDATA=home,
                   XDG_CONFIG_HOME=home, XDG_CACHE_HOME=home, PYTHONNOUSERSITE="1", PYTHONUTF8="1",
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file",
                   GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GH_PROMPT_DISABLED="1",
                   MTW_PASSWORD_POPUP="0")
        if os.name == "nt":
            (Path(home) / "Temp").mkdir()
            # Git for Windows normally supplies this in its disabled system config.
            env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.autocrlf", GIT_CONFIG_VALUE_0="true")
        yield env


def compute_mtw_release_hash(repo_dir: Path) -> str:
    mtw_dir = repo_dir / MTW_REL
    # Never load candidate code into the process holding the promotion capability.
    code = (
        "import pathlib, runpy, sys; root = pathlib.Path(sys.argv[1]); "
        "bundle = runpy.run_path(str(root / 'scripts' / 'runtime_bundle.py')); "
        "print(bundle['_version'](bundle['_files'](root, use_cache=False)))"
    )
    with candidate_environment() as env:
        version = _run([sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(mtw_dir)],
                       cwd=repo_dir, timeout=60, env=env).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{24}", version):
        raise ValueError("无效的运行时版本")
    return version


def node_releases(state_dir: Path) -> dict[str, list[str]]:
    """Inspect registered nodes only, excluding stale instructions left by retired nodes."""
    skills_dir = state_dir / "skills"
    paths = set()
    for manifest in [state_dir / "native.json", *state_dir.glob("local-node-*.json")]:
        if not manifest.is_file():
            continue
        for node in json.loads(manifest.read_text(encoding="utf-8-sig")).get("agents", []):
            if node.get("instructions"):
                path = Path(node["instructions"])
                if path.parent.parent != skills_dir or path.name != "SKILL.md" or path.resolve() != path:
                    raise ValueError("节点指令路径不属于当前套件")
                paths.add(path)
    result = {}
    for path in sorted(paths or skills_dir.glob("*/SKILL.md")):
        versions = sorted(set(RELEASE_RE.findall(path.read_text(encoding="utf-8"))))
        if versions or path in paths:
            result[path.parent.name] = versions
    for binding in ("watchdog-binding.json", "general-patrol-binding.json"):
        path = state_dir / binding
        if path.is_file():
            release = json.loads(path.read_text(encoding="utf-8-sig")).get("release")
            if not isinstance(release, str) or not re.fullmatch(r"[0-9a-f]{24}", release):
                raise ValueError(f"无效的节点版本：{binding}")
            result[binding] = [release]
    return result


def _versions(nodes: dict[str, list[str]]) -> set[str]:
    return {release for versions in nodes.values() for release in versions}


def _uniform_release(nodes: dict[str, list[str]]) -> str | None:
    versions = _versions(nodes)
    return next(iter(versions)) if len(versions) == 1 and all(nodes.values()) else None


def detect_active_release(state_dir: Path) -> str | None:
    return _uniform_release(node_releases(state_dir))


def _verify_installed(state_dir: Path, expected: str) -> None:
    nodes = node_releases(state_dir)
    if _uniform_release(nodes) != expected:
        raise ValueError(f"节点版本未统一到 {expected}，保留原发布台账：{nodes}")


def _remote_branch_sha(repo_dir: Path, branch: str, *, remote="origin", runner=_run) -> str | None:
    ref = f"refs/heads/{branch}"
    proc = runner(["git", "ls-remote", "--heads", "--", remote, ref], cwd=repo_dir, check=False)
    if proc.returncode != 0:
        raise RuntimeError("无法查询目标仓库分支，请检查远端地址和访问权限")
    if not (proc.stdout or "").strip():
        return None
    row = proc.stdout.split()
    if len(row) != 2 or row[1] != ref or not re.fullmatch(r"[0-9a-f]{40}", row[0]):
        raise ValueError("目标仓库未返回唯一匹配的分支记录")
    return row[0]


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"拒绝写入重定向路径：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as f:
            tmp = Path(f.name)
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def _resolve_or_create_workspace(
    *,
    profile: str | None,
    workspace_query: str | None,
    create_name: str | None,
    create_slug: str | None,
    issue_prefix: str,
    apply: bool,
    runner=_run,
) -> dict[str, Any]:
    workspaces = _multica_json(["workspace", "list"], profile=profile, runner=runner) or []
    if workspace_query:
        q = workspace_query.strip().casefold()
        matches = [
            w for w in workspaces
            if w.get("id") == workspace_query
            or (w.get("slug") or "").casefold() == q
            or (w.get("name") or "").casefold() == q
        ]
        if len(matches) == 1:
            return {"status": "existing", "workspace": matches[0]}
        if len(matches) > 1:
            raise ValueError(f"Multiple workspaces matched {workspace_query!r}; pass exact UUID or slug")
        if not create_slug:
            available = ", ".join(f"{w.get('name')} ({w.get('slug') or w.get('id')})" for w in workspaces) or "none"
            raise ValueError(f"Workspace {workspace_query!r} not found. Available: {available}")

    if create_slug or create_name:
        slug = (create_slug or workspace_query or "mtw-rsi").strip().lower()
        name = (create_name or f"MTW RSI ({slug})").strip()
        existing = next((w for w in workspaces if (w.get("slug") or "").casefold() == slug), None)
        if existing:
            return {"status": "existing", "workspace": existing}
        if not apply:
            return {
                "status": "planned_create",
                "workspace": {"id": f"PREVIEW_WS_{slug}", "name": name, "slug": slug},
                "command": ["multica", *(["--profile", profile] if profile else []), "workspace", "create",
                            "--name", name, "--slug", slug, "--issue-prefix", issue_prefix],
            }
        try:
            created = _multica_json(
                ["workspace", "create", "--name", name, "--slug", slug, "--issue-prefix", issue_prefix],
                profile=profile,
                runner=runner,
            )
            ws = created.get("workspace", created) if isinstance(created, dict) else created
            return {"status": "created", "workspace": ws}
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            raise RuntimeError(
                f"无法新建工作区（自托管实例通常限制仅实例管理员可创建工作区）：{detail}\n"
                "建议：由实例管理员先创建工作区，或直接传 `--workspace <现有工作区slug或ID>` 在其中创建独立 RSI Project。"
            ) from None

    if len(workspaces) == 1:
        return {"status": "existing", "workspace": workspaces[0]}
    available = ", ".join(f"{w.get('name')} [slug={w.get('slug')}, id={w.get('id')}]" for w in workspaces) or "none"
    raise ValueError(
        f"检测到 {len(workspaces)} 个工作区（{available}）。请传 `--workspace <slug或ID>` 选择其一，"
        "或传 `--create-workspace-slug <slug> --create-workspace-name <名称>` 新建独立 RSI 工作区。"
    )


def _resolve_or_create_project(
    *,
    profile: str | None,
    workspace_id: str,
    project_query: str | None,
    project_title: str,
    repo_url: str,
    apply: bool,
    runner=_run,
) -> dict[str, Any]:
    if workspace_id.startswith("PREVIEW_WS_"):
        return {
            "status": "planned_create",
            "project": {"id": "PREVIEW_PROJECT", "title": project_title, "workspace_id": workspace_id},
        }
    projects = _multica_json(["project", "list"], profile=profile, workspace_id=workspace_id, runner=runner) or []
    if isinstance(projects, dict):
        projects = projects.get("projects") or []
    target = (project_query or project_title).strip()
    matches = [
        p for p in projects
        if not p.get("archived_at")
        and (p.get("id") == target or (p.get("title") or "").casefold() == target.casefold())
    ]
    if len(matches) == 1:
        return {"status": "existing", "project": matches[0]}
    if len(matches) > 1:
        raise ValueError(f"Multiple active projects matched {target!r}; pass exact project UUID via --project")
    if project_query and re.fullmatch(r"[0-9a-f-]{36}", project_query):
        raise ValueError(f"Project UUID {project_query} not found in workspace {workspace_id}")
    clean_repo_url = repo_url.removesuffix(".git")
    if not apply:
        return {
            "status": "planned_create",
            "project": {"id": "PREVIEW_PROJECT", "title": target, "workspace_id": workspace_id},
            "command": [
                "multica", *(["--profile", profile] if profile else []),
                "--workspace-id", workspace_id,
                "project", "create", "--title", target, "--repo", clean_repo_url,
            ],
        }
    created = _multica_json(
        [
            "project", "create",
            "--title", target,
            "--description", "Recursive self-improvement (RSI) & continuous optimization loop for multica-team-workflow",
            "--repo", clean_repo_url,
        ],
        profile=profile,
        workspace_id=workspace_id,
        runner=runner,
    )
    proj = created.get("project", created) if isinstance(created, dict) else created
    return {"status": "created", "project": proj}


def build_wizard_bootstrap_args(
    paths: dict[str, Path],
    *,
    workspace_id: str,
    project_id: str,
    branch: str,
    profile: str | None,
    ci_mode: str,
    ci_checks: list[str],
    merge_policy: str | None,
    work_window: str | None,
    roles: str | None,
    dispatch_engine: str | None,
    model_tier: str | None,
    reuse: bool,
    apply: bool,
    git_choices: dict[str, str] | None = None,
) -> list[str]:
    wizard_py = paths["repo"] / MTW_REL / "scripts" / "wizard.py"
    cmd = [sys.executable, str(wizard_py)]
    if not apply:
        cmd.append("--non-interactive")
    cmd.extend([
        "--mode", "admin",
        "--repo-dir", str(paths["repo"]),
        "--state-dir", str(paths["state"]),
        "--worktree-root", str(paths["worktrees"]),
        "--workspace", workspace_id,
        "--project", project_id,
        "--branch", branch,
        "--qa-surface", "cli",
        "--generalbot",
        "--ci-mode", ci_mode,
    ])
    if merge_policy:
        cmd.extend(["--merge-policy", merge_policy])
    for key in GIT_CHOICES:
        decision = (git_choices or {}).get(key)
        if decision is None and not reuse:
            decision = "deny"
        if decision is not None:
            cmd.extend(["--" + key.replace("_", "-"), decision])
    for mod in DEFAULT_AUDIT_MODULES:
        cmd.extend(["--audit-module", mod])
    if ci_mode == "configured":
        for chk in ci_checks:
            cmd.extend(["--ci-check", chk])
    if profile:
        cmd.extend(["--profile", profile])
    if work_window:
        cmd.extend(["--work-window", work_window])
    if roles:
        cmd.extend(["--roles", roles])
    if dispatch_engine:
        cmd.extend(["--dispatch-engine", dispatch_engine])
    if model_tier:
        cmd.extend(["--model-tier", model_tier])
    if reuse:
        cmd.append("--reuse")
    else:
        cmd.extend(["--postfix=-{machine}-{engine}", "--issue-workspace"])
        if not model_tier:
            cmd.extend(["--model-tier", "balanced"])
    if apply:
        cmd.append("--apply")
    return cmd


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record_ledger_promotion(
    ledger_path: Path,
    *,
    previous_release: str | None,
    previous_sha: str | None,
    current_release: str,
    current_sha: str,
    branch: str,
    note: str,
) -> dict[str, Any]:
    existing = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.is_file() else {}
    history = list(existing.get("history") or [])
    entry = {
        "promoted_at": _utc_now(),
        "branch": branch,
        "from_release": previous_release,
        "from_sha": previous_sha,
        "to_release": current_release,
        "to_sha": current_sha,
        "note": note,
    }
    history.append(entry)
    doc: dict[str, Any] = {
        "format": "mtw-rsi-ledger-v1",
        "branch": branch,
        "current": {"release": current_release, "sha": current_sha, "updated_at": entry["promoted_at"]},
        "last_known_good": (
            {"release": previous_release, "sha": previous_sha}
            if previous_release and previous_sha and previous_release != current_release
            else existing.get("last_known_good")
        ),
        "history": history[-30:],
    }
    _atomic_json(ledger_path, doc)
    return doc


def _published_snapshot(paths, branch, versions, *, runner, prefer_ledger=False):
    """Use the last confirmed publication, even if the seed was advanced independently."""
    if paths["ledger"].is_file():
        ledger = json.loads(paths["ledger"].read_text(encoding="utf-8"))
        current = ledger.get("current") or {}
        if ledger.get("branch") != branch:
            raise ValueError("发布台账与目标分支不一致")
        # A failed fast-forward can leave every node ahead of the last publication.
        release, sha = current.get("release"), current.get("sha")
        if (isinstance(release, str) and re.fullmatch(r"[0-9a-f]{24}", release)
                and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
                and (prefer_ledger or release in versions)):
            return release, sha
    # A pre-ledger installation is recoverable only if its checkout matches its active bundle.
    if len(versions) == 1 and compute_mtw_release_hash(paths["repo"]) in versions:
        sha = runner(["git", "rev-parse", "HEAD"], cwd=paths["repo"]).stdout.strip()
        return next(iter(versions)), sha
    return None, None


@contextmanager
def _candidate_checkout(repo: Path, sha: str, *, runner):
    """Check the exact commit without switching the registered checkout or its branch."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("无效的候选提交")
    with tempfile.TemporaryDirectory(prefix="mtw-rsi-canary-") as temp:
        candidate = Path(temp).resolve() / "candidate"
        runner(["git", "worktree", "add", "--detach", str(candidate), sha], cwd=repo)
        try:
            yield candidate
        finally:
            runner(["git", "worktree", "remove", "--force", str(candidate)], cwd=repo)


def cmd_bootstrap(args: argparse.Namespace, *, runner=_run) -> int:
    source_repo = Path(args.source_repo).expanduser().resolve()
    paths = layout(Path(args.root) if args.root else default_rsi_root(source_repo))
    if paths["root"] == source_repo or paths["root"].is_relative_to(source_repo):
        raise ValueError(f"RSI root must be outside your working checkout ({source_repo}): {paths['root']}")

    profile = args.profile if args.profile != "" else None
    reuse = (paths["state"] / "native.json").is_file()
    git_choices = {k: getattr(args, k) for k in GIT_CHOICES if getattr(args, k) is not None}
    if (paths["repo"] / ".git").exists():
        origin = runner(["git", "remote", "get-url", "origin"], cwd=paths["repo"]).stdout.strip()
        if origin.rstrip("/").removesuffix(".git") != args.repo_url.rstrip("/").removesuffix(".git"):
            raise ValueError("引导仓 origin 与 --repo-url 不一致，已停止安装")
    remote_sha = _remote_branch_sha(source_repo, args.branch, remote=args.repo_url, runner=runner)
    if remote_sha is None and args.apply:
        print(f"目标仓库缺少分支 {args.branch}，未创建工作区或项目。", file=sys.stderr)
        return 2
    previous_release, previous_sha = (None, None)
    if reuse and args.apply:
        previous_release, previous_sha = _published_snapshot(
            paths, args.branch, _versions(node_releases(paths["state"])), runner=runner)
    ws_plan = _resolve_or_create_workspace(
        profile=profile,
        workspace_query=args.workspace,
        create_name=args.create_workspace_name,
        create_slug=args.create_workspace_slug,
        issue_prefix=args.issue_prefix,
        apply=args.apply,
        runner=runner,
    )
    ws = ws_plan["workspace"]
    proj_plan = _resolve_or_create_project(
        profile=profile,
        workspace_id=ws["id"],
        project_query=args.project,
        project_title=args.project_title,
        repo_url=args.repo_url,
        apply=args.apply,
        runner=runner,
    )
    proj = proj_plan["project"]

    plan_report = {
        "mode": "apply" if args.apply else "preview",
        "profile": profile,
        "rsi_root": str(paths["root"]),
        "isolated_seed_repo": str(paths["repo"]),
        "worktrees_dir": str(paths["worktrees"]),
        "state_dir": str(paths["state"]),
        "checks_file": str(paths["checks"]),
        "repo_url": args.repo_url,
        "branch": args.branch,
        "remote_branch_exists": remote_sha is not None,
        "remote_branch_sha": remote_sha,
        "workspace_action": ws_plan["status"],
        "workspace": {"id": ws.get("id"), "name": ws.get("name"), "slug": ws.get("slug")},
        "project_action": proj_plan["status"],
        "project": {"id": proj.get("id"), "title": proj.get("title")},
        "audit_modules": list(DEFAULT_AUDIT_MODULES),
        "git_choices": {k: git_choices.get(k, "inherit" if reuse else "deny") for k in GIT_CHOICES},
        "orca_excluded": True,
    }
    print(json.dumps(plan_report, ensure_ascii=False, indent=2))

    if remote_sha is None:
        print(
            f"\n[提示] 远端 origin 尚未创建 `{args.branch}` 分支。"
            f"请先经授权推送初始化分支（例如 `git push origin HEAD:refs/heads/{args.branch}`），"
            "再执行 rsi.py bootstrap。"
        )
        return 2 if args.apply else 0

    if not args.apply:
        if not paths["repo"].exists():
            print(
                f"\n[预览] 尚未克隆独立引导仓 `{paths['repo']}`。"
                "确认上方 Workspace / Project 与隔离目录无误后，加 `--apply`（建议在本人交互终端执行以便首次设密）即可完成克隆、写入 checks.json 并安装 RSI 套件。"
            )
            return 0
    else:
        for d in (paths["root"], paths["worktrees"], paths["state"]):
            d.mkdir(parents=True, exist_ok=True)
        if not (paths["repo"] / ".git").exists():
            runner(["git", "clone", "--branch", args.branch, args.repo_url, str(paths["repo"])], check=True)
        else:
            runner(["git", "fetch", "origin", args.branch], cwd=paths["repo"], check=True)
            runner(["git", "checkout", args.branch], cwd=paths["repo"], check=True)
            runner(["git", "merge", "--ff-only", f"origin/{args.branch}"], cwd=paths["repo"], check=True)
        # Only a fresh installation needs a checks file before wizard preflight.
        if not reuse and not paths["checks"].exists():
            _atomic_json(paths["checks"], build_mtw_checks_spec())

    if ws["id"].startswith("PREVIEW_") or proj["id"].startswith("PREVIEW_"):
        print("\n[预览] Workspace 或 Project 将在 `--apply` 时新建；创建后将自动调用 wizard.py 完成管理员套件装配。")
        return 0

    ci_checks = list(args.ci_checks or DEFAULT_CI_CHECKS)
    wizard_cmd = build_wizard_bootstrap_args(
        paths,
        workspace_id=ws["id"],
        project_id=proj["id"],
        branch=args.branch,
        profile=profile,
        ci_mode=args.ci_mode,
        ci_checks=ci_checks,
        merge_policy=args.merge_policy,
        work_window=args.work_window,
        roles=args.roles,
        dispatch_engine=args.dispatch_engine,
        model_tier=args.model_tier,
        reuse=reuse,
        apply=args.apply,
        git_choices=git_choices,
    )
    proc = runner(wizard_cmd, capture=False, check=False, timeout=None)
    if proc.returncode == 0 and args.apply and (paths["repo"] / ".git").exists():
        active_rel = compute_mtw_release_hash(paths["repo"])
        _verify_installed(paths["state"], active_rel)
        if args.overwrite_checks:
            _atomic_json(paths["checks"], build_mtw_checks_spec())
        head_sha = runner(["git", "rev-parse", "HEAD"], cwd=paths["repo"]).stdout.strip()
        _record_ledger_promotion(
            paths["ledger"],
            previous_release=previous_release,
            previous_sha=previous_sha,
            current_release=active_rel,
            current_sha=head_sha,
            branch=args.branch,
            note="bootstrap",
        )
    return proc.returncode


def cmd_status(args: argparse.Namespace, *, runner=_run) -> int:
    source_repo = Path(args.source_repo).expanduser().resolve()
    paths = layout(Path(args.root) if args.root else default_rsi_root(source_repo))
    installed = (paths["state"] / "native.json").is_file()
    repo_ready = (paths["repo"] / ".git").exists()
    nodes = node_releases(paths["state"])
    versions = _versions(nodes)
    active_release = _uniform_release(nodes)

    local_sha = None
    local_release = None
    remote_sha = None
    remote_error = None
    behind_commits = None
    if repo_ready:
        local_sha = runner(["git", "rev-parse", "HEAD"], cwd=paths["repo"], check=False).stdout.strip() or None
        local_release = compute_mtw_release_hash(paths["repo"])
        try:
            remote_sha = _remote_branch_sha(paths["repo"], args.branch, runner=runner)
        except (ValueError, RuntimeError) as exc:
            remote_error = str(exc)
        if remote_sha:
            runner(["git", "fetch", "origin", args.branch], cwd=paths["repo"], check=False)
            cnt = runner(["git", "rev-list", "--count", f"HEAD..origin/{args.branch}"], cwd=paths["repo"], check=False)
            if cnt.returncode == 0 and cnt.stdout.strip().isdigit():
                behind_commits = int(cnt.stdout.strip())

    ledger = json.loads(paths["ledger"].read_text(encoding="utf-8")) if paths["ledger"].is_file() else None
    last_run = paths["state"] / AUTO_RESULT
    report = {
        "rsi_root": str(paths["root"]),
        "installed": installed,
        "seed_repo_ready": repo_ready,
        "branch": args.branch,
        "active_runtime_release": active_release,
        "node_releases": nodes,
        "mixed_releases": len(versions) > 1,
        "seed_repo_head": local_sha,
        "seed_repo_mtw_release": local_release,
        "remote_branch_head": remote_sha,
        "remote_error": remote_error,
        "seed_behind_remote_commits": behind_commits,
        "needs_promotion": bool(
            installed
            and (active_release is None or (behind_commits and behind_commits > 0)
                 or (local_release and active_release != local_release))
        ),
        "rollback_available": bool(ledger and ledger.get("last_known_good")),
        "last_known_good": (ledger or {}).get("last_known_good"),
        "auto_promote_last_run": json.loads(last_run.read_text(encoding="utf-8")) if last_run.is_file() else None,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _wizard_blocker(detail: str) -> str | None:
    if "CONTROL changed, merging or under maintenance" in detail or "项目仍有自动合并票据" in detail:
        return "control_blocked"
    if any(marker in detail for marker in (
        "节点仍有未完成的派单或交接", "节点仍有活动任务", "节点仍在运行或不可用",
        "Selected nodes still busy", "Node became busy", "is busy or unmanaged",
    )):
        return "busy"
    return None


def _canary_runtime_check(seed_repo: Path, receipt: str | None, runner) -> dict[str, Any]:
    name = "runtime_bundle_isolated_import"
    if receipt is not None:
        try:
            valid = bool(re.fullmatch(r"[0-9a-f]{24}", receipt)) and receipt == compute_mtw_release_hash(seed_repo)
        except (OSError, ValueError, subprocess.SubprocessError):
            valid = False
        return {
            "check": name,
            "ok": valid,
            "exit_code": 0 if valid else 1,
            "release": receipt if valid else "",
            "tail": "" if valid else "契约套件的运行时回执缺失或与候选版本不符",
        }

    # Older candidates have no receipt protocol. Keep their standalone isolated check.
    with tempfile.TemporaryDirectory(prefix="mtw-canary-release-") as tmp_rel:
        rb_code = (
            "import sys, pathlib; "
            "mtw = pathlib.Path(sys.argv[1]); "
            "sys.path.insert(0, str(mtw / 'scripts')); "
            "import runtime_bundle; "
            "out = runtime_bundle.runtime_scripts(pathlib.Path(sys.argv[2]), apply=True, source=mtw); "
            "print(out.parent.name)"
        )
        rb_proc = runner(
            [sys.executable, "-I", "-B", "-c", rb_code, str(seed_repo / MTW_REL), tmp_rel],
            cwd=seed_repo,
            check=False,
            timeout=60,
        )
        return {
            "check": name,
            "ok": rb_proc.returncode == 0,
            "exit_code": rb_proc.returncode,
            "release": (rb_proc.stdout or "").strip(),
            "tail": (rb_proc.stderr or "").strip()[-400:],
        }


def _offline_checks(seed_repo: Path, runner) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []

    # Stage 1: Full MTW contracts + doc_lint + tools tests + verify_skill strict
    contracts = (MTW_REL / "tests" / "contracts.py").as_posix()
    suite = seed_repo / contracts
    receipt = None
    with tempfile.TemporaryDirectory(prefix="mtw-canary-") as tmp:
        receipt_path = Path(tmp) / "runtime"
        supports_receipt = suite.is_file() and b"--runtime-receipt" in suite.read_bytes()
        if supports_receipt:
            # Keep preverification isolated. Never retry without the declared flag.
            contracts_cmd = [sys.executable, "-I", "-B", contracts, "all", "--runtime-receipt", str(receipt_path)]
        else:
            contracts_cmd = [sys.executable, contracts, "all"]

        checks = [
            ("mtw_contracts_all", contracts_cmd, 900),
            ("doc_lint", [sys.executable, "tools/doc_lint.py"], 900),
        ]
        if (seed_repo / "tools").is_dir():
            checks.append(("tools_unittest", [sys.executable, "-m", "unittest", "discover", "-s", "tools"], 900))
        if (seed_repo / ".mtw" / "verify" / "SKILL.md").is_file():
            checks.append(("verify_skill_strict", [
                sys.executable, ".agents/skills/multica-team-workflow/scripts/verify_skill.py",
                "validate", "--strict", "--repo-dir", ".",
            ], 60))

        for name, cmd, timeout in checks:
            proc = runner(cmd, cwd=seed_repo, check=False, timeout=timeout)
            results.append({
                "check": name,
                "ok": proc.returncode == 0,
                "exit_code": proc.returncode,
                "tail": ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-400:],
            })
            if proc.returncode != 0:
                return results
            if name == "mtw_contracts_all" and supports_receipt:
                try:
                    with receipt_path.open("rb") as stream:
                        receipt = stream.read(25).decode("ascii")
                except (OSError, UnicodeError):
                    receipt = ""  # Only legacy candidates use None.

    # Stage 2: Check against the candidate after all other gates have run.
    results.append(_canary_runtime_check(seed_repo, receipt, runner))
    return results


def run_canary_checks(seed_repo: Path, state_dir: Path, *, live_repo: Path | None = None, runner=_run,
                      refresh=None, expected_release=None) -> dict[str, Any]:
    """Run offline checks before the delegated refresh or administrator preview."""
    with candidate_environment() as env:
        results = _offline_checks(seed_repo, partial(runner, env=env))
    if not results[-1]["ok"]:
        return {"ok": False, "refresh_strategy": None, "results": results}

    if refresh is not None:
        # Delegated promotion can refresh existing nodes only. Full reuse requires an administrator.
        if not expected_release or results[-1]["release"] != expected_release:
            raise ValueError("隔离构建与候选版本不一致")
        refresh(seed_repo, apply=False, expected_release=expected_release)
        results.append({"check": "rsi_refresh_preview", "ok": True})
        return {"ok": True, "refresh_strategy": "refresh-nodes", "results": results}

    # Stage 3: Compatibility dry-run against live state_dir (try lightweight refresh-nodes all, fallback to full --reuse)
    wizard_py = seed_repo / MTW_REL / "scripts" / "wizard.py"
    # The wizard runs candidate code, but validates the registered installation's repo identity.
    live_repo = live_repo or seed_repo
    light_cmd = [
        sys.executable, str(wizard_py),
        "--non-interactive", "--reuse", "--refresh-nodes", "all",
        "--repo-dir", str(live_repo), "--state-dir", str(state_dir),
    ]
    light_proc = runner(light_cmd, cwd=seed_repo, check=False, timeout=180)
    if light_proc.returncode == 0:
        results.append({
            "check": "wizard_dry_run_refresh_nodes",
            "ok": True,
            "exit_code": 0,
            "tail": (light_proc.stdout or "").strip()[-400:],
        })
        return {"ok": True, "refresh_strategy": "refresh-nodes", "results": results}

    full_cmd = [
        sys.executable, str(wizard_py),
        "--non-interactive", "--reuse",
        "--repo-dir", str(live_repo), "--state-dir", str(state_dir),
    ]
    full_proc = runner(full_cmd, cwd=seed_repo, check=False, timeout=180)
    results.append({
        "check": "wizard_dry_run_full_reuse",
        "ok": full_proc.returncode == 0,
        "exit_code": full_proc.returncode,
        "lightweight_skip_reason": ((light_proc.stderr or "") + " " + (light_proc.stdout or "")).strip()[-240:],
        "tail": ((full_proc.stdout or "") + "\n" + (full_proc.stderr or "")).strip()[-400:],
    })
    return {
        "ok": full_proc.returncode == 0,
        "refresh_strategy": "full-reuse" if full_proc.returncode == 0 else None,
        "results": results,
    }


def _check_auto_target(paths, branch, *, runner):
    """Check the registered installation before running any code from the remote."""
    repo = paths["repo"]
    native = paths["state"] / "native.json"
    if (not native.is_file() or native.resolve() != native or repo.resolve() != repo
            or not (repo / ".git").is_dir() or paths["root"].is_relative_to(REPO_ROOT)):
        raise ValueError("自动晋升需要独立的 RSI 引导仓和已安装的套件")
    config = json.loads(native.read_text(encoding="utf-8-sig"))
    if (config.get("branch") != branch or Path(config.get("repo_dir") or "") != repo
            or config.get("qa_surface") != "cli" or config.get("installation_mode") != "admin"):
        raise ValueError("自动晋升目标与已安装的 RSI 管理套件不一致")
    origin = runner(["git", "remote", "get-url", "origin"], cwd=repo).stdout.strip()
    repository = config.get("repository")
    if not repository or origin.rstrip("/").removesuffix(".git") not in (
        f"https://{repository}", "git@" + repository.replace("/", ":", 1), f"ssh://git@{repository}",
    ):
        raise ValueError("引导仓 origin 与已安装的 RSI 仓库不一致")


def cmd_schedule(args: argparse.Namespace, *, runner=_run) -> int:
    paths = layout(Path(args.root) if args.root else default_rsi_root(Path(args.source_repo)))
    if args.action == "enable":
        _check_auto_target(paths, args.branch, runner=runner)
    from rsi_autopilot import configure
    result = configure(paths, args.branch, args.action, apply=args.apply, minute=args.minute)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_promote(args: argparse.Namespace, *, runner=_run) -> int:
    source_repo = Path(args.source_repo).expanduser().resolve()
    paths = layout(Path(args.root) if args.root else default_rsi_root(source_repo))
    if not (paths["state"] / "native.json").is_file() or not (paths["repo"] / ".git").exists():
        raise ValueError(f"RSI installation not found in {paths['root']}; run `rsi.py bootstrap` first")

    return _promote(args, paths, {}, runner=runner)


class TargetMoved(ValueError):
    """The checked remote ref moved before any nodes were changed."""


def run_scheduled(paths, run_id, refresh, pause_dispatch, *, runner=_run):
    """Called only by the verified Multica runner, with no task-controlled arguments."""
    if not run_id or not callable(refresh) or not callable(pause_dispatch):
        raise ValueError("需要已核验的 Multica Run 和晋升权限")
    args = argparse.Namespace(apply=True, force=False, no_fetch=False, branch=DEFAULT_BRANCH)
    # Only trusted Git commands need the host's transport configuration.
    git_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("MULTICA_")}
    git_env.update(MTW_PASSWORD_POPUP="0", GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never",
                   GH_PROMPT_DISABLED="1", PYTHONUTF8="1")
    runner = partial(runner, env=git_env)
    _check_auto_target(paths, args.branch, runner=runner)
    # Store only structured outcomes. Wizard output can contain private task details.
    summary = {"run": run_id, "started_at": _utc_now(), "stage": "seed", "status": "failed"}
    code = 1
    try:
        branch = runner(["git", "branch", "--show-current"], cwd=paths["repo"]).stdout.strip()
        if branch != args.branch:
            # Rollback deliberately detaches HEAD. Only a manual promotion should resume upgrades.
            summary["status"] = "paused_detached" if not branch else "paused_wrong_branch"
            code = 0
        else:
            # Only interrupt admission after the offline checks pass. Keep the same
            # pause through publication, including a fresh canary if a merge landed.
            with ExitStack() as stack:
                paused = False

                def refresh_nodes(candidate, *, apply, expected_release):
                    nonlocal paused
                    if not paused:
                        summary["stage"] = "drain"
                        stack.enter_context(pause_dispatch(summary))
                        paused = True
                    summary["stage"] = "refresh" if apply else "refresh_preview"
                    refresh(candidate, apply=apply, expected_release=expected_release)

                try:
                    code = _promote(args, paths, summary, runner=runner, refresh=refresh_nodes)
                except TargetMoved:
                    if not paused:
                        raise
                    summary["rechecked_tip"] = True
                    code = _promote(args, paths, summary, runner=runner, refresh=refresh_nodes)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        code = 1
        summary["status"] = _wizard_blocker(str(exc)) or "failed"
        if summary["status"] == "failed":
            summary["error"] = type(exc).__name__
        elif summary["stage"] == "canary":
            summary["stage"] = "refresh_preview"
        if summary.get("dispatch") == "restore_pending":
            summary.update(status="restore_pending", stage="resume")
        elif summary.get("drain_timeout"):
            summary.update(status="drain_timeout", stage="drain")
        elif summary["status"] == "busy":
            code = 0
    finally:
        summary.update(exit_code=code, finished_at=_utc_now())
        _atomic_json(paths["state"] / AUTO_RESULT, summary)
    return summary


def _promote(args, paths, summary, *, runner, refresh=None):
    repo = paths["repo"]
    nodes = node_releases(paths["state"])
    versions = _versions(nodes)
    previous_release, previous_sha = _published_snapshot(
        paths, args.branch, versions, runner=runner, prefer_ledger=True)
    if args.no_fetch:
        candidate_sha = runner(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
    else:
        # Pin the exact remote tip. Live workers can fetch concurrently, so never read FETCH_HEAD.
        summary["stage"] = "remote"
        candidate_sha = _remote_branch_sha(repo, args.branch, runner=runner)
        if not candidate_sha:
            raise ValueError(f"远端缺少目标分支 {args.branch}")
        summary["candidate_sha"] = candidate_sha
        if (refresh is not None and _uniform_release(nodes) == previous_release and previous_release
                and runner(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip() == candidate_sha
                and compute_mtw_release_hash(repo) == previous_release):
            summary.update(status="up_to_date", stage="done")
            return 0
        runner(["git", "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=",
                "origin", f"refs/heads/{args.branch}"], cwd=repo)
    summary["stage"] = "candidate"
    with _candidate_checkout(repo, candidate_sha, runner=runner) as candidate:
        candidate_release = compute_mtw_release_hash(candidate)
        if _uniform_release(nodes) == candidate_release and not args.force:
            if args.apply and not args.no_fetch:
                _check_seed_target(repo, args.branch, candidate_sha, runner=runner)
                _verify_installed(paths["state"], candidate_release)
                _advance_seed(repo, args.branch, candidate_sha, candidate_release, runner=runner)
                if previous_release and previous_release != candidate_release:
                    _record_ledger_promotion(
                        paths["ledger"], previous_release=previous_release, previous_sha=previous_sha,
                        current_release=candidate_release, current_sha=candidate_sha,
                        branch=args.branch, note="promote",
                    )
            summary.update(status="up_to_date", stage="done")
            if refresh is None:
                print(json.dumps({"status": "up_to_date", "active_release": candidate_release,
                                  "head_sha": candidate_sha, "node_releases": nodes}, ensure_ascii=False, indent=2))
            return 0

        summary["stage"] = "canary"
        canary = run_canary_checks(candidate, paths["state"], live_repo=repo, runner=runner,
                                   refresh=refresh, expected_release=candidate_release)
        report = {
            "mode": "apply" if args.apply else "preview",
            "from_release": previous_release,
            "from_sha": previous_sha,
            "node_releases": nodes,
            "mixed_releases": len(versions) > 1,
            "candidate_release": candidate_release,
            "candidate_sha": candidate_sha,
            "canary_ok": canary["ok"],
            "refresh_strategy": canary["refresh_strategy"],
            "canary_checks": canary["results"],
        }
        if refresh is None:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        if not canary["ok"]:
            if canary["results"]:
                failed = canary["results"][-1]
                summary["stage"] = failed["check"]
            return 1

        if not args.apply:
            print("\n[金丝雀预检全绿] 确认晋升请在交互终端运行本命令并追加 `--apply`（将触发标准共享工作流密码验证）。")
            return 0

        summary["stage"] = "recheck"
        if not args.no_fetch:
            _check_seed_target(repo, args.branch, candidate_sha, runner=runner)
        elif compute_mtw_release_hash(repo) != candidate_release:
            raise ValueError("本地运行时代码与预检的 HEAD 不一致")
        if compute_mtw_release_hash(candidate) != candidate_release:
            raise ValueError("预检期间候选运行时代码已变化，请重新运行预检")

        summary["stage"] = "refresh"
        if refresh is not None:
            refresh(candidate, apply=True, expected_release=candidate_release)
        else:
            wizard_py = candidate / MTW_REL / "scripts" / "wizard.py"
            apply_cmd = [sys.executable, str(wizard_py), "--reuse",
                         "--repo-dir", str(repo), "--state-dir", str(paths["state"])]
            if canary["refresh_strategy"] == "refresh-nodes":
                apply_cmd.extend(["--refresh-nodes", "all"])
            if args.force:
                apply_cmd.append("--force")
            proc = runner([*apply_cmd, "--apply"], capture=False, check=False, timeout=None)
            if proc.returncode:
                return proc.returncode
        summary["stage"] = "verify_nodes"
        _verify_installed(paths["state"], candidate_release)

    summary["stage"] = "publish"
    if not args.no_fetch:
        _advance_seed(repo, args.branch, candidate_sha, candidate_release, runner=runner)
    _record_ledger_promotion(
        paths["ledger"],
        previous_release=previous_release,
        previous_sha=previous_sha,
        current_release=candidate_release,
        current_sha=candidate_sha,
        branch=args.branch,
        note="promote",
    )
    summary.update(status="promoted", stage="done")
    return 0


def _check_seed_target(repo, branch, sha, *, runner):
    if runner(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo).stdout.strip():
        raise ValueError("引导仓存在本地变更，请先处理后再晋升")
    # Recheck the tracked ref before applying a potentially long-running canary.
    ref = f"refs/remotes/origin/{branch}"
    runner(["git", "fetch", "--no-tags", "origin", f"refs/heads/{branch}:{ref}"], cwd=repo)
    if runner(["git", "rev-parse", "--verify", ref], cwd=repo).stdout.strip() != sha:
        raise TargetMoved("预检期间目标分支已变化，请重新运行预检")
    # Reject a divergent local branch before changing any nodes.
    local = f"refs/heads/{branch}"
    if runner(["git", "show-ref", "--verify", "--quiet", local], cwd=repo, check=False).returncode == 0:
        runner(["git", "merge-base", "--is-ancestor", local, sha], cwd=repo)


def _advance_seed(repo, branch, sha, release, *, runner):
    runner(["git", "checkout", branch], cwd=repo)
    runner(["git", "merge", "--ff-only", sha], cwd=repo)
    if (runner(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip() != sha
            or compute_mtw_release_hash(repo) != release):
        raise ValueError("引导仓与已通过预检的候选版本不一致")


def cmd_rollback(args: argparse.Namespace, *, runner=_run) -> int:
    source_repo = Path(args.source_repo).expanduser().resolve()
    paths = layout(Path(args.root) if args.root else default_rsi_root(source_repo))
    if not paths["ledger"].is_file():
        raise ValueError(f"No promotion ledger found at {paths['ledger']}")
    ledger = json.loads(paths["ledger"].read_text(encoding="utf-8"))
    target = ledger.get("last_known_good")
    if not isinstance(target, dict) or not target.get("sha") or not target.get("release"):
        raise ValueError("No `last_known_good` snapshot recorded in promotion-ledger.json to roll back to")

    nodes = node_releases(paths["state"])
    current_release, current_sha = _published_snapshot(paths, args.branch, _versions(nodes), runner=runner)
    target_sha = target["sha"]
    target_release = target["release"]

    plan = {
        "mode": "apply" if args.apply else "preview",
        "current_release": current_release,
        "current_sha": current_sha,
        "node_releases": nodes,
        "rollback_to_release": target_release,
        "rollback_to_sha": target_sha,
    }
    print(json.dumps(plan, ensure_ascii=False, indent=2))
    if not args.apply:
        print("\n[回滚预览] 确认回退到上一版健康快照请追加 `--apply`（将触发标准共享工作流密码验证）。")
        return 0

    if not re.fullmatch(r"[0-9a-f]{40}", target_sha):
        raise ValueError("无效的回滚提交")
    runner(["git", "checkout", "--detach", target_sha], cwd=paths["repo"], check=True)
    verified_rel = compute_mtw_release_hash(paths["repo"])
    if verified_rel != target_release:
        raise ValueError(f"Target commit {target_sha} produced release {verified_rel}, expected {target_release}")

    wizard_py = paths["repo"] / MTW_REL / "scripts" / "wizard.py"
    apply_cmd = [
        sys.executable, str(wizard_py),
        "--reuse", "--refresh-nodes", "all",
        *(["--force"] if args.force else []),
        "--repo-dir", str(paths["repo"]),
        "--state-dir", str(paths["state"]),
        "--apply",
    ]
    proc = runner(apply_cmd, capture=False, check=False, timeout=None)
    if proc.returncode == 0:
        _verify_installed(paths["state"], target_release)
        _record_ledger_promotion(
            paths["ledger"],
            previous_release=current_release,
            previous_sha=current_sha,
            current_release=target_release,
            current_sha=target_sha,
            branch=args.branch,
            note="rollback",
        )
    return proc.returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="subcommand", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--root", help="Dedicated RSI directory outside working checkout (default: ../mtw-rsi)")
        p.add_argument("--source-repo", default=str(REPO_ROOT), help=argparse.SUPPRESS)
        p.add_argument("--branch", default=DEFAULT_BRANCH, help=f"RSI evolution branch (default: {DEFAULT_BRANCH})")

    p_boot = sub.add_parser("bootstrap", help="Preview or provision isolated RSI clone, workspace/project, and MTW admin suite.")
    _add_common(p_boot)
    p_boot.add_argument("--profile", default=DEFAULT_PROFILE, help=f"Multica CLI profile (default: {DEFAULT_PROFILE}; pass '' for default profile)")
    p_boot.add_argument("--workspace", help="Existing Multica workspace slug, name, or UUID")
    p_boot.add_argument("--create-workspace-slug", help="Create a new Multica workspace with this permanent slug")
    p_boot.add_argument("--create-workspace-name", help="Display name when creating a new Multica workspace")
    p_boot.add_argument("--issue-prefix", default="RSI", help="Issue prefix when creating a workspace (default: RSI)")
    p_boot.add_argument("--project", help="Existing Multica project title or UUID")
    p_boot.add_argument("--project-title", default=DEFAULT_PROJECT_TITLE, help=f"Project title to match or create (default: {DEFAULT_PROJECT_TITLE!r})")
    p_boot.add_argument("--repo-url", default=DEFAULT_REPO_URL, help=f"Repository clone URL (default: {DEFAULT_REPO_URL})")
    p_boot.add_argument("--ci-mode", choices=("configured", "strict", "verify-only"), default="configured")
    p_boot.add_argument("--ci-check", dest="ci_checks", action="append", help="Required CI check name in configured mode (default: contracts)")
    p_boot.add_argument("--merge-policy", choices=("auto", "manual"), help="PR 合并策略，更新时默认沿用")
    for key, choices in GIT_CHOICES.items():
        p_boot.add_argument("--" + key.replace("_", "-"), choices=choices,
                            help="独立交付授权，首次安装默认 deny，更新时默认沿用")
    p_boot.add_argument("--work-window", help="Optional recurring work window (e.g. 09:00-17:00 or off)")
    p_boot.add_argument("--roles", help="Optional role engine mapping (e.g. 'qa=codex dev=codex review=codex verify=codex')")
    p_boot.add_argument("--dispatch-engine", help="Optional dispatch runtime engine or UUID")
    p_boot.add_argument("--model-tier", choices=("balanced", "fast", "quality"))
    p_boot.add_argument("--overwrite-checks", action="store_true", help="Refresh state/checks.json with standard MTW RSI checks")
    p_boot.add_argument("--apply", action="store_true", help="Execute workspace/project creation, repo clone, and wizard setup")

    p_stat = sub.add_parser("status", help="Inspect active runtime snapshot vs latest RSI branch commits and rollback readiness.")
    _add_common(p_stat)

    p_prom = sub.add_parser("promote", help="Run 3-stage canary checks on latest RSI commits and refresh live nodes.")
    _add_common(p_prom)
    p_prom.add_argument("--no-fetch", action="store_true", help="Validate current local seed-repo HEAD without fetching origin")
    p_prom.add_argument("--force", action="store_true", help="Force immediate node refresh even if nodes are busy or hash unchanged")
    p_prom.add_argument("--apply", action="store_true", help="Apply promotion after canary checks pass (prompts for workflow password)")

    p_sched = sub.add_parser("schedule", help="管理 Multica 内每两小时运行一次的 RSI 自动晋升规则")
    _add_common(p_sched)
    p_sched.add_argument("action", choices=("status", "enable", "disable"), nargs="?", default="status")
    p_sched.add_argument("--minute", type=int, help="启用时指定每两小时的触发分钟（0–59），默认沿用现有规则")
    p_sched.add_argument("--apply", action="store_true", help="实际启用或停用任务，省略时仅预览")

    p_roll = sub.add_parser("rollback", help="Roll back live nodes to the last known good runtime release snapshot.")
    _add_common(p_roll)
    p_roll.add_argument("--force", action="store_true", help="Force immediate rollback without waiting for busy nodes")
    p_roll.add_argument("--apply", action="store_true", help="Execute rollback (prompts for workflow password)")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    dispatch = {
        "bootstrap": cmd_bootstrap,
        "status": cmd_status,
        "promote": cmd_promote,
        "schedule": cmd_schedule,
        "rollback": cmd_rollback,
    }
    try:
        if args.subcommand in ("bootstrap", "promote", "rollback", "schedule") and args.apply:
            # The wizard separately locks state/. Serialize the entire RSI transaction,
            # including canary checks, seed changes and ledger publication, on the parent.
            root = Path(args.root) if args.root else default_rsi_root(Path(args.source_repo))
            lock = runpy.run_path(str(REPO_ROOT / MTW_REL / "scripts" / "installation_lock.py"))["installation_lock"]
            with lock(root.expanduser(), f"RSI {args.subcommand}"):
                return dispatch[args.subcommand](args)
        return dispatch[args.subcommand](args)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except subprocess.SubprocessError:
        print("外部命令失败或超时，未完成本次操作。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
