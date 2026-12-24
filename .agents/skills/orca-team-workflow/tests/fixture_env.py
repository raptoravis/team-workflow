"""Offline test fixtures: real local bare Git remote + clone, plus FakeGitHubClient & FakeOrcaClient."""

from __future__ import annotations

import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import MANAGED_LABELS, encode_meta_comment, format_utc, scope_digest
from state_store import default_runtime_state, save_config, save_ledger, save_runtime_state
from work_window import default_work_window_doc, save_work_window


def run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


class FakeGitHubClient:
    """In-memory GitHub Issues / Labels / PRs / Actions double matching GitHubClient's interface."""

    def __init__(self, repository: str = "acme/demo", *, bare_remote: Path | None = None):
        self.repository = repository
        self.bare_remote = bare_remote
        self.labels: dict[str, dict[str, str]] = {}
        self.issues: dict[int, dict[str, Any]] = {}
        self.prs: dict[int, dict[str, Any]] = {}
        self.workflow_runs: list[dict[str, Any]] = []
        self.reran_workflows: list[int] = []
        self._next_issue = 1
        self._next_pr = 100

    def auth_status(self) -> str:
        return "Logged in to github.com as test-user"

    def api(self, endpoint: str, *, method: str = "GET", expect_json: bool = True, timeout: int = 45) -> Any:
        ep = endpoint.strip("/")
        parts = ep.split("/")
        # repos/<owner>/<repo>
        if len(parts) == 3 and parts[0] == "repos" and method.upper() == "GET":
            return {"full_name": self.repository, "default_branch": "main"}
        # repos/<owner>/<repo>/git/ref/heads/<branch> or .../git/refs/heads/<branch>
        if len(parts) >= 6 and parts[0] == "repos" and parts[3] == "git" and parts[4] in ("ref", "refs") and parts[5] == "heads":
            from urllib.parse import unquote
            branch = unquote("/".join(parts[6:]))
            if self.bare_remote:
                proc = subprocess.run(
                    ["git", "-C", str(self.bare_remote), "rev-parse", "--verify", f"refs/heads/{branch}"],
                    capture_output=True, text=True, check=False,
                )
                if proc.returncode != 0:
                    raise RuntimeError("HTTP 404: Reference does not exist")
                sha = proc.stdout.strip()
                if method.upper() == "GET":
                    return {"ref": f"refs/heads/{branch}", "object": {"sha": sha}}
                if method.upper() == "DELETE":
                    run_git(self.bare_remote, "update-ref", "-d", f"refs/heads/{branch}")
                    return ""
            raise RuntimeError("HTTP 404: Not Found")
        raise RuntimeError(f"Unsupported fake gh api endpoint: {method} {endpoint}")

    def list_labels(self) -> list[dict[str, Any]]:
        return list(self.labels.values())

    def sync_managed_labels(self, *, apply: bool = False) -> dict[str, Any]:
        created, updated, unchanged = [], [], []
        for name, (color, desc) in sorted(MANAGED_LABELS.items()):
            cur = self.labels.get(name)
            if cur is None:
                created.append(name)
                if apply:
                    self.labels[name] = {"name": name, "color": color, "description": desc}
            elif cur["color"].lower() != color.lower() or cur["description"] != desc:
                updated.append(name)
                if apply:
                    self.labels[name] = {"name": name, "color": color, "description": desc}
            else:
                unchanged.append(name)
        return {"created": created, "updated": updated, "unchanged": unchanged, "applied": apply}

    def list_issues(
        self,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        limit: int = 200,
        include_body: bool = True,
    ) -> list[dict[str, Any]]:
        rows = []
        for item in self.issues.values():
            if state != "all" and item["state"].lower() != state.lower():
                continue
            if labels and not set(labels).issubset(set(item["label_names"])):
                continue
            copied = dict(item)
            if not include_body:
                copied.pop("body", None)
            rows.append(copied)
        return rows[:limit]

    def get_issue(self, number: int, *, refresh: bool = False) -> dict[str, Any]:
        if number not in self.issues:
            raise KeyError(f"Issue #{number} not found")
        return dict(self.issues[number])

    def hydrate_issue_bodies(
        self,
        issues: list[dict[str, Any]],
        *,
        predicate: Any = None,
        ignore_errors: bool = False,
    ) -> list[dict[str, Any]]:
        for row in issues:
            if not isinstance(row, dict) or row.get("number") is None:
                continue
            if isinstance(row.get("body"), str):
                continue
            if predicate is not None and not predicate(row):
                continue
            num = int(row["number"])
            if num in self.issues:
                row["body"] = self.issues[num].get("body", "")
            elif not ignore_errors:
                raise KeyError(f"Issue #{num} not found")
        return issues

    def create_issue(self, *, title: str, body: str, labels: list[str] | None = None, created_at: str | None = None) -> dict[str, Any]:
        num = self._next_issue
        self._next_issue += 1
        ts = created_at or format_utc(datetime.now(timezone.utc))
        row = {
            "number": num,
            "title": title,
            "body": body,
            "state": "OPEN",
            "label_names": list(labels or []),
            "labels": [{"name": n} for n in (labels or [])],
            "url": f"https://github.com/{self.repository}/issues/{num}",
            "createdAt": ts,
            "updatedAt": ts,
            "closedAt": None,
            "comments": [],
        }
        self.issues[num] = row
        return dict(row)

    def edit_issue_labels(self, number: int, *, add=(), remove=()) -> None:
        row = self.issues[number]
        lbls = [l for l in row["label_names"] if l not in set(remove)]
        for a in add:
            if a not in lbls:
                lbls.append(a)
        row["label_names"] = lbls
        row["labels"] = [{"name": n} for n in lbls]

    def close_issue(self, number: int, *, comment: str | None = None, reason: str = "completed") -> None:
        row = self.issues[number]
        row["state"] = "CLOSED"
        row["closedAt"] = format_utc(datetime.now(timezone.utc))
        if comment:
            self.comment_issue(number, comment)

    def reopen_issue(self, number: int, *, comment: str | None = None) -> None:
        row = self.issues[number]
        row["state"] = "OPEN"
        row["closedAt"] = None
        if comment:
            self.comment_issue(number, comment)

    def comment_issue(self, number: int, body: str, *, meta: dict[str, Any] | None = None) -> None:
        full_body = body.rstrip()
        if meta is not None:
            full_body = f"{full_body}\n\n{encode_meta_comment(meta)}" if full_body else encode_meta_comment(meta)
        row = self.issues[number]
        row.setdefault("comments", []).append({"body": full_body, "meta": meta})

    def list_prs(self, *, head: str | None = None, base: str | None = None, state: str = "all", limit: int = 50) -> list[dict[str, Any]]:
        out = []
        for pr in self.prs.values():
            if state != "all" and pr["state"].lower() != state.lower():
                continue
            if head and pr["headRefName"] != head:
                continue
            if base and pr["baseRefName"] != base:
                continue
            out.append(dict(pr))
        return out[:limit]

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        return dict(self.prs[pr_number])

    def create_pr(self, *, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        num = self._next_pr
        self._next_pr += 1
        head_oid = ""
        if self.bare_remote:
            head_oid = run_git(self.bare_remote, "rev-parse", f"refs/heads/{head}")
        pr = {
            "number": num,
            "title": title,
            "body": body,
            "state": "OPEN",
            "url": f"https://github.com/{self.repository}/pull/{num}",
            "headRefName": head,
            "baseRefName": base,
            "headRefOid": head_oid,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "statusCheckRollup": [],
            "mergeCommit": None,
        }
        self.prs[num] = pr
        return dict(pr)

    def merge_pr(self, pr_number: int, *, method: str = "merge", match_head_sha: str | None = None) -> str:
        pr = self.prs[pr_number]
        if match_head_sha and pr.get("headRefOid") and pr["headRefOid"] != match_head_sha:
            raise RuntimeError("Head SHA mismatch during merge")
        pr["state"] = "MERGED"
        pr["mergedAt"] = format_utc(datetime.now(timezone.utc))
        # Advance bare remote base branch if present.
        merge_oid = pr["headRefOid"]
        if self.bare_remote and pr["headRefOid"]:
            if method == "merge":
                run_git(self.bare_remote, "update-ref", f"refs/heads/{pr['baseRefName']}", pr["headRefOid"])
            merge_oid = run_git(self.bare_remote, "rev-parse", f"refs/heads/{pr['baseRefName']}")
        pr["mergeCommit"] = {"oid": merge_oid}
        return "Merged"

    def list_workflow_runs(self, *, branch: str | None = None, event: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        rows = [
            r for r in self.workflow_runs
            if (not branch or r.get("headBranch") == branch) and (not event or r.get("event") == event)
        ]
        return rows[:limit]

    def rerun_failed_workflow(self, run_id: int) -> str:
        self.reran_workflows.append(int(run_id))
        return "Rerunning"


class FakeOrcaClient:
    """In-memory Orca CLI double matching OrcaClient's interface."""

    def __init__(self, *, repo_path: str = "", repository: str = "acme/demo", bots: list[str] | None = None):
        self.repos = [
            {
                "id": "repo-fake-1",
                "path": repo_path,
                "gitRemoteIdentity": {"canonicalKey": f"github.com/{repository}"},
            }
        ]
        self.bots = [{"id": f"bot-{i}", "name": name, "agent": "codex"} for i, name in enumerate(bots or ["空明"], 1)]
        self.automations: dict[str, dict[str, Any]] = {}
        self.workers: dict[str, dict[str, Any]] = {}
        self.worker_outputs: dict[str, Any] = {}
        self.released_workers: list[str] = []
        self.denied_prompts: list[dict[str, Any]] = []
        self.removed_worktrees: list[dict[str, Any]] = []
        self.worktrees: list[dict[str, Any]] = []
        self.external_visibility: dict[str, str] = {}
        self.bot_posts: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []
        self.automation_runs: list[str] = []
        self._auto_seq = 1
        self._worker_seq = 1
        self._lock = threading.Lock()

    def status(self) -> dict[str, Any]:
        return {"app": {"running": True}, "runtime": {"reachable": True, "state": "ready"}}

    def repo_list(self) -> list[dict[str, Any]]:
        return list(self.repos)

    def installed_agents(self) -> list[dict[str, Any]]:
        return [{"id": "codex", "name": "Codex", "default": True}, {"id": "claude", "name": "Claude", "default": False}]

    def bot_list(self) -> list[dict[str, Any]]:
        return list(self.bots)

    def repo_set_external_worktree_visibility(self, repo_id: str, mode: str = "show") -> dict[str, Any]:
        self.external_visibility[repo_id] = mode
        return {"repoId": repo_id, "externalWorktreeVisibility": mode}

    def worktree_list(self, *, repo_id: str | None = None) -> list[dict[str, Any]]:
        return list(self.worktrees)

    def bot_post(self, message: str, *, bot: str | None = None) -> dict[str, Any]:
        rec = {"bot": bot, "message": message}
        self.bot_posts.append(rec)
        return rec

    def worktree_set(self, selector: str, **kwargs) -> dict[str, Any]:
        return {"selector": selector, **kwargs}

    def worktree_rm(
        self,
        selector: str,
        *,
        force: bool = False,
        delete_branch: bool = False,
        environment: str | None = None,
    ) -> dict[str, Any]:
        rec = {
            "removed": selector,
            "force": force,
            "delete_branch": delete_branch,
            "environment": environment,
        }
        self.removed_worktrees.append(rec)
        return rec

    def reference_add(self, selector: str, *urls: str) -> dict[str, Any]:
        return {"selector": selector, "urls": list(urls)}

    def automations_list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self.automations.values()]

    def automations_create(self, **kwargs) -> dict[str, Any]:
        with self._lock:
            aid = f"auto-{self._auto_seq}"
            self._auto_seq += 1
            row = {
                "id": aid,
                "name": kwargs["name"],
                "prompt": kwargs["prompt"],
                "trigger": kwargs.get("trigger"),
                "time": kwargs.get("time_hhmm"),
                "day": kwargs.get("day"),
                "timezone": kwargs.get("timezone"),
                "precheck": kwargs.get("precheck"),
                "workspace": kwargs.get("workspace"),
                "repo": kwargs.get("repo"),
                "base_branch": kwargs.get("base_branch"),
                "baseBranch": kwargs.get("base_branch"),
                "reuse_session": kwargs.get("reuse_session", False),
                "enabled": not kwargs.get("disabled", False),
                "status": "paused" if kwargs.get("disabled") else "active",
                "bot": kwargs.get("bot"),
                "provider": kwargs.get("provider"),
                "agentId": kwargs.get("provider"),
                "agent": kwargs.get("agent"),
                "model": kwargs.get("model"),
                "effort": kwargs.get("effort"),
            }
            self.automations[aid] = row
            return dict(row)

    def automations_edit(self, automation_id: str, **kwargs) -> dict[str, Any]:
        with self._lock:
            row = self.automations[automation_id]
            for bad_empty_key in ("provider", "agent", "model", "effort"):
                if kwargs.get(bad_empty_key) == "":
                    raise ValueError(f"FakeOrcaClient: empty string not allowed for {bad_empty_key!r}")
            for k, target_k in (
                ("name", "name"),
                ("prompt", "prompt"),
                ("trigger", "trigger"),
                ("time_hhmm", "time"),
                ("day", "day"),
                ("timezone", "timezone"),
                ("precheck", "precheck"),
                ("base_branch", "base_branch"),
                ("provider", "provider"),
            ):
                val = kwargs.get(k)
                if val is not None:
                    row[target_k] = val
            if kwargs.get("base_branch") is not None:
                row["baseBranch"] = kwargs["base_branch"]
            if kwargs.get("provider") is not None:
                row["agentId"] = kwargs["provider"]
            agent_val = kwargs.get("agent")
            if agent_val == "bot":
                row["agent"] = None
                row["model"] = None
                row["effort"] = None
            elif agent_val is not None:
                if agent_val != row.get("agent"):
                    row["model"] = None
                    row["effort"] = None
                row["agent"] = agent_val
            if kwargs.get("model") is not None:
                row["model"] = kwargs["model"]
            if kwargs.get("effort") is not None:
                row["effort"] = kwargs["effort"]
            if kwargs.get("enabled") is True:
                row["enabled"] = True
                row["status"] = "active"
            elif kwargs.get("enabled") is False:
                row["enabled"] = False
                row["status"] = "paused"
            return dict(row)

    def automations_remove(self, automation_id: str) -> dict[str, Any]:
        with self._lock:
            self.automations.pop(automation_id, None)
            return {"removed": automation_id}

    def automations_run(self, automation_id: str) -> dict[str, Any]:
        self.automation_runs.append(automation_id)
        return {"automationId": automation_id, "runId": f"run-{len(self.automation_runs)}"}

    def run_create(self, objective: str) -> dict[str, Any]:
        rid = f"orca-run-{len(self.runs) + 1}"
        rec = {"runId": rid, "objective": objective}
        self.runs.append(rec)
        return rec

    def worker_start(self, **kwargs) -> dict[str, Any]:
        worktree = kwargs.get("worktree")
        creates = worktree in ("new-child", "new-top-level")
        if not creates and any(kwargs.get(k) is not None for k in ("repo", "name", "base_branch", "setup")):
            raise ValueError("FakeOrcaClient: creation flags (repo, name, base_branch, setup) rejected for existing worktree")
        if kwargs.get("effort") and not kwargs.get("model"):
            raise ValueError("FakeOrcaClient: --effort requires --model")
        did = f"disp-{self._worker_seq}"
        self._worker_seq += 1
        ws_out = f"remote-ws-{self._worker_seq}" if (creates and kwargs.get("on_server")) else worktree
        rec = {
            "dispatchId": did,
            "state": "running",
            "liveness": "live",
            "agent": kwargs.get("agent"),
            "worktree": worktree,
            "workspace": ws_out,
            "name": kwargs.get("name"),
            "repo": kwargs.get("repo"),
            "base_branch": kwargs.get("base_branch"),
            "task_title": kwargs.get("task_title"),
            "spec": kwargs.get("spec"),
            "on_server": kwargs.get("on_server"),
            "model": kwargs.get("model"),
            "effort": kwargs.get("effort"),
        }
        self.workers[did] = rec
        return {"dispatchId": did, "state": "running", "workspace": ws_out}

    def worker_list(self, *, run_id: str | None = None, include_remote: bool = False) -> list[dict[str, Any]]:
        return list(self.workers.values())

    def worker_show(self, dispatch_id: str) -> dict[str, Any]:
        return dict(self.workers[dispatch_id])

    def worker_read(
        self,
        dispatch_id: str,
        *,
        source: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        stored = self.worker_outputs.get(dispatch_id, "")
        if isinstance(stored, dict):
            return stored
        # Return real Orca transcript structure by default so tests exercise real transcript extraction!
        return {
            "dispatchId": dispatch_id,
            "source": "transcript",
            "transcript": {
                "messages": [
                    {"role": "user", "blocks": [{"type": "text", "text": self.workers.get(dispatch_id, {}).get("spec", "")}]},
                    {"role": "assistant", "blocks": [{"type": "text", "text": str(stored)}]},
                ],
                "limited": False,
            },
        }

    def worker_release(self, dispatch_id: str) -> dict[str, Any]:
        self.released_workers.append(dispatch_id)
        if dispatch_id in self.workers:
            self.workers[dispatch_id]["terminalState"] = "released"
        return {"dispatchId": dispatch_id, "releaseState": "released"}

    def worker_deny(self, dispatch_id: str, prompt_id: str, reason: str) -> dict[str, Any]:
        rec = {"dispatchId": dispatch_id, "promptId": prompt_id, "reason": reason}
        self.denied_prompts.append(rec)
        if dispatch_id in self.workers:
            self.workers[dispatch_id].pop("observation", None)
        return rec

    def automations_runs(self, automation_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        return list(getattr(self, "automation_run_history", {}).get(automation_id, []))[:limit]


def create_test_repo(tmp_root: Path, *, repository: str = "acme/demo", branch: str = "main") -> tuple[Path, Path, Path]:
    """Create a real bare origin repo + local working clone + state dir with an initial commit."""
    bare = (tmp_root / "origin.git").resolve()
    work = (tmp_root / "repo").resolve()
    state = (tmp_root / "state").resolve()
    bare.mkdir(parents=True)
    run_git(bare, "init", "--bare", "--initial-branch", branch)
    subprocess.run(["git", "clone", str(bare), str(work)], check=True, capture_output=True, text=True)
    # Set origin URL to fake github URL? Keep local bare as pushurl so real pushes work while origin matches repository!
    run_git(work, "remote", "set-url", "origin", f"https://github.com/{repository}.git")
    run_git(work, "config", f"url.{bare.as_uri()}.insteadOf", f"https://github.com/{repository}.git")
    run_git(work, "checkout", "-B", branch)
    (work / "README.md").write_text("# Demo\n", encoding="utf-8")
    run_git(work, "add", "README.md")
    run_git(work, "commit", "-m", "init")
    run_git(work, "push", "-u", "origin", branch)
    run_git(bare, "symbolic-ref", "HEAD", f"refs/heads/{branch}")
    state.mkdir(parents=True)
    return bare, work, state


def seed_installation(
    state: Path,
    repo: Path,
    *,
    repository: str = "acme/demo",
    branch: str = "main",
    merge_policy: str = "auto",
    ci_mode: str = "configured",
    ci_checks: list[str] | None = None,
    verify_commit: str = "allow",
    verify_push: str = "allow",
    verify_merge: str = "allow",
    scan_publish: str = "split",
    test_publish: str = "deny",
) -> dict[str, Any]:
    scope = scope_digest(repository, branch, "default")
    config = {
        "version": 1,
        "repository": repository,
        "repo_dir": str(repo.resolve()),
        "branch": branch,
        "set_id": "default",
        "scope": scope,
        "state_dir": str(state.resolve()),
        "worktree_root": str((state.parent / "worktrees").resolve()),
        "tech_lead": "alice",
        "bot_name": "空明",
        "default_agent": "codex",
        "orca_repo_id": "repo-fake-1",
        "role_models": {},
        "concurrency": {"dev": 2, "review": 2, "verify": 2, "qa": 2},
        "ci_policy": {"ci_mode": ci_mode, "ci_checks": ci_checks if ci_checks is not None else ["CI / test"]},
        "merge_policy": merge_policy,
        "merge_method": "merge",
        "verify_git_authorization": {
            "commit": verify_commit,
            "push": verify_push,
            "merge": verify_merge,
            "ci_branch": "manual",
            "optimization": {"commit": "deny", "push": "deny", "merge": "deny"},
        },
        "scan_publish": scan_publish,
        "test_publish": test_publish,
        "enable_qa": True,
        "generalbot": True,
        "general_notify": False,
        "excluded_labels": ["ai-fix"],
    }
    save_config(state, config)
    save_ledger(state, {"version": 1, "labels": list(MANAGED_LABELS.keys()), "automations": {}})
    save_runtime_state(state, default_runtime_state(scope))
    save_work_window(state, default_work_window_doc())
    return config
