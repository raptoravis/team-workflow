"""Interactive setup and update. No credentials or hand-written UUID files needed."""

import argparse
import copy
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import multica_api
from multica_api import api_session, cli, hydrate_instructions, load, parallel_reads, profile, workspace_id
from model_settings import select_settings
from engine_switch import parse_switches, switch_workers, validate_switches
from naming import naming_options
from resources import Ledger
from label_migration import migrate_labels
from task_environment import selected_defaults
from runtime_auth import report_codex_accounts, saved_auth_context
from codex_binding import device_binding
from local_tools import ensure_local_tools
from feature_catalog import part_patterns
from native import (bootstrap_scan_if_needed, merge_policy, native_state, pause_native, print_scan_bootstrap,
                    provision_native, saved_ci, scan_authorization, test_authorization, testbot_enabled_for_install,
                    testbot_options_requested)
from playwright_agents import allowlist_patterns, find_playwright_package_dir
from native_contract import CI_MODES, CI_DELIVERY, DISPATCH_TRIGGERS, MERGE_SLOT_KEY, PARALLEL_ROLES, QA_SURFACES, ci_settings, normalize_audit_modules, normalize_qa_surface, worker_concurrency_matches
from native_autopilots import discover_dispatcher, known_titles
from installation_sets import begin_set, complete_set, descriptor, host_name, select_set, sync_first_set_id
from workflow_admin import check_project, project_rules, require_creator, verify_workflow
from provision import INACTIVE, permissions_need_update, register, retire, team
from setup_workflow import bot_name, initialize_home, matches_scope, repository_id
from setup_workflow import ALIASES, ROLES, fetch_branch, git, install, machine_name, valid, add_concurrency_options, parse_concurrency


class ChoiceRequired(Exception):
    """A chat client can present the printed choices and resume with flags."""


def multica_cmd(*args):
    prof = ["--profile", profile.get()] if profile.get() else []
    return ["multica", *prof, *args]


def login(interactive=False, allow_cloud_setup=False):
    workspace_id.set(None)
    command = "login"
    try:
        return cli("workspace", "list")
    except RuntimeError as error:
        if "no server configured" in str(error).lower():
            # A pristine CLI has no server URL. Require explicit confirmation before Cloud setup.
            if not allow_cloud_setup:
                if not interactive:
                    raise RuntimeError(
                        "尚未配置 Multica 服务器。Cloud 请加 --setup-cloud 或先运行 multica setup，"
                        "自托管请先运行 multica setup self-host。"
                    ) from None
                answer = (
                    input(
                        "未检测到服务器配置。是否初始化 Multica Cloud（会启动本机 daemon）？"
                        "自托管请选 N 并先运行 multica setup self-host [y/N] "
                    )
                    .strip()
                    .lower()
                )
                if answer != "y":
                    raise RuntimeError(
                        "已取消 Cloud 初始化。自托管请先运行 multica setup self-host。"
                    ) from None
            command = "setup"
            print("首次配置 Multica Cloud，登录后 CLI 会启动本机 daemon。")
        elif not re.search(
            r"not (?:logged in|authenticated)|unauthenticated|401|multica login|"
            r"(?:invalid|expired|missing) (?:access )?token|token (?:expired|invalid)",
            str(error),
            re.I,
        ):
            raise
    print("请在浏览器中完成 Multica 登录。无需复制 Token。", flush=True)
    run_kwargs = {"check": True}
    if command == "setup":
        from task_environment import daemon_process_env
        env = daemon_process_env()
        if env is not None:
            run_kwargs["env"] = env
    subprocess.run(multica_cmd(command), **run_kwargs)
    return cli("workspace", "list")


def choose(key, title, rows, field, requested=None, preferred=None, interactive=False, preferred_label="已配置"):
    if not rows:
        raise ValueError(f"未找到可选的{title}。请检查当前账号的访问权限。")
    if requested:
        exact = [r for r in rows if requested == r["id"]]
        matches = exact or [
            r
            for r in rows
            if requested.casefold() in (r[field].casefold(), (r.get("slug") or "").casefold())
        ]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            print(f"{title}选择已失效，请重新选择。")
        else:
            rows = matches
    elif len(rows) == 1:
        return rows[0]
    default = None
    print(f"请选择{title}（--{key}）")
    for index, row in enumerate(rows, 1):
        if row["id"] == preferred:
            default = index
        note = row.get("slug") or row.get("role") or row.get("status") or ""
        suffix = f" [{row['id']}]" if not interactive else ""
        print(f"  {index}. {row[field]} {note}{suffix}", f"（{preferred_label}）" if default == index else "")
    if not interactive:
        raise ChoiceRequired
    while True:
        answer = input(f"输入序号{'，回车沿用 ' + str(default) if default else ''} > ").strip()
        if not answer and default:
            return rows[default - 1]
        if answer.isdecimal() and 1 <= int(answer) <= len(rows):
            return rows[int(answer) - 1]


def member_code(user):
    for value in (
        user.get("github_login"),
        user.get("git_name"),
        user.get("name"),
        (user.get("email") or "").split("@")[0],
    ):
        value = re.sub(r"[^a-zA-Z0-9_-]+", "-", value or "").strip("-_")
        if value:
            return value[:36].lower()
    return "member-" + user["id"][:8]


def select_mode(args, saved, interactive):
    explicit = args.mode
    implied = "admin" if args.team else None
    if explicit and implied and explicit != implied:
        raise ValueError("--mode conflicts with --team")
    selected = explicit or implied or saved.get("installation_mode")
    if selected == "dispatcher":
        print("旧缓存使用已移除的仅调度模式，请重新选择普通成员或管理员／调度机。")
        selected = None
    if selected is None:
        selected = choose("mode", "安装模式", [
            dict(id="member", name="普通成员：仅配置本机执行节点"),
            dict(id="admin", name="管理员／调度机：本机节点、Issuebot、Scanbot、Dispatch 和自动化"),
            dict(id="cleanup", name="清理：仅原安装管理员可卸载本套资源（先预览）"),
        ], "name", interactive=interactive)["id"]
    if selected not in {"member", "admin", "cleanup"}:
        raise ValueError("Unknown saved installation mode")
    args.mode = selected
    args.team = selected == "admin"
    print("安装模式：" + {"member": "普通成员", "admin": "管理员／调度机", "cleanup": "清理"}[selected])
    return selected


def select_project_mode(args, home, config):
    """Keep the recorded administrator; later installations join as members."""
    if not args.team:
        return False
    old = native_state(home)
    fields = ("workspace", "project", "repository", "repo_dir", "owner")
    if old and any(old.get(k) != config[k] for k in fields):
        raise ValueError("Native configuration belongs to another installation")
    titles = known_titles("dev", config["project"])
    ledger_file = home / "resources.json"
    if ledger_file.is_symlink() or ledger_file.resolve() != ledger_file:
        raise ValueError("Redirected resource ledger")
    ledger = load(ledger_file) if ledger_file.exists() else {}
    if ledger and any(ledger.get(k) != config[k] for k in fields):
        raise ValueError("Resource ledger belongs to another installation")
    recorded = {e["id"] for e in ledger.get("created", [])
                if e["kind"] == "autopilot" and e["name"] in titles}
    if old.get("autopilot_id"):
        recorded.add(old["autopilot_id"])
    if len(recorded) > 1:
        raise ValueError("Multiple recorded native rules; review exact IDs")
    rules = project_rules(cli, config["project"])
    existing = [a for a in rules if a.get("project_id") == config["project"]
                and (a.get("title") in titles
                     or (a.get("description") or "").startswith(DISPATCH_TRIGGERS["dev"] + " "))]
    if recorded:
        pinned = next(iter(recorded))
        current = cli("autopilot", "get", pinned)["autopilot"]
        agent_id = next((n.get("agent_id") for n in old.get("agents", [])), None)
        if (current.get("id") != pinned or current.get("project_id") != config["project"]
                or current.get("title") not in titles or current.get("execution_mode") != "run_only"
                or (agent_id and current.get("assignee_id") != agent_id)):
            raise ValueError("Native autopilot identity changed")
        require_creator(current, config["owner"])
        verify_workflow(cli, config, ledger)
        if any(a["id"] != pinned for a in existing):
            raise ValueError("Multiple native dispatchers own this project; review exact IDs")
        return False
    if len(existing) > 1:
        raise ValueError("Multiple native dispatchers own this project; review exact IDs")
    if not rules:
        return False
    if old or ledger.get("pending") or ledger.get("created"):
        raise ValueError("A native dispatcher already owns this project; explicitly migrate the partial installation")
    args.mode, args.team = "member", False
    print("该项目已有管理员／原生派单入口，改为普通成员模式，仅配置本机执行节点。")
    print("保留现有 Dispatch、Issuebot、Scanbot、自动化和团队设置；节点注册后由原管理员同步队列。")
    return True


def base_branch(repo):
    try:
        result = git(repo, "ls-remote", "--symref", "origin", "HEAD")
    except RuntimeError:
        return git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD").removeprefix(
            "origin/"
        )
    match = re.search(r"^ref: refs/heads/(.+)\s+HEAD$", result, re.M)
    if not match:
        raise ValueError("origin 没有可识别的默认分支，请显式指定 --branch")
    return match[1].strip()


def local_runtimes(user, workspace, start=False, device=None, interactive=False, *, saved_binding=None):
    host = socket.gethostname().lower()

    def read(allow_device=True):
        all_rows = cli("runtime", "list")
        owned = [r for r in all_rows if r["owner_id"] == user and r["workspace_id"] == workspace]
        daemon = os.environ.get("MULTICA_DAEMON_ID")
        local = [
            r
            for r in owned
            if (
                r["daemon_id"] == daemon
                if daemon
                else (r.get("device_info") or "").split(" · ")[0].strip().lower()
                in {host, host.split(".")[0]}
            )
        ]
        matched = {r.get("daemon_id") for r in local}
        ambiguous = len(matched) > 1 or None in matched or "" in matched
        if device or ambiguous or (not local and allow_device):
            devices = {
                r["daemon_id"]: (r.get("device_info") or r["name"]).split(" · ")[0]
                for r in owned
                if r.get("daemon_id")
                and (r["status"] == "online" or r["daemon_id"] in matched)
                and (device or not ambiguous or r["daemon_id"] in matched)
            }
            if not devices and (device or ambiguous):
                raise ValueError("无法唯一确认当前设备，请检查 daemon 和 --device")
            if devices:
                choices = [
                    dict(id=k, name=v, status=k if interactive else "") for k, v in devices.items()
                ]
                if not device and len(choices) == 1:
                    suffix = f" [{choices[0]['id']}]"
                    print(f"无法自动匹配本机，请确认设备（--device） {choices[0]['name']}{suffix}")
                    if not interactive or input("这是当前电脑吗？[y/N] ").strip().lower() != "y":
                        raise ChoiceRequired
                selected = choose(
                    "device", "当前电脑", choices, "name", device, interactive=interactive
                )
                return [r for r in owned if r["daemon_id"] == selected["id"]]
        return local

    rows = read(allow_device=not start or bool(device))
    if start and not any(r["status"] == "online" for r in rows):
        binding = saved_binding
        pinned = [pin for r in rows if (pin := device_binding(r))]
        if pinned:
            if len(pinned) != 1 or (binding and binding != pinned[0]):
                raise ValueError("本机 Codex 账户绑定与套件设置冲突，未启动 daemon")
            binding = pinned[0]
        if binding:
            if ((binding.get("daemon_profile") or "") != (profile.get() or "")
                    or not binding.get("daemon_id") or not binding.get("codex_home")
                    or not Path(binding["codex_home"]).is_absolute() or not Path(binding["codex_home"]).is_dir()
                    or not any(r["id"] == binding.get("runtime_id") and r["daemon_id"] == binding["daemon_id"]
                               and r.get("provider", "").lower() == "codex" for r in rows)):
                raise ValueError("Saved Runtime auth binding does not match this local daemon/profile; verify the original binding before starting")
        def ready(candidates):
            return any(r["status"] == "online" and (not binding or
                       (r["id"] == binding["runtime_id"] and r["daemon_id"] == binding["daemon_id"])) for r in candidates)
        if cli("daemon", "status")["status"] == "stopped":
            from task_environment import daemon_process_env
            if binding:
                environment = daemon_process_env(extra={"CODEX_HOME": binding["codex_home"]})
                print("Start saved daemon with expected CODEX_HOME", binding["codex_home"])
                subprocess.run(multica_cmd("daemon", "start", "--daemon-id", binding["daemon_id"]), check=True, env=environment, timeout=120)
            else:
                environment = daemon_process_env()
                subprocess.run(multica_cmd("daemon", "start"), check=True, env=environment, timeout=120)
        for _ in range(10):
            time.sleep(2)
            session = multica_api.current_session()
            if session is not None:
                session.invalidate_for(("runtime",))
            rows = read(allow_device=bool(device))
            if ready(rows):
                break
        if binding and not ready(rows):
            raise ValueError("Saved Runtime/daemon did not return online; do not adopt another runtime")
        if not any(r["status"] == "online" for r in rows) and not device:
            rows = read(allow_device=True)
    return rows


def read_roles(raw, options):
    by_id = {r["id"]: r for r in options}
    result = {}
    for group in raw.split():
        role, sep, engines = group.partition("=")
        role = role.lower()
        if not sep or role not in ROLES or role in result:
            raise ValueError("角色格式应为 qa=1 dev=1,2 review=2 verify=2")
        result[role] = {}
        for choice in engines.split(","):
            if choice.isdecimal() and 1 <= int(choice) <= len(options):
                runtime = options[int(choice) - 1]
            elif choice in by_id:
                runtime = by_id[choice]
            else:
                matches = [r for r in options if r["provider"].lower() == choice.lower()]
                if len(matches) != 1:
                    raise ValueError(f"无法唯一确定引擎 {choice}，请从列表中选择。")
                runtime = matches[0]
            provider = valid(runtime["provider"].lower())
            if provider in result[role]:
                raise ValueError(f"同一角色不能重复绑定 {provider}")
            result[role][provider] = runtime["id"]
    if not result:
        raise ValueError("至少选择一个角色。")
    return result


def select_roles(rows, old, saved, requested, interactive):
    previous = []
    for role in ROLES:
        selected = []
        for node in old.get("agents", []):
            if node["role"][:-3].lower() != role:
                continue
            binding = saved.get(node["agent_name"])
            selected.append(binding if any(r["id"] == binding for r in rows) else node["engine"])
        if selected:
            previous.append(role + "=" + ",".join(selected))
    previous = " ".join(previous)
    options = sorted(
        [r for r in rows if r["status"] == "online" or r["id"] in saved.values()],
        key=lambda r: (r["provider"], r["id"]),
    )
    if not options:
        raise ValueError("本机没有可用 Runtime。可用 --start-daemon 启动并等待自动发现。")
    print("本机引擎（--roles，多角色可复用同一引擎）")
    for i, r in enumerate(options, 1):
        print(
            f"  {i}. {r['provider']} · {r.get('custom_name') or r['name']} · {r['status']}",
            "" if interactive else r["id"],
        )
    if previous:
        print("上次配置", ", ".join(a["agent_name"] for a in old["agents"]))
    if requested is None and interactive:
        requested = input(
            "按序号选角色，例如 qa=1 dev=1,2 review=2 verify=2。回车沿用上次配置 > "
        ).strip()
    if not requested and not previous:
        print('请选择本机角色和引擎，例如 --roles "qa=claude dev=codex review=claude verify=codex"')
        raise ChoiceRequired
    return read_roles(requested or previous, options)


def select_postfix(args, previous, member, machine, nodes, interactive=False):
    """Require a naming choice before the first node creation."""
    from naming import ROLE_ALIASES as _NAMING_ROLE_ALIASES
    if args.postfix is not None or previous.get("agents") or previous.get("retired_agents"):
        return
    _, overrides, supplied = naming_options(args, previous)
    def _has_node_postfix(r, e):
        return any(ar + "." + e in supplied for ar in _NAMING_ROLE_ALIASES.get(r, (r,)))
    def _node_override(r, e, fallback):
        return next((overrides[ar + "." + e] for ar in _NAMING_ROLE_ALIASES.get(r, (r,)) if ar + "." + e in overrides), fallback)
    if nodes and all(_has_node_postfix(role, engine) for role, engine in nodes):
        return
    presets = [
        ("机器名 + 引擎缩写", "-{machine}-{engine}"),
        ("仅机器名", "-{machine}"),
        ("空后缀", ""),
        ("方括号中的机器名 + 引擎缩写", "[{machine}-{engine}]"),
    ]
    print("请选择 bot 名字后缀（--postfix），不会自动采用默认模板：")
    role, engine = next((r, e) for r, e in nodes if not _has_node_postfix(r, e))
    for i, (label, pattern) in enumerate(presets, 1):
        example = bot_name(role, member, machine, engine, pattern, args.set_id)
        print(f"  {i}. {label} · {example} · --postfix={pattern}")
    print("也可指定任意 postfix，例如 --postfix=-night 或 --postfix=-{machine}-team1；--postfix= 表示空后缀。")
    if not interactive:
        raise ChoiceRequired
    while True:
        answer = input("输入序号，或直接输入自定义 postfix（不自动补横线） > ")
        if not answer:
            continue
        if answer.isdecimal() and 1 <= int(answer) <= len(presets):
            pattern = presets[int(answer) - 1][1]
        else:
            pattern = answer
        names = [bot_name(r, member, machine, e, _node_override(r, e, pattern), args.set_id)
                 for r, e in nodes]
        if len({name.casefold() for name in names}) != len(names):
            print("此后缀会导致 bot 重名，请选择含 {engine} 的模板，或用 --node-postfix 分别指定。")
            continue
        args.postfix = pattern
        print("名字预览：" + "、".join(names))
        return


def select_scan_publish(args, team, owner, old, interactive=False):
    grant = scan_authorization(team, owner, old, args.scan_publish)
    scope = grant["scope"]
    if grant["publish"] in ("allow", "split", "deny"):
        return grant["publish"]
    title = f"允许 Scanbot 自动提交功能清单到目录并普通推送到 {scope['repository']} 的 {scope['branch']} 分支？"
    return choose("scan-publish", title, [dict(id="split", name=f"授权提交和推送清单目录 {part_patterns(scope['path'])}（含索引 {scope['path']}），可按大功能分目录"),
                                          dict(id="deny", name="仅分析，不写入")],
                  "name", interactive=interactive)["id"]


def plan_testbot_upgrade(args, old, interactive, repo):
    """Resolve optional Testbot adoption locally before an existing administrator upgrade."""
    installed = testbot_enabled_for_install(old)
    if not installed and not testbot_options_requested(args):
        if old.get("test_autopilot_id"):
            raise ValueError("已记录 Testbot 自动化，但缺少节点和授权，请核对原套件")
        if old.get("autopilot_id") and not old.get("testbot_skipped"):
            args.test_publish = choose(
                "test-publish", f"为已有套件补装 Testbot 和测试自动化 · {old['repository']} → {old['branch']}",
                [
                    dict(id="deny", name="只读验证与提 Bug，不提交、不推送"),
                    dict(id="allow", name="授权提交测试白名单内的文件并普通推送到目标分支"),
                    dict(id="skip", name="保留当前配置，跳过 Testbot 和测试自动化"),
                ], "name", interactive=interactive,
            )["id"]
    if args.test_publish == "skip":
        args.test_publish = None
        if installed or old.get("test_autopilot_id") or testbot_options_requested(args):
            raise ValueError("skip 仅用于未安装 Testbot 的套件，不能卸载节点或与 Testbot 配置混用")
        args.skip_testbot = True
    enabled = testbot_enabled_for_install(old, args)
    if enabled and not installed and args.playwright_root is None:
        package = find_playwright_package_dir(repo)
        if package:
            root = Path(package).relative_to(repo)
            args.playwright_root = root.as_posix() if root.parts else ""
            print("检测到 Playwright 目录", root, "（可用 --playwright-root 指定）")
    print("Testbot 和测试自动化", "沿用并核对" if installed else "将安装" if enabled else
          "未启用（可用 --test-publish deny 只读启用）")
    return enabled


def select_test_publish(args, team, owner, old, interactive=False):
    grant = test_authorization(
        team,
        owner,
        old,
        getattr(args, "test_publish", None),
        playwright_root=getattr(args, "playwright_root", None),
        playwright_test_dir=getattr(args, "playwright_test_dir", None),
    )
    scope = grant["scope"]
    if grant["publish"] in ("allow", "deny"):
        return grant["publish"]
    patterns = ", ".join(allowlist_patterns(
        playwright_root=scope["playwright_root"],
        playwright_test_dir=scope["playwright_test_dir"],
    ))
    title = f"允许 Testbot 自动提交单测/集成测试/Playwright E2E 资产并普通推送到 {scope['repository']} 的 {scope['branch']} 分支？"
    return choose(
        "test-publish",
        title,
        [
            dict(id="allow", name=f"授权提交并普通推送白名单测试路径（{patterns}）"),
            dict(id="deny", name="仅只读验证与提真 Bug，不提交或推送测试代码"),
        ],
        "name",
        interactive=interactive,
    )["id"]


def select_ci(args, team, old, interactive=False, transfer=None):
    previous = saved_ci(old, transfer)
    mode = args.ci_mode or previous.get("ci_mode", "configured")
    checks = args.ci_checks
    if interactive and not args.ci_mode:
        mode = choose("ci-mode", f"CI 模式 · {team['repository']} → {team['branch']}", [
            dict(id="configured", name="B · 检查 PR 的全部实际任务，并核对预期检查名"),
            dict(id="strict", name="A · 要求严格分支保护和必需检查"),
            dict(id="verify-only", name="C · 只需 Verify 本地验收，仍遵守 GitHub 限制"),
        ], "name", preferred=mode, interactive=True, preferred_label="默认")["id"]
    if mode == "configured" and checks is None:
        checks = previous.get("ci_checks", [])
        if interactive:
            print("预期检查名（每行一个，空行结束）", "回车沿用 " + repr(checks) if checks else "")
            entered = []
            while name := input("检查名 > ").strip():
                entered.append(name)
            checks = entered or checks
        if not checks:
            print('configured 模式需要 PR Checks 页的准确检查名。请传 --ci-check "检查名"，多项时重复传入。')
            raise ChoiceRequired
    return ci_settings(mode, checks or [])


def select_admin_options(args, team, owner, old, interactive=False, transfer=None):
    # Leave a cached choice implicit so provisioning revalidates its exact path.
    if scan_authorization(team, owner, old, args.scan_publish)["publish"] not in ("allow", "split", "deny"):
        args.scan_publish = select_scan_publish(args, team, owner, old, interactive)
    if testbot_enabled_for_install(old, args, transfer):
        if test_authorization(
            team,
            owner,
            old,
            getattr(args, "test_publish", None),
            playwright_root=getattr(args, "playwright_root", None),
            playwright_test_dir=getattr(args, "playwright_test_dir", None),
        )["publish"] not in ("allow", "deny"):
            args.test_publish = select_test_publish(args, team, owner, old, interactive)
    policy = merge_policy(old, args.merge_policy, transfer)
    if interactive and args.merge_policy is None:
        policy = choose("merge-policy", f"PR 合并策略 · {team['repository']} → {team['branch']}", [
            dict(id="auto", name="由已获合并授权的 Verify 在 CI 核对通过后合并，无授权则等待人工"),
            dict(id="manual", name="等待人工合并"),
        ], "name", preferred=policy, interactive=True, preferred_label="默认")["id"]
    args.merge_policy = policy
    ci = select_ci(args, team, old, interactive, transfer)
    args.ci_mode, args.ci_checks = ci["ci_mode"], ci["ci_checks"]


def member_control_merge_policy(scope, agents, api):
    """Use only a uniquely identified live CONTROL for this repository and branch."""
    from native_contract import matches_control, scope_digest
    from workflow_admin import project_issues
    digest = scope_digest(scope)
    rows = list(project_issues(scope, api, fields="id,project_id,metadata"))
    candidates = [r for r in rows if (r.get("metadata") or {}).get("mtw_native_scope") == digest
                  and (r.get("metadata") or {}).get("mtw_native_merge_policy")]
    if len(candidates) != 1:
        return None
    item = api("issue", "get", candidates[0]["id"])
    meta = item.get("metadata") or {}
    dispatch = next((a for a in agents if a.get("id") == meta.get("mtw_dispatcher_id")), None)
    if (not matches_control(item, candidates[0]["id"], scope["project"], digest)
            or meta.get("mtw_native_scope") != digest or item.get("creator_type") != "member"
            or not dispatch or dispatch.get("owner_id") != item.get("creator_id")):
        return None
    try:
        policy = json.loads(meta["mtw_native_merge_policy"])
    except (KeyError, TypeError, ValueError):
        return None
    value = policy.get("merge_policy") if isinstance(policy, dict) else None
    return value if value in ("auto", "manual") else None


def member_auto_merge_default(scope, agents, api):
    return member_control_merge_policy(scope, agents, api) == "auto"


def _member_online_role_agents(old, scope, api, role, flag_hint):
    """Verify existing remote worker identities before syncing online settings."""
    from setup_workflow import WORKFLOW_VERSION
    nodes = [n for n in old.get("agents", []) if n.get("role", "")[:-3].lower() == role]
    if not nodes:
        return []
    label = "Verify" if role == "verify" else role
    verified = []
    for node in nodes:
        aid, name = node.get("agent_id"), node.get("agent_name")
        runtime = old.get("bindings", {}).get(name)
        if not aid or not name or not runtime:
            raise ValueError(f"无法核实原 {label} 节点身份，请明确指定 {flag_hint}")
        agent = api("agent", "get", aid)
        if (agent.get("id") != aid or agent.get("name") != name
                or agent.get("owner_id") != scope["owner"] or agent.get("runtime_id") != runtime
                or not matches_scope(dict(scope, workflow_version=WORKFLOW_VERSION), agent, role)):
            raise ValueError(f"原 {label} 节点身份或项目范围不匹配，请核实后明确指定 {flag_hint}")
        verified.append(agent)
    return verified


def member_online_merge(old, scope, api):
    """Read the existing owner's Verify grants without guessing at identities."""
    from native_contract import verify_merge_grant
    saved = old.get("verify_git_authorization")
    if not isinstance(saved, dict) or saved.get("scope") != scope:
        return None
    agents = _member_online_role_agents(old, scope, api, "verify", "--verify-merge")
    if not agents:
        return None
    values = []
    for agent in agents:
        try:
            values.append("allow" if verify_merge_grant((agent.get("instructions") or "").splitlines()) else "deny")
        except ValueError:
            raise ValueError("原 Verify 节点合并授权无效，请核实后明确指定 --verify-merge") from None
    if len(set(values)) != 1:
        raise ValueError("本套 Verify 节点的合并授权不一致，请明确指定 --verify-merge")
    return values[0]


def member_online_ci_branch(old, scope, api):
    """Read the existing owner's Verify branch-CI repair grant without guessing at identities."""
    from native_contract import branch_ci_grant
    saved = old.get("verify_git_authorization")
    if not isinstance(saved, dict) or saved.get("scope") != scope:
        return None
    agents = _member_online_role_agents(old, scope, api, "verify", "--verify-ci-branch")
    if not agents:
        return None
    values = []
    for agent in agents:
        try:
            values.append(branch_ci_grant((agent.get("instructions") or "").splitlines()))
        except ValueError:
            raise ValueError("原 Verify 节点 CI 修复授权无效，请核实后明确指定 --verify-ci-branch") from None
    if len(set(values)) != 1:
        raise ValueError("本套 Verify 节点的 CI 修复授权不一致，请明确指定 --verify-ci-branch")
    return values[0]


def member_online_optimization(old, scope, api, actions):
    """Inherit only unspecified optimization grants from this member's existing Verify nodes."""
    from native_contract import optimization_grant
    saved = old.get("verify_git_authorization")
    if not actions or not isinstance(saved, dict) or saved.get("scope") != scope:
        return None
    hint = "、".join("--verify-optimization-" + key for key in actions)
    agents = _member_online_role_agents(old, scope, api, "verify", hint)
    if not agents:
        return None
    grants = []
    for agent in agents:
        if agent.get("archived_at") or agent.get("workspace_id", scope["workspace"]) != scope["workspace"]:
            raise ValueError("无法核实原 Verify 节点的优化单授权，请核对节点归属和状态")
        try:
            # Use the dispatcher's parser, including its default deny for missing markers.
            grants.append(optimization_grant((agent.get("instructions") or "").splitlines()))
        except ValueError:
            raise ValueError("原 Verify 节点的优化单授权无效，请明确指定优化单的三项授权") from None
    result = {}
    for key in actions:
        values = {grant[key] for grant in grants}
        if len(values) != 1:
            raise ValueError(f"本套 Verify 节点的优化单授权不一致，请明确指定 --verify-optimization-{key}")
        result[key] = grants[0][key]
    return result


def member_online_concurrency(old, scope, roles, requested, api, *, remote_ids=None):
    """Read verified online concurrency for reused member roles not overridden on CLI."""
    if (not isinstance(old, dict) or old.get("_recovered")
            or any(old.get(k) != scope[k] for k in scope)):
        return {}
    synced = {}
    for role in PARALLEL_ROLES:
        if not roles.get(role) or requested.get(role) is not None:
            continue
        nodes = [n for n in old.get("agents", []) if n.get("role", "")[:-3].lower() == role]
        if not nodes:
            continue
        if any(not n.get("agent_id") or (remote_ids is not None and n["agent_id"] not in remote_ids) for n in nodes):
            continue
        flag = f"--{role}-concurrency"
        agents = _member_online_role_agents(old, scope, api, role, flag)
        if not agents:
            continue
        values = []
        for agent in agents:
            if not worker_concurrency_matches(role, agent):
                raise ValueError(f"原 {role} 节点并行上限与指令不匹配，请核实后明确指定 {flag}")
            values.append(agent["max_concurrent_tasks"])
        if len(set(values)) != 1:
            raise ValueError(f"本套 {role} 节点的线上并行上限不一致，请明确指定 {flag}")
        synced[role] = values[0]
    return synced


def select_verify_git(args, old, scope, interactive=False, default_merge=False, default_ci_branch=None):
    """Only an explicit decision by this installation's owner can authorize delivery."""
    saved = old.get("verify_git_authorization")
    if not isinstance(saved, dict) or saved.get("scope") != scope:
        saved = {}
    actions = {"commit": "在本单登记的 mtw/分支名 提交修复",
               "push": "普通推送到同仓库对应的 fix/分支名 并创建或更新 PR",
               "merge": "仅在项目自动模式下，核实 CI 策略后合并本套已验收的 PR"}
    result = {"scope": scope}
    print(f"本套 Verify 的 QA Bug 授权 · {scope['repository']} → {scope['branch']} · "
          "含对应 after-PR 回归分支，直至撤销。禁止强推、直推目标分支和绕过保护。")
    missing = False
    for key, title in actions.items():
        value = getattr(args, "verify_" + key) or saved.get(key)
        if key == "merge" and not value and not old and default_merge:
            value = "allow"
            print("项目自动合并已开启：本套 Verify 默认获合并授权；可用 --verify-merge deny 关闭。")
        if value not in ("allow", "deny"):
            if not interactive:
                print(f"请选择 --verify-{key} allow 或 deny · {title}")
                missing = True
                continue
            value = choose("verify-" + key, title, [
                dict(id="allow", name="授权"), dict(id="deny", name="不授权")
            ], "name", interactive=True)["id"]
        result[key] = value
        print(title, "已授权" if value == "allow" else "未授权")
    if missing:
        raise ChoiceRequired
    if result["commit"] != "allow" or result["push"] != "allow":
        print("Verify 自动交付需要提交和推送两项授权，缺项时将在开工检查转人工。")
    if result["merge"] == "deny":
        print("本套 Verify 不自动合并 PR，提交和推送选择不受影响。")
    grant = getattr(args, "verify_ci_branch", None) or saved.get("ci_branch")
    if not grant:
        if (not old and default_ci_branch in ("auto", "manual")
                and result["commit"] == "allow" and result["push"] == "allow"):
            grant = "auto" if default_ci_branch == "auto" and result["merge"] == "allow" else "manual"
            print(f"项目目标分支 CI 修复默认授权：{grant}；可用 --verify-ci-branch 覆盖。")
        else:
            grant = "deny"
    if grant not in CI_DELIVERY:
        raise ValueError("Invalid CI repair authorization")
    result["ci_branch"] = grant
    previous_optimization = saved.get("optimization", {})
    result["optimization"] = {}
    for key in actions:
        value = getattr(args, "verify_optimization_" + key, None) or previous_optimization.get(key, "deny")
        if value not in ("allow", "deny"):
            raise ValueError("Invalid optimization Git authorization")
        result["optimization"][key] = value
    print("本套 Verify 的优化项（性能、内存与代码质量/重构优化）独立授权", result["optimization"])
    print("本套 Verify 的目标分支 CI 修复授权", scope["repository"], "→", scope["branch"], grant,
          {"deny": "不交付", "manual": "提交、普通推送独立分支和创建 PR，等待人工合并",
           "auto": "提交、普通推送独立分支和创建 PR，按项目策略合并"}[grant])
    return result


def write_json(path, obj):
    if path.resolve() != path or path.is_symlink():
        raise ValueError("拒绝写入重定向配置路径")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            json.dump(obj, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def existing(repo, state_dir=None):
    home = Path(state_dir) if state_dir else repo / ".multica"
    files = {p.name: p for p in home.glob("local-node-*.json")}
    for pending in home.glob("local-node-*.json.new"):
        files[pending.name.removesuffix(".new")] = pending
    result = []
    for name, path in sorted(files.items()):
        if path.is_symlink() or path.resolve() != path:
            raise ValueError("Redirected manifest")
        data = load(path)
        data["member"] = valid(data["member"]).lower()
        if name != f"local-node-{data['member']}.json":
            raise ValueError("Manifest member mismatch")
        for node in [*data["agents"], *data.get("retired_agents", [])]:
            node["engine"] = node["engine"].lower()
        result.append(data)
    return result


def matches_saved(value, selected, rows, field):
    ids = {r["id"] for r in rows if r["id"] == value}
    matches = ids or {
        r["id"]
        for r in rows
        if value.casefold() in (r[field].casefold(), (r.get("slug") or "").casefold())
    }
    return matches == {selected["id"]}


def refresh_roster_agents(config, agents, api):
    """Do not publish another member's preview-time concurrency or instruction markers."""
    candidates = {
        a["id"]: a for a in agents
        if a.get("id") and f"Project `{config['project']}`" in (a.get("instructions") or "")
        and any((a.get("name") or "").removeprefix("mtw:").lower().startswith(role + "-")
                for role in ROLES)
    }
    reads = {aid: (lambda aid=aid: api("agent", "get", aid)) for aid in candidates}
    with multica_api.uncached_reads():
        fresh = parallel_reads(reads) if multica_api.is_real_cli(api) else {aid: read() for aid, read in reads.items()}
    for aid, agent in fresh.items():
        before = candidates[aid]
        if (not isinstance(agent, dict) or agent.get("id") != aid
                or any(agent.get(k) != before.get(k) for k in ("owner_id", "name", "runtime_id"))):
            raise ValueError("团队节点身份在预览后发生变化，请重新预览")
    return [fresh.get(a.get("id"), a) for a in agents]


def roster(config, agents, previous):
    data = {
        key: config[key]
        for key in ("workspace", "project", "tech_lead", "repository", "branch", "workflow_version")
    }
    if config.get("repo_dir"):
        data["repo_dir"] = config["repo_dir"]
    if config.get("installation_mode"):
        data["installation_mode"] = config["installation_mode"]
    for field in ("postfix","node_postfix","set_id","machine","member","managed_task_environment","worktree_root","avatar_palettes"):
        if field in config:
            data[field] = config[field]
    data["excluded_labels"] = previous.get("excluded_labels", ["ai-fix"])
    if config.get("profile"):
        data["profile"] = config["profile"]
    if config.get("qa_surface") == "cli":
        data["qa_surface"] = "cli"
    for role in ROLES:
        candidates = [
            a
            for a in agents
            if a["name"].removeprefix("mtw:").lower().startswith(role + "-")
            and not (a.get("instructions") or "").startswith(INACTIVE)
            and f"Project `{config['project']}`" in (a.get("instructions") or "")
            and f"节点 `{a['name']}`" in a["instructions"]
        ]
        for agent in candidates:
            if not worker_concurrency_matches(role, agent):
                raise ValueError(f"节点 {agent['name']} 的并发配置与指令不匹配，请先更新节点")
            if not matches_scope(config, agent, role):
                raise ValueError(
                    f"节点 {agent['name']} 的仓库、分支或工作流版本不匹配，请先更新节点"
                )
        ids = [agent["id"] for agent in candidates]
        valid_ids = set(ids)
        data[role] = list(
            dict.fromkeys([*(i for i in previous.get(role, []) if i in valid_ids), *ids])
        )
    return data


def projected_agents(remote, config, owner, renames, removed, bindings=None):
    simulated = copy.deepcopy(remote)
    by_name = {a["name"]: a for a in simulated}
    for name in removed:
        if name in by_name:
            prev = by_name[name].get("instructions") or ""
            if not prev.startswith(INACTIVE):
                by_name[name]["instructions"] = INACTIVE + "\n" + prev
    for node in config.get("agents", []):
        name = node["agent_name"]
        original = renames.get(name)
        target = by_name.get(original) if original else by_name.get(name)
        instructions = node.get("preview_instructions") or Path(node["instructions"]).read_text(
            encoding="utf-8"
        )
        if target:
            target["name"] = name
            target["instructions"] = instructions
            target["max_concurrent_tasks"] = node.get("max_concurrent_tasks", 1)
        else:
            simulated.append(
                dict(
                    id="preview:" + name,
                    name=name,
                    owner_id=owner,
                    runtime_id=(bindings or {}).get(name),
                    status="idle",
                    max_concurrent_tasks=node.get("max_concurrent_tasks", 1),
                    instructions=instructions,
                )
            )
    return simulated


def preview_team(config, agents, previous, caller, planned_labels=(), *, force=False, home=None):
    data = roster(config, agents, previous)
    by_id = {a["id"]: a["name"] for a in agents}
    for role in ROLES:
        names = [by_id.get(i, i) for i in data[role]]
        print(f"团队队列 {role}: {', '.join(names) if names else '（缺失）'}")
    missing = [r for r in ROLES if not data[r]]
    if missing:
        print("提示：当前团队仍缺少角色：" + ", ".join(missing) + "，待其他成员注册后重试 --team。")
        return data
    team(data, False, caller=caller, agents=agents, planned_labels=planned_labels, force=force, home=home)
    return data


def configure(args):
    general_options = (getattr(args, "generalbot", False) or getattr(args, "general_workspace", None) is not None
                       or getattr(args, "general_notify", None) is not None)
    concurrency = {role + "_concurrency": getattr(args, role + "_concurrency") for role in PARALLEL_ROLES}
    if args.switch_admin or args.handoff or args.to_admin or args.to_node:
        raise ValueError("管理员归属不可转移，禁止交出、换权或接管现有工作流")
    if any(v is not None for v in concurrency.values()) and args.mode == "cleanup":
        raise ValueError("请在安装或更新执行节点时设置并发数")
    args.engine_switches = parse_switches(args.switch_engine)
    if args.engine_switches and (not args.reuse or args.new_set or args.roles is not None or args.mode == "cleanup"):
        raise ValueError("--switch-engine requires --reuse and cannot be combined with --roles, --new-set or cleanup")
    if args.mode == "cleanup":
        if getattr(args, "project_rsi", None) is not None:
            raise ValueError("清理不支持修改项目 RSI 设置")
        if general_options:
            raise ValueError("清理不支持修改 Generalbot 设置")
        from cleanup import cleanup
        if args.issue_workspace or args.issue_concurrency is not None:
            raise ValueError("清理不支持修改 Issuebot 设置")
        if testbot_options_requested(args):
            raise ValueError("清理不支持修改 Testbot 设置")
        if not args.state_dir:
            raise ValueError("cleanup requires the installation's explicit --state-dir")
        select_set(args,Path(args.repo_dir).resolve(),choose,sys.stdin.isatty() and not args.non_interactive)
        return cleanup(args)
    interactive = sys.stdin.isatty() and not args.non_interactive
    password_interactive = getattr(args, "_password_interactive", interactive)
    args.postfix_selector = lambda old, member, machine, nodes: select_postfix(
        args, old, member, machine, nodes, interactive)
    repo = Path(git(args.repo_dir, "rev-parse", "--show-toplevel")).resolve()
    home = select_set(args,repo,choose,interactive)
    if (home / "admin-switch.json").exists():
        raise ValueError("发现旧管理员移交记录，保留原记录，禁止覆盖或接管")
    if home.resolve() != home:
        raise ValueError("不支持重定向的 .multica 目录")
    team_file = home / "team.json"
    if team_file.is_symlink() or team_file.resolve() != team_file:
        raise ValueError("不支持重定向的 team.json")
    previous = load(team_file) if team_file.exists() else {}
    manifests = existing(repo, home)
    if args.force and not manifests:
        raise ValueError("--force 需要已有的本机节点清单")
    last = manifests[0] if len(manifests) == 1 else (previous or descriptor(home) or native_state(home)) if not manifests else {}
    select_mode(args, last, interactive)
    if not args.team and getattr(args, "project_rsi", None) is not None:
        raise ValueError("仅管理员套件可配置项目 RSI")
    sync_first_set_id(args, home)
    if args.mode == "cleanup":
        if general_options:
            raise ValueError("清理不支持修改 Generalbot 设置")
        from cleanup import cleanup
        if any(v is not None for v in concurrency.values()):
            raise ValueError("请在安装或更新执行节点时设置并发数")
        if args.issue_workspace or args.issue_concurrency is not None:
            raise ValueError("清理不支持修改 Issuebot 设置")
        if testbot_options_requested(args):
            raise ValueError("清理不支持修改 Testbot 设置")
        args.state_dir = str(home)
        return cleanup(args)
    if (home / "cleanup-state.json").exists():
        raise ValueError("Cleanup is in progress; resume with --mode cleanup before installing again")
    with api_session():
        outcome = _configure_in_session(args, repo, home, team_file, previous, manifests, last, interactive, concurrency, general_options)
    if outcome and outcome.get("admin_applied"):
        # RSI signs the final worker pools and needs the first administrator's key.
        # Its own installation lock must be acquired after the wizard releases it.
        ready = True
        member_error = None
        if outcome["first_admin_setup"]:
            password = setup_initial_workflow_password(home, interactive=password_interactive)
            ready = password["status"] in ("configured", "already_set")
        if ready:
            from project_rsi_setup import sync_installation
            sync_installation(home, args.project_rsi, cli, force=args.force)
            # Local nodes and settings are current; enrolled member nodes follow the same release.
            from node_refresh import sync_enrolled_members
            try:
                sync_enrolled_members(home, repo, force=args.force)
            except RuntimeError as error:
                member_error = error
        elif args.project_rsi is not False:
            print("项目 RSI 尚未授权。设密后请重新执行管理员完整更新 --reuse --apply。")
        if ready and outcome.get("quota_recovery"):
            from quota_recovery import start_passes
            current = native_state(home)
            record = current.get("quota_recovery")
            if not record or record["id"] != outcome["quota_recovery"]["id"]:
                raise ValueError("额度恢复验证记录已变化")
            start_passes(home, current, record, cli)
            print("额度恢复：验证通道已启动，等待业务心跳和实际工单交接；Run completed 本身不代表流转恢复。")
        if member_error:
            raise member_error
    if outcome and outcome.get("admin_applied") and interactive:
        from feishu_notify import run_setup_guide, setup_guidance
        feishu_guide = setup_guidance(home)
        if not feishu_guide["configured"]:
            try:
                enter_feishu = input("是否现在进入飞书人工干预群聊提醒配置向导？[y/N] ").strip().lower() == "y"
            except (KeyboardInterrupt, EOFError):
                print()
                enter_feishu = False
            if enter_feishu:
                run_setup_guide(home)


from password_gate import format_cmd as _format_cmd, quote_cmd_arg as _quote_cmd_arg  # noqa: E402,F401


def setup_initial_workflow_password(home, *, interactive=False):
    """Mandatory after the first administrator bootstrap; the password is only typed in a real terminal."""
    from password_gate import ensure_configured, print_required
    native_file = home / "native.json"
    if not native_file.is_file() or native_file.is_symlink() or native_file.resolve() != native_file:
        print("未找到可信的 native.json（缺失或位于重定向路径），无法自动设置共享工作流授权密码。")
        print_required(home, "安装已完成，但尚未设置共享工作流授权密码；设置之前，所有线上设置更新都会被拒绝。")
        return dict(status="missing_native")
    return ensure_configured(home, interactive=interactive)


def _completed_admin(native_doc, set_doc):
    return bool(
        native_doc.get("control_issue")
        and (native_doc.get("embedded") or {}).get("dispatcher_agent")
        and not set_doc.get("provisioning")
    )


def _configure_in_session(args, repo, home, team_file, previous, manifests, last, interactive, concurrency, general_options):
    saved_native_preflight = native_state(home) if home.exists() else {}
    saved_set_preflight = descriptor(home) if home.exists() else {}
    if getattr(args, "audit_modules", None) is not None:
        if not args.team:
            raise ValueError("仅管理员套件可配置 --audit-module")
        if [str(x).strip().lower() for x in args.audit_modules if str(x).strip()] != ["off"]:
            normalize_audit_modules(args.audit_modules)
    effective_qa_surface = normalize_qa_surface(
        getattr(args, "qa_surface", None)
        or last.get("qa_surface")
        or saved_native_preflight.get("qa_surface")
    )
    test_preflight = args.team and plan_testbot_upgrade(args, saved_native_preflight, interactive, repo)
    def _run_tools_check():
        if test_preflight and effective_qa_surface != "cli":
            test_prev_scope = (saved_native_preflight.get("test_git_authorization") or {}).get("scope") or {}
            pw_root_preflight = (
                args.playwright_root if getattr(args, "playwright_root", None) is not None else test_prev_scope.get("playwright_root", "")
            )
            test_engine_preflight = getattr(args, "test_engine", None) or next(
                (n.get("engine") for n in saved_native_preflight.get("agents", []) if n.get("role") in ("Testcasebot", "Testbot")),
                getattr(args, "dispatch_engine", None),
            )
            return ensure_local_tools(
                include_playwright=True,
                repo_dir=str(repo),
                playwright_root=pw_root_preflight,
                test_engine=test_engine_preflight,
            )
        return ensure_local_tools()

    def _build_prefetch_jobs(space_id, project_id):
        from workflow_admin import project_issues
        jobs = {
            "user": lambda: cli("user", "profile", "get"),
            "members": lambda: cli("workspace", "member", "list"),
            "agents": lambda: cli("agent", "list"),
            "runtimes": lambda: cli("runtime", "list"),
        }
        if args.team:
            jobs.update({
                "autopilots": lambda: cli("autopilot", "list"),
                "labels": lambda: cli("label", "list"),
                "views": lambda: cli("view", "list"),
                "workflows": lambda: cli("workflow", "list"),
                "proj_wf": lambda _pid=project_id: cli("project", "workflow", "get", _pid),
                "profiles": lambda: cli("runtime", "profile", "list"),
                "issues": lambda _sid=space_id, _pid=project_id: list(project_issues(
                    dict(workspace=_sid, project=_pid),
                    cli,
                    fields="id,title,project_id,creator_type,creator_id,metadata,labels,assignee_id,status",
                )),
            })
            if saved_native_preflight.get("control_issue"):
                cid = saved_native_preflight["control_issue"]
                jobs["control"] = lambda _cid=cid: cli("issue", "get", _cid)
        if args.reuse:
            if args.team:
                wb_path = home / "watchdog-binding.json"
                if wb_path.is_file() and not wb_path.is_symlink():
                    try:
                        wb = load(wb_path)
                        if wb.get("autopilot"):
                            jobs[f"ap:{wb['autopilot']}"] = lambda _id=wb["autopilot"]: cli("autopilot", "get", _id)
                    except (OSError, ValueError):
                        pass
                for k, v in saved_native_preflight.items():
                    if ((k == "autopilot_id" or k.endswith("_autopilot_id"))
                            and isinstance(v, str) and v
                            and k not in ("retired_ci_autopilot_id", "retired_scan_autopilot_id",
                                          "retired_test_autopilot_id", "retired_qa_handoff_autopilot_id")):
                        jobs[f"ap:{v}"] = lambda _id=v: cli("autopilot", "get", _id)
        prefetch_branch = args.branch or (last.get("branch") if args.reuse else None)
        if args.apply and not interactive and prefetch_branch:
            def _fetch_and_catalog(_b=prefetch_branch, _sid=space_id, _pid=project_id):
                fetch_branch(repo, _b)
                if args.team:
                    from feature_catalog import catalog_summary
                    try:
                        catalog_summary(
                            dict(repo_dir=str(repo), repository=repository_id(repo), branch=_b,
                                 workspace=_sid, project=_pid),
                            allow_local_ref=True,
                        )
                    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
                        pass
            jobs["git_fetch"] = _fetch_and_catalog
        return jobs

    if not args.team:
        previous = {}
    profile.set(args.profile or last.get("profile") or None)
    if args.reuse and last:
        args.workspace = args.workspace or last["workspace"]
        if args.workspace == last["workspace"]:
            args.project = args.project or last["project"]
        if last.get("installation_mode") == "dispatcher":
            for field in ("branch", "tech_lead", "member", "machine"):
                if not getattr(args, field) and last.get(field):
                    setattr(args, field, last[field])

    import uuid as _uuid
    def _is_uuid(val):
        try:
            _uuid.UUID(str(val))
            return True
        except (ValueError, TypeError, AttributeError):
            return False

    fast_wave = (
        args.reuse
        and multica_api.is_real_cli(cli)
        and _is_uuid(args.workspace)
        and _is_uuid(args.project)
        and args.workspace == last.get("workspace")
        and args.project == last.get("project")
    )
    if fast_wave:
        workspace_id.set(args.workspace)
        wave1_jobs = {
            "tools": _run_tools_check,
            "spaces": lambda: login(interactive=interactive, allow_cloud_setup=args.setup_cloud),
            "projects": lambda: cli("project", "list"),
            **_build_prefetch_jobs(args.workspace, args.project),
        }
        try:
            people = parallel_reads(wave1_jobs)
        except (RuntimeError, ValueError) as exc:
            err_lower = str(exc).lower()
            if any(marker in err_lower for marker in (
                "not found", "forbidden", "access denied", "permission denied", "not a member",
            )):
                active_prof = profile.get() or "默认"
                ws_tok = workspace_id.set(None)
                try:
                    live_spaces = cli("workspace", "list")
                except (RuntimeError, ValueError, OSError):
                    live_spaces = None
                finally:
                    workspace_id.reset(ws_tok)
                if isinstance(live_spaces, list) and not any(
                    isinstance(s, dict) and s.get("id") == args.workspace for s in live_spaces
                ):
                    raise ValueError(
                        f"当前 profile（{active_prof}）下找不到已缓存的 Workspace {args.workspace}；"
                        "可能默认 multica 配置已切换到其他服务器。请先运行 `multica config show` 核对，或显式传入 `--profile <名称>` 后重试。"
                    ) from exc
            raise
        tools_report = people["tools"]
        spaces = people["spaces"]
        space = choose(
            "workspace", "Workspace", spaces, "name", args.workspace, last.get("workspace"), interactive
        )
        workspace_id.set(space["id"])
        projects = [
            p
            for p in people["projects"]
            if p["workspace_id"] == space["id"] and not p.get("archived_at")
        ]
        project = choose(
            "project",
            "项目",
            projects,
            "title",
            args.project,
            last.get("project") if last.get("workspace") == space["id"] else None,
            interactive,
        )
    else:
        tools_pool = None
        tools_future = None
        if args.reuse and multica_api.is_real_cli(cli):
            tools_pool = ThreadPoolExecutor(max_workers=1)
            tools_future = tools_pool.submit(_run_tools_check)
            try:
                spaces = login(interactive=interactive, allow_cloud_setup=args.setup_cloud)
                tools_report = tools_future.result()
            finally:
                tools_pool.shutdown(wait=True)
        else:
            tools_report = _run_tools_check()
            spaces = login(interactive=interactive, allow_cloud_setup=args.setup_cloud)
        space = choose(
            "workspace", "Workspace", spaces, "name", args.workspace, last.get("workspace"), interactive
        )
        workspace_id.set(space["id"])
        projects = [
            p
            for p in cli("project", "list")
            if p["workspace_id"] == space["id"] and not p.get("archived_at")
        ]
        project = choose(
            "project",
            "项目",
            projects,
            "title",
            args.project,
            last.get("project") if last.get("workspace") == space["id"] else None,
            interactive,
        )
        if multica_api.is_real_cli(cli):
            people = parallel_reads(_build_prefetch_jobs(space["id"], project["id"]))
        else:
            people = parallel_reads({
                "user": lambda: cli("user", "profile", "get"),
                "members": lambda: cli("workspace", "member", "list"),
            })
    for tool in (tools_report or {}).get("tools", []):
        if tool.get("note"):
            print("提示：", tool["note"])
    user = people["user"]
    defaults=getattr(args,"set_defaults",{})
    if args.new_set and not args.member and defaults.get("owner")==user["id"]:
        args.member=defaults.get("member")
    members = [dict(m, id=m["user_id"]) for m in people["members"]]
    if not any(m["id"] == user["id"] for m in members):
        raise ValueError("无法确认当前账号的 Workspace 成员身份")
    if previous and (previous["workspace"] != space["id"] or previous["project"] != project["id"]):
        raise ValueError("本机调度配置属于另一个项目，停止覆盖。")
    project_scope = dict(workspace=space["id"], project=project["id"], owner=user["id"],
                         repo_dir=str(repo), repository=repository_id(repo))
    if args.reuse and last.get("installation_mode") == "dispatcher":
        legacy_native = native_state(home)
        if legacy_native and any(legacy_native.get(k) != v for k, v in project_scope.items()):
            raise ValueError("Native configuration belongs to another installation")
        for field in ("branch", "tech_lead", "member", "machine"):
            if not getattr(args, field) and legacy_native.get(field):
                setattr(args, field, legacy_native[field])
    for cached in (descriptor(home), previous, saved_native_preflight):
        if cached.get("owner") and cached["owner"] != user["id"]:
            raise ValueError("本机缓存属于其他账号，请使用独立套件，禁止覆盖管理员")
    if not args.team and saved_native_preflight.get("control_issue"):
        raise ValueError("不能将管理员套件改为普通成员，请使用独立套件")
    if select_project_mode(args, home, project_scope):
        sync_first_set_id(args, home)
        previous = {}
        manifests = existing(repo, home)
    if args.team:
        check_project(cli, dict(project_scope, installation_mode="admin"), saved_native_preflight, user["id"])
        from project_rsi_setup import preview_installation
        preview_installation(home, saved_native_preflight, args.project_rsi, cli, force=args.force)
    elif args.project_rsi is not None:
        raise ValueError("仅管理员套件可配置项目 RSI")
    if not args.team and (args.merge_policy or args.ci_mode or args.ci_checks):
        raise ValueError("--merge-policy、--ci-mode 和 --ci-check 仅可由本项目的管理员套件设置")
    if not args.team and getattr(args, "model_trial", None):
        raise ValueError("--model-trial 仅可由管理员套件设置")
    if not args.team and (args.issue_workspace or args.issue_concurrency is not None):
        raise ValueError("仅管理员套件可修改 Issuebot 的调用范围和并发")
    if not args.team and general_options:
        raise ValueError("仅管理员套件可配置 Generalbot")
    if not args.team and testbot_options_requested(args):
        raise ValueError("仅管理员套件可配置 Testbot（单元测试 / 集成测试 / Playwright E2E）")
    for saved_manifest in manifests:
        if matches_saved(saved_manifest["workspace"], space, spaces, "name") and matches_saved(
            saved_manifest["project"], project, projects, "title"
        ):
            saved_manifest.update(workspace=space["id"], project=project["id"])
    # Fail early on an unsettled merge. Provisioning still rechecks CONTROL before writes.
    reads = {"agents": lambda: cli("agent", "list")}
    if args.team and saved_native_preflight.get("control_issue"):
        reads["control"] = lambda: cli("issue", "get", saved_native_preflight["control_issue"])
    inventory = parallel_reads(reads)
    if not args.force and MERGE_SLOT_KEY in (inventory.get("control", {}).get("metadata") or {}):
        raise ValueError("项目仍有自动合并票据，请先核对合并请求和真实 Run，保留合并记录")
    remote = inventory["agents"]
    saved_binding = None
    if args.start_daemon:
        saved_native = native_state(home)
        if saved_native and any(saved_native.get(k) != v for k, v in project_scope.items()):
            raise ValueError("Saved Runtime auth binding belongs to another installation")
        codex_bindings = {saved_native.get("bindings", {}).get(n["agent_name"])
                          for n in saved_native.get("agents", []) if n.get("engine") == "codex"}
        codex_bindings.discard(None)
        if len(codex_bindings) > 1:
            raise ValueError("Saved Codex Runtime binding is ambiguous")
        if codex_bindings:
            saved_binding = saved_auth_context(home, saved_native.get("auth_context", {}), next(iter(codex_bindings))).get("expected_runtime")
    rows = local_runtimes(user["id"], space["id"], args.start_daemon, args.device, interactive, saved_binding=saved_binding)
    mine = {a["name"]: a["runtime_id"] for a in remote if a["owner_id"] == user["id"]}
    matching = [
        m
        for m in manifests
        if m["workspace"] == space["id"]
        and m["project"] == project["id"]
        and (
            m.get("owner") == user["id"]
            or (
                not m.get("owner")
                and (
                    m["member"] == member_code(user)
                    or (args.member and m["member"] == args.member.lower())
                    or any(n["agent_name"] in mine for n in m["agents"])
                )
            )
        )
    ]
    if args.member:
        matching = [m for m in matching if m["member"] == args.member.lower()]
    old = matching[0] if len(matching) == 1 else {}
    if len(matching) > 1:
        old = choose(
            "member",
            "本机配置",
            [dict(m, id=m["member"]) for m in matching],
            "member",
            interactive=interactive,
        )
    member = valid(args.member or old.get("member") or member_code(user)).lower()
    if args.force and not old:
        raise ValueError("--force 未匹配到当前账号和项目的本机节点清单")
    local_ids = {r["id"] for r in rows}
    if not old and any(m["member"] == member for m in manifests):
        if args.member:
            raise ValueError("该成员代号已被另一配置使用")
        member = member[:36] + "-" + project["id"][:8]
    if not old and any(m["member"] == member for m in manifests):
        raise ValueError("本机已有其他账号的同名配置，请指定 --member")
    lead = next((m for m in members if m["id"] == old.get("tech_lead")), None)
    if not lead and project.get("lead_type") == "member":
        lead = next((m for m in members if m["id"] == project.get("lead_id")), None)
    if args.tech_lead or not lead:
        lead = choose(
            "tech-lead",
            "技术负责人",
            members,
            "name",
            args.tech_lead,
            lead["id"] if lead else None,
            interactive=interactive,
        )
    args.issue_members = None
    if args.team and (args.issue_private or args.allow_issue_member):
        args.issue_members = sorted({
            choose("allow-issue-member", "Issuebot 调用成员", members, "name", target,
                   interactive=interactive)["id"] for target in args.allow_issue_member or []
        })
    allow_dispatchers = old.get("allow_dispatchers")
    if args.private:
        allow_dispatchers = []
    if args.allow_dispatcher:
        resolved = []
        for target in args.allow_dispatcher:
            picked = choose(
                "allow-dispatcher",
                "调度账号",
                members,
                "name",
                target,
                interactive=interactive,
            )
            resolved.append(picked["id"])
        allow_dispatchers = sorted(set(resolved))
    branch = args.branch or old.get("branch") or base_branch(repo)
    machine = args.machine or old.get("machine")
    saved = old.get("bindings", {})
    if old and not saved and (home / "bindings.json").is_file():
        saved = load(home / "bindings.json")
    if old and not saved:
        saved = {n["agent_name"]: mine.get(n["agent_name"]) for n in old["agents"]}
    if not old and not args.new_set:
        hydrate_instructions(
            remote, cli,
            predicate=lambda a: a.get("owner_id") == user["id"] and a.get("runtime_id") in local_ids,
        )
        recovered = []
        machines = set()
        providers = {r["id"]: r["provider"].lower() for r in rows}
        for a in remote:
            text = a.get("instructions") or ""
            if (
                a["owner_id"] != user["id"]
                or a["runtime_id"] not in local_ids
                or text.startswith(INACTIVE)
                or f"Project `{project['id']}`" not in text
                or f"节点 `{a['name']}`" not in text
            ):
                continue
            engine = providers[a["runtime_id"]]
            suffix = "-" + ALIASES.get(engine, engine)
            bare_name = a["name"].removeprefix("mtw:").lower()
            for role in ROLES:
                prefix = f"{role}-{member}-"
                tail = bare_name.removeprefix(prefix)
                if tail == bare_name:
                    continue
                if tail.endswith(suffix):
                    m_slug = tail[: -len(suffix)]
                    if m_slug:
                        machines.add(m_slug)
                elif tail != engine:
                    continue
                role_prefix = "QA" if role == "qa" else role.capitalize()
                recovered.append(
                    dict(agent_name=a["name"], agent_id=a["id"], role=role_prefix + "bot", engine=engine)
                )
                saved[a["name"]] = a["runtime_id"]
        if len(machines) > 1:
            raise ValueError("同一 Runtime 存在多组机器名称，无法安全确定原节点")
        if recovered:
            old = {"agents": recovered,"_recovered":True}
            machine = machine or next(iter(machines), None)
    machine = machine_name(machine)
    selected_manifest = old
    if args.engine_switches:
        native_nodes = native_state(home).get("agents", []) if args.team else []
        validate_switches(args.engine_switches, [*old.get("agents", []), *native_nodes])
        old = switch_workers(old, rows, args.engine_switches)
        saved = old.get("bindings", saved)
    print(
        f"{space['name']} / {project['title']} · {member} · {machine} · {branch} · 负责人 {lead['name']}"
    )
    roles = select_roles(rows, old, saved, args.roles, interactive)
    select_postfix(args, old, member, machine,
                   [(role, engine) for role in ROLES for engine in roles.get(role, {})], interactive)
    if interactive and args.worktree_root is None and not old:
        entered = input(f"worktree 根目录（回车默认 {repo.parent}） > ").strip()
        if entered:
            args.worktree_root = entered
    options = argparse.Namespace(
        repo_dir=repo,
        state_dir=home,
        worktree_root=args.worktree_root,
        mode=args.mode,
        workspace=space["id"],
        project=project["id"],
        member=member,
        machine=machine,
        tech_lead=lead["id"],
        branch=branch,
        postfix=args.postfix,
        node_postfix=args.node_postfix,
        set_id=args.set_id,
        qa_surface=effective_qa_surface,
        **concurrency,
        **{role + "_engines": ",".join(roles.get(role, {})) for role in ROLES},
    )
    options.installation_mode = "admin" if args.team else "member"
    options.previous = old
    from avatar_palettes import assign_palettes
    avatar_assignments = dict(previous.get("avatar_palettes") or {})
    for account, preset in (old.get("avatar_palettes") or {}).items():
        if account in avatar_assignments and avatar_assignments[account] != preset:
            raise ValueError("当前用户的头像色系与共享配置不一致，请先核对 avatar_palettes")
        avatar_assignments[account] = preset
    options.avatar_palettes = assign_palettes((), avatar_assignments)
    member_scope = dict(workspace=space["id"], project=project["id"], owner=user["id"],
                        repository=project_scope["repository"], branch=branch, member=member,
                        set_id=args.set_id, profile=profile.get())
    online_merge = None
    online_ci_branch = None
    online_optimization = None
    online_concurrency = {}
    remote_ids = {a.get("id") for a in remote if a.get("id")}
    if (not args.team and old and not args.engine_switches
            and not descriptor(home).get("provisioning") and not any(home.glob("*.new"))):
        online_concurrency = member_online_concurrency(
            selected_manifest, member_scope, roles, concurrency, cli, remote_ids=remote_ids)
        if online_concurrency:
            from native_contract import DEFAULT_CONCURRENCY, DEV_FOLLOWERS
            prev_copy = copy.deepcopy(old)
            saved_wc = dict(prev_copy.get("worker_concurrency") or {})
            changed_wc = {}
            for role in PARALLEL_ROLES:
                if role not in online_concurrency or role in DEV_FOLLOWERS:
                    continue
                if saved_wc.get(role, DEFAULT_CONCURRENCY) != online_concurrency[role]:
                    changed_wc[role] = online_concurrency[role]
                saved_wc[role] = online_concurrency[role]
            effective_dev = (concurrency["dev"] if concurrency.get("dev") is not None
                             else saved_wc.get("dev", DEFAULT_CONCURRENCY))
            for role in DEV_FOLLOWERS:
                if role not in online_concurrency:
                    continue
                prior_choice = saved_wc.get(role, "dev")
                if prior_choice == "dev" and online_concurrency[role] == effective_dev:
                    saved_wc[role] = "dev"
                else:
                    prior_resolved = effective_dev if prior_choice == "dev" else prior_choice
                    if prior_resolved != online_concurrency[role]:
                        changed_wc[role] = online_concurrency[role]
                    saved_wc[role] = online_concurrency[role]
            prev_copy["worker_concurrency"] = saved_wc
            options.previous = prev_copy
            if changed_wc:
                print("同步原节点的线上并行上限：", json.dumps(changed_wc, ensure_ascii=False))
    if roles.get("verify"):
        verify_scope = member_scope
        default_merge = False
        default_ci_branch = None
        if not args.team and not old and (not args.verify_merge or not args.verify_ci_branch):
            try:
                control_policy = member_control_merge_policy(verify_scope, remote, cli)
                default_merge = control_policy == "auto"
                default_ci_branch = control_policy
            except (RuntimeError, ValueError, KeyError, TypeError):
                print("无法核实项目合并策略，请明确选择 Verify 合并与 CI 修复授权。")
        grant_source = old
        if not args.team and old and not args.verify_merge:
            online_merge = member_online_merge(old, verify_scope, cli)
            if online_merge is not None:
                grant_source = copy.deepcopy(grant_source)
                grant_source["verify_git_authorization"]["merge"] = online_merge
                print("同步原 Verify 节点的线上合并授权：", online_merge)
        if not args.team and old and not args.verify_ci_branch:
            online_ci_branch = member_online_ci_branch(old, verify_scope, cli)
            if online_ci_branch is not None:
                grant_source = copy.deepcopy(grant_source)
                grant_source["verify_git_authorization"]["ci_branch"] = online_ci_branch
                print("同步原 Verify 节点的线上 CI 修复授权：", online_ci_branch)
        if not args.team and old:
            inherited = tuple(key for key in ("commit", "push", "merge")
                              if getattr(args, "verify_optimization_" + key, None) is None)
            online_optimization = member_online_optimization(old, verify_scope, cli, inherited)
            if online_optimization is not None:
                grant_source = copy.deepcopy(grant_source)
                grant_source["verify_git_authorization"]["optimization"] = online_optimization
                print("同步原 Verify 节点的线上优化单授权", online_optimization)
        options.verify_git_authorization = select_verify_git(
            args, grant_source, verify_scope, interactive,
            default_merge=default_merge, default_ci_branch=default_ci_branch)
    elif args.verify_commit or args.verify_push or args.verify_merge or args.verify_ci_branch or any(getattr(args, "verify_optimization_" + k, None) for k in ("commit", "push", "merge")):
        raise ValueError("Git 授权只适用于本套已选择的 Verify 节点")
    options.managed_task_environment = selected_defaults(old)
    if options.managed_task_environment:
        print("Codex task environment defaults", json.dumps(options.managed_task_environment))
    options.other_directories = {
        Path(n["working_directory"])
        for m in manifests
        if m is not selected_manifest
        for n in [*m["agents"], *m.get("retired_agents", [])]
        if n.get("working_directory")
    }
    config = install(options, preview=True)
    if config.get("worktree_root"):
        print("工作树根目录", config["worktree_root"])
    for node in config["agents"]:
        role = node["role"][:-3].lower()
        following = config["worker_concurrency"].get(role) == "dev"
        print("并行上限", node["agent_name"], node["max_concurrent_tasks"], "（跟随 Dev）" if following else "")
    # Explicit ACLs (including a saved --private) and recovered nodes take
    # precedence. A pending automatic grant must still match on retry.
    automatic = old.get("automatic_dispatcher") if not (args.private or args.allow_dispatcher) else None
    if args.team and automatic is not None:
        print("切换为管理员，撤销原成员模式的自动派单授权。")
        automatic = None
        allow_dispatchers = []
    auto_grant = automatic is not None or (not old and allow_dispatchers is None)
    if auto_grant and not args.team:
        identity = discover_dispatcher(config, members, remote, cli)
        if automatic and identity != automatic:
            raise ValueError("派单身份与已保存的授权不一致，请核实后使用 --allow-dispatcher 或 --private")
        automatic = identity
        if automatic:
            account = automatic["account"]
            allow_dispatchers = [] if account == user["id"] else [account]
            print("自动识别项目 Dispatch", automatic["agent_id"], "调度账号", account)
        else:
            allow_dispatchers = []
            print("未发现可确认的原生派单入口，新节点仅本人可调用。")
    codex_ids = {engines["codex"] for engines in roles.values() if "codex" in engines}
    from codex_accounts import preflight as account_preflight
    account_preflight(home, dict(config, owner=user["id"]), rows, codex_ids, cli)
    pins = [pin for r in rows if r["id"] in codex_ids and (pin := device_binding(r))]
    if args.team:
        # Report shared worker and administrator runtimes together after selection.
        args.worker_codex_ids = codex_ids
        args.reported_codex_ids = set()
    else:
        report_codex_accounts(home, rows, codex_ids, cli)
    extra_model_targets = (
        tuple(
            f"{role}{suffix}"
            for role in ("dispatch", "explore", "issue", "scan", "feature", "test", "testcase", "general")
            for suffix in ("", ".codex", ".claude", ".antigravity", ".agy")
        )
        if args.team else ()
    )
    options.model_settings = select_settings(config["agents"], old,
                                             getattr(args, "models", None),
                                             getattr(args, "efforts", None),
                                             codex_home=pins[0]["codex_home"] if pins else None,
                                             extra_targets=extra_model_targets,
                                             model_tier=getattr(args, "model_tier", None))
    if profile.get():
        config["profile"] = profile.get()
    bindings = {
        n["agent_name"]: roles[n["role"][:-3].lower()][n["engine"]] for n in config["agents"]
    }
    prior = {(n["role"].lower(), n["engine"]): n["agent_name"] for n in old.get("agents", [])}
    for retired in old.get("retired_agents", []):
        role = retired["role"].lower()
        if retired["engine"] in roles.get(role[:-3], {}):
            prior.setdefault((role, retired["engine"]), retired["agent_name"])
    # Resume an interrupted batch rename without creating a second agent.
    for key, name in prior.items():
        pending = old.get("pending_renames", {}).get(name)
        if pending in mine:
            prior[key] = pending
    renames = {}
    for node in config["agents"]:
        name = node["agent_name"]
        original = prior.get((node["role"].lower(), node["engine"]))
        if original and original != name:
            renames[name] = original
    removed = (
        (set(prior.values()) | set(old.get("pending_retire", [])))
        - bindings.keys()
        - set(renames.values())
    )
    if args.private:
        # Older installations retired nodes without revoking their invocation grants.
        providers = {r["id"]: r["provider"].lower() for r in rows}
        hydrate_instructions(
            remote, cli,
            predicate=lambda a: (
                a.get("owner_id") == user["id"]
                and a.get("name") not in bindings
                and a.get("name") not in renames.values()
            ),
        )
        for agent in remote:
            name = agent["name"]
            text = agent.get("instructions") or ""
            provider = providers.get(agent["runtime_id"])
            if (
                provider
                and agent["owner_id"] == user["id"]
                and name not in bindings
                and name not in renames.values()
                and text.startswith(INACTIVE)
                and f"Project `{project['id']}`" in text
                and f"节点 `{name}`" in text
                and any(n["agent_name"]==name and n.get("agent_id")==agent["id"] for n in old.get("retired_agents",[]))
                and permissions_need_update(agent, [])
            ):
                removed.add(name)
    registration = dict(
        owner=user["id"],
        force=args.force,
        previous=selected_manifest,
        renames=renames,
        local_ids=local_ids,
        allow_members=allow_dispatchers,
    )
    skip_preview = bool(args.apply and not interactive and args.reuse and multica_api.is_real_cli(cli))
    renaming = {}
    if allow_dispatchers is not None:
        print(
            "调度权限",
            [m["name"] for m in members if m["id"] in allow_dispatchers and m["id"] != user["id"]]
            or "仅本人",
        )
    if removed:
        print("以下节点将停止接单，保留远程记录：", sorted(removed))
        if not skip_preview:
            retire(removed, config, user["id"], False, local_ids=local_ids, force=args.force)
    if not skip_preview:
        register(config, bindings, False, **registration)
    if args.team:
        print("将同步团队队列、Workflow、标签、Dispatch、Issuebot、Scanbot、QA/Dev 派单、CI 失败修复和功能扫描自动化。")
        hydrate_instructions(
            remote, cli,
            predicate=lambda a: (
                a.get("owner_id") == user["id"]
                or any((a.get("name") or "").removeprefix("mtw:").lower().startswith(r + "-") for r in ROLES)
            ),
        )
        simulated = projected_agents(remote, config, user["id"], renames, removed, bindings)
        renaming = migrate_labels(home, dict(config, owner=user["id"]), cli)
        planned_labels = {new for _, new in renaming.values()}
        if skip_preview:
            if all(roster(config, simulated, previous)[r] for r in ROLES):
                select_admin_options(args, config, user["id"], native_state(home), interactive)
        else:
            from resource_prefix import migrate_resources
            migrate_resources(home, dict(config, owner=user["id"]), False)
            planned = preview_team(config, simulated, previous, user["id"], planned_labels, force=args.force, home=home)
            from issue_views import ensure_issue_views
            ensure_issue_views(home, dict(planned, owner=user["id"]), False, force=args.force)
            if all(planned[r] for r in ROLES):
                select_admin_options(args, config, user["id"], native_state(home), interactive)
                preview_native = provision_native(planned, home, user, member=member, rows=rows, args=args, agents=simulated, apply=False)
                if args.force:
                    from force_reconcile import prune_extra_agents, runner_keep_agent_ids
                    keep = {a["id"] for a in simulated if any(a["id"] in planned[r] for r in ROLES)}
                    keep |= {n["agent_id"] for n in config.get("agents", []) if n.get("agent_id")}
                    keep |= {
                        preview_native.get(k)
                        for k in ("dispatch", "explorebot", "issuebot", "featurebot", "scanbot", "testcasebot", "testbot", "generalbot", "watchdog_agent")
                        if preview_native.get(k) and not str(preview_native.get(k)).startswith("PREVIEW_")
                    }
                    if preview_native.get("control_issue"):
                        keep |= runner_keep_agent_ids(
                            home, dict(planned, owner=user["id"], control_issue=preview_native.get("control_issue")),
                        )
                    prune_extra_agents(home, dict(planned, owner=user["id"]), keep, cli, apply=False, agents=remote)
    if not args.apply and (not interactive or input("应用以上变更？[y/N] ").strip().lower() != "y"):
        if args.team and _completed_admin(saved_native_preflight, saved_set_preflight):
            print("提示：应用更新时须验证共享工作流授权密码。优先使用本机保存的密码，无法自动验证时再提示输入。")
        print("仅预览，未修改项目或节点。")
        return
    if args.team and _completed_admin(saved_native_preflight, saved_set_preflight):
        # Online settings of a finished administrator installation change only with the valid password.
        from password_gate import require_update_authorization
        password_interactive = getattr(args, "_password_interactive", interactive)
        require_update_authorization(home, interactive=password_interactive, purpose="wizard-update",
                                     profile=profile.get() or "", expected_actor=user["id"])
    from installation_lock import installation_lock
    from force_update import execution_checkpoint
    with installation_lock(home, "wizard apply"), execution_checkpoint(
            home, dict(config, owner=user["id"]), cli, enabled=args.force):
        # A fresh session must not serve the preview's cached agent details at apply time.
        with multica_api.uncached_reads(), api_session():
            if online_merge is not None and member_online_merge(old, verify_scope, cli) != online_merge:
                raise ValueError("Verify 线上合并授权在预览后发生变化，请重新预览")
            if online_ci_branch is not None and member_online_ci_branch(old, verify_scope, cli) != online_ci_branch:
                raise ValueError("Verify 线上 CI 修复授权在预览后发生变化，请重新预览")
            if online_optimization is not None and member_online_optimization(
                    old, verify_scope, cli, tuple(online_optimization)) != online_optimization:
                raise ValueError("Verify 线上优化单授权在预览后发生变化，请重新预览")
            if online_concurrency and member_online_concurrency(
                    selected_manifest, member_scope, roles, concurrency, cli, remote_ids=remote_ids) != online_concurrency:
                raise ValueError("节点线上并行上限在预览后发生变化，请重新预览")
        stored_host = descriptor(home).get("hostname")
        if stored_host and stored_host != host_name():
            raise ValueError("Cached set belongs to another computer; use --new-set with another --set ID")
        if select_project_mode(args, home, project_scope):
            if args.project_rsi is not None:
                raise ValueError("仅管理员套件可配置项目 RSI")
            options.mode = "member"
            config["installation_mode"] = "member"
            if sync_first_set_id(args, home):
                options.set_id = args.set_id
                config["set_id"] = args.set_id
                if getattr(options, "verify_git_authorization", None):
                    options.verify_git_authorization = copy.deepcopy(options.verify_git_authorization)
                    options.verify_git_authorization["scope"]["set_id"] = args.set_id
                preview_by_pair = {
                    (n["role"].lower(), n["engine"]): n["agent_name"]
                    for n in config.get("agents", [])
                }
                repreview = install(options, preview=True)
                old_names = [n["agent_name"] for n in config.get("agents", [])]
                new_names = [n["agent_name"] for n in repreview["agents"]]
                if not args.apply and (new_names != old_names or getattr(options, "verify_git_authorization", None)):
                    raise ValueError("项目在预览期间已由其他管理员初始化，套件代号或节点名称发生变化，请重新运行并确认预览")
                if getattr(options, "model_settings", None):
                    options.model_settings = {
                        n["agent_name"]: options.model_settings[preview_by_pair[(n["role"].lower(), n["engine"])]]
                        for n in repreview["agents"]
                        if preview_by_pair.get((n["role"].lower(), n["engine"])) in options.model_settings
                    }
        if auto_grant and not args.team:
            current_members = [dict(m, id=m["user_id"]) for m in cli("workspace", "member", "list")]
            if discover_dispatcher(config, current_members, cli("agent", "list"), cli) != automatic:
                raise ValueError("派单身份在预览后发生变化，请重新预览授权")
        if args.team:
            current_native = native_state(home)
            check_project(cli, config, current_native, user["id"])
            if not args.force or current_native.get("autopilot_id"):
                pause_native(home, dict(config, owner=user["id"]), force=args.force)
            if renaming:
                migrate_labels(home, dict(config, owner=user["id"]), cli, expected_plan=renaming)
        initialize_home(home)
        begin_set(home,args,config,user["id"])
        config = install(options, write_manifest=False)
        if set(bindings) != {n["agent_name"] for n in config["agents"]}:
            bindings = {
                n["agent_name"]: roles[n["role"][:-3].lower()][n["engine"]] for n in config["agents"]
            }
            renames = {}
            for node in config["agents"]:
                name = node["agent_name"]
                original = prior.get((node["role"].lower(), node["engine"]))
                if original and original != name:
                    renames[name] = original
            removed = (
                (set(prior.values()) | set(old.get("pending_retire", [])))
                - bindings.keys()
                - set(renames.values())
            )
            registration = dict(registration, renames=renames)
        config.update(owner=user["id"], bindings=bindings)
        if profile.get():
            config["profile"] = profile.get()
        if allow_dispatchers is not None:
            config["allow_dispatchers"] = allow_dispatchers
        if automatic:
            config["automatic_dispatcher"] = automatic
        manifest = home / f"local-node-{member}.json"
        if renames:
            config["pending_renames"] = renames
        # Retain the active manifest until the remote changes have succeeded.
        pending_file = manifest.with_suffix(".json.new")
        config["pending_retire"] = sorted(removed)
        write_json(pending_file, config)

        def checkpoint(node, agent_id):
            # If the next registration fails, retries must still pin this ID.
            if node.get("agent_id") != agent_id:
                node["agent_id"] = agent_id
                write_json(pending_file, config)

        previous_limits = {a["id"]: a.get("max_concurrent_tasks") for a in remote if a.get("id")}
        updated_workers = {}
        reg_kwargs = dict(registration, out_agents=updated_workers) if multica_api.is_real_cli(cli) else registration
        register(config, bindings, True, checkpoint=checkpoint, **reg_kwargs)
        retire(removed, config, user["id"], True, local_ids=local_ids, force=args.force)
        config.pop("pending_renames", None)
        config.pop("pending_retire", None)
        write_json(manifest, config)
        pending_file.unlink()
        if args.team:
            merged_agents = None
            if (
                multica_api.is_real_cli(cli)
                and not renames
                and not removed
                and all(n.get("agent_id") for n in config.get("agents", []))
            ):
                merged = [updated_workers.get(a["id"], a) for a in remote]
                seen_ids = {a.get("id") for a in merged if isinstance(a, dict) and a.get("id")}
                for aid, saved in updated_workers.items():
                    if aid not in seen_ids and isinstance(saved, dict):
                        merged.append(saved)
                        seen_ids.add(aid)
                if all(n.get("agent_id") in seen_ids for n in config.get("agents", [])):
                    merged_agents = merged
            agents = merged_agents if merged_agents is not None else cli("agent", "list")
            hydrate_instructions(
                agents, cli,
                predicate=lambda a: (
                    a.get("owner_id") == user["id"]
                    or any((a.get("name") or "").removeprefix("mtw:").lower().startswith(r + "-") for r in ROLES)
                ),
            )
            agents = refresh_roster_agents(config, agents, cli)
            data = roster(config, agents, previous)
            if not all(data[r] for r in ROLES):
                raise ValueError("节点安装已完成，团队仍缺少角色。待其他成员完成注册后重试 --team。")
            ledger = Ledger(home, dict(data, owner=user["id"]))
            ledger.require_resolved()
            check_project(cli, data, native_state(home), user["id"])
            from resource_prefix import migrate_resources
            migrate_resources(home, dict(data, owner=user["id"]), True)
            team(data, True, caller=user["id"], agents=agents, resource_log=ledger.record, resource_begin=ledger.begin, admin_state=native_state(home), force=args.force, home=home)
            from issue_views import ensure_issue_views
            ensure_issue_views(home, dict(data, owner=user["id"]), True, force=args.force)
            data = provision_native(data, home, user, member=member, rows=rows, args=args, agents=agents, apply=True, trigger_scan=False)
            if args.force:
                from force_reconcile import prune_extra_agents, runner_keep_agent_ids
                live_state = native_state(home)
                keep = {id_ for r in ROLES for id_ in data[r]}
                keep |= {n["agent_id"] for n in live_state.get("agents", []) if n.get("agent_id")}
                keep |= runner_keep_agent_ids(home, live_state)
                saved_admin_ids = {n.get("agent_id") for n in saved_native_preflight.get("agents", []) if n.get("agent_id")}
                current_admin_ids = {n.get("agent_id") for n in live_state.get("agents", []) if n.get("agent_id")}
                reuse_inventory = agents if (multica_api.is_real_cli(cli) and current_admin_ids <= saved_admin_ids) else None
                prune_extra_agents(home, dict(data, owner=user["id"]), keep, cli, apply=True, agents=reuse_inventory)
            ledger.require_resolved()
            write_json(team_file, data)
            print("团队配置已同步", team_file)
        complete_set(home, args.mode, project_rsi=args.project_rsi)
        if args.team and (data.get("scan_bootstrap") or {}).get("action") == "deferred":
            scan_bootstrap = bootstrap_scan_if_needed(native_state(home), cli, apply=True)
            data["scan_bootstrap"] = scan_bootstrap
            write_json(team_file, data)
            print_scan_bootstrap(scan_bootstrap)
        print("本机配置已同步", member)
        if not args.team:
            if any(previous_limits.get(n.get("agent_id"))
                   != n.get("max_concurrent_tasks", 1) for n in config.get("agents", [])
                   if n["role"][:-3].lower() in PARALLEL_ROLES):
                print("执行节点并发已变更：请原安装管理员核对并同步发布调度登记。"
                      "变更完成后须核对登记值、线上值、指令标记和临时限额，并以原工单的实际派发 Run 确认恢复。")
    had_completed_admin = _completed_admin(saved_native_preflight, saved_set_preflight)
    return dict(
        admin_applied=bool(args.team),
        quota_recovery=data.get("quota_recovery") if args.team else None,
        first_admin_setup=bool(args.team and not had_completed_admin),
    )


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--workflow-access"]:
        from workflow_access import entry
        return entry(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Codex 独立账户绑定请使用 codex_accounts.py --help；"
        "共享工作流密码授权请使用 --workflow-access --help"))
    add_concurrency_options(parser)
    parser.add_argument("--repo-dir", default=".")
    parser.add_argument("--state-dir", help="Configuration cache directory, separate from the code repository")
    parser.add_argument("--set", dest="set_id", help="Select a cached bot set by its local ID")
    parser.add_argument("--refresh-nodes", metavar="ROLES", help="配合 --reuse 直接刷新已安装角色（如 qa,test,dispatch 或 all），不等待空闲，不中止在途 Run，保留接单和调度设置")
    parser.add_argument("--force", action="store_true",
                        help="先记录并备份执行状态，再立即更新，不等待 Run 或合并槽空闲；保留在途 Run 和票据。需 --reuse，写入仍需 --apply")
    parser.add_argument("--new-set", action="store_true", help="Create another independent set, preserving all existing sets")
    parser.add_argument("--postfix", help="Choose the suffix before first bot creation; supports {machine}, {engine}, {provider}, {set}; --postfix= explicitly selects no suffix")
    parser.add_argument("--node-postfix", action="append", help="Override one node's postfix: role.provider=SUFFIX (repeatable)")
    parser.add_argument("--mode", choices=("member", "admin", "cleanup"),
                        help="Installation mode; asked on first setup and saved for updates. cleanup UNINSTALLS the managed workflow on this machine; to remove finished issues' worktrees use cleanup_worktrees.py")
    for retired in ("--switch-admin", "--to-admin", "--to-node", "--handoff"):
        parser.add_argument(retired, help=argparse.SUPPRESS)
    parser.add_argument("--dispatch-engine", help="Local runtime provider or UUID for the native coordinator (default: saved or Codex)")
    parser.add_argument("--merge-policy", choices=("auto", "manual"),
                        help="管理员设置团队 PR 合并策略。新安装默认 auto，更新沿用原策略")
    parser.add_argument("--ci-mode", choices=CI_MODES,
                        help="管理员设置 PR 检查模式。默认 configured，更新沿用原选择")
    parser.add_argument("--ci-check", dest="ci_checks", action="append", metavar="NAME",
                        help="configured 模式必须出现的检查名，可重复传入，更新时替换原名单")
    parser.add_argument("--scan-publish", choices=("allow", "split", "deny"),
                        help="Scanbot commit and push: allow (one catalog), split (index and scoped parts with optional feature directories), deny (read only)")
    parser.add_argument("--generalbot", action="store_true", help="管理员增装 Generalbot 和巡检、日报、周报")
    parser.add_argument("--project-rsi", action=argparse.BooleanOptionalAction, default=None,
                        help="管理员完整安装和更新默认启用项目 RSI，--no-project-rsi 停用并记住选择，--project-rsi 重新启用")
    parser.add_argument("--general-workspace", action=argparse.BooleanOptionalAction, help="允许工作区成员调用 Generalbot，默认对工作区开放（传 --no-general-workspace 限制为仅本人）")
    parser.add_argument("--general-notify", action=argparse.BooleanOptionalAction, help="允许 Generalbot 向已配置飞书群推送摘要，默认关闭")
    parser.add_argument("--test-publish", choices=("allow", "deny", "skip"),
                        help="Testbot 和自动化。allow 授权白名单提交和普通推送，deny 只读验证与提 Bug，skip 保持未安装")
    parser.add_argument("--test-engine", help="Testbot 独立运行引擎或本机 Runtime UUID（如 codex、antigravity、claude；省略时沿用 Dispatch Runtime）")
    parser.add_argument("--test-model", help="Testbot 模型（优先沿用同引擎的 Testbot 设置，首次未指定模型与推理强度且引擎相同时沿用 Dispatch）")
    parser.add_argument("--test-effort", help="Testbot 推理强度（如 high、xhigh、none）")
    parser.add_argument("--playwright-root", help="可选：目标仓库中 Playwright 所在的相对子目录（如 frontend；默认仓库根目录）")
    parser.add_argument("--playwright-test-dir", help="可选：Playwright E2E 测试目录相对 playwright-root 的路径（默认 tests/e2e）")
    parser.add_argument("--qa-surface", choices=QA_SURFACES,
                        help="目标项目 QA 与测试探索形态：web（默认，沿用网页与 Playwright 流程）或 cli（无网页部署的命令行/技能库仓库，按 .mtw/verify/ 树外沙盒实测并跳过 Playwright 强制检查）")
    parser.add_argument("--audit-module", dest="audit_modules", action="append", metavar="PATH",
                        help="管理员可选：显式指定 Explorebot refactor/sweep 只读审计的代码模块相对路径（可重复传入；传 off 恢复自动目录发现）")
    parser.add_argument("--issue-concurrency", type=parse_concurrency, metavar="N",
                        help="管理员设置 Issuebot 独立并行上限（1–50，默认 2，更新沿用）")
    intake = parser.add_mutually_exclusive_group()
    intake.add_argument("--issue-workspace", "--allow-issue-workspace", action="store_true",
                        help="仅向当前工作区全体成员开放 Issuebot 的调用权限")
    intake.add_argument("--allow-issue-member", action="append", help="Admin: set Issuebot's member allow-list (repeat for each name or ID)")
    intake.add_argument("--issue-private", action="store_true", help="Admin: restrict Issuebot to its owner")
    parser.add_argument("--dispatch-model", help="Native coordinator model; defaults to the installed model catalog")
    parser.add_argument("--dispatch-effort", help="Native coordinator effort; new Codex Dispatch defaults to low/medium by tier, saved choices are preserved")
    parser.add_argument("--model-tier", choices=("balanced", "fast", "quality"),
                        help="按角色分层配置模型与推理档位（Codex 与 Antigravity 均支持）：balanced（默认：Dev 高、Review/QA/Test/General 中、Verify/Dispatch/Issue/Scan 轻快低档）、fast（极致省时省 Token）、quality（高推理保守档）。配合 --reuse 可一键重配已有节点")
    parser.add_argument("--model-trial", help="管理员套件可选的单角色模型对照实验 JSON 路径，off 关闭")
    parser.add_argument("--worktree-root", help="Absolute directory where bootstrap and per-Issue worktrees are created (default: parent of --repo-dir)")
    parser.add_argument("--switch-engine", help="Explicitly change cached bots in place: 'codex=antigravity dev.claude=RUNTIME_UUID'; requires --reuse, preserves IDs and names")
    parser.add_argument("--work-window", metavar="SPEC", action="append",
                        help="可重复，整组设置循环排班：[DAYS@]HH:MM-HH:MM[=explore|existing-only]；新建窗口省略 =MODE 时默认 explore；已有旧版排班如无窗口模式则继承 CONTROL 缺省模式；默认工作日 09:00-18:00 探索，其余时间仅处理工单；off 关闭，default 恢复缺省；更新省略则沿用")
    parser.add_argument("--work-days", metavar="DAYS",
                        help="循环工作时间窗口的生效星期（默认 mon-fri，可选 weekdays、daily 或逗号列表如 mon,tue,wed,thu,fri）")
    parser.add_argument("--work-timezone", metavar="TZ",
                        help="循环工作时间窗口时区（默认 Asia/Shanghai）")
    parser.add_argument("--resume-native", action="store_true", help="Explicitly resume native/QA rules after a saved provider quota block is resolved")
    for name in (
        "workspace",
        "project",
        "member",
        "branch",
        "tech-lead",
        "roles",
        "models",
        "efforts",
        "device",
        "machine",
        "profile",
    ):
        parser.add_argument("--" + name)
    access = parser.add_mutually_exclusive_group()
    access.add_argument("--private", action="store_true", help="Revoke dispatcher grants")
    access.add_argument(
        "--allow-dispatcher",
        action="append",
        help="Grant invocation permission on local nodes to this dispatcher member (repeatable)",
    )
    parser.add_argument(
        "--reuse",
        action="store_true",
        help="Reuse the selected cached bot set, preserving names, IDs, models and bindings",
    )
    parser.add_argument(
        "--non-interactive", action="store_true", help="Print missing choices and exit 2"
    )
    parser.add_argument("--apply", action="store_true", help="Apply the selected settings")
    parser.add_argument("--verify-commit", choices=("allow", "deny"), help="Authorize Verify commits on this set's Issue branches")
    for action in ("commit", "push", "merge"):
        parser.add_argument("--verify-optimization-" + action, choices=("allow", "deny"),
                            help="优化单独立 Git 授权。首次安装默认 deny，成员更新未指定的项沿用已核实的线上设置")
    parser.add_argument("--verify-ci-branch", choices=CI_DELIVERY,
                        help="目标分支 push 失败的独立交付授权。deny 禁止，manual 提交推送并提 PR，auto 还允许按策略合并")
    parser.add_argument("--verify-merge", choices=("allow", "deny"),
                        help="单独授权或禁止本套 Verify 在项目 auto 模式下合并已验收且满足 CI 策略的 PR")
    parser.add_argument("--verify-push", choices=("allow", "deny"), help="Authorize normal pushes to this repo's registered per-Issue fix/ branches and PR delivery")
    parser.add_argument(
        "--setup-cloud",
        action="store_true",
        help="Explicitly run 'multica setup' for Multica Cloud when no server is configured",
    )
    parser.add_argument(
        "--start-daemon", action="store_true", help="Start local daemon if no runtime is online"
    )
    parser.add_argument(
        "--team", action="store_true", help="Also initialize the central team configuration"
    )
    try:
        args = parser.parse_args(argv)
        explicit_non_interactive = args.non_interactive
        args._password_interactive = sys.stdin.isatty() and not explicit_non_interactive
        if args.force:
            if not args.reuse or not args.state_dir or args.new_set or args.mode == "cleanup":
                parser.error("--force requires --reuse --state-dir and cannot create or clean up a set")
            args.non_interactive = True
            print("Force：先持久化执行快照，再立即同步受管节点设置；不等待 Run 或合并槽空闲，不中止或重派在途任务。")
        if args.refresh_nodes is not None:
            from node_refresh import refresh, validate_requested_roles
            allowed = {"refresh_nodes", "repo_dir", "state_dir", "set_id", "reuse", "non_interactive", "apply", "force", "_password_interactive"}
            defaults = vars(parser.parse_args([]))
            if not args.reuse or not args.state_dir or any(
                    v != defaults[k] for k, v in vars(args).items() if k not in allowed):
                parser.error("--refresh-nodes requires --reuse --state-dir and cannot change configuration")
            validate_requested_roles(args.refresh_nodes)
            repo = Path(git(args.repo_dir, "rev-parse", "--show-toplevel")).resolve()
            home = select_set(args, repo, choose, False)
            if args.apply and (home / "native.json").is_file():
                from password_gate import require_update_authorization
                require_update_authorization(home, interactive=args._password_interactive, purpose="refresh-nodes")
            refresh(home, repo, args.set_id, args.refresh_nodes, apply=args.apply, force=args.force)
            return
        configure(args)
    except ChoiceRequired:
        raise SystemExit(2)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
