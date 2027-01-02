"""Run POSIX member acceptance checks. Use finish --apply to delete the session's temporary autopilots."""
import argparse
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shlex
from subprocess import TimeoutExpired
import sys
import uuid

import multica_api as api
import member_sync as members
from installation_lock import installation_lock
from native_autopilots import execution_history
from native_contract import RUN_TERMINAL
from node_refresh import installation
from password_gate import require_update_authorization
from project_rsi_runtime import BINDING, check_grant
from resources import admin_owned, save
import runtime_bundle
from shared_cleanup import idle
from workflow_admin import require_operator

PREFIX = "mtw:member-acceptance:"
MARKER = "MTW_REMOTE_RUNTIME_SMOKE "
PROBE = "scripts/member_acceptance_probe.py"
MODULES = ("metadata_budget", "native_dispatch", "incident_guidance", "project_rsi_worker", "native_verify")
CHECKS = frozenset(("installed_byte_identity", "installed_import_origins", "peak_then_cleanup", "wire_escaping",
                    "actual_dry_handoff", "consumed_recovery", "dependency_integrity", "rsi_context_selection",
                    "supplement_guidance", "no_platform_calls", "synthetic_inputs_unchanged"))


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def safe_path(value):
    path = Path(value).expanduser().absolute()
    require(path.resolve() == path, "Redirected acceptance path")
    return path


def context(home):
    cached = api.load(home / "native.json")
    state, local = installation(home, Path(cached["repo_dir"]), cached["set_id"])
    api.workspace_id.set(state["workspace"])
    api.profile.set(state.get("profile") or None)
    api.check_scope(state)
    require_operator(api.cli, state["owner"])
    binding = api.load(home / BINDING)
    check_grant(state, binding, api.cli)
    return state, local, binding


def snapshot(agent):
    return {**{key: agent.get(key) for key in members.SETTINGS}, "instructions_hash": members.digest(agent["instructions"])}


def fingerprint(value):
    return hashlib.sha256(members.encoded(value)).hexdigest()


def listed_rules():
    page = api.cli("autopilot", "list")
    rows = page.get("autopilots") if isinstance(page, dict) else page
    require(isinstance(rows, list) and len({r["id"] for r in rows}) == len(rows), "Invalid autopilot inventory")
    if isinstance(page, dict):
        require(page.get("total", len(rows)) == len(rows)
                and not any(page.get(k) for k in ("has_more", "next_cursor", "truncated")), "Incomplete autopilot inventory")
    return rows


def execution(node, workspace):
    """Bind the only manual Run to this member, including a fresh check after pausing."""
    runs = execution_history(api.cli, node["rule"])
    if node["phase"] == "create_intent" and not runs:
        return None, None
    require(node["phase"] in ("trigger_intent", "triggered") and len(runs) == 1,
            "Missing or duplicate acceptance execution; never retrigger")
    run = runs[0]
    require(run.get("source") == "manual" and run.get("task_id") and not run.get("trigger_id")
            and not run.get("issue_id"), "Acceptance execution source changed")
    if node.get("task"):
        require(run["id"] == node.get("run_id", run["id"]) and run["task_id"] == node["task"]["id"],
                "Acceptance execution changed")
    matches = []
    for tasks in api.agent_task_pages(api.cli, node["agent"]):
        matches = [t for t in tasks if t["id"] == run["task_id"]]
        if matches:
            break
    require(len(matches) == 1, "Acceptance task missing from member history")
    task = matches[0]
    require(task["agent_id"] == node["agent"] and task["runtime_id"] == node["runtime"]
            and task.get("workspace_id") == workspace and not task.get("issue_id"), "Acceptance task identity changed")
    return run, {k: task.get(k) for k in ("id", "status", "created_at", "completed_at")}


def targets(home, state, local, binding, selected):
    roster = members.roster(state, local)
    enrolled = binding.get("member_sync") or {}
    require(roster.keys() == enrolled.keys() and roster, "Member enrollment changed or missing")
    require(not selected or set(selected) <= roster.keys(), "Only enrolled member IDs may be selected")
    runtimes = {r["id"]: r for r in api.cli("runtime", "list")}
    result = []
    for aid, (role, row) in roster.items():
        if selected and aid not in selected:
            continue
        agent = api.cli("agent", "get", aid)
        peer = enrolled[aid]
        require(all(peer.get(k) == v for k, v in members.identity(state, role, row, agent).items()), "Member identity changed")
        runtime = runtimes[agent["runtime_id"]]
        require(runtime["status"] == "online" and runtime["owner_id"] == peer["owner"]
                and runtime["workspace_id"] == state["workspace"], "Member runtime offline or changed")
        idle(api.cli, agent)
        pin = members.launch(agent["instructions"])
        require(not PureWindowsPath(pin["home"]).drive and PurePosixPath(pin["home"]).is_absolute(),
                "Acceptance currently supports enrolled POSIX members only")
        proof = api.load(home / "member-sync" / (hashlib.sha256(aid.encode()).hexdigest() + ".json"))
        version = pin["version"]
        require(proof["binding"] == peer and proof["release"] == version
                and proof["instructions"] == members.digest(agent["instructions"]), "Member publication receipt drift")
        root = home / "releases" / version
        files = runtime_bundle._release_files(root)
        require(runtime_bundle._version(files) == version, "Local pinned release changed")
        require(all("scripts/" + name + ".py" in files for name in MODULES), "Release does not support this probe")
        name, payload = members.package(state, peer["installation"], proof["commit"], files)
        require(name == pin["skill"] and members._bundle_hash(payload) == proof["bundle_hash"], "Member package receipt changed")
        members.verify_skill(state, peer["owner"], name, api.cli("skill", "get", proof["skill"]), payload)
        require(proof["skill"] in members.attachments(aid), "Member package not attached")
        result.append(dict(agent=aid, role=role, name=agent["name"], runtime=agent["runtime_id"], version=version,
            home=pin["home"], python=pin["python"], skill=pin["skill"], settings=snapshot(agent), source_files=len(files),
            installed_probe_sha256=hashlib.sha256(files[PROBE]).hexdigest() if PROBE in files else None,
            module_sha256={n: hashlib.sha256(files["scripts/" + n + ".py"]).hexdigest() for n in MODULES}))
    return result


def commands(node, probe, challenge):
    skill_path = '"$CODEX_HOME/skills/' + node["skill"]
    read = "cat " + skill_path + '/SKILL.md"'
    prepare = node["python"] + " -I -B " + skill_path + '/prepare.py" ' + shlex.quote(node["home"]) + " " + node["version"]
    body = probe.encode()
    digest = hashlib.sha256(body).hexdigest()
    args = [node["python"], "-I", "-B", "-X", "utf8"]
    if node.get("installed_probe_sha256") == digest:
        # Execute precisely the bytes just verified, never re-open the path after checking it.
        code = ('import hashlib,sys;from pathlib import Path;'
                f'p=Path(sys.argv[1])/"{PROBE}";'
                f'p.resolve()==p and p.is_file() and p.stat().st_size=={len(body)} or sys.exit("Invalid probe path or size");'
                f'src=p.read_bytes();hashlib.sha256(src).hexdigest()=="{digest}" or sys.exit("Probe changed");'
                'exec(compile(src,"<mtw-member-acceptance>","exec"))')
        args += ["-c", code]
    else:
        args += ["-"]
    args += [
            node["home"] + "/releases/" + node["version"], node["agent"], challenge, node["version"]]
    command = shlex.join(args)
    if node.get("installed_probe_sha256") == digest:
        command += " && printf '\\nMTW_ACCEPTANCE_EXIT probe 0\\n'"
    else:
        # Keep legacy-package checks visible; opaque payloads caused redundant metadata reads.
        command += (" <<'MTW_MEMBER_ACCEPTANCE_PROBE' && printf '\\nMTW_ACCEPTANCE_EXIT probe 0\\n'\n"
                    + probe.replace("\r\n", "\n").rstrip() + "\nMTW_MEMBER_ACCEPTANCE_PROBE")
    return dict(read=read, prepare=prepare + " && printf '\\nMTW_ACCEPTANCE_EXIT prepare 0\\n'", probe=command)


def prompt(cmd, version):
    return ("本次仅为管理员已授权的单次运行包验收（run_only，无业务工单）。只执行下列固定命令，每条最多一次，"
            "先 prepare，再 probe；prepare 未返回 MTW_WORKER_READY " + version + " 时立即停止。"
            "可先用 read 命令读取受管技能。控制端已核验管理员身份、授权密码、签名登记和当前规则归属；"
            "节点不重复查询 autopilot、Run、工单或其他元数据，命令只执行已核验的同版探针，旧包则附透明全文，无需另取任务描述。"
            "节点和任务身份由控制端通过真实 Run 绑定核验；探针不读取任何环境变量。"
            "不自行修改命令、测试或断言，不重试失败；仅受管 prepare 可写入运行包缓存。"
            "不读 .env、登录文件、TaskEnv 或环境变量全集，不修改业务代码、票据、账号、权限、排班，不启动业务检查。"
            "probe 以真实安装模块和合成数据执行，Mock 只阻止平台 I/O。最终只返回实际 bootstrap 行、退出码及 probe JSON。\n"
            + "\n".join(key + ":\n```sh\n" + cmd[key] + "\n```" for key in ("read", "prepare", "probe")))


def shell_body(command):
    """Decode a bounded POSIX shell wrapper, never execute or loosely unescape it."""
    require(isinstance(command, str), "Invalid command evidence")
    for _ in range(4):
        head = command.lstrip().split(maxsplit=1)
        if not head or head[0] not in ("sh", "bash", "zsh", "/bin/sh", "/bin/bash", "/bin/zsh"):
            return command.strip()
        args = shlex.split(command)
        if len(args) == 3 and args[1] in ("-c", "-lc"):
            command = args[2]
        else:
            return command.strip()
    raise ValueError("Excessive shell wrappers")


def argv(command):
    return shlex.split(shell_body(command))


def same_command(actual, expected):
    if "\n" not in expected:
        return argv(actual) == argv(expected)
    # Preserve the complete probe source and quoted heredoc delimiter, while
    # accepting equivalent quoting of the interpreter/path in the header.
    body = shell_body(actual).replace("\r\n", "\n")
    if "\n" not in body:
        return False
    header, source = body.split("\n", 1)
    expected_header, expected_source = expected.split("\n", 1)
    return bool(re.search(r"<<(['\"])MTW_MEMBER_ACCEPTANCE_PROBE\1", header)
                and argv(header) == argv(expected_header) and source == expected_source)


def verify_messages(node, messages, task):
    require(messages, "Acceptance evidence incomplete")
    require(all(m.get("task_id") == task and not m.get("truncated") and not m.get("output_truncated") for m in messages),
            "Wrong task or truncated execution evidence")
    require(all(type(m.get("seq")) is int and m["seq"] > 0 for m in messages)
            and [m["seq"] for m in messages] == sorted({m["seq"] for m in messages}), "Duplicate or unordered evidence")
    for message in messages:
        require(message.get("type") in {"tool_use", "tool_result", "text", "assistant", "assistant_message", "message",
                "reasoning", "thinking", "heartbeat", "status", "turn_started"}
                and not message.get("tool_calls") and not message.get("tool_call_id"), "Hidden or unknown tool evidence")
        content = message.get("content")
        require(content is None or isinstance(content, str) or (isinstance(content, list) and all(
            isinstance(b, dict) and b.get("type") in {"text", "thinking", "reasoning"} and not b.get("tool_calls") for b in content)),
            "Structured content may hide tool execution")
    calls = {}
    counts = {key: 0 for key in node["commands"]}
    expected = node["commands"]
    for message in messages:
        if message["type"] != "tool_use":
            continue
        require(message.get("tool") == "exec_command", "Unexpected acceptance tool")
        data = message.get("input") or {}
        actual = data.get("command", data.get("cmd", ""))
        matches = [key for key, command in expected.items() if same_command(actual, command)]
        require(len(matches) == 1, "Executed command changed or extra command observed")
        key = matches[0]
        counts[key] += 1
        require(counts[key] <= 1 and message["call_id"] not in calls, "Acceptance command was repeated")
        calls[message["call_id"]] = (key, message["seq"])
    ready, receipts, results = [], [], set()
    for message in messages:
        if message["type"] != "tool_result":
            continue
        require(message.get("call_id") in calls, "Unpaired tool output")
        require(message["call_id"] not in results, "Duplicate tool output")
        results.add(message["call_id"])
        require(not message.get("is_error") and not message.get("error") and all(
            type(message[k]) is int and message[k] == 0 for k in ("exit_code", "returncode") if k in message), "Tool command failed")
        kind, seq = calls[message["call_id"]]
        require(message["seq"] > seq and isinstance(message.get("output"), str), "Invalid tool output")
        output = message["output"]
        if kind in ("prepare", "probe"):
            require(len(re.findall(r"(?m)^MTW_ACCEPTANCE_EXIT " + kind + r" 0$", output)) == 1,
                    "Missing successful command exit evidence")
        if kind == "prepare" and re.search(r"(?m)^MTW_WORKER_READY " + node["version"] + r"\s*$", output):
            ready.append(message["seq"])
        if kind != "probe" or MARKER not in output:
            continue
        require(len(ready) == 1 and ready[0] < seq, "Probe ran before verified bootstrap")
        lines = [line[len(MARKER):] for line in output.splitlines() if line.startswith(MARKER)]
        require(len(lines) == 1, "Missing or duplicate probe receipt")
        receipt = json.loads(lines[0])
        require(isinstance(receipt, dict) and receipt.get("schema") == "mtw-remote-runtime-smoke-v1"
                and isinstance(receipt.get("host_fingerprint"), str) and receipt["host_fingerprint"].strip()
                and receipt.get("agent") == node["agent"] and receipt.get("challenge") == node["challenge"]
                and receipt.get("release") == node["version"] and receipt.get("task") in (None, task)
                and receipt.get("release_dir") == node["home"] + "/releases/" + node["version"]
                and receipt.get("source_files") == node["source_files"]
                and receipt.get("module_sha256") == node["module_sha256"], "Probe identity or byte evidence mismatch")
        checks = receipt.get("checks") or {}
        require(isinstance(checks, dict) and checks.keys() == CHECKS and all(value is True for value in checks.values()),
                "Probe checks incomplete or failed")
        receipts.append(receipt)
    require(len(ready) == len(receipts) == counts["prepare"] == counts["probe"] == 1, "Acceptance evidence incomplete")
    require(results == calls.keys(), "Tool execution has no complete result")
    return receipts[0]


class Session:
    def __init__(self, home, directory, state, binding):
        self.home, self.directory, self.state, self.binding = home, directory, state, binding
        self.path = directory / "session.json"
        self.record = api.load(self.path) if self.path.exists() else None
        if self.record:
            require(self.record["scope"] == {k: state[k] for k in ("workspace", "project", "owner")}, "Session scope changed")
            require(self.record.get("binding_hash") == fingerprint(binding), "Session enrollment or authorization changed")

    def save(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        save(self.path, self.record)

    def authorize(self):
        require(api.load(self.home / BINDING) == self.binding, "Member authorization changed")
        check_grant(self.state, self.binding, api.cli)
        require_operator(api.cli, self.state["owner"])

    def rule(self, node):
        require(node["agent"] in self.binding["member_sync"] and re.fullmatch("[0-9a-f]{32}", node["challenge"])
                and node["title"] == PREFIX + node["role"] + ":" + node["challenge"], "Not a member acceptance rule")
        if not node.get("rule"):
            # Read back a lost create response. Never create or trigger again.
            require(node["phase"] == "create_intent", "Missing acceptance rule ID")
            found = [r for r in listed_rules() if r["title"] == node["title"]]
            require(len(found) == 1, "Creation unconfirmed; preserve session and inspect service")
            node["rule"] = found[0]["id"]
        detail = api.cli("autopilot", "get", node["rule"])
        rule = detail["autopilot"]
        require(admin_owned(rule, self.state["owner"]) and rule.get("workspace_id") == self.state["workspace"]
                and rule["id"] == node["rule"] and rule.get("assignee_type") == "agent"
                and rule["project_id"] == self.state["project"] and rule["assignee_id"] == node["agent"]
                and rule["title"] == node["title"] and rule["execution_mode"] == "run_only"
                and rule["description"] == node["prompt"] and detail.get("triggers") == []
                and not detail.get("collaborators") and not rule.get("subscribers"), "Acceptance rule ownership or content changed")
        return rule

    def start(self, nodes, apply):
        require(self.record is None, "Session already exists; use status/finish, never repeat start")
        require(nodes, "No enrolled member nodes selected")
        if not apply:
            return dict(action="start", apply=False, nodes=[{k: n[k] for k in ("agent", "role", "version", "python")} for n in nodes])
        self.authorize()
        require(not any(r["title"].startswith(PREFIX) and r["status"] == "active"
                        and r.get("assignee_id") in {n["agent"] for n in nodes} for r in listed_rules()), "Unclosed member acceptance exists")
        probe = Path(__file__).with_name("member_acceptance_probe.py").read_bytes().decode("utf-8")
        for node in nodes:
            node["challenge"] = uuid.uuid4().hex
            node["commands"] = commands(node, probe, node["challenge"])
            node["prompt"] = prompt(node["commands"], node["version"])
            node["title"] = PREFIX + node["role"] + ":" + node["challenge"]
            node["phase"] = "planned"
        self.record = dict(schema="mtw-member-acceptance-v1", scope={k: self.state[k] for k in ("workspace", "project", "owner")},
                           binding_hash=fingerprint(self.binding), probe_sha256=hashlib.sha256(probe.encode()).hexdigest(), nodes=nodes)
        self.save()
        for node in nodes:
            self.authorize()
            agent = api.cli("agent", "get", node["agent"])
            require(snapshot(agent) == node["settings"], "Member settings changed before launch")
            idle(api.cli, agent)
            node["phase"] = "create_intent"
            self.save()
            response = api.cli("autopilot", "create", "--title", node["title"], "--mode", "run_only",
                "--project", self.state["project"], "--agent", node["agent"], "--description", node["prompt"])
            node["rule"] = response.get("autopilot", response)["id"]
            self.save()
            require(self.rule(node)["status"] == "active", "Acceptance rule is not active")
            self.authorize()
            agent = api.cli("agent", "get", node["agent"])
            require(snapshot(agent) == node["settings"], "Member settings changed before trigger")
            idle(api.cli, agent)
            node["phase"] = "trigger_intent"
            self.save()
            api.cli("autopilot", "trigger", node["rule"])
            node["phase"] = "triggered"
            self.save()
        return self.status()

    def status(self):
        require(self.record is not None, "No acceptance session; preview start first")
        for node in self.record["nodes"]:
            # Do not discard the captured result when the remote rule is already gone.
            if node.get("deleted") or (node.get("delete_pending") and self.confirm_deletion(node)):
                continue
            node["passed"] = False
            node["terminal"] = False
            node["untriggered"] = False
            for key in ("error", "receipt", "command_exit_codes", "transcript_sha256"):
                node.pop(key, None)
            try:
                require(node["phase"] != "planned", "Node was not launched")
                self.rule(node)
                run, task = execution(node, self.state["workspace"])
                node["untriggered"] = run is None
                require(run is not None, "Acceptance was not triggered")
                node.update(run_id=run["id"], run_status=run["status"], task=task)
                node["terminal"] = task["status"] in RUN_TERMINAL and run["status"] in RUN_TERMINAL
                path = self.directory / (node["agent"] + "-messages.json")
                messages = api.load(path) if path.exists() else []
                since = max([m["seq"] for m in messages], default=0)
                incoming = api.cli("issue", "run-messages", task["id"], "--since", str(since))
                if isinstance(incoming, dict):
                    require(not any(incoming.get(k) for k in ("has_more", "truncated", "next_cursor")), "Execution evidence truncated")
                    incoming = incoming["messages"]
                require(all(m["seq"] > since and m["task_id"] == task["id"] for m in incoming), "Invalid incremental evidence")
                if incoming:
                    messages.extend(incoming)
                    save(path, messages)
                require(snapshot(api.cli("agent", "get", node["agent"])) == node["settings"], "Member settings drifted during acceptance")
                if node["terminal"]:
                    require(task["status"] == run["status"] == "completed" and task.get("completed_at"), "Acceptance is not completed")
                    node["receipt"] = verify_messages(node, messages, task["id"])
                    node["command_exit_codes"] = dict(prepare=0, probe=0)
                    node["transcript_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
                    node["passed"] = True
            except ValueError as error:
                node["error"] = str(error)
            self.save()
        return self.summary()

    def summary(self):
        nodes = self.record["nodes"]
        fields = ("agent", "role", "version", "phase", "task", "passed", "paused", "delete_pending", "deleted", "error")
        return dict(passed=all(n.get("passed") for n in nodes), nodes=[{k: n.get(k) for k in fields} for n in nodes])

    def confirm_deletion(self, node):
        with api.uncached_reads():
            if any(r["id"] == node["rule"] and r["status"] != "archived" for r in listed_rules()):
                return False
        node.pop("delete_pending", None)
        node["deleted"] = True
        self.save()
        return True

    def delete_rule(self, node):
        with api.uncached_reads():
            self.authorize()
            status = self.rule(node)["status"]
            if status == "archived":
                require(self.confirm_deletion(node), "Rule deletion unconfirmed")
                return
            if status == "active":
                api.cli("autopilot", "update", node["rule"], "--status", "paused")
            require(self.rule(node)["status"] == "paused", "Rule pause unconfirmed")
            node["paused"] = True
            self.authorize()
            run, task = execution(node, self.state["workspace"])
            require((node["untriggered"] and run is None) or (
                node["terminal"] and run is not None and run["status"] == node["run_status"] and task == node["task"]),
                "Acceptance execution changed during cleanup")
            require(self.rule(node)["status"] == "paused", "Rule changed before deletion")
            # Persist evidence and intent first. A lost reply must not cause a blind replay.
            node["delete_pending"] = True
            self.save()
            try:
                api.cli("autopilot", "delete", node["rule"], json_output=False)
            except (RuntimeError, OSError, TimeoutExpired):
                if not self.confirm_deletion(node):
                    raise
            else:
                require(self.confirm_deletion(node), "Rule deletion unconfirmed")

    def finish(self, apply):
        result = self.status()
        if apply:
            require(all(n["phase"] == "planned" or n["terminal"] or n["untriggered"] for n in self.record["nodes"]),
                    "Active acceptance or unverified execution remains; inspect status")
            for node in self.record["nodes"]:
                if node["phase"] == "planned" or node.get("deleted"):
                    continue
                self.delete_rule(node)
            result = self.summary()
            result["passed"] = result["passed"] and all(n.get("deleted") for n in self.record["nodes"])
            report = dict(schema="mtw-member-acceptance-report-v1", scope=self.record["scope"],
                passed=result["passed"], node_count=len(self.record["nodes"]),
                physical_hosts_observed=len({n["receipt"]["host_fingerprint"] for n in self.record["nodes"] if n.get("receipt")}),
                nodes=[{k: n.get(k) for k in ("agent", "role", "runtime", "version", "rule", "run_id", "run_status", "task",
                    "passed", "paused", "deleted", "error", "receipt", "command_exit_codes", "transcript_sha256")}
                    for n in self.record["nodes"]])
            save(self.directory / "acceptance.json", report)
        return dict(action="finish", apply=apply, **result)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "status", "finish"))
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--agent", action="append", default=[])
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    require(not args.apply or args.action != "status", "Status never writes to the service")
    require(not args.agent or args.action == "start", "Agent selection is fixed at session creation")
    home, directory = safe_path(args.state_dir), safe_path(args.evidence_dir)
    # Status is read-only on the service, but journals incremental local evidence.
    # Serialize it with launch/finish so a stale reader cannot overwrite trigger intent.
    with installation_lock(home, "member acceptance") if args.apply or args.action != "start" else nullcontext():
        state, local, binding = context(home)
        if args.apply:
            require_update_authorization(home, interactive=sys.stdin.isatty(), purpose="member-acceptance",
                                         profile=state.get("profile"), expected_actor=state["owner"])
        session = Session(home, directory, state, binding)
        if args.action == "start":
            result = session.start(targets(home, state, local, binding, args.agent), args.apply)
        elif args.action == "finish":
            result = session.finish(args.apply)
        else:
            result = session.status()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


if __name__ == "__main__":
    try:
        outcome = main()
        if outcome.get("action") == "finish" and outcome.get("apply") and not outcome["passed"]:
            sys.exit(2)
    except ValueError as error:
        sys.exit(str(error))
    except (RuntimeError, OSError, TimeoutExpired):
        sys.exit("Service operation unconfirmed; inspect saved session with status. Do not repeat start or trigger.")
