"""Signed, single-repository publication gate for verified RSI workflow repairs."""
import hashlib
import io
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from general_delivery import github
from installation_lock import installation_lock
from project_rsi import require
import project_rsi_worktrees as work
from resources import save
from runtime_bundle import _files, _manifest_version, _version

REPO = "raptoravis/team-workflow"
REF = "refs/heads/main"
WORKFLOW = ".github/workflows/contracts.yml"
MAX_PUSHES = 3
MAX_RERUNS = 2
MAX_UPDATES = 3
JOBS = {"contracts", "docs", "checks (core)", "checks (install)", "checks (admin)", "checks (audit)"}
ERRORS = (OSError, RuntimeError, subprocess.SubprocessError)


def summaries(data):
    return [dict(issue=row["identifier"], **row["push"])
            for row in sorted(data["cases"].values(), key=lambda r: r.get("at", 0), reverse=True)
            if row.get("push")][:20]


def enabled(binding):
    return binding.get("repair_worktrees") is True and binding.get("repair_push") is True


def arm(binding, root, case):
    """Persist the grant and base in the controller's journal, outside the worker's writable directory."""
    if not enabled(binding):
        return
    record, repo, path = work.inspect(root)
    require(work.primary(binding["source"]) == repo and record["base"] == work.git(path, "rev-parse", "HEAD"),
            "推送基线与登记仓库不符")
    case["push_grant"] = dict(epoch=binding["repair_push_epoch"], base=record["base"])


def authorized(binding, case):
    grant = case.get("push_grant") or {}
    require(enabled(binding) and grant.get("epoch") and binding.get("repair_push_epoch") == grant["epoch"],
            "本案例没有当前自动推送授权")


def remote_url(repo):
    for flags in ((), ("--push",)):
        url = work.git(repo, "remote", "get-url", *flags, "--all", "origin")
        require(re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                             + REPO + r"(?:\.git)?", url), "仅接受唯一且已绑定的 team-workflow origin")
    require(work.git(repo, "config", "--type=bool", "--default=false", "--get", "remote.origin.mirror") == "false",
            "禁止镜像推送")


def network(repo, *args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "--no-optional-locks", "-C", str(repo), *args],
        stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, timeout=90,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never"),
    ).decode("utf8").strip()


def remote_head(repo):
    remote_url(repo)
    row = network(repo, "ls-remote", "--exit-code", "origin", REF).split()
    require(len(row) == 2 and row[1] == REF and re.fullmatch("[0-9a-f]{40}", row[0]), "远端 main 不明确")
    return row[0]


def push_exact(repo, sha):
    remote_url(repo)
    network(repo, "-c", "push.followTags=false", "push", "--porcelain", "--no-follow-tags",
            "--recurse-submodules=no", "origin", sha + ":" + REF)


def read_ci(sha):
    """Only the push workflow for this exact repository, ref and SHA counts."""
    state = {"repository": "github.com/" + REPO}
    page = github(state, f"actions/workflows/contracts.yml/runs?event=push&branch=main&head_sha={sha}&per_page=5")
    runs = page.get("workflow_runs")
    if runs == [] and page.get("total_count") == 0:
        return None
    require(isinstance(runs, list) and len(runs) == page.get("total_count") == 1, "工作流记录不唯一")
    run = runs[0]
    require(run.get("event") == "push" and run.get("path") == WORKFLOW
            and run.get("head_branch") == "main" and run.get("head_sha") == sha
            and all((run.get(k) or {}).get("full_name") == REPO for k in ("repository", "head_repository"))
            and all(type(run.get(k)) is int and run[k] > 0 for k in ("id", "run_attempt")), "CI 身份不匹配")
    if run.get("status") == "completed" and run.get("conclusion") == "success":
        data = github(state, f"actions/runs/{run['id']}/jobs?filter=latest&per_page=100")
        jobs = data.get("jobs")
        require(isinstance(jobs, list) and len(jobs) == data.get("total_count") == len(JOBS)
                and {j.get("name") for j in jobs} == JOBS
                and all(j.get("run_id") == run["id"] and j.get("head_sha") == sha
                        and j.get("status") == "completed" and j.get("conclusion") == "success" for j in jobs),
                "工作流测试项不全或未通过")
    return run


def rerun_failed(run_id):
    subprocess.run(["gh", "api", "--hostname", "github.com", "--method", "POST",
                    f"repos/{REPO}/actions/runs/{run_id}/rerun-failed-jobs"],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   check=True, timeout=30)


def check_ci(progress, authorize, persist):
    run = read_ci(progress["commit"])
    if run is None:
        return "awaiting_ci"
    progress.update(run_id=run["id"], run_attempt=run["run_attempt"])
    if run["status"] != "completed":
        return "awaiting_ci"
    if run["conclusion"] == "success":
        return "ci_passed"
    if run["conclusion"] not in ("failure", "timed_out"):
        return "ci_stopped"
    # A lost response is not authority to replay the same request on every pass.
    attempt = f"{run['id']}:{run['run_attempt']}"
    if progress.get("rerun_intent") == attempt:
        return "ci_retry_unconfirmed" if progress.get("unconfirmed") == attempt else "awaiting_ci_retry"
    if progress.get("reruns", 0) >= MAX_RERUNS:
        return "ci_failed"
    authorize()
    progress.update(rerun_intent=attempt, reruns=progress.get("reruns", 0) + 1, status="awaiting_ci_retry")
    persist()
    try:
        rerun_failed(run["id"])
    except ERRORS:
        progress["unconfirmed"] = attempt
        return "ci_retry_unconfirmed"
    return "awaiting_ci_retry"


def published_path(repo, start, checkout, remote):
    """An intermediate ff is safe only if the same commits are already on remote main."""
    return (remote and remote != start
            and work.git(repo, "merge-base", start, checkout) == start
            and work.git(repo, "merge-base", checkout, remote) == checkout)


def local_pin(binding, root, case, *, synced_main=None):
    """Trust only the controller's verification record, never a worker-supplied receipt alone."""
    authorized(binding, case)
    pin = case["push"]
    record, repo, path = work.inspect(root)
    commit = pin["commit"]
    local = work.git(repo, "rev-parse", "main")
    checkout = work.git(path, "rev-parse", "HEAD")
    # An administrator may have merged the repair, or a hold interrupted the previous
    # recheck. Only advance() supplies the live remote tip. Deployment still requires
    # exact local and case pins after integrate() has independently verified that tip.
    require(local == commit or published_path(repo, commit, local, synced_main), "未确认的本地主线变更")
    require(checkout == commit or published_path(repo, commit, checkout, synced_main),
            "案例工作树不在已发布的快进路径上")
    require(work.primary(binding["source"]) == repo and record["base"] == case["push_grant"]["base"]
            and work.git(repo, "branch", "--show-current") == "main"
            and not work.git(repo, "status", "--porcelain") and not work.git(path, "status", "--porcelain"),
            "本地 main 或案例提交发生变化")
    receipt = json.loads((root / "patch-receipt.json").read_text(encoding="utf8"))
    require(receipt["files"] == case["push_files"] and receipt["git_commit"] == commit
            and receipt["verified_release"] == case["verified_release"]
            and (checkout != commit or case["verified_release"] ==
                 _version(_files(work.candidate(root), use_cache=False))), "已验证发布内容变化")
    return repo, path


def verify_landed_changes(repo, case, remote):
    """Prove that the verified delta and the later edits commute on all protected paths."""
    progress = case["push"]
    original = progress.get("original_commit", progress["commit"])
    base = case["push_grant"]["base"]
    hashes = case["push_contents"]
    require(set(hashes) == set(case["push_files"]) and hashes, "修复清单不完整")
    require(work.git(repo, "merge-base", original, remote) == original
            and work.git(repo, "rev-list", "--parents", "-1", original).split() == [original, base],
            "远端没有完整保留原修复提交")
    work.verify_delta(repo, base, original, hashes)
    paths = [(work.SKILL / name).as_posix() for name in hashes]
    with tempfile.TemporaryDirectory(prefix="mtw-replay-") as tmp:
        # Never use the live index, working files or external diff/filter commands for the proof.
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"), GIT_LITERAL_PATHSPECS="1")

        def run(*args, patch=None):
            result = subprocess.run(["git", "--no-replace-objects", "-C", str(repo), *args],
                                    input=patch, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    timeout=60, env=env)
            require(result.returncode == 0, "同文件改动未通过独立重放，保留现场")
            return result.stdout

        def delta(start, end):
            return run("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--full-index",
                       "--binary", start, end, "--", *paths)

        repair = delta(base, original)
        concurrent = delta(original, remote)
        require(repair, "缺少需重放的修复")
        if not concurrent:
            return dict(hashes)  # A later change restored the exact original blobs.
        run("read-tree", base)
        apply = ("apply", "--cached", "--whitespace=nowarn")
        # The concurrent changes must apply even in the absence of the repair.
        run(*apply, patch=concurrent)
        peer = run("write-tree")
        run(*apply, patch=repair)
        run("diff", "--cached", "--quiet", "--no-ext-diff", "--no-textconv", remote, "--", *paths)
        run(*apply, "--reverse", patch=repair)
        require(run("write-tree") == peer, "反向重放未还原并发修改")
        run(*apply, "--reverse", patch=concurrent)
        require(run("write-tree") == run("rev-parse", base + "^{tree}"), "反向重放未还原起点")
        contents = {}
        for name, path in zip(hashes, paths):
            require(run("ls-tree", remote, "--", path).startswith(b"100644 blob "), "修复文件类型变化")
            contents[name] = run("cat-file", "blob", remote + ":" + path)
        return work.content_hashes(contents)


def integrate(root, case, repo, path, remote, authorize):
    """Reconcile a concurrent advance without rebasing or replacing local main."""
    from project_rsi_cases import recheck_snapshot
    progress = case["push"]
    current = progress["commit"]
    require(progress.get("updates", 0) < MAX_UPDATES, "远端连续变化，保留现场")
    authorize()
    # Never incorporate unrelated commits from local main, nor accept a rewritten origin.
    require(work.git(repo, "merge-base", progress["base"], remote) == progress["base"],
            "本地含未发布提交或远端历史变化")
    base = work.git(repo, "merge-base", current, remote)
    landed = base == current
    overlap = work.git(repo, "diff", "--name-only", base, remote, "--",
                       *((work.SKILL / rel).as_posix() for rel in case["push_files"]))
    require(landed or not overlap, "远端改动涉及未合入的修复，保留候选待重新审查")
    merged_contents = progress.get("merged_contents")
    if overlap:
        merged_contents = verify_landed_changes(repo, case, remote)
        run = read_ci(remote)
        require(run and run["status"] == "completed" and run["conclusion"] == "success",
                "同文件整合需要当前主线 CI 通过")
    local = work.git(repo, "rev-parse", "main")
    require(local == current or (landed and published_path(repo, current, local, remote)),
            "本地主线不是已核对的远端后继提交")
    require(landed or not progress.get("pushed"), "远端已撤回修复，不自动重新推送")
    if landed:
        tree = work.git(repo, "rev-parse", remote + "^{tree}")
    else:
        # Fail on conflicts before modifying the case checkout. Only the exact
        # validated delta may be present on top of the new remote parent.
        tree = work.git(path, "merge-tree", "--write-tree", current, remote)
        work.verify_delta(path, remote, tree, case["push_contents"])
    authorize()
    if landed:
        require(remote_head(repo) == remote, "复验前远端已变化")
        work.git(path, "merge", "--ff-only", remote)
    else:
        work.git(path, "merge", "--no-commit", "--no-ff", remote)
    require(work.git(path, "write-tree") == tree, "整合后的候选树不符")
    release = recheck_snapshot(root, tree)
    authorize()
    require(work.git(repo, "rev-parse", "main") == local and not work.git(repo, "status", "--porcelain")
            and work.git(path, "write-tree") == tree and not work.git(path, "diff", "--name-only")
            and not work.git(path, "ls-files", "--others", "--exclude-standard"), "整合验证期间出现并发改动")
    if not landed:
        work.git(path, "commit", "-m", "merge: RSI 整合 origin/main 并重新验证修复")
    tip = work.git(path, "rev-parse", "HEAD")
    require(work.git(path, "rev-parse", "HEAD^{tree}") == tree
            and (tip == remote if landed else work.git(path, "rev-list", "--parents", "-1", tip).split()
                 == [tip, current, remote]), "整合提交不符合预期")
    authorize()
    if landed:
        require(remote_head(repo) == remote, "复验期间远端已变化")
    require(work.git(repo, "branch", "--show-current") == "main" and work.git(repo, "rev-parse", "main") == local
            and not work.git(repo, "status", "--porcelain"), "main 已推进")
    if local != tip:
        work.git(repo, "merge", "--ff-only", tip)
    require(work.git(repo, "rev-parse", "main") == tip, "整合后 main 回读失败")
    publication_file = root / "git-publication.json"
    publication = json.loads(publication_file.read_text())
    publication.setdefault("original_commit", current)
    publication.update(commit=tip, revalidated_main=tip)
    save(publication_file, publication)
    receipt_file = root / "patch-receipt.json"
    receipt = json.loads(receipt_file.read_text())
    receipt.update(git_commit=tip, verified_release=release, release=release, pending=[], status="published_local")
    save(receipt_file, receipt)
    case["verified_release"] = release
    case["push"] = dict(base=remote, commit=tip, updates=progress.get("updates", 0) + 1,
                        status="revalidated", attempts=0)
    if landed:
        if merged_contents:
            # Retain the original approved hashes for every subsequent replay.
            case["push"]["merged_contents"] = merged_contents
        case["push"].update(pushed=tip, original_commit=progress.get("original_commit", current),
                            attempts=progress["attempts"])


def advance(binding, root, case, authorize, persist):
    """One idempotent push/CI step for an already verified local transaction."""
    authorized(binding, case)
    require(case.get("push") and case.get("push_files"), "缺少控制器验证记录")
    repo = work.primary(binding["source"])
    with installation_lock(repo, "RSI remote publication"):
        authorize()
        remote = remote_head(repo)
        progress = case["push"]
        advanced = remote not in (progress["base"], progress["commit"])
        if advanced:
            # local_pin may need the new tip to verify a partially completed fast-forward.
            network(repo, "fetch", "--no-tags", "--no-write-fetch-head", "--refmap=", "origin", REF)
            require(remote_head(repo) == remote, "拉取期间远端变化")
        repo, path = local_pin(binding, root, case, synced_main=remote)
        if advanced:
            integrate(root, case, repo, path, remote, authorize)
            persist()
            repo, path = local_pin(binding, root, case)
            progress = case["push"]
            remote = remote_head(repo)
        sha = progress["commit"]
        if remote != sha:
            require(not progress.get("pushed") and remote == progress["base"], "远端已变化，不重推已发布的修复")
            if progress["attempts"] >= MAX_PUSHES:
                return "push_exhausted"
            work.verify_delta(repo, remote, sha, case["push_contents"])
            authorize()
            local_pin(binding, root, case)
            progress.update(status="push_intent", attempts=progress["attempts"] + 1)
            persist()
            try:
                push_exact(repo, sha)
            except ERRORS:
                pass  # An ambiguous exit still requires remote readback.
            if remote_head(repo) != sha:
                return "push_retry" if progress["attempts"] < MAX_PUSHES else "push_exhausted"
        progress.update(status="awaiting_ci", pushed=sha)
        persist()
        result = check_ci(progress, authorize, persist)
        if result == "ci_passed":
            local_pin(binding, root, case)
            require(remote_head(repo) == sha, "CI 期间 main 已推进")
        return result


def before_deploy(binding, root, case, release):
    """Require the controller's live success record, not a case-directory claim."""
    progress = case.get("push") or {}
    require(progress.get("status") == "ci_passed" and progress.get("commit") == progress.get("pushed")
            and progress.get("run_id") and case.get("verified_release") == release,
            "部署缺少匹配当前提交的 CI 通过记录")
    repo, _ = local_pin(binding, root, case)
    require(remote_head(repo) == progress["commit"], "节点部署前远端 main 已变化")
    if "merged_contents" in progress:
        require(verify_landed_changes(repo, case, progress["commit"]) == progress["merged_contents"],
                "同文件整合回执与当前验证内容不符")


def retire_landed(binding, root, case, authorize):
    """Retire a blocked publication only when its exact patch survives on green main.

    This releases the publication queue; it does not assert deployment or issue acceptance.
    """
    progress = case.get("push") or {}
    if case.get("status") != "patch_pending" or progress.get("status") != "publication_blocked":
        return None
    original = progress.get("original_commit")
    if not isinstance(original, str) or not re.fullmatch(r"[0-9a-f]{40}", original):
        return None
    with installation_lock(work.primary(binding["source"]), "RSI publication retirement"):
        authorize()
        repo = work.primary(binding["source"])
        remote = remote_head(repo)
        repo, _ = local_pin(binding, root, case, synced_main=remote)
        require(work.git(repo, "rev-parse", "main") == remote, "本地主线未同步")
        pushed = progress.get("pushed")
        require(pushed == progress.get("commit") and
                work.git(repo, "merge-base", original, pushed) == original and
                work.git(repo, "merge-base", pushed, remote) == pushed, "发布提交谱系不符")
        files = set(work.git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", original).splitlines())
        expected = {(work.SKILL / name).as_posix() for name in case["push_files"]}
        require(files == expected and files, "原补丁文件范围不符")
        require(set(case["push_contents"]) == set(case["push_files"]), "补丁内容证明不完整")
        for name, digest in case["push_contents"].items():
            blob = subprocess.check_output(["git", "--no-replace-objects", "-C", str(repo), "show",
                                            original + ":" + (work.SKILL / name).as_posix()], timeout=30)
            require(hashlib.sha256(blob).hexdigest() == digest, "原补丁内容不符")
        patch = subprocess.check_output(["git", "--no-replace-objects", "-C", str(repo), "show",
                                         "--format=", "--binary", original], timeout=30)
        require(bool(patch), "原补丁为空")
        subprocess.run(["git", "--no-replace-objects", "-C", str(repo), "apply", "--reverse", "--check"],
                       input=patch, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=30)
        run = read_ci(remote)
        require(run and run.get("status") == "completed" and run.get("conclusion") == "success", "当前主线 CI 未通过")
        authorize()
        require(remote_head(repo) == remote and work.git(repo, "rev-parse", "main") == remote
                and not work.git(repo, "status", "--porcelain"), "核验期间主线发生变化")
        return dict(original_commit=original, previous_commit=pushed, verified_commit=remote,
                    run_id=run["id"], run_attempt=run["run_attempt"])


def _runtime_versions(repo, tree, cache):
    """Reconstruct installed versions from Git blobs, including LF member bundles without avatars."""
    entries = {name: oid for name, oid in tree.items()
               if re.fullmatch(r"scripts/[^/]+\.(?:py|mjs)|templates/[^/]+\.tmpl|avatars/[^/]+\.png", name)}
    missing = sorted(set(entries.values()) - cache.keys())
    if missing:
        data = io.BytesIO(subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(repo), "cat-file", "--batch"],
            input="".join(oid + "\n" for oid in missing).encode(), stderr=subprocess.PIPE, timeout=30))
        for oid in missing:
            actual, kind, size = data.readline().decode("ascii").split()
            require(actual == oid and kind == "blob", "运行包 Git 对象不符")
            body = data.read(int(size))
            require(data.read(1) == b"\n", "运行包 Git 对象不完整")
            raw = hashlib.sha256(body).hexdigest()
            crlf = raw if b"\0" in body or b"\r\n" in body else hashlib.sha256(body.replace(b"\n", b"\r\n")).hexdigest()
            cache[oid] = (raw, crlf)
    versions = set()
    for mode in (0, 1):
        manifest = {name: cache[oid][0 if name.startswith("avatars/") else mode] for name, oid in entries.items()}
        versions.add(_manifest_version(manifest))
        versions.add(_manifest_version({k: v for k, v in manifest.items() if not k.startswith("avatars/")}))
    return versions


def _checkout_versions(repo, requested):
    """Prove mixed LF/CRLF releases only from an exact local byte inventory."""
    try:
        checkout = _files(repo / work.SKILL, use_cache=False)
    except (OSError, ValueError, RuntimeError):
        return {}
    proofs = {}
    code = {k: body for k, body in checkout.items() if not k.startswith("avatars/")}
    variants = (checkout, code) if len(code) < len(checkout) else (checkout,)
    for files in variants:
        installed = _version(files)
        if installed not in requested:
            continue
        normalized = {k: body.replace(b"\r\n", b"\n") if k in code else body for k, body in files.items()}
        if any(b"\r" in normalized[k] or b"\0" in normalized[k] for k in code):
            continue
        proofs[installed] = _version(normalized)
    return proofs


def landed_releases(binding, case, releases):
    """Bind both live releases to main commits preserving the green retirement's repaired files."""
    authorized(binding, case)
    proof, push = case["retirement"], case["push"]
    original, verified = proof["original_commit"], proof["verified_commit"]
    require(all(re.fullmatch("[a-f0-9]{40}", sha) for sha in (original, verified, proof["previous_commit"]))
            and original == push["original_commit"] and proof["previous_commit"] == push["pushed"] == push["commit"]
            and proof["run_id"] and proof["run_attempt"] and push["status"] == "publication_blocked"
            and case["push_files"] and set(case["push_contents"]) == set(case["push_files"]),
            "主线退役记录不完整")
    repo = work.primary(binding["source"])
    head = remote_head(repo)
    require(work.git(repo, "merge-base", original, verified) == original
            and work.git(repo, "merge-base", verified, head) == verified, "退役修复已不在主线")

    def tree(sha):
        rows = work.git(repo, "ls-tree", "-r", sha + ":" + work.SKILL.as_posix()).splitlines()
        return {name: meta.split()[2] for meta, name in (row.split("\t", 1) for row in rows)
                if meta.startswith("100644 blob ")}

    baseline = tree(verified)
    fixed = {name: baseline[name] for name in case["push_files"]}
    require(any(name.startswith(("scripts/", "templates/")) for name in fixed), "修复缺少运行文件")
    # Bound work on each pass. Never infer deployment from a later SHA alone.
    history = work.git(repo, "rev-list", "--first-parent", "--max-count=32", head, "^" + original + "^")
    matches, cache = {}, {}
    requested, checkout = set(releases.values()), None
    for sha in dict.fromkeys([verified, *history.splitlines()]):
        files = baseline if sha == verified else tree(sha)
        if not all(files.get(name) == oid for name, oid in fixed.items()):
            continue
        versions = _runtime_versions(repo, files, cache)
        found = requested & versions
        if requested - matches.keys() - found:
            # A Windows checkout may contain newly generated LF files among CRLF scripts.
            # Bind the live bytes to the committed tree without guessing per-file variants.
            if checkout is None:
                checkout = _checkout_versions(repo, requested)
            found.update(version for version, normalized in checkout.items() if normalized in versions)
        if found and work.git(repo, "merge-base", original, sha) == original:
            matches.update({version: sha for version in found})
        if requested <= matches.keys():
            return {aid: dict(release=version, commit=matches[version]) for aid, version in releases.items()}
    return None


def gate(binding, root, case, authorize, persist):
    try:
        result = advance(binding, root, case, authorize, persist)
    except ERRORS:
        result = "publication_retry"
    except (ValueError, TypeError, KeyError, AttributeError):
        result = "publication_blocked"
    if case.get("push"):
        case["push"]["status"] = result
    case.update(status="patch_pending", application=result)
    persist()
    return result == "ci_passed"
