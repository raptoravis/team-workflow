"""Opt-in rollout of one verified team-workflow release to registered member workers."""

from contextlib import suppress
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import sys
import tempfile

import multica_api as api
import member_bootstrap as bootstrap
from execution_environment import read_capabilities
from force_update import active_checkpoint
from native_contract import scope_digest
from project_rsi import require, worker_release
from project_rsi_runtime import BINDING, check_grant
import project_rsi_push as publication
from resources import save
import runtime_bundle
from setup_workflow import ROLES, matches_scope, render_worker_text


SETTINGS = (
    "id",
    "workspace_id",
    "name",
    "runtime_id",
    "owner_id",
    "model",
    "thinking_level",
    "permission_mode",
    "max_concurrent_tasks",
    "custom_args",
    "runtime_mode",
    "service_tier",
    "disabled_runtime_skills",
    "invocation_targets",
    "custom_env_key_count",
    "archived_at",
)
LAUNCH = re.compile(
    r'(?P<python>python(?:3(?:\.\d+)?)?) -I -B "\$CODEX_HOME/skills/'
    r'(?P<skill>mtw-[a-z0-9-]+)/prepare\.py" "(?P<home>[^"\n]+)" (?P<version>[a-f0-9]{24})'
)


class MemberDrift(ValueError):
    """A member node was edited after the administrator-approved enrollment.

    This is the only refusal an explicit administrator force may resolve, and only by
    re-enrolling through the password-gated RSI setup; every other refusal stays final.
    """


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(text):
    return bootstrap.digest(text.replace("\r\n", "\n").strip().encode())


def roster(state, local):
    own = {a["agent_id"] for a in local["agents"]}
    result = {}
    for role in ROLES:
        for row in state["embedded"]["pools"].get(role, []):
            aid = row["id"]
            if aid in own:
                continue
            require(aid in state[role] and aid not in result, "成员节点登记不一致")
            result[aid] = (role, row)
    return result


def identity(state, role, row, agent):
    require(
        agent["id"] == row["id"]
        and agent["name"] == row["name"]
        and agent["runtime_id"] == row["runtime_id"]
        and agent["workspace_id"] == state["workspace"]
        and agent.get("owner_id")
        and agent["owner_id"] != state["owner"]
        and not agent.get("archived_at")
        and agent["status"] != "archived"
        and matches_scope(state, agent, role),
        "成员身份、角色或工作区变化",
    )
    return dict(role=role, owner=agent["owner_id"], runtime=row["runtime_id"], name=row["name"])


def launch(text):
    matches = list(LAUNCH.finditer(text))
    require(
        len(matches) == 1 and matches[0]["version"] == worker_release(dict(instructions=text)),
        "成员缺少唯一受管运行包或版本不一致",
    )
    return matches[0]


def skill_access(state, skill, owner, name):
    require(
        skill.get("workspace_id") == state["workspace"]
        and skill.get("created_by") == state["owner"]
        and skill.get("visibility") == "members"
        and skill.get("visible_to") == [owner]
        and skill.get("name") == name,
        "成员技能所有权或可见范围异常",
    )


def enroll(state, local, cli):
    """Capture an explicit administrator-approved roster for the signed RSI binding."""
    targets = roster(state, local)
    require(targets, "没有可同步的已登记成员节点")
    enrolled, previous = {}, {}
    for aid, (role, row) in targets.items():
        agent = cli("agent", "get", aid)
        peer = identity(state, role, row, agent)
        text = agent["instructions"]
        name = launch(text)["skill"]
        attached = [s for s in cli("agent", "skills", "list", aid) if s["name"] == name]
        require(len(attached) == 1, "成员未绑定受管启动技能")
        sid = attached[0]["id"]
        if sid not in previous:
            previous[sid] = cli("skill", "get", sid, "--with-content")
        skill = previous[sid]
        skill_access(state, skill, peer["owner"], name)
        files = {r["path"]: r["content"] for r in skill["files"]}
        if "runtime.json" in files:
            installation = json.loads(files["runtime.json"])["installation"]
        else:
            # Migrate the previous single-release bootstrap without executing remote code.
            found = re.search(r'^INSTALLATION = "([0-9a-f]{64})"', files["prepare.py"], re.M)
            require(found, "成员启动技能缺少安装绑定")
            installation = found[1]
        enrolled[aid] = dict(peer, installation=installation, initial=digest(text))
    for peer in enrolled.values():
        roles = [(v["role"], aid) for aid, v in enrolled.items() if v["installation"] == peer["installation"]]
        require(
            bootstrap.installation(state["workspace"], state["project"], peer["owner"], roles)
            == peer["installation"],
            "成员安装登记与已授权节点不匹配",
        )
    return enrolled


def render(state, role, agent, version, skill):
    """Regenerate guidance while preserving only the member's recorded environment and grants."""
    import node_refresh

    text = agent["instructions"].replace("\r\n", "\n")
    environment = read_capabilities(text)
    scope = {k: v for k, v in state.items() if k != "execution_environment"}
    if environment:
        scope["execution_environment"] = environment
    old = launch(text)
    path = PureWindowsPath if PureWindowsPath(old["home"]).drive else PurePosixPath
    home = path(old["home"])
    scripts = home / "releases" / version / "scripts"
    directory = re.search(r"，只读(?:引导目录)? ([^\n，]+)，(?:人工)?负责人 ", text)
    require(directory and home.is_absolute() and path(directory[1]).is_absolute(), "成员工作目录缺失")
    policy, grant = {}, ""
    if role == "qa":
        repos = set(re.findall(r'--repo-dir "([^"\n]+)"', text))
        require(len(repos) == 1, "成员 QA 仓库路径不唯一")
        repo = path(repos.pop())
    else:
        policies = [line for line in text.splitlines() if line.startswith("MTW_ISSUE_WORKSPACE ")]
        require(len(policies) == 1, "成员缺少工单工作树策略")
        policy = json.loads(policies[0].split(" ", 1)[1])
        require(
            policy["scope"] == scope_digest(state) and path(policy["root"]).is_absolute(), "成员工作树作用域不符"
        )
        common = path(policy["common_dir"])
        repo = common.parent if common.name == ".git" else common
    require(repo.is_absolute(), "需要成员仓库绝对路径")
    if role == "verify":
        found = re.search(r"^MTW_VERIFY_DELIVERY .*?(?=\n\n)", text, re.M | re.S)
        require(found, "成员 Verify 授权块缺失")
        grant = found[0]
    rendered = render_worker_text(
        scope,
        role,
        agent["name"],
        path(directory[1]),
        agent["max_concurrent_tasks"],
        repo,
        home,
        scripts,
        policy,
        grant,
    )
    # Keep the local interpreter and bootstrap. The target release owns the worker template.
    header = next(line for line in text.splitlines() if LAUNCH.search(line))
    header = header.replace(old["skill"], skill).replace(old["version"], version)
    header = header.replace(
        "不自行重装、不联网下载。", "不自行重装或另行下载。仅受管 prepare.py 可校验并补齐固定提交的公开头像。"
    )
    header = header.replace("仅返回 MTW_WORKER_READY", "标准错误中的 MTW_LOCAL_CLEANUP 仅为本机统计。标准输出返回 MTW_WORKER_READY")
    rendered = re.sub(r'\bpython (?=(?:-B )?")', old["python"] + " ", rendered)
    credential, marker, body = rendered.partition("\n节点 ")
    require(marker and "【凭据保护】" in credential, "运行包节点模板边界变化")
    result = credential + "\n" + header + marker + body
    require(
        node_refresh.grants(text) == node_refresh.grants(result)
        and matches_scope(state, dict(name=agent["name"], instructions=result), role)
        and read_capabilities(result) == environment
        and launch(result)["version"] == version,
        "成员授权、执行环境或目标版本变化",
    )
    return result


def render_pinned(scripts, state, role, agent, version, skill):
    # Only the verified release supplies worker guidance. Never pass CLI configuration or credentials.
    fields = ("workspace", "project", "branch", "repository", "tech_lead", "workflow_version", "qa_surface")
    scope = {k: state[k] for k in fields if k in state}
    node = {k: agent[k] for k in ("name", "instructions", "max_concurrent_tasks")}
    code = (
        "import sys,json;sys.path.insert(0,sys.argv[1]);from member_sync import render;"
        "print(render(*json.load(sys.stdin)),end='')"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", code, str(scripts)],
        input=encoded([scope, role, node, version, skill]),
        capture_output=True,
        timeout=40,
    )
    require(result.returncode == 0, "成员指令渲染失败，保留原版本")
    return result.stdout.decode().replace("\r\n", "\n")


def published_files(source, repo, commit, version):
    """Require an exact runtime inventory, allowing checkout line endings on text only."""
    files = runtime_bundle._files(source, use_cache=False)
    require(runtime_bundle._version(files) == version, "运行包与已验证版本不符")
    lines = publication.work.git(repo, "ls-tree", "-r", commit + ":" + publication.work.SKILL.as_posix())
    blobs = {}
    for line in lines.splitlines():
        meta, name = line.split("\t", 1)
        if re.fullmatch(r"scripts/[^/]+\.(py|mjs)|templates/[^/]+\.tmpl|avatars/[^/]+\.png", name):
            require(meta.startswith("100644 blob "), "运行包包含重定向文件")
            blobs[name] = meta.split()[2]
    require(files.keys() == blobs.keys(), "运行包文件清单与发布提交不符")
    for name, body in files.items():
        if not name.startswith("avatars/"):
            body = body.replace(b"\r\n", b"\n")
        require(
            hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest() == blobs[name],
            "成员运行文件与发布提交不符: " + name,
        )
    return files


def package(state, installation, commit, files):
    version = runtime_bundle._version(files)
    name = f"mtw-workflow-{installation[:8]}-{version[:12]}-{commit[:8]}"
    assets, parts, chunk = {}, [], {}
    size = 0
    for path, body in sorted(files.items()):
        if path.startswith("avatars/"):
            assets[path] = dict(size=len(body), sha256=bootstrap.digest(body))
            continue
        # Batch text uploads. Preserve exact source bytes, including mixed line endings.
        if chunk and size + len(body) > 400_000:
            parts.append(encoded(chunk))
            chunk, size = {}, 0
        chunk[path] = body.decode("utf8")
        size += len(body)
    if chunk:
        parts.append(encoded(chunk))
    manifest = dict(
        version=version,
        commit=commit,
        installation=installation,
        repository=state["repository"],
        branch=state["branch"],
        assets=assets,
        parts=[bootstrap.digest(part) for part in parts],
    )
    payload = {f"source-{i}.json": data for i, data in enumerate(parts)}
    payload["runtime.json"] = encoded(manifest)
    payload["prepare.py"] = files["scripts/member_bootstrap.py"].replace(b"\r\n", b"\n")
    payload["SKILL.md"] = (
        f"---\nname: {name}\ndescription: 受管成员运行包 {commit[:8]}，仅限已登记节点使用。\n---\n\n"
        "按节点指令执行 prepare.py，核对安装身份和完整版本。仅可从指定提交补齐经校验的公开头像。"
        "保留旧版本供在途任务使用，准备失败不得回退或更改权限。\n"
    ).encode()
    return name, payload


def lookup(state, owner, name):
    matches = [s for s in api.cli("skill", "list") if s["name"] == name]
    require(len(matches) <= 1, "同名成员技能不唯一")
    if matches:
        skill = api.cli("skill", "get", matches[0]["id"])
        skill_access(state, skill, owner, name)
        return skill


def verify_skill(state, owner, name, skill, payload, *, partial=False):
    skill_access(state, skill, owner, name)
    actual = {r["path"]: r["content_hash"] for r in skill["files"]}
    expected = {k: bootstrap.digest(v) for k, v in payload.items() if k != "SKILL.md"}
    require(
        skill["content_hash"] == bootstrap.digest(payload["SKILL.md"])
        and len(actual) == len(skill["files"])
        and actual.items() <= expected.items()
        and (partial or actual == expected),
        "成员运行包回读不符",
    )
    return actual


def stage(state, owner, name, payload, directory, authorize):
    for key, value in payload.items():
        (directory / key).write_bytes(value)
    skill = lookup(state, owner, name)
    if not skill:
        authorize()
        # Read back after ambiguous writes. Never overwrite another skill or rename on conflict.
        with suppress(RuntimeError, OSError, subprocess.SubprocessError):
            api.cli(
                "skill",
                "create",
                "--name",
                name,
                "--visibility",
                "members",
                "--visible-to",
                owner,
                "--content-file",
                str(directory / "SKILL.md"),
            )
        skill = lookup(state, owner, name)
        require(skill, "未确认成员技能创建结果")
    existing = verify_skill(state, owner, name, skill, payload, partial=True)
    revision = skill["revision"]
    for key in payload:
        if key == "SKILL.md" or key in existing:
            continue
        try:
            api.cli(
                "skill",
                "files",
                "upsert",
                skill["id"],
                "--path",
                key,
                "--content-file",
                str(directory / key),
                "--base-revision",
                str(revision),
            )
        except (RuntimeError, OSError, subprocess.SubprocessError):
            fresh = api.cli("skill", "get", skill["id"])
            require(
                fresh["revision"] == revision + 1
                and key in verify_skill(state, owner, name, fresh, payload, partial=True),
                "成员运行文件上传未确认",
            )
        revision += 1
    fresh = api.cli("skill", "get", skill["id"])
    require(fresh["revision"] == revision, "成员技能在上传期间发生变化")
    verify_skill(state, owner, name, fresh, payload)
    return fresh["id"]


def attachments(aid):
    return {s["id"] for s in api.cli("agent", "skills", "list", aid)}


def _bundle_hash(payload):
    return bootstrap.digest(encoded({path: bootstrap.digest(body) for path, body in payload.items()}))


def _superseded(home, state, saved, proof):
    """Only our own receipts may identify an obsolete attachment. Never infer ownership from a prefix."""
    if saved.get("scope") != proof["scope"] or saved.get("binding") != proof["binding"]:
        return {}
    pending = dict(saved.get("superseded", {}))
    pending.pop(proof["skill"], None)  # A rollback can select an older package.
    if saved.get("skill") == proof["skill"]:
        return pending
    release, commit = saved.get("release", ""), saved.get("commit", "")
    if (not saved.get("skill") or not re.fullmatch("[a-f0-9]{24}", release)
            or not re.fullmatch("[a-f0-9]{40}", commit)):
        return pending
    fingerprint = saved.get("bundle_hash")
    if not fingerprint:
        # A pre-upgrade receipt may be verified against the local immutable release.
        root = home / "releases" / release
        if not root.is_dir() or root.resolve() != root:
            return pending
        files = runtime_bundle._release_files(root)
        if runtime_bundle._version(files) != release:
            return pending
        _, payload = package(state, proof["binding"]["installation"], commit, files)
        fingerprint = _bundle_hash(payload)
    pending[saved["skill"]] = dict(release=release, commit=commit, bundle_hash=fingerprint)
    return pending


def _detach_superseded(state, agent, desired, proof, authorize, *, force):
    """After publishing, keep busy agents intact and defer cleanup until a later idle refresh."""
    import node_refresh
    from shared_cleanup import idle

    aid = agent["id"]
    current = proof["skill"]
    peer = proof["binding"]
    if agent.get("status") != "idle":
        return False
    before = attachments(aid)
    require(current in before, "当前运行包未绑定")
    stale = before.intersection(proof["superseded"])
    if not stale:
        return True
    for sid in sorted(stale):
        prior = proof["superseded"][sid]
        require(re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", sid) and re.fullmatch(r"[a-f0-9]{24}", prior["release"])
                and re.fullmatch(r"[a-f0-9]{40}", prior["commit"]), "历史运行包回执异常")
        name = f"mtw-workflow-{peer['installation'][:8]}-{prior['release'][:12]}-{prior['commit'][:8]}"
        skill = api.cli("skill", "get", sid)
        skill_access(state, skill, peer["owner"], name)
        hashes = {row["path"]: row["content_hash"] for row in skill["files"]}
        require(skill["id"] == sid and name not in desired and "SKILL.md" not in hashes
                and len(hashes) == len(skill["files"])
                and bootstrap.digest(encoded({**hashes, "SKILL.md": skill["content_hash"]})) == prior["bundle_hash"],
                "历史运行包内容已变化，保留绑定")
    authorize()
    node_refresh.control(state, force=force)
    fresh = api.cli("agent", "get", aid)
    check_agent(fresh, agent, desired)
    if attachments(aid) != before:
        raise ValueError("清理前成员技能绑定已变化")
    try:
        idle(api.cli, fresh)
    except ValueError:
        return False
    # A missing acknowledgement must not repeat a write or replace unrelated bindings.
    with suppress(RuntimeError, OSError, subprocess.SubprocessError):
        api.cli("agent", "skills", "remove", aid, "--skill-ids", ",".join(sorted(stale)))
    require(attachments(aid) == before - stale, "历史运行包解绑未确认")
    print("Detached superseded packages", agent["name"], len(stale))
    return True


def check_agent(agent, expected, text):
    require(
        all(agent.get(k) == expected.get(k) for k in SETTINGS)
        and agent["status"] != "archived"
        and digest(agent["instructions"]) == digest(text),
        "成员指令、权限或身份发生变化",
    )


def publish(state, agent, desired, sid, path, authorize, *, force=False):
    import node_refresh

    aid = agent["id"]
    before = attachments(aid)

    def check_live():
        node_refresh.control(state, force=force)
        check_agent(api.cli("agent", "get", aid), agent, agent["instructions"])

    if sid not in before:
        authorize()
        check_live()
        with suppress(RuntimeError, OSError, subprocess.SubprocessError):
            api.cli("agent", "skills", "add", aid, "--skill-ids", sid)
    require(attachments(aid) == before | {sid}, "未确认成员技能绑定")
    if digest(agent["instructions"]) != digest(desired):
        path.write_bytes(desired.encode())
        authorize()
        check_live()
        with suppress(RuntimeError, OSError, subprocess.SubprocessError):
            api.cli("agent", "update", aid, "--instructions-file", str(path))
    check_agent(api.cli("agent", "get", aid), agent, desired)
    require(attachments(aid) == before | {sid}, "成员运行包绑定已变化")


def sync(home, state, local, roles, source, version, binding, *, apply, authorize, commit=None):
    """Only signed members of the current installation participate. Caller owns the installation lock."""
    enrolled = binding.get("member_sync")
    if not enrolled:
        return {}
    require(binding.get("repair_push") and binding.get("repair_worktrees"), "成员同步需要已授权的工作流发布")
    check_grant(state, binding, api.cli)
    targets = roster(state, local)
    require(enrolled.keys() == targets.keys(), "成员名单变化，需重新登记")
    selected = {aid: pair for aid, pair in targets.items() if pair[0] in roles}
    if not selected:
        return {}
    repo = publication.work.primary(binding["source"])
    commit = commit or publication.work.git(source, "rev-parse", "HEAD")
    require(re.fullmatch("[0-9a-f]{40}", commit), "缺少发布提交")
    files = published_files(source, repo, commit, version)
    if apply:
        require(publication.remote_head(repo) == commit, "跨节点发布前 main 已变化")
        ci = publication.read_ci(commit)
        require(
            ci and ci["status"] == "completed" and ci["conclusion"] == "success", "跨节点发布需要 main CI 通过"
        )
    runtimes = {r["id"]: r for r in api.cli("runtime", "list")}
    owners = {m["user_id"] for m in api.cli("workspace", "member", "list")}
    packages, changes, results = {}, [], {}
    for aid, (role, row) in selected.items():
        peer = enrolled[aid]
        agent = api.cli("agent", "get", aid)
        bound = identity(state, role, row, agent)
        runtime = runtimes[bound["runtime"]]
        require(
            all(peer[k] == v for k, v in bound.items())
            and bound["owner"] in owners
            and runtime["workspace_id"] == state["workspace"]
            and runtime["owner_id"] == bound["owner"],
            "成员绑定变化，需重新登记",
        )
        require(runtime["status"] == "online", "成员运行环境离线，不能确认部署")
        key = (peer["owner"], peer["installation"])
        if key not in packages:
            packages[key] = package(state, peer["installation"], commit, files)
        name, payload = packages[key]
        desired = render_pinned(source / "scripts", state, role, agent, version, name)
        import node_refresh

        require(
            matches_scope(state, dict(name=agent["name"], instructions=desired), role)
            and node_refresh.grants(agent["instructions"]) == node_refresh.grants(desired)
            and read_capabilities(agent["instructions"]) == read_capabilities(desired)
            and worker_release(dict(instructions=desired)) == version
            and launch(desired)["skill"] == name,
            "成员运行指令与授权不符",
        )
        receipt = home / "member-sync" / (bootstrap.digest(aid.encode()) + ".json")
        require(receipt.resolve() == receipt, "成员回执路径重定向")
        saved = api.load(receipt) if receipt.exists() else {}
        previous = saved.get("instructions") if saved.get("binding") == peer else peer["initial"]
        if digest(agent["instructions"]) not in (previous, digest(desired)):
            raise MemberDrift(f"成员指令已由其他操作修改：{agent['name']}")
        changes.append((key, agent, desired, receipt, saved))
        if not apply:
            print("Member preview", agent["name"], version)
            if saved.get("binding") == peer and (saved.get("superseded") or saved.get("release") != version):
                print("Member cleanup when idle: verify and detach superseded packages", agent["name"])
    if not apply:
        return {}
    with tempfile.TemporaryDirectory(prefix="mtw-member-") as tmp:
        root = Path(tmp).resolve()
        for key, (name, payload) in packages.items():
            owner, _ = key
            authorize()
            sid = stage(state, owner, name, payload, root, authorize)
            require(publication.remote_head(repo) == commit, "成员切换前 main 已变化")
            bundle_hash = _bundle_hash(payload)
            for group, agent, desired, receipt, saved in changes:
                if group != key:
                    continue
                publish(state, agent, desired, sid, root / "instructions.txt", authorize,
                        force=active_checkpoint(home) is not None)
                proof = dict(
                    scope=scope_digest(state),
                    binding=enrolled[agent["id"]],
                    commit=commit,
                    release=version,
                    skill=sid,
                    bundle_hash=bundle_hash,
                    instructions=digest(desired),
                )
                pending = _superseded(home, state, saved, proof)
                if pending:
                    proof["superseded"] = pending
                receipt.parent.mkdir(exist_ok=True)
                if not receipt.exists() or api.load(receipt) != proof:
                    save(receipt, proof)
                if pending:
                    with api.uncached_reads():
                        if _detach_superseded(state, agent, desired, proof, authorize,
                                              force=active_checkpoint(home) is not None):
                            del proof["superseded"]
                            save(receipt, proof)
                results[agent["id"]] = version
                print("Verified member", agent["name"], version)
            verify_skill(state, owner, name, api.cli("skill", "get", sid), payload)
    return results


def manual(home, state, local, roles, source, version, apply):
    path = home / BINDING
    if not path.is_file():
        return
    binding = api.load(path)
    if not binding.get("member_sync"):
        return

    def authorize():
        require(api.load(path) == binding, "跨节点授权已变化")
        check_grant(state, binding, api.cli)

    with api.uncached_reads():
        sync(home, state, local, roles, source, version, binding, apply=apply, authorize=authorize)
