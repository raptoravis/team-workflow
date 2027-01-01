"""Install the local, per-node workflow. Never modify a shared checkout."""

import argparse
import hashlib
import json
import os
import re
import socket
import subprocess
from pathlib import Path, PurePath, PureWindowsPath
from urllib.parse import quote, unquote, urlparse

import qa_paths
from checks import load_checks
from execution_environment import environment_marker, local_capabilities, validate_capabilities
from instructions import cli_qa_instructions, doki_qa_instructions, qa_catalog_identity, render, worker_template
from native_contract import normalize_qa_surface, scope_digest, QA_BUG_SOURCE_LABEL, VERIFY_MERGE
from native_contract import BRANCH_CI_GRANT, CI_DELIVERY
from native_contract import DEV_FOLLOWERS, PARALLEL_ROLES, DEFAULT_CONCURRENCY, ADMIN_CONCURRENCY, MAX_CONCURRENCY, CONCURRENCY_MARKER, valid_concurrency
from naming import ALIASES as ALIASES, bot_name as bot_name, chosen_name, local_name, naming_options
from issue_workspace import installation_root, workspace_policy

ROOT = Path(__file__).resolve().parents[1]
ROLES = {
    "qa": "qabot-runner",
    "dev": "devbot-fixer",
    "review": "reviewbot-reviewer",
    "verify": "verifybot-gatekeeper",
}


def parse_concurrency(value):
    if not re.fullmatch(r"[0-9]{1,2}", value) or not 1 <= int(value) <= MAX_CONCURRENCY:
        raise argparse.ArgumentTypeError(f"并行上限必须是 1 到 {MAX_CONCURRENCY} 之间的整数")
    return int(value)


def parse_follower_concurrency(value):
    return "dev" if value == "dev" else parse_concurrency(value)


def add_concurrency_options(parser):
    for role in PARALLEL_ROLES:
        follows = role in DEV_FOLLOWERS
        default = "跟随 Dev，传 dev 可恢复跟随" if follows else f"管理员 {ADMIN_CONCURRENCY}、成员 {DEFAULT_CONCURRENCY}"
        parser.add_argument(f"--{role}-concurrency", type=parse_follower_concurrency if follows else parse_concurrency,
                            metavar="N|dev" if follows else "N",
                            help=f"每个 {role} 节点的并行上限（1–{MAX_CONCURRENCY}，默认{default}，更新沿用）")


def worker_limits(args, old):
    choices = {}
    mode = getattr(args, "installation_mode", None) or old.get("installation_mode", "member")
    base_limit = ADMIN_CONCURRENCY if mode == "admin" else DEFAULT_CONCURRENCY
    for role in PARALLEL_ROLES:
        requested = getattr(args, role + "_concurrency", None)
        if requested is not None and not engines(getattr(args, role + "_engines", "")):
            raise ValueError(f"--{role}-concurrency 仅适用于所选的 {role} 节点")
        default = "dev" if role in DEV_FOLLOWERS else base_limit
        limit = requested if requested is not None else old.get("worker_concurrency", {}).get(role, default)
        if not (role in DEV_FOLLOWERS and limit == "dev") and not valid_concurrency(role, limit):
            raise ValueError(f"Invalid {role} concurrency (1–{MAX_CONCURRENCY})")
        choices[role] = limit
    # Keep the reference even when an explicit override equals today's Dev limit.
    resolved = {role: choices["dev"] if value == "dev" else value for role,value in choices.items()}
    return choices, resolved


def machine_name(override=None):
    if override is not None:
        return valid(override.strip().lower())
    host = socket.gethostname().split(".")[0].lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", host).strip("-_")
    if not slug or len(slug) > 48:
        slug = (slug[:35] or "host") + "-" + hashlib.sha256(host.encode()).hexdigest()[:8]
    return slug


def git(repo, *args, timeout=None):
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return result.stdout.strip()


def parse_repo_url(url):
    text = url.strip()
    scp = re.fullmatch(r"(?:[^@]+@)?([^:/]+):(.+)", text)
    if scp and "://" not in text:
        host, path = scp.group(1), scp.group(2)
    else:
        parsed = urlparse(text)
        host, path = parsed.hostname or "", parsed.path
        if parsed.port and parsed.port != {"https": 443, "http": 80, "ssh": 22}.get(parsed.scheme):
            host += f":{parsed.port}"
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [segment for segment in path.split("/") if segment]
    if not host or len(parts) < 2:
        raise ValueError("Unsupported GitHub remote URL")
    return host.lower(), "/".join(parts).lower()


WORKFLOW_VERSION = 3
INACTIVE = "MTW_INACTIVE 本节点已从本机配置移除，停止执行任务。"


def repository_id(repo):
    from multica_api import current_session
    session = current_session()
    key = str(Path(repo))
    if session is not None:
        with session.lock:
            cached = session.repo_ids.get(key)
        if cached is not None:
            return cached
    url = git(repo, "remote", "get-url", "origin")
    if url.startswith("file://"):
        parsed = urlparse(url)
        raw_path = unquote(parsed.path)
        netloc = unquote(parsed.netloc)
        if re.fullmatch(r"[A-Za-z]:", netloc):
            local_url = netloc + raw_path
        elif netloc and netloc.lower() != "localhost":
            local_url = f"//{netloc}{raw_path}"
        elif re.match(r"^/[A-Za-z]:", raw_path):
            local_url = raw_path[1:]
        else:
            local_url = raw_path
        path = str(Path(local_url).resolve())
        rid = "local-" + hashlib.sha256(path.encode()).hexdigest()
    elif Path(url).is_absolute() or url.startswith(("./", "../", ".\\", "..\\")):
        # Local test clones must not publish host paths.
        path = str((Path(repo) / url).resolve())
        rid = "local-" + hashlib.sha256(path.encode()).hexdigest()
    else:
        host, path = parse_repo_url(url)
        rid = host + "/" + path
    if session is not None:
        with session.lock:
            session.repo_ids[key] = rid
    return rid


def scope_marker(config, name, role):
    if config.get("workflow_version") != WORKFLOW_VERSION:
        raise ValueError("请更新节点并重新生成 team.json")
    fields = ("workspace", "project", "repository", "branch")
    if not all(config.get(k) for k in fields):
        raise ValueError("Missing team scope")
    data = [WORKFLOW_VERSION, *(config[k] for k in fields), name, role]
    return "MTW_SCOPE " + json.dumps(data, separators=(",", ":"))


def matches_scope(config, agent, role):
    if not agent.get("name") or (agent.get("instructions") or "").startswith(INACTIVE):
        return False
    markers = [
        line
        for line in (agent.get("instructions") or "").splitlines()
        if line.startswith("MTW_SCOPE ")
    ]
    return markers == [scope_marker(config, agent["name"], role)]


def valid(name):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", name):
        raise ValueError(f"Invalid member or engine: {name!r}")
    return name


def engines(raw):
    if raw.strip().lower() in ("", "none", "null", "-"):
        return []
    return list(dict.fromkeys(valid(e.strip().lower()) for e in raw.split(",")))


def fetch_branch(repo, branch):
    from multica_api import current_session
    session = current_session()
    key = (str(Path(repo).resolve()), branch)
    if session is not None:
        with session.lock:
            if key in session.git_fetched:
                return
    git(repo, "fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
    if session is not None:
        with session.lock:
            session.git_fetched.add(key)


def worktree(repo, path, base):
    from multica_api import current_session
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Unexpected redirected path {path}")
    session = current_session()
    repo_key = str(Path(repo))
    use_cache = session is not None
    if not path.exists():
        if path.parent.is_symlink() or path.parent.resolve() != path.parent:
            raise ValueError(f"Unexpected redirected parent path {path.parent}")
        path.parent.mkdir(parents=True, exist_ok=True)
        if session is not None:
            with session.lock:
                session.worktrees_verified.pop(str(path), None)
        git(repo, "worktree", "add", "--detach", str(path), base)
        if use_cache:
            with session.lock:
                if repo_key in session.worktrees:
                    session.worktrees[repo_key].add(path.resolve())
    git_file = path / ".git"
    if not git_file.is_file():
        raise ValueError(f"Not a registered worktree of {repo}: {path}")
    git_sig = None
    if use_cache:
        git_sig = (git_file.read_bytes(), repo_key)
        with session.lock:
            if session.worktrees_verified.get(str(path)) == git_sig:
                return
    registered = None
    if use_cache:
        with session.lock:
            registered = session.worktrees.get(repo_key)
    if registered is None:
        registered = {
            Path(line[9:]).resolve()
            for line in git(
                repo, "-c", "core.quotePath=false", "worktree", "list", "--porcelain"
            ).splitlines()
            if line.startswith("worktree ")
        }
        if use_cache:
            with session.lock:
                session.worktrees[repo_key] = registered
    info = git(path, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir").splitlines()
    if len(info) != 2:
        raise ValueError(f"Not a registered worktree of {repo}: {path}")
    toplevel = Path(info[0]).resolve()
    path_common = Path(info[1]).resolve()
    if use_cache:
        with session.lock:
            session.common_dir[str(path)] = path_common
    if (
        toplevel != path
        or path_common != common(repo)
        or path.resolve() not in registered
    ):
        raise ValueError(f"Not a registered worktree of {repo}: {path}")
    if use_cache:
        with session.lock:
            session.worktrees_verified[str(path)] = git_sig


def common(repo):
    from multica_api import current_session
    session = current_session()
    key = str(Path(repo))
    if session is not None:
        with session.lock:
            cached = session.common_dir.get(key)
        if cached is not None:
            return cached
    resolved = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    if session is not None:
        with session.lock:
            session.common_dir[key] = resolved
    return resolved


def initialize_home(home):
    if home.is_symlink() or home.resolve() != home:
        raise ValueError("Redirected .multica directory")
    home.mkdir(parents=True, exist_ok=True)
    ignore = home / ".gitignore"
    if ignore.is_symlink() or ignore.resolve() != ignore:
        raise ValueError("Redirected .multica/.gitignore")
    if not ignore.exists():
        with ignore.open("x", encoding="utf-8") as f:
            f.write(
                "local-node-*.json\nskills/\nbindings.json\nteam.json\nchecks.json\ndispatch-*\n*.new\n*.tmp\n"
                "resources.json\nnative.json\nset.json\ncleanup-state.json\nadmin-switch.json\ndispatcher-service.json\n"
                "releases/\nverify-cache/\ntrial-results/\n"
                "feishu-notify.json\nfeishu-notify-state.json\ngeneral-feishu-notify.json\ngeneral-notify-state.json\n"
                "general-history.json\ngeneral-records/\ngeneral-operations.json\ngeneral-receipts.json\n"
                "runtime-source-change.json\nresource-prefix-pending.json\nissue-view-rename.json\n"
                "backlog-pause.json\nwatchdog*.json\n*.log\ninstall-dispatcher.ps1\n"
            )


def verify_git_instructions(decision):
    from native_contract import OPTIMIZATION_GRANT
    optimization = (decision or {}).get("optimization", {})
    optimization_line = OPTIMIZATION_GRANT + json.dumps({k: optimization.get(k, "deny") for k in ("commit", "push", "merge")}, separators=(",", ":"))
    if not decision:
        return f"MTW_VERIFY_DELIVERY deny\n{VERIFY_MERGE}deny\n{BRANCH_CI_GRANT}deny\n{optimization_line}\n没有安装成员的 Git 授权，禁止提交、推送和合并 PR。"
    ci = decision.get("ci_branch", "deny")
    if ci not in CI_DELIVERY:
        raise ValueError("Invalid CI repair authorization")
    scope = decision["scope"]
    commit = "授权" if decision["commit"] == "allow" else "不授权"
    push = "授权" if decision["push"] == "allow" else "不授权"
    merge = "allow" if decision.get("merge") == "allow" else "deny"
    delivery = "allow" if decision["commit"] == decision["push"] == "allow" else "deny"
    return (
        f"MTW_VERIFY_DELIVERY {delivery}\n{VERIFY_MERGE}{merge}\n{optimization_line}\n{BRANCH_CI_GRANT}{ci}\n"
        f"{scope['owner']} 授权仅限本套 {scope['set_id']} 的本单分支（含 after-PR 回归），撤销即停。"
        f"Bug/需求单{commit}在本单登记的 mtw/分支名 提交，{push}将该提交普通推送至同仓对应的 fix/分支名 并维护本单 PR。"
        "优化和 CI 修复各用独立标记。仅由 native_verify.py 按票据执行，禁止直推目标、强推或修改他人 PR。"
    )


def render_worker(scope, role, name, path, limit, repo, home, scripts_dir, wt_root, decision):
    policy = workspace_policy(repo, scope, common(repo), worktree_root=wt_root)
    grant = verify_git_instructions(decision) if role == "verify" else ""
    observed = dict(scope, execution_environment=local_capabilities())
    text = render_worker_text(observed, role, name, path, limit, repo, home, scripts_dir, policy, grant)
    return text, policy


def _doki_guidance(scope, repo, scripts_dir):
    if isinstance(scripts_dir, Path):
        return doki_qa_instructions(scope, repo, scripts_dir, full=False)
    # The QA renderer resolves a file URI on its host. Rebase its exact script prefix
    # for the member OS without resolving a foreign filesystem path on this machine.
    local = Path(__file__).resolve().parent
    text = doki_qa_instructions(scope, repo, local, full=False)
    windows = isinstance(scripts_dir, PureWindowsPath)
    uri = ("file:///" if windows else "file://") + quote(scripts_dir.as_posix(), safe="/:")
    text = text.replace(local.as_uri() + "/", uri + "/")
    return text.replace(str(local) + os.sep, str(scripts_dir) + ("\\" if windows else "/"))


def render_worker_text(scope, role, name, path, limit, repo, home, scripts_dir, policy, grant):
    """Render explicit target facts; foreign paths never identify the rendering host."""
    environment = validate_capabilities(scope.get("execution_environment", {}))
    if not isinstance(scripts_dir, PurePath):
        scripts_dir = Path(scripts_dir)
    skill = "multica-" + ROLES[role]
    qa_surface = scope.get("qa_surface", "web")
    doki_web = role == "qa" and qa_surface != "cli" and (scope["repository"], scope["branch"]) == qa_paths.DOKI
    content = worker_template(skill, role, qa_surface=qa_surface,
                              doki=doki_web or (role == "verify" and (scope["repository"], scope["branch"]) == qa_paths.DOKI))
    if role == "qa" and qa_surface == "cli":
        content = cli_qa_instructions(content, scope)
    if role in PARALLEL_ROLES:
        content += f"\n{CONCURRENCY_MARKER}{limit}\n"
    content = render(content, dict(
        TECH_LEAD=scope["tech_lead"], BRANCH=scope["branch"], NODE=name, DIRECTORY=path,
        ISSUE_WORKSPACE_POLICY=json.dumps(policy, ensure_ascii=False, separators=(",", ":")),
        PROJECT=scope["project"], WORKSPACE=scope["workspace"], SCRIPTS=scripts_dir,
        CHECKS_FILE=home / "checks.json", REPOSITORY=scope["repository"],
        NATIVE_SCOPE=scope_digest(scope), QA_ORIGIN_LABEL=QA_BUG_SOURCE_LABEL, QA_REPO=repo,
        QA_CATALOG_IDENTITY=qa_catalog_identity(scope) if role == "qa" else "",
        VERIFY_GIT_AUTHORIZATION=grant,
    ))
    if doki_web:
        content += _doki_guidance(scope, repo, scripts_dir)
    elif role == "qa":
        content += (
            "\n若目标版本的 .mtw/qa/adapter.json 声明 project，按本票指引选取已登记 CASE。"
            "仅运行安装端 checks.json 的 allowed_commands 逐项批准的命令。"
            f'先用 python "{scripts_dir / "testbot_deploy.py"}" --qa-repo "{repo}" 读取当前完整 SHA，'
            f'再用 python "{scripts_dir / "isolated_qa.py"}" --repo-dir "{repo}" --case CASE --expected-sha SHA。'
            "此结果仅证明临时源码副本中的项目检查，不代表线上实测。\n"
        )
    if role == "verify" and (scope["repository"], scope["branch"]) == qa_paths.DOKI:
        content += (
            "\n涉及手机发现页访客进入 V3 故事并退出时，在候选工作树根目录执行专项浏览器验收 "
            f'python -B "{scripts_dir / "doki_discover_verify.py"}" --evidence-dir "树外新目录"。'
            "工具沿用 .mtw/verify 零 dotenv 隔离启动与清理，仅在专项前端进程覆盖 PHONE_WORKS_ONLY/DISCOVER_RELEASES，"
            "保留 dev/test target 及真实模块别名，临时发布原作及标记克隆共 19 张 V3 搜索卡片，验证关闭分发、模拟分发同序及重排。"
            "JSON 留存原始/有效配置、覆盖范围、后端真实 release/hash、截图及实际偏移；该隔离 V3 配置及模拟分发不代表 DEV 产品发行可见范围。"
            "仍须执行标准门禁与工单其他验收要求。\n"
        )
    if environment:
        content += "\n" + environment_marker(environment) + "\n"
    content += "\n" + scope_marker(scope, name, role) + "\n"
    return content


def install(args, *, preview=False, write_manifest=True):
    from multica_api import current_session
    session = current_session()
    use_cache = session is not None
    raw_repo_key = str(Path(args.repo_dir).resolve())
    repo = None
    if use_cache:
        with session.lock:
            repo = session.toplevels.get(raw_repo_key)
    if repo is None:
        repo = Path(git(args.repo_dir, "rev-parse", "--show-toplevel")).resolve()
        if use_cache:
            with session.lock:
                session.toplevels[raw_repo_key] = repo
    home = Path(getattr(args, "state_dir", None) or repo / ".multica").absolute()
    if (home / "cleanup-state.json").exists():
        raise ValueError("Cleanup is incomplete; resume cleanup before reinstalling")
    if write_manifest and not preview and any((home / key).exists() for key in ("native.json", "team.json", "admin-switch.json")):
        raise ValueError("已有管理员配置，禁止直接覆盖；请使用向导核对管理员身份")
    member = valid(args.member.strip()).lower()
    branch_key = (str(repo), args.branch)
    already_checked = False
    if use_cache:
        with session.lock:
            already_checked = branch_key in session.checked_branches
    if not already_checked:
        git(repo, "check-ref-format", "--branch", args.branch)
        if use_cache:
            with session.lock:
                session.checked_branches.add(branch_key)
    if args.branch.startswith("-") or not re.fullmatch(r"[\w./-]+", args.branch):
        raise ValueError("Invalid base branch")
    base = f"refs/remotes/origin/{args.branch}"
    trusted_checks = None
    if engines(getattr(args, "verify_engines", "")):
        trusted_checks = load_checks(home / f"local-node-{member}.json")
        if isinstance(trusted_checks, tuple) and trusted_checks[0] is not None:
            raise ValueError("Native Verify requires direct host checks; configure executor=host")
    if not preview:
        fetch_branch(repo, args.branch)
    key = hashlib.sha256(f"{common(repo)}|{args.workspace}|{args.project}".encode()).hexdigest()[
        :12
    ]
    if preview and (home.is_symlink() or home.resolve() != home):
        raise ValueError("Redirected .multica directory")
    if not preview:
        initialize_home(home)
    manifest = home / f"local-node-{member}.json"
    from runtime_bundle import runtime_scripts
    scripts_dir = runtime_scripts(home, apply=not preview)
    old = getattr(args, "previous", None)
    if old is None:
        old = json.loads(manifest.read_text(encoding="utf-8-sig")) if manifest.exists() else {}
    if old.get("repo_dir") and Path(old["repo_dir"]).resolve() != repo:
        raise ValueError("Existing cache belongs to another repository directory")
    if old.get("workspace") and (old["workspace"], old["project"]) != (
        args.workspace,
        args.project,
    ):
        raise ValueError("Existing manifest belongs to another project")
    machine = machine_name(getattr(args, "machine", None) or old.get("machine"))
    concurrency, limits = worker_limits(args, old)
    postfix, node_postfix, _ = naming_options(args, old)
    # Keep the original local name (and therefore the worktree and branches)
    # across renames and temporary retirement, without re-enabling old roles.
    history = [*old.get("retired_agents", []), *old.get("agents", [])]
    prior = {(n["role"].lower(), n["engine"].lower()): n for n in history}
    previous_paths = [Path(n["working_directory"]) for n in history if n.get("working_directory")]
    requested_root = getattr(args, "worktree_root", None)
    wt_root = installation_root(repo, old, requested_root)
    qa_surface = normalize_qa_surface(getattr(args, "qa_surface", None) or old.get("qa_surface"))
    scope = dict(
        workspace=args.workspace,
        project=args.project,
        repository=repository_id(repo),
        branch=args.branch,
        tech_lead=args.tech_lead,
        workflow_version=WORKFLOW_VERSION,
    )
    if qa_surface == "cli":
        scope["qa_surface"] = "cli"
    decision = getattr(args, "verify_git_authorization", None)
    if decision:
        expected = dict(workspace=args.workspace, project=args.project, repository=scope["repository"],
                        branch=args.branch, member=member, set_id=args.set_id)
        if any(decision["scope"].get(k) != v for k, v in expected.items()):
            raise ValueError("Verify Git authorization scope changed after selection")
    agents = []
    for role, suffix in ROLES.items():
        for engine in engines(getattr(args, role + "_engines", "")):
            prefix = "QA" if role == "qa" else role.capitalize()
            previous = prior.pop((prefix.lower() + "bot", engine), {})
            name = chosen_name(role, member, machine, engine, args, old, previous, getattr(args,"set_id","default"))
            if any(n["agent_name"].casefold() == name.casefold() for n in agents):
                raise ValueError(f"Duplicate bot name {name}; use {{engine}} or --node-postfix to distinguish engines")
            # Renaming a remote node must not strand local branches or uncommitted work.
            local = previous.get("local_name") or local_name(previous.get("agent_name", name))
            if not re.fullmatch(r"[A-Za-z0-9_-]+", local):
                raise ValueError("Invalid local worktree name")
            path = wt_root / f"wt-{key}-{local}"
            legacy = repo.parent / f"wt-{role}"
            if (
                previous.get("working_directory")
                and Path(previous["working_directory"]) == legacy
                and legacy.exists()
            ):
                if previous_paths.count(legacy) == 1 and legacy not in getattr(
                    args, "other_directories", set()
                ):
                    path = legacy
                else:
                    print(f"保留旧共享目录 {legacy}，为 {name} 使用独立目录 {path}")
            if not preview or path.exists():
                worktree(repo, path, base)
            skill = "multica-" + suffix
            target = home / "skills" / local_name(name) / "SKILL.md"
            if target.resolve() != target:
                raise ValueError("Redirected skill path")
            if not preview:
                target.parent.mkdir(parents=True, exist_ok=True)
            content, policy = render_worker(scope, role, name, path, limits.get(role, 1), repo, home,
                                            scripts_dir, wt_root, decision)
            if not preview:
                target.write_text(content, encoding="utf-8")
            agents.append(
                dict(
                    agent_name=name,
                    local_name=local,
                    role=prefix + "bot",
                    max_concurrent_tasks=limits.get(role, 1),
                    engine=engine,
                    working_directory=str(path),
                    skill=skill,
                    instructions=str(target),
                )
            )
            if previous.get("agent_id"):
                agents[-1]["agent_id"] = previous["agent_id"]
            if previous.get("engine_switch_source"):
                agents[-1]["engine_switch_source"] = previous["engine_switch_source"]
            agents[-1].update(getattr(args, "model_settings", {}).get(name, {}))
            if role in ("dev", "review", "verify"):
                agents[-1].update(workspace_mode="issue-shared", issue_workspace_policy=policy)
            if preview:
                agents[-1]["preview_instructions"] = content
    if not agents:
        raise ValueError("Specify at least one engine")
    data = dict(
        **scope,
        repo_dir=str(repo),
        installation_mode=getattr(args, "mode", None) or old.get("installation_mode", "member"),
        member=member,
        machine=machine,
        postfix=postfix,
        node_postfix=node_postfix,
        set_id=getattr(args,"set_id",old.get("set_id","default")),
        worker_concurrency=concurrency,
        agents=agents,
        retired_agents=list(prior.values()),
        managed_task_environment=dict(getattr(args, "managed_task_environment", old.get("managed_task_environment", {}))),
    )
    palettes = getattr(args, "avatar_palettes", old.get("avatar_palettes"))
    if palettes is not None:
        data["avatar_palettes"] = dict(palettes)
    if requested_root or old.get("worktree_root"):
        data["worktree_root"] = str(wt_root)
    if decision:
        data["verify_git_authorization"] = decision
    if manifest.is_symlink():
        raise ValueError("Redirected manifest")
    if preview or not write_manifest:
        return data
    manifest.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(manifest)
    return data


def main():
    import sys

    if len(sys.argv) == 1 or "--wizard" in sys.argv:
        from wizard import main as wizard

        return wizard([arg for arg in sys.argv[1:] if arg != "--wizard"])
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("workspace", "project", "member", "tech-lead"):
        parser.add_argument("--" + key, required=True)
    for role in ROLES:
        parser.add_argument(f"--{role}-engines", default="")
    add_concurrency_options(parser)
    parser.add_argument("--repo-dir", default=".")
    parser.add_argument("--state-dir", help="Configuration cache directory, separate from the code repository")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--machine", help="Short machine alias, defaults to hostname")
    parser.add_argument("--postfix", help="Literal optional suffix; supports {machine}, {engine}, {provider}, {set}; empty is allowed")
    parser.add_argument("--node-postfix", action="append", help="Per-node role.provider=SUFFIX override")
    args = parser.parse_args()
    from local_tools import ensure_local_tools
    try:
        ensure_local_tools()
    except RuntimeError as error:
        parser.exit(1, f"{error}\n")
    install(args)


if __name__ == "__main__":
    main()
