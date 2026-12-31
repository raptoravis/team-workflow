"""Uninstall only resources pinned to this installation; delete its cache last."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from multica_api import check_scope, cli, hydrate_instructions, load, paginate_issues, profile
from native_contract import MERGE_SLOT_KEY, canonical_text, scope_digest
from provision import ensure_released
from resources import SCOPE, save
from workflow_admin import project_issues, project_rules, require_creator, require_operator, verify_workflow
from setup_workflow import INACTIVE, ROOT, common, git, matches_scope, repository_id


# Historical test output shared by the controller, outside any one set.
# An arbitrary *-tests.log may belong to the user.
TEST_LOGS = {
    "bot-admission-native-tests.log", "commit-preflight-tests.log",
    "dispatch-five-min-native-tests.log", "fast-dispatch-native-tests.log",
    "issue-shared-native-tests.log", "issue-shared-workflow-tests.log",
    "issue-workspace-naming-tests.log", "issue-workspace-tests.log",
    "native-health-final-tests.log", "native-health-only-tests.log",
    "native-health-tests.log", "settings-legacy-tests.log", "settings-wizard-tests.log",
}


def safe_home(home, repo):
    import project_rsi_cleanup
    home = Path(home).absolute()
    if (home / "admin-switch.json").exists():
        raise ValueError("发现旧管理员移交记录，禁止清理套件")
    structured = home.name == ".multica" or bool(re.fullmatch(r"\.multica--[A-Za-z0-9_-]+",home.name)) or (home.parent.name == "cache" and home.parent.parent.name == ".multica")
    if (not structured or home.resolve() != home or home.is_symlink()
            or home == repo or repo.is_relative_to(home) or ROOT.is_relative_to(home)
            or (home / ".git").exists()):
        raise ValueError("Unsafe cleanup cache path")
    allowed = {".gitignore", "resources.json", "cleanup-state.json", "bindings.json", "checks.json",
               "team.json", "native.json", "set.json", "dispatch-config.json", "dispatch-configs",
               "dispatcher-service.json", "dispatcher.log", "install-dispatcher.ps1", "skills",
               "backlog-pause.json", "watchdog.json", "watchdog-binding.json", "watchdog-run.json",
               "general-patrol-binding.json",
               "feishu-notify.json", "feishu-notify-state.json", "general-feishu-notify.json",
               "general-notify-state.json", "general-history.json", "general-records",
               "general-operations.json", "general-receipts.json", "runtime-source-change.json",
               "resource-prefix-pending.json", "issue-view-rename.json",
               "releases", "verify-cache", "trial-results"} | project_rsi_cleanup.CACHE
    for entry in home.iterdir():
        if entry.name not in allowed and not re.fullmatch(
            r"local-node-[A-Za-z0-9_-]+\.json(?:\.new)?|(?:dispatch|control-lifecycle|feishu-state|general-history|general-notify)(?:-[A-Za-z0-9_-]+)?\.(?:json|lock)(?:-journal)?|.+\.tmp", entry.name
        ):
            raise ValueError(f"Unrecognized cache entry; preserve it: {entry}")
    for entry in home.rglob("*"):
        if entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction()) or entry.resolve() != entry:
            raise ValueError(f"Redirected cache entry: {entry}")
    resuming_rmtree = (
        (home / "cleanup-state.json").is_file()
        and not (home / "cleanup-state.json").is_symlink()
        and load(home / "cleanup-state.json").get("ready_for_rmtree") is True
    )
    if not resuming_rmtree:
        project_rsi_cleanup.validate_cache(home)
    for folder in ("releases", "verify-cache"):
        if (home / folder).exists() and not resuming_rmtree:
            from runtime_bundle import validate_cache_entry
            validate_cache_entry(home / folder)
    snapshots = home / "dispatch-configs"
    if snapshots.exists():
        from dispatch_snapshot import config_home
        if not snapshots.is_dir():
            raise ValueError("Invalid dispatch snapshot directory")
        for snapshot in snapshots.iterdir():
            config_home(snapshot)
    records = home / "general-records"
    if records.exists() and (not records.is_dir() or any(
            p.name not in ("general-history.json", "general-notify-state.json", "general-patrol-run.json") or not p.is_file()
            for p in records.iterdir())):
        raise ValueError("Unknown Generalbot records; preserve installation")
    observations = home / "trial-results"
    if observations.exists():
        for row in observations.iterdir():
            if (not re.fullmatch(r"[a-f0-9]{64}\.json", row.name) or not row.is_file()
                    or load(row).get("ticket") != row.stem):
                raise ValueError(f"Unknown trial observation: {row}")
    return home


def inventory(home):
    manifests = [load(p) for p in sorted(home.glob("local-node-*.json*"))
                 if p.name.endswith((".json", ".json.new"))]
    if (home / "native.json").exists():
        manifests.append(load(home / "native.json"))
    ledger = load(home / "resources.json") if (home / "resources.json").exists() else None
    team = load(home / "team.json") if (home / "team.json").exists() else None
    base = next(iter(manifests), None) or team or ledger
    if not base or not base.get("repo_dir"):
        raise ValueError("No installation with an explicit repository path was found")
    config = dict(base)
    if not config.get("owner"):
        raise ValueError("缺少原安装管理员身份，禁止清理")
    for data in [*manifests, *([ledger] if ledger else []), *([team] if team else [])]:
        if data.get("owner", config["owner"]) != config["owner"]:
            raise ValueError("管理员归属记录冲突，禁止清理")
        for field in ("workspace", "project", "repository", "repo_dir"):
            if data.get(field) != config.get(field):
                raise ValueError("Cache contains multiple installations; do not delete it")
    if team and not ledger:
        raise ValueError("Legacy team cache lacks resources.json; verify exact created IDs before cleanup")
    if ledger and ledger.get("legacy_untracked"):
        raise ValueError("Legacy resources remain unverified; preserve cache until exact created IDs are recorded")
    if ledger and ledger.get("pending"):
        raise ValueError("Unconfirmed resource creation; preserve cache and verify exact IDs before cleanup")
    nodes = {}
    for manifest in manifests:
        if manifest.get("owner") != config.get("owner"):
            raise ValueError("Cache contains another account's nodes")
        for node in [*manifest.get("agents", []), *manifest.get("retired_agents", [])]:
            if not node.get("agent_id"):
                raise ValueError("Node ID missing; cannot infer ownership from its name")
            node = dict(node, runtime_id=manifest.get("bindings", {}).get(node["agent_name"]))
            prior = nodes.get(node["agent_id"])
            if prior and any(prior.get(k) != node.get(k) for k in ("working_directory", "engine", "role")):
                raise ValueError("Conflicting node records")
            nodes[node["agent_id"]] = node
    return config, list(nodes.values()), ledger


def workspace_issues():
    yield from paginate_issues(cli, include_closed=True, fields="id,project_id,labels",
                               parallel_pages=True, strict_page=True, error_cls=ValueError)


def validate_nodes(config, nodes, remote):
    node_ids = {node["agent_id"] for node in nodes if node.get("agent_id")}
    hydrate_instructions(remote, cli, predicate=lambda a: a.get("id") in node_ids)
    by_id = {a["id"]: a for a in remote}
    for node in nodes:
        current = by_id.get(node["agent_id"])
        if not current:
            if any(a["name"] == node["agent_name"] for a in remote):
                raise ValueError("Agent ID changed; refusing a same-name replacement")
            continue
        text = current.get("instructions") or ""
        active = dict(current, instructions=text.removeprefix(INACTIVE + "\n"))
        role_key = node["role"][:-3].lower()
        accepted_roles = {"feature": ("feature", "scan"), "scan": ("scan", "feature"),
                          "testcase": ("testcase", "test"), "test": ("test", "testcase")}.get(role_key, (role_key,))
        if (current.get("owner_id") != config["owner"] or current["name"] != node["agent_name"]
                or (node.get("runtime_id") and current["runtime_id"] != node["runtime_id"])
                or not any(matches_scope(config, active, sr) for sr in accepted_roles)):
            raise ValueError(f"Agent ownership or managed scope changed: {node['agent_name']}")
        if not current.get("archived_at") and current.get("status") != "idle":
            raise ValueError(f"Agent has an unfinished run: {node['agent_name']}")
    ensure_released(config["project"], {n["agent_id"] for n in nodes})


def local_paths(config, nodes):
    repo = Path(config["repo_dir"])
    from issue_workspace import workspace_policy
    issue_root = Path(workspace_policy(repo, config, common(repo))["root"])
    if issue_root.is_symlink() or issue_root.resolve() != issue_root:
        raise ValueError("Redirected Issue worktree root; preserve it")
    if issue_root.exists() and any(issue_root.iterdir()):
        raise ValueError("Shared per-Issue worktrees remain; preserve them and verify an explicit cleanup plan before uninstalling")
    return node_paths(config, nodes)


def node_paths(config, nodes):
    """Validate only the named nodes' bootstrap worktrees and branches."""
    repo = Path(config["repo_dir"])
    from issue_workspace import resolve_worktree_root
    wt_root = resolve_worktree_root(repo, config.get("worktree_root"))
    key = hashlib.sha256(f"{common(repo)}|{config['workspace']}|{config['project']}".encode()).hexdigest()[:12]
    registered = {Path(line[9:]).resolve() for line in git(repo, "worktree", "list", "--porcelain").splitlines()
                  if line.startswith("worktree ")}
    paths, branches = set(), set()
    for node in nodes:
        local = node.get("local_name", node["agent_name"])
        if not re.fullmatch(r"[A-Za-z0-9_-]+", local):
            raise ValueError("Invalid managed worktree name")
        path = Path(node["working_directory"])
        if path != wt_root / f"wt-{key}-{local}" or path.resolve() != path or path.is_symlink():
            raise ValueError(f"Unrecognized or legacy shared worktree; preserve it: {path}")
        if path.exists():
            if path not in registered or common(path) != common(repo):
                raise ValueError(f"Worktree is no longer owned by the target repository: {path}")
            if git(path, "status", "--porcelain", "--untracked-files=all"):
                raise ValueError(f"Uncommitted work; preserve it: {path}")
            if node.get("role") in ("Scanbot", "Featurebot", "Testbot", "Testcasebot"):
                try:
                    git(path, "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/" + config["branch"])
                except RuntimeError:
                    raise ValueError(f"Unpublished {node['role']} commit; preserve the worktree: {path}") from None
        if path in registered or path.exists():
            paths.add(path)
        for branch in git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/mtw/{local}/").splitlines():
            try:
                git(repo, "merge-base", "--is-ancestor", branch, "refs/remotes/origin/" + config["branch"])
            except RuntimeError:
                raise ValueError(f"Unmerged local branch; preserve it: {branch}") from None
            branches.add(branch)
    return sorted(paths), sorted(branches)


def service_control(home, *, apply=False):
    file = home / "dispatcher-service.json"
    if not file.exists():
        return None
    data = load(file)
    if (Path(data["config"]) != home / "team.json" or Path(data["runner"]).name != "service.py"
            or data.get("service_manager") != "Windows Task Scheduler"):
        raise ValueError("Unrecognized dispatcher service identity")
    if os.name != "nt":
        raise ValueError("Clean up this Windows service on its original Windows machine")
    # Metadata is data on stdin, never interpolated into PowerShell code.
    code = r'''
$ErrorActionPreference='Stop'
$d=[Console]::In.ReadToEnd() | ConvertFrom-Json
$task=Get-ScheduledTask -TaskName $d.task_name -TaskPath $d.task_path -ErrorAction SilentlyContinue
$expected='-B "{0}" "{1}" --apply --interval {2}' -f $d.runner,$d.config,$d.interval_seconds
function Resolve-UserSid([string]$identity) {
  if ($identity.StartsWith('S-1-')) { return ([Security.Principal.SecurityIdentifier]::new($identity)).Value }
  return ([Security.Principal.NTAccount]::new($identity)).Translate([Security.Principal.SecurityIdentifier]).Value
}
$ownerSid=Resolve-UserSid $d.user
if ($ownerSid -ne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) { throw 'Use the original Windows account' }
if ($task -and ($task.Actions.Count -ne 1 -or $task.Actions[0].Execute -ne $d.executable -or $task.Actions[0].Arguments -ne $expected -or (Resolve-UserSid $task.Principal.UserId) -ne $ownerSid)) { throw 'Scheduled task identity changed' }
$dispatcher=Join-Path (Split-Path $d.runner) 'dispatcher.py'
$configPattern='(?:^|\s|")'+[regex]::Escape($d.config)+'(?:"|\s|$)'
$runnerPattern='(?:^|\s|")'+[regex]::Escape($d.runner)+'(?:"|\s|$)'
$dispatcherPattern='(?:^|\s|")'+[regex]::Escape($dispatcher)+'(?:"|\s|$)'
$workers=@(Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" | Where-Object { $_.CommandLine -and $_.CommandLine -match $configPattern -and $_.CommandLine -match '(?:^|\s)--apply(?:\s|$)' -and ($_.CommandLine -match $runnerPattern -or $_.CommandLine -match $dispatcherPattern) })
if ($d.apply) {
  if ($task) { Disable-ScheduledTask -InputObject $task | Out-Null; Stop-ScheduledTask -InputObject $task }
  foreach ($p in $workers) { if (Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue) { Stop-Process -Id $p.ProcessId -ErrorAction Stop } }
  foreach ($p in $workers) { if (Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue) { Wait-Process -Id $p.ProcessId -Timeout 10 -ErrorAction Stop } }
  if ($task) { Unregister-ScheduledTask -InputObject $task -Confirm:$false }
}
@{task_exists=[bool]$task; worker_count=$workers.Count; task_name=$d.task_name} | ConvertTo-Json -Compress
'''
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if not shell:
        raise ValueError("PowerShell is required to verify the recorded service")
    result = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", code],
                            input=json.dumps(dict(data, apply=apply)), capture_output=True,
                            encoding="utf-8", errors="replace", check=False, timeout=45)
    if result.returncode:
        raise ValueError("Dispatcher service verification failed: " + result.stderr.strip())
    return json.loads(result.stdout)


def _plan_watchdog(home, config, remote):
    path = home / "watchdog-binding.json"
    if not path.is_file():
        return None
    binding = load(path)
    if not isinstance(binding, dict) or not any(binding.get(k) for k in ("autopilot", "agent", "runtime_profile")):
        return None
    if (binding.get("owner") != config["owner"] or binding.get("workspace") != config["workspace"]
            or binding.get("project") != config["project"] or binding.get("scope") != scope_digest(config)):
        raise ValueError("Watchdog binding belongs to another installation")
    wd = {"autopilot": None, "agent": None, "runtime_profile": None}
    ap_id = binding.get("autopilot")
    if ap_id and any(a["id"] == ap_id for a in cli("autopilot", "list")["autopilots"]):
        ap = cli("autopilot", "get", ap_id)["autopilot"]
        require_creator(ap, config["owner"])
        if ap.get("project_id") != config["project"] or ap.get("workspace_id") != config["workspace"]:
            raise ValueError("Watchdog autopilot changed project or workspace")
        wd["autopilot"] = dict(id=ap_id, title=ap.get("title", "mtw:Watchdog 健康巡检"), status=ap.get("status"))
    ag_id = binding.get("agent")
    if ag_id:
        ag = next((a for a in remote if a["id"] == ag_id), None)
        if ag:
            if ag.get("owner_id") != config["owner"] or ag.get("workspace_id") != config["workspace"]:
                raise ValueError("Watchdog agent ownership changed")
            if not ag.get("archived_at") and ag.get("status") != "idle":
                raise ValueError("Watchdog agent has an unfinished run")
            if not ag.get("archived_at") or (ag.get("permission_mode") or ag.get("visibility")) != "private":
                wd["agent"] = dict(id=ag_id, name=ag.get("name", binding.get("agent_name", "Watchdog")),
                                   archived=bool(ag.get("archived_at")))
    rp_id = binding.get("runtime_profile")
    if rp_id:
        rp = next((p for p in cli("runtime", "profile", "list") if p["id"] == rp_id), None)
        if rp and rp.get("enabled") and rp.get("daemon_id") == binding.get("daemon"):
            wd["runtime_profile"] = rp_id
    return wd if any(wd.values()) else None


def _plan_general_patrol(home, config, remote):
    path = home / "general-patrol-binding.json"
    if not path.is_file():
        return None
    binding = load(path)
    if not isinstance(binding, dict) or not any(binding.get(k) for k in ("agent", "runtime_profile")):
        return None
    if (binding.get("owner") != config["owner"] or binding.get("workspace") != config["workspace"]
            or binding.get("project") != config["project"] or binding.get("scope") != scope_digest(config)):
        raise ValueError("General patrol binding belongs to another installation")
    gp = {"agent": None, "runtime_profile": None}
    ag_id = binding.get("agent")
    if ag_id:
        ag = next((a for a in remote if a["id"] == ag_id), None)
        if ag:
            if ag.get("owner_id") != config["owner"] or ag.get("workspace_id") != config["workspace"]:
                raise ValueError("General patrol agent ownership changed")
            if not ag.get("archived_at") and ag.get("status") != "idle":
                raise ValueError("General patrol agent is busy with a patrol pass (retryable): wait for it to finish, "
                                 "then run cleanup again; the patrol schedule is paused when cleanup applies")
            if not ag.get("archived_at") or (ag.get("permission_mode") or ag.get("visibility")) != "private":
                gp["agent"] = dict(id=ag_id, name=ag.get("name", binding.get("agent_name", "General Patrol")),
                                   archived=bool(ag.get("archived_at")))
    rp_id = binding.get("runtime_profile")
    if rp_id:
        rp = next((p for p in cli("runtime", "profile", "list") if p["id"] == rp_id), None)
        if rp and rp.get("enabled") and rp.get("daemon_id") == binding.get("daemon"):
            gp["runtime_profile"] = rp_id
    return gp if any(gp.values()) else None


def _check_labels_unreferenced(config, remote, labels, label_ids):
    if not label_ids:
        return
    if any(labels[id_].get("usage_count") != 0 for id_ in label_ids):
        for issue in workspace_issues():
            if issue.get("project_id") != config["project"] and label_ids.intersection(label["id"] for label in issue.get("labels", [])):
                raise ValueError(f"Created label is used by another project: {issue['id']}")
    for agent in remote:
        if agent.get("archived_at"):
            continue
        for line in (agent.get("instructions") or "").splitlines():
            if line.startswith("MTW_SCOPE "):
                scope = json.loads(line.removeprefix("MTW_SCOPE "))
                if scope[1] == config["workspace"] and scope[2] != config["project"]:
                    raise ValueError("Another workflow installation may share these workspace labels")


def build_plan(home, config, nodes, ledger):
    import project_rsi_cleanup
    repo = Path(config["repo_dir"])
    safe_home(home, repo)
    if repository_id(repo) != config["repository"]:
        raise ValueError("Target origin no longer matches this installation")
    remote = cli("agent", "list", "--include-archived")
    validate_nodes(config, nodes, remote)
    hydrate_instructions(remote, cli, predicate=lambda a: not a.get("archived_at"))
    wd_plan = _plan_watchdog(home, config, remote)
    gp_plan = _plan_general_patrol(home, config, remote)
    rsi_plan = project_rsi_cleanup.plan(home, config, cli, remote)
    if config.get("remote_uninstalled"):
        if any(not a.get("archived_at") and a["id"] in {n["agent_id"] for n in nodes} for a in remote):
            raise ValueError("远端仍有活动节点，禁止清理本机缓存")
        paths, branches = local_paths(config, nodes)
        actions = []
        if ledger and not any(ledger.get(k) != config.get(k) for k in SCOPE):
            entries = [e for e in ledger.get("created", []) if e["kind"] == "label"]
            labels = {label["id"]: label for label in cli("label", "list")} if entries else {}
            owned_ids = {n["agent_id"] for n in nodes}
            same_project_other = any(
                a["id"] not in owned_ids and not a.get("archived_at")
                and any(
                    line.startswith("MTW_SCOPE ")
                    and json.loads(line.removeprefix("MTW_SCOPE "))[1:5]
                    == [config[k] for k in ("workspace", "project", "repository", "branch")]
                    for line in (a.get("instructions") or "").splitlines()
                )
                for a in remote
            )
            if not same_project_other:
                candidate_actions, label_ids = [], set()
                for entry in entries:
                    current = labels.get(entry["id"])
                    if current:
                        if current["name"] != entry["name"]:
                            raise ValueError("Created label has been repurposed")
                        label_ids.add(entry["id"])
                        candidate_actions.append(entry)
                if label_ids:
                    try:
                        _check_labels_unreferenced(config, remote, labels, label_ids)
                        actions = candidate_actions
                    except ValueError:
                        # Another project shares these workspace labels; preserve them and still clean local state.
                        actions = []
        return dict(service=service_control(home), resources=actions, worktrees=paths, branches=branches, agents=[],
                    watchdog=wd_plan, general_patrol=gp_plan, project_rsi=rsi_plan)
    if (home/"native.json").exists():
        controller=load(home/"native.json")
        served={n["agent_id"] for n in nodes}
        for role in ("qa","dev","review","verify"):
            served.update(controller.get(role,[]))
        ensure_released(config["project"],served)
    owned_ids={n["agent_id"] for n in nodes}
    if ledger and any(e["kind"] in {"label","workflow"} for e in ledger.get("created",[])):
        for agent in remote:
            if agent["id"] in owned_ids or agent.get("archived_at"):
                continue
            for line in (agent.get("instructions") or "").splitlines():
                if line.startswith("MTW_SCOPE "):
                    marker=json.loads(line.removeprefix("MTW_SCOPE "))
                    if marker[1:5]==[config[k] for k in ("workspace","project","repository","branch")]:
                        raise ValueError("Other bot sets still use this project's shared team resources; preserve this cache")
    paths, branches = local_paths(config, nodes)
    service = service_control(home)
    entries = ledger.get("created", []) if ledger else []
    if ledger and any(ledger.get(k) != config.get(k) for k in SCOPE):
        raise ValueError("Resource ledger identity changed")
    labels = {label["id"]: label for label in cli("label", "list")} if any(e["kind"] == "label" for e in entries) else {}
    autos = {a["id"]: a for a in cli("autopilot", "list")["autopilots"]} if any(e["kind"] == "autopilot" for e in entries) else {}
    workflows = {w["id"]: w for w in cli("workflow", "list")} if any(e["kind"] == "workflow" for e in entries) else {}
    actions, label_ids = [], set()
    for entry in entries:
        kind, id_ = entry["kind"], entry["id"]
        if kind == "label":
            current = labels.get(id_)
            if current:
                if current["name"] != entry["name"]:
                    raise ValueError("Created label has been repurposed")
                label_ids.add(id_)
        elif kind == "autopilot":
            current = autos.get(id_)
            if current:
                current = cli("autopilot", "get", id_)["autopilot"]
                require_creator(current, config["owner"])
                expected = dict(entry["details"], title=entry["name"], project_id=config["project"])
                allowed_qa = {expected.pop("assignee_id", None)}
                if entry["name"].startswith("QA intake "):
                    allowed_qa.update(n["agent_id"] for n in nodes if n["role"].lower() == "qabot")
                    if (home / "team.json").exists():
                        allowed_qa.update(load(home / "team.json").get("qa", []))
                if current.get("assignee_id") not in allowed_qa:
                    raise ValueError("Created autopilot was reassigned outside this installation")
                if any(current.get(k) != v for k, v in expected.items()):
                    raise ValueError("Created autopilot has been repurposed")
        elif kind == "workflow":
            current = workflows.get(id_)
            if current:
                current = cli("workflow", "get", id_)
                if (current["name"] != entry["name"] or set(current.get("project_ids", [])) - {config["project"]}
                        or current.get("owner_id") != config["owner"]
                        or entry["details"].get("restore") != "default"):
                    raise ValueError("Created workflow is shared or has changed identity")
                binding = cli("project", "workflow", "get", config["project"])
                if (binding.get("workflow") or {}).get("id") == id_:
                    cli("project", "workflow", "set", config["project"], "default", "--dry-run")
        elif kind == "issue_view":
            from issue_views import validate_view
            views = cli("view", "list")
            current = next((v for v in views if v["id"] == id_), None)
            if current:
                validate_view(cli("view", "get", id_), entry, config)
        elif kind == "control_issue":
            try:
                current = cli("issue", "get", id_)
            except RuntimeError as error:
                if not re.search(
                    r"\bissue(?:\s+[0-9a-f-]+)? not found\b"
                    r"|\bThe requested resource was not found\.", str(error), re.I
                ):
                    raise
                # Confirm absence in the scoped, fully paginated inventory before
                # treating a CLI error as successful deletion.
                if any(issue["id"] == id_ for issue in workspace_issues()):
                    raise
                current = None
            if current:
                meta = current.get("metadata") or {}
                if (current.get("creator_type") != "member" or current.get("creator_id") != config["owner"]
                        or meta.get("mtw_admin_transfer")
                        or meta.get("mtw_dispatcher_id") not in (None, config.get("dispatch"))):
                    raise ValueError("CONTROL 管理员归属不符，禁止清理")
                if (current["project_id"] != config["project"] or current["title"] != entry["name"]
                        or canonical_text(current.get("description")) != canonical_text(entry["details"]["description"])
                        or cli("issue", "runs", id_, "--active")):
                    raise ValueError("Native control Issue changed identity or has an active run")
                if meta.get("mtw_native_ci_intake") or MERGE_SLOT_KEY in meta:
                    raise ValueError("Native control Issue still holds an unresolved CI intake or merge slot")
        else:
            raise ValueError(f"Unknown created resource kind: {kind}")
        if current:
            actions.append(entry)
    _check_labels_unreferenced(config, remote, labels, label_ids)
    agents = []
    for node in nodes:
        current = next((a for a in remote if a["id"] == node["agent_id"]), None)
        if current and (not current.get("archived_at") or current.get("permission_mode", current.get("visibility")) != "private"):
            agents.append(dict(node, archived=bool(current.get("archived_at"))))
    return dict(service=service, resources=actions, worktrees=paths, branches=branches, agents=agents,
                watchdog=wd_plan, general_patrol=gp_plan, project_rsi=rsi_plan)


def check_cleanup_owner(home, config, ledger):
    """Check the live installation owner, including on interrupted cleanup retries."""
    owner = config.get("owner")
    if (not owner or not ledger or ledger.get("owner") != owner or not (home / "native.json").is_file()):
        raise ValueError("只有原安装管理员的管理套件可以执行 cleanup")
    state = load(home / "native.json")
    if (state.get("installation_mode") != "admin" or any(state.get(k) != config.get(k) for k in SCOPE)
            or not state.get("agents") or state["agents"][0].get("role") != "Dispatchbot"):
        raise ValueError("只有原安装管理员的管理套件可以执行 cleanup")
    require_operator(cli, owner)
    node = state["agents"][0]
    dispatcher = node.get("agent_id")
    if not dispatcher or state.get("embedded", {}).get("dispatcher_agent") != dispatcher:
        raise ValueError("缺少原 Dispatch 身份，禁止清理")
    matches = [a for a in cli("agent", "list", "--include-archived") if a["id"] == dispatcher]
    if len(matches) != 1:
        raise ValueError("Dispatch ID changed or unavailable; refusing cleanup")
    hydrate_instructions(matches, cli)
    agent = matches[0]
    if (agent.get("owner_id") != owner or agent.get("workspace_id") != state["workspace"]
            or agent.get("name") != node["agent_name"]
            or not matches_scope(state, dict(agent, instructions=(agent.get("instructions") or "").removeprefix(
                INACTIVE + "\n")), "dispatch")):
        raise ValueError("Dispatch 归属不符，禁止其他账号清理")
    ids = {e["id"] for e in ledger["created"] if e["kind"] == "autopilot"}
    for rule in project_rules(cli, config["project"]):
        require_creator(rule, owner)
        if rule["id"] not in ids or rule.get("workspace_id") != state["workspace"]:
            raise ValueError("发现其他套件的项目自动化，禁止清理")
    journal = home / "cleanup-state.json"
    if journal.exists() and load(journal).get("scope") != {k: config[k] for k in SCOPE}:
        raise ValueError("Cleanup checkpoint belongs to another installation")
    # A managed project with a CONTROL and a workflow must be uninstalled
    # through the password gate first. No cross-account filesystem cleanup.
    workflow_ids = {e["id"] for e in ledger["created"] if e["kind"] == "workflow"}
    if workflow_ids and state.get("control_issue"):
        if (not agent.get("archived_at") or any(w["id"] in workflow_ids for w in cli("workflow", "list"))
                or any(row["id"] == state["control_issue"] for row in project_issues(config, cli))
                or project_rules(cli, config["project"])):
            raise ValueError("请先使用 --workflow-access cleanup --whole-workflow 验证密码并卸载共享工作流")
        config["remote_uninstalled"] = True
    else:
        verify_workflow(cli, config, ledger, resuming=journal.exists())
    config["dispatch"] = dispatcher


def cleanup(args):
    from contextlib import nullcontext
    from installation_lock import installation_lock
    home = Path(args.state_dir).absolute()
    with installation_lock(home, "cleanup apply") if args.apply else nullcontext():
        with installation_lock(home / "project-rsi", "RSI cleanup") if args.apply else nullcontext():
            _run_cleanup(args, home)


def _cleanup_local_server(home, config, repo):
    """Best-effort stop and remove scoped .mtw-local-server under worktree_root on uninstall."""
    from contextlib import suppress
    from issue_workspace import resolve_worktree_root
    try:
        wt_root = resolve_worktree_root(repo, config.get("worktree_root"))
    except ValueError:
        return
    server_dir = wt_root / ".mtw-local-server"
    if not server_dir.exists():
        return
    if (server_dir.is_symlink() or getattr(server_dir, "is_junction", lambda: False)()
            or server_dir.resolve() != server_dir):
        return
    if home.parent.name == "cache" and home.parent.is_dir():
        for sibling in home.parent.iterdir():
            if sibling == home or not sibling.is_dir():
                continue
            for manifest_path in (sibling / "native.json", *sibling.glob("local-node-*.json")):
                if not manifest_path.is_file():
                    continue
                with suppress(OSError, ValueError):
                    other = load(manifest_path)
                    other_repo = Path(other["repo_dir"]) if other.get("repo_dir") else None
                    if other_repo and resolve_worktree_root(other_repo, other.get("worktree_root")) == wt_root:
                        return
    with suppress(Exception):
        import doki_local_server
        doki_local_server.stop(root_override=server_dir)
    with suppress(OSError):
        shutil.rmtree(server_dir)


def _run_cleanup(args, home):
    if not home.exists():
        # No ownership proof remains. Never prune a caller-supplied parent.
        print("Installation cache absent; no resources changed", home)
        return
    # Validate the path before reading any records from it.
    safe_home(home, Path(args.repo_dir).resolve())
    config, nodes, ledger = inventory(home)
    repo = Path(config["repo_dir"])
    if args.repo_dir != "." and Path(git(args.repo_dir, "rev-parse", "--show-toplevel")).resolve() != repo:
        raise ValueError("Explicit target repository differs from the cleanup cache")
    safe_home(home, repo)
    profile.set(args.profile or config.get("profile") or None)
    check_scope(config)
    check_cleanup_owner(home, config, ledger)
    plan = build_plan(home, config, nodes, ledger)
    print("Cleanup", config["repository"], config["project"])
    if plan["service"]:
        print("Remove dispatcher service", plan["service"]["task_name"])
    for entry in plan["resources"]:
        print("Delete", entry["kind"], entry["name"], entry["id"])
    for node in plan["agents"]:
        print("Archive agent (Multica retains history)", node["agent_name"], node["agent_id"])
    wd = plan.get("watchdog")
    if wd:
        if wd["autopilot"]:
            print("Delete watchdog autopilot", wd["autopilot"]["title"], wd["autopilot"]["id"])
        if wd["agent"]:
            print("Archive watchdog agent", wd["agent"]["name"], wd["agent"]["id"])
        if wd["runtime_profile"]:
            print("Disable watchdog runtime profile", wd["runtime_profile"])
    gp = plan.get("general_patrol")
    rsi = plan.get("project_rsi")
    if rsi:
        for rid, _ in rsi["rules"]:
            print("删除 RSI 规则", rid)
        for aid in rsi["agents"]:
            print("归档 RSI 节点", aid)
        if rsi["profile"]:
            print("停用 RSI 专用运行配置", rsi["profile"])
    if gp:
        if gp["agent"]:
            print("Archive general patrol agent", gp["agent"]["name"], gp["agent"]["id"])
        if gp["runtime_profile"]:
            print("Disable general patrol runtime profile", gp["runtime_profile"])
    for path in plan["worktrees"]:
        print("Remove worktree", path)
    for branch in plan["branches"]:
        print("Delete merged local branch", branch)
    if (home / "feishu-notify.json").exists():
        print("Note: cleanup will remove local feishu-notify.json; after reinstalling, run feishu_notify.py --state-dir <CACHE_DIR> --setup-guide to rebind Feishu group alerts.")
    if (home / "general-feishu-notify.json").exists():
        print("清理会删除 Generalbot 的专用飞书配置，重新安装后需单独绑定。")
    print("Delete cache last", home)
    if not args.apply:
        prune_cache_parents(home, apply=False)
        print("Cleanup preview only; no resources changed.")
        return
    check_cleanup_owner(home, config, ledger)
    # The complete scoped inventory already confirmed absent IDs. Cleanup must
    # not re-fetch deleted rules through the stricter installation/update path.
    for entry in plan["resources"]:
        if entry["kind"] != "autopilot":
            continue
        ap = cli("autopilot", "get", entry["id"])["autopilot"]
        require_creator(ap, config["owner"])
        expected = dict(entry["details"], title=entry["name"], project_id=config["project"])
        if ap.get("id") != entry["id"] or any(ap.get(k) != v for k, v in expected.items()):
            raise ValueError("Created autopilot changed before cleanup pause")
        if ap.get("status") == "active":
            cli("autopilot", "update", entry["id"], "--status", "paused")
    validate_nodes(config, nodes, cli("agent", "list", "--include-archived"))
    journal = home / "cleanup-state.json"
    state = load(journal) if journal.exists() else dict(scope={k:config[k] for k in SCOPE}, completed=[])
    if state["scope"] != {k:config[k] for k in SCOPE}:
        raise ValueError("Cleanup checkpoint belongs to another installation")
    save(journal, state)

    def finish(key):
        if key not in state["completed"]:
            state["completed"].append(key)
            save(journal, state)

    service_control(home, apply=True)
    finish("service")
    if rsi:
        from project_rsi_cleanup import retire
        retire(home, config, cli, rsi, finish)
    if wd:
        if wd["autopilot"]:
            from native_autopilots import TERMINAL
            ap = cli("autopilot", "get", wd["autopilot"]["id"])["autopilot"]
            require_creator(ap, config["owner"])
            if (ap.get("id") != wd["autopilot"]["id"]
                    or ap.get("project_id") != config["project"]
                    or (ap.get("workspace_id") and ap["workspace_id"] != config["workspace"])):
                raise ValueError("Watchdog autopilot changed before deletion")
            if ap.get("status") == "active":
                cli("autopilot", "update", wd["autopilot"]["id"], "--status", "paused")
            runs = (cli("autopilot", "runs", wd["autopilot"]["id"], "--limit", "20") or {}).get("runs") or []
            if any(r.get("status") not in TERMINAL for r in runs):
                raise ValueError("Watchdog autopilot still has an active run")
            cli("autopilot", "delete", wd["autopilot"]["id"], json_output=False)
            finish("watchdog_autopilot:" + wd["autopilot"]["id"])
        if wd["agent"]:
            fresh_wd = next(
                (a for a in cli("agent", "list", "--include-archived") if a.get("id") == wd["agent"]["id"]),
                None,
            )
            if (not fresh_wd or fresh_wd.get("owner_id") != config["owner"]
                    or (fresh_wd.get("workspace_id") and fresh_wd["workspace_id"] != config["workspace"])):
                raise ValueError("Watchdog agent ownership changed")
            if not fresh_wd.get("archived_at") and fresh_wd.get("status") != "idle":
                raise ValueError("Watchdog agent has an unfinished run")
            cli("agent", "update", wd["agent"]["id"], "--permission-mode", "private")
            if not fresh_wd.get("archived_at"):
                cli("agent", "archive", wd["agent"]["id"])
            finish("watchdog_agent:" + wd["agent"]["id"])
        if wd["runtime_profile"]:
            cli("runtime", "profile", "update", wd["runtime_profile"], "--disabled")
            finish("watchdog_profile:" + wd["runtime_profile"])
    # Delete both dispatch rules before archiving nodes; recheck last queued runs.
    for entry in plan["resources"]:
        if entry["kind"] == "autopilot":
            current = cli("autopilot", "get", entry["id"])["autopilot"]
            require_creator(current, config["owner"])
            expected = dict(entry["details"], title=entry["name"], project_id=config["project"])
            if current.get("id") != entry["id"] or any(current.get(k) != v for k, v in expected.items()):
                raise ValueError("Autopilot changed before deletion")
            cli("autopilot", "delete", entry["id"], json_output=False)
            finish("autopilot:" + entry["id"])
    for entry in plan["resources"]:
        if entry["kind"] == "control_issue":
            control = cli("issue", "get", entry["id"])
            meta = control.get("metadata") or {}
            if (control.get("id") != entry["id"] or control.get("project_id") != config["project"]
                    or control.get("creator_type") != "member" or control.get("creator_id") != config["owner"]
                    or meta.get("mtw_admin_transfer") or meta.get("mtw_dispatcher_id") not in (None, config["dispatch"])
                    or meta.get("mtw_native_ci_intake") or MERGE_SLOT_KEY in meta):
                raise ValueError("CONTROL changed before deletion")
            cli("issue", "delete", entry["id"], "--yes")
            finish("control_issue:" + entry["id"])
    validate_nodes(config, nodes, cli("agent", "list", "--include-archived"))
    for node in plan["agents"]:
        validate_nodes(config, [node], cli("agent", "list", "--include-archived"))
        cli("agent", "update", node["agent_id"], "--permission-mode", "private")
        if not node["archived"]:
            cli("agent", "archive", node["agent_id"])
        finish("agent:" + node["agent_id"])
    if gp:
        if gp["agent"]:
            fresh_gp = next(
                (a for a in cli("agent", "list", "--include-archived") if a.get("id") == gp["agent"]["id"]),
                None,
            )
            if (not fresh_gp or fresh_gp.get("owner_id") != config["owner"]
                    or (fresh_gp.get("workspace_id") and fresh_gp["workspace_id"] != config["workspace"])):
                raise ValueError("General patrol agent ownership changed")
            if not fresh_gp.get("archived_at") and fresh_gp.get("status") != "idle":
                # Its schedule rule was paused above, so at most the pass already in flight remains.
                raise ValueError("General patrol agent is still finishing a patrol pass (retryable): "
                                 "its schedule is paused; wait a moment and run cleanup again to resume from the checkpoint")
            cli("agent", "update", gp["agent"]["id"], "--permission-mode", "private")
            if not fresh_gp.get("archived_at"):
                cli("agent", "archive", gp["agent"]["id"])
            finish("general_patrol_agent:" + gp["agent"]["id"])
        if gp["runtime_profile"]:
            cli("runtime", "profile", "update", gp["runtime_profile"], "--disabled")
            finish("general_patrol_profile:" + gp["runtime_profile"])
    # Remove owned view filters before deleting the labels they reference.
    for entry in sorted(plan["resources"], key=lambda e: e["kind"] != "issue_view"):
        if entry["kind"] == "issue_view":
            from issue_views import validate_view
            validate_view(cli("view", "get", entry["id"]), entry, config)
            cli("view", "delete", entry["id"])
            finish("issue_view:" + entry["id"])
        elif entry["kind"] == "workflow":
            require_operator(cli, config["owner"])
            workflow = cli("workflow", "get", entry["id"])
            if (workflow.get("id") != entry["id"] or workflow.get("owner_id") != config["owner"]
                    or workflow.get("name") != entry["name"] or set(workflow.get("project_ids", [])) - {config["project"]}):
                raise ValueError("Workflow changed before deletion")
            binding = cli("project", "workflow", "get", config["project"])
            if (binding.get("workflow") or {}).get("id") == entry["id"]:
                cli("project", "workflow", "set", config["project"], "default")
            cli("workflow", "delete", entry["id"])
            finish("workflow:" + entry["id"])
        elif entry["kind"] == "label":
            cli("label", "delete", entry["id"])
            finish("label:" + entry["id"])
    # Git refuses dirty worktrees, checked-out branches and unmerged branch deletion; never force.
    paths, branches = local_paths(config, nodes)
    for path in paths:
        git(repo, "worktree", "remove", str(path))
        finish("worktree:" + str(path))
    for branch in branches:
        git(repo, "branch", "-d", "--", branch)
        finish("branch:" + branch)
    _cleanup_local_server(home, config, repo)
    remaining = build_plan(home, config, nodes, ledger)
    if (remaining["agents"] or remaining["resources"] or remaining["worktrees"] or remaining["branches"]
            or remaining.get("watchdog") or remaining.get("general_patrol") or remaining.get("project_rsi")):
        raise ValueError("Cleanup is incomplete; preserve cache and retry")
    if remaining["service"] and (remaining["service"]["task_exists"] or remaining["service"]["worker_count"]):
        raise ValueError("Dispatcher still exists; preserve cache")
    safe_home(home, repo)
    state["ready_for_rmtree"] = True
    save(journal, state)
    # Exact, resolved installation directory has been checked again immediately before removal.
    recovery = {p.name: p.read_bytes() for p in home.iterdir()
                if p.is_file() and (p.suffix in {".json", ".new"} or p.name == ".gitignore")}
    try:
        shutil.rmtree(home)
        prune_cache_parents(home, apply=True)
    except OSError:
        # A Windows file lock can interrupt rmtree after some records are gone.
        # Restore the ownership records so the same command remains resumable.
        if home.is_symlink() or home.resolve() != home:
            raise
        home.mkdir(parents=True, exist_ok=True)
        for name, content in recovery.items():
            path = home / name
            if not path.exists():
                with path.open("xb") as stream:
                    stream.write(content)
        raise
    print("Cleanup complete. Cache removed. Agent history remains archived in Multica.")


def prune_cache_parents(home, *, apply):
    """Preview or remove only known logs and scaffolding after the last set."""
    parent, container = home.parent, home.parent.parent
    if parent.name != "cache" or container.name != ".multica" or not container.exists():
        return
    for path in (container, parent, home):
        if path.is_symlink() or path.resolve() != path:
            raise ValueError(f"Redirected cleanup path: {path}")
    if parent.exists():
        logs = []
        for entry in sorted(parent.iterdir()):
            if entry == home and not apply:
                continue  # Preview the contents after removing the selected set.
            if (entry.name not in TEST_LOGS or entry.is_symlink()
                    or entry.resolve() != entry or not entry.is_file()):
                print("Keep .multica for another installation or custom entry", entry)
                return
            logs.append(entry)
        for log in logs:
            print("Delete test log", log)
            if apply:
                log.unlink()
        print("Remove empty directory", parent)
        if apply:
            parent.rmdir()

    ignore = container / ".gitignore"
    generated = {
        b"cache/\n",
        b"local-node-*.json\nskills/\nbindings.json\nteam.json\nchecks.json\ndispatch-*\n*.new\n*.tmp\ncache/\n",
    }
    remaining = set(container.iterdir()) - {parent}
    if (remaining == {ignore} and not ignore.is_symlink() and ignore.is_file()
            and ignore.resolve() == ignore and ignore.read_bytes().replace(b"\r\n", b"\n") in generated):
        print("Delete generated ignore file", ignore)
        if apply:
            ignore.unlink()
    elif remaining:
        print("Keep .multica for custom entry", min(remaining))
        return
    print("Remove empty directory", container)
    if apply:
        container.rmdir()
