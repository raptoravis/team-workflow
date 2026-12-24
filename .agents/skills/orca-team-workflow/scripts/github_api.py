"""GitHub CLI (gh) wrapper for Issues, Labels, Pull Requests, Checks, and Actions runs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from contracts import MANAGED_LABELS, canonical_repo, encode_meta_comment, is_transient_network_error
from session_cache import current_session, parallel_calls, parallel_reads

_TRANSIENT_WRITE_BACKOFF = (0.5, 1.5)
_ISSUE_BASE_FIELDS = "number,title,state,labels,assignees,author,createdAt,updatedAt,closedAt,url"
_ISSUE_FULL_FIELDS = f"{_ISSUE_BASE_FIELDS},body"


class GitHubApiError(RuntimeError):
    """Raised when a gh CLI command fails."""


def _gh_prefix() -> list[str]:
    override = (os.environ.get("OTW_GH_COMMAND") or "").strip()
    if override:
        if override.endswith(".py") and Path(override).is_file():
            return [sys.executable, override]
        return [override]
    return ["gh"]


def _is_readonly_gh(args: tuple[str, ...]) -> bool:
    if len(args) < 2:
        return False
    return args[:2] in (
        ("auth", "status"),
        ("label", "list"),
        ("issue", "list"),
        ("issue", "view"),
        ("pr", "list"),
        ("pr", "view"),
        ("pr", "checks"),
        ("run", "list"),
        ("run", "view"),
    )


def _extract_gh_repo(args: tuple[str, ...]) -> str:
    for idx, token in enumerate(args):
        if token in ("-R", "--repo") and idx + 1 < len(args):
            return args[idx + 1].casefold()
        if token.startswith("--repo="):
            return token.split("=", 1)[1].casefold()
    return ""


def _gh_read_namespace(args: tuple[str, ...]) -> str | None:
    if not _is_readonly_gh(args):
        return None
    if args[:2] == ("auth", "status"):
        return "gh:auth"
    repo = _extract_gh_repo(args)
    return f"gh:{repo}:{args[0]}"


def _invalidate_gh_session(session: Any, args: tuple[str, ...]) -> None:
    if not args:
        session.invalidate_prefix("gh:")
        return
    res = args[0]
    sub = args[1] if len(args) > 1 else ""
    repo = _extract_gh_repo(args)
    if res == "label":
        session.invalidate(f"gh:{repo}:label")
    elif res == "issue":
        target = args[2] if sub in ("edit", "close", "reopen", "comment") and len(args) >= 3 and not args[2].startswith("-") else None
        ns = f"gh:{repo}:issue"
        if target is not None:
            session.invalidate(
                ns,
                predicate=lambda k: (
                    k[3][:2] == ("issue", "list")
                    or (k[3][:2] == ("issue", "view") and k[3][2:3] == (target,))
                ),
            )
        else:
            session.invalidate(ns)
    elif res == "pr":
        target = args[2] if sub in ("merge", "edit", "close", "comment") and len(args) >= 3 and not args[2].startswith("-") else None
        ns = f"gh:{repo}:pr"
        if target is not None:
            session.invalidate(
                ns,
                predicate=lambda k: (
                    k[3][:2] == ("pr", "list")
                    or (k[3][:2] in (("pr", "view"), ("pr", "checks")) and k[3][2:3] == (target,))
                ),
            )
        else:
            session.invalidate(ns)
        if sub == "merge":
            session.invalidate(f"gh:{repo}:issue")
            with session.lock:
                session.git_fetched.clear()
    elif res == "run":
        session.invalidate(f"gh:{repo}:run")
    else:
        session.invalidate_prefix("gh:")


def run_gh(*args: str, cwd: str | Path | None = None, timeout: int = 60, expect_json: bool = False) -> Any:
    prefix = _gh_prefix()
    cmd = [*prefix, *args]
    max_attempts = 3 if _is_readonly_gh(args) else 1

    def invoke() -> Any:
        proc: subprocess.CompletedProcess[str] | None = None
        for attempt in range(max_attempts):
            if attempt > 0:
                time.sleep(0.5 * attempt)
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(cwd) if cwd else None,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                )
            except FileNotFoundError as exc:
                raise GitHubApiError("gh CLI is not installed or not in PATH") from exc
            except subprocess.TimeoutExpired as exc:
                if attempt + 1 < max_attempts:
                    continue
                raise GitHubApiError(f"gh command timed out after {timeout}s") from exc

            if proc.returncode == 0:
                break
            err_msg = (proc.stderr or proc.stdout or "").strip()
            if attempt + 1 >= max_attempts or not is_transient_network_error(err_msg):
                break

        assert proc is not None
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            raise GitHubApiError(stderr or stdout or f"gh exited with status {proc.returncode}")
        if expect_json:
            if not stdout:
                return None
            try:
                return json.loads(stdout)
            except json.JSONDecodeError as exc:
                raise GitHubApiError(f"Invalid JSON from gh: {stdout[:200]}") from exc
        return stdout

    session = current_session()
    if session is None:
        return invoke()

    namespace = _gh_read_namespace(args)
    if namespace is None:
        _invalidate_gh_session(session, args)
        try:
            return invoke()
        finally:
            _invalidate_gh_session(session, args)

    repo_key = _extract_gh_repo(args)
    cwd_key = "" if repo_key else (str(Path(cwd).resolve()) if cwd else "")
    cache_key = ("gh", tuple(prefix), cwd_key, args, bool(expect_json))
    return session.cached_call(namespace, cache_key, invoke)


class GitHubClient:
    """Repository-scoped GitHub Issues, PR, Labels, and Actions helper."""

    def __init__(self, repository: str, *, cwd: str | Path | None = None):
        self.repository = canonical_repo(repository)
        self.cwd = cwd

    def _call(self, *args: str, expect_json: bool = False, timeout: int = 60) -> Any:
        return run_gh(*args, cwd=self.cwd, timeout=timeout, expect_json=expect_json)

    def _invalidate_issue_cache(self, number: int | None = None) -> None:
        session = current_session()
        if session is None:
            return
        ns = f"gh:{self.repository.casefold()}:issue"
        if number is not None:
            target = str(number)
            session.invalidate(
                ns,
                predicate=lambda k: (
                    k[3][:2] == ("issue", "list")
                    or (k[3][:2] == ("issue", "view") and k[3][2:3] == (target,))
                ),
            )
        else:
            session.invalidate(ns)

    def api(self, endpoint: str, *, method: str = "GET", expect_json: bool = True, timeout: int = 45) -> Any:
        args = ["api"]
        if method.upper() != "GET":
            args.extend(["-X", method.upper()])
        args.append(endpoint)
        return self._call(*args, expect_json=expect_json, timeout=timeout)

    def auth_status(self) -> str:
        return self._call("auth", "status")

    # --- Labels ---
    def list_labels(self) -> list[dict[str, Any]]:
        data = self._call(
            "label", "list", "-R", self.repository, "--limit", "500",
            "--json", "name,color,description",
            expect_json=True,
        )
        return list(data or [])

    def sync_managed_labels(self, *, apply: bool = False) -> dict[str, Any]:
        existing = {row["name"]: row for row in self.list_labels()}
        to_create: list[str] = []
        to_update: list[str] = []
        unchanged: list[str] = []
        write_jobs: dict[str, Any] = {}
        for name, (color, description) in sorted(MANAGED_LABELS.items()):
            cur = existing.get(name)
            if cur is None:
                to_create.append(name)
                if apply:
                    write_jobs[f"create:{name}"] = (
                        lambda _n=name, _c=color, _d=description: self._call(
                            "label", "create", _n,
                            "-R", self.repository,
                            "--color", _c,
                            "--description", _d,
                        )
                    )
            elif (cur.get("color") or "").lower() != color.lower() or (cur.get("description") or "") != description:
                to_update.append(name)
                if apply:
                    write_jobs[f"edit:{name}"] = (
                        lambda _n=name, _c=color, _d=description: self._call(
                            "label", "edit", _n,
                            "-R", self.repository,
                            "--color", _c,
                            "--description", _d,
                        )
                    )
            else:
                unchanged.append(name)
        if apply and write_jobs:
            parallel_calls(write_jobs)
        return {"created": to_create, "updated": to_update, "unchanged": unchanged, "applied": apply}

    # --- Issues ---
    def list_issues(
        self,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        limit: int = 200,
        include_body: bool = True,
    ) -> list[dict[str, Any]]:
        fields = _ISSUE_FULL_FIELDS if include_body else _ISSUE_BASE_FIELDS
        args = [
            "issue", "list", "-R", self.repository,
            "--state", state,
            "--limit", str(limit),
            "--json", fields,
        ]
        for label in labels or ():
            args.extend(["--label", label])
        data = self._call(*args, expect_json=True)
        return [self._normalize_issue(item) for item in (data or [])]

    def get_issue(self, number: int, *, refresh: bool = False) -> dict[str, Any]:
        if refresh:
            self._invalidate_issue_cache(number)
        data = self._call(
            "issue", "view", str(number), "-R", self.repository,
            "--json", "number,title,state,labels,assignees,author,createdAt,updatedAt,closedAt,url,body,comments",
            expect_json=True,
        )
        return self._normalize_issue(data)

    def hydrate_issue_bodies(
        self,
        issues: list[dict[str, Any]],
        *,
        predicate: Any = None,
        ignore_errors: bool = False,
    ) -> list[dict[str, Any]]:
        """Fill missing issue `body` fields on demand via concurrent `get_issue` calls."""
        by_num: dict[int, list[dict[str, Any]]] = {}
        for row in issues:
            if not isinstance(row, dict) or row.get("number") is None:
                continue
            if isinstance(row.get("body"), str):
                continue
            if predicate is not None and not predicate(row):
                continue
            by_num.setdefault(int(row["number"]), []).append(row)
        if not by_num:
            return issues

        def _fetch(num: int) -> dict[str, Any] | None:
            try:
                return self.get_issue(num)
            except Exception:
                if ignore_errors:
                    return None
                raise

        fetched = parallel_reads({num: (lambda _n=num: _fetch(_n)) for num in by_num})
        for num, group in by_num.items():
            detail = fetched.get(num)
            if isinstance(detail, dict):
                body = detail.get("body") if isinstance(detail.get("body"), str) else ""
                comments = detail.get("comments")
                for row in group:
                    row["body"] = body
                    if isinstance(comments, list) and "comments" not in row:
                        row["comments"] = comments
        return issues

    def create_issue(self, *, title: str, body: str, labels: list[str] | None = None) -> dict[str, Any]:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="otw-issue-", suffix=".md", delete=False
            ) as handle:
                handle.write(body)
                tmp_path = Path(handle.name)
            args = ["issue", "create", "-R", self.repository, "--title", title, "--body-file", str(tmp_path)]
            for label in labels or ():
                args.extend(["--label", label])
            created_number: int | None = None
            last_exc: Exception | None = None
            for attempt in range(len(_TRANSIENT_WRITE_BACKOFF) + 1):
                try:
                    url = self._call(*args).splitlines()[-1].strip()
                    created_number = int(url.rstrip("/").split("/")[-1])
                    break
                except GitHubApiError as exc:
                    last_exc = exc
                    if attempt >= len(_TRANSIENT_WRITE_BACKOFF) or not is_transient_network_error(exc):
                        raise
                    time.sleep(_TRANSIENT_WRITE_BACKOFF[attempt])
                    self._invalidate_issue_cache()
                    try:
                        recent = self.list_issues(state="open", limit=50, include_body=True)
                        match = next(
                            (
                                r for r in recent
                                if r.get("title") == title and (r.get("body") or "").strip() == (body or "").strip()
                            ),
                            None,
                        )
                        if match is not None:
                            created_number = int(match["number"])
                            break
                    except Exception:
                        pass
            if created_number is None:
                assert last_exc is not None
                raise last_exc
            return self.get_issue(created_number)
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def edit_issue_labels(
        self,
        number: int,
        *,
        add: list[str] | tuple[str, ...] = (),
        remove: list[str] | tuple[str, ...] = (),
    ) -> None:
        args = ["issue", "edit", str(number), "-R", self.repository]
        for label in add:
            args.extend(["--add-label", label])
        for label in remove:
            args.extend(["--remove-label", label])
        if len(args) <= 5:
            return
        add_set = set(add)
        rem_set = set(remove)
        for attempt in range(len(_TRANSIENT_WRITE_BACKOFF) + 1):
            try:
                self._call(*args)
                return
            except GitHubApiError as exc:
                if attempt >= len(_TRANSIENT_WRITE_BACKOFF) or not is_transient_network_error(exc):
                    raise
                time.sleep(_TRANSIENT_WRITE_BACKOFF[attempt])
                try:
                    fresh = self.get_issue(number, refresh=True)
                    cur = set(fresh.get("label_names") or ())
                    if add_set.issubset(cur) and cur.isdisjoint(rem_set):
                        return
                except Exception:
                    pass

    def close_issue(self, number: int, *, comment: str | None = None, reason: str = "completed") -> None:
        args = ["issue", "close", str(number), "-R", self.repository, "--reason", reason]
        if comment:
            args.extend(["--comment", comment])
        for attempt in range(len(_TRANSIENT_WRITE_BACKOFF) + 1):
            try:
                self._call(*args)
                return
            except GitHubApiError as exc:
                if attempt >= len(_TRANSIENT_WRITE_BACKOFF) or not is_transient_network_error(exc):
                    raise
                time.sleep(_TRANSIENT_WRITE_BACKOFF[attempt])
                try:
                    fresh = self.get_issue(number, refresh=True)
                    if fresh.get("state") == "CLOSED":
                        return
                except Exception:
                    pass

    def reopen_issue(self, number: int, *, comment: str | None = None) -> None:
        args = ["issue", "reopen", str(number), "-R", self.repository]
        if comment:
            args.extend(["--comment", comment])
        for attempt in range(len(_TRANSIENT_WRITE_BACKOFF) + 1):
            try:
                self._call(*args)
                return
            except GitHubApiError as exc:
                if attempt >= len(_TRANSIENT_WRITE_BACKOFF) or not is_transient_network_error(exc):
                    raise
                time.sleep(_TRANSIENT_WRITE_BACKOFF[attempt])
                try:
                    fresh = self.get_issue(number, refresh=True)
                    if fresh.get("state") == "OPEN":
                        return
                except Exception:
                    pass

    def comment_issue(self, number: int, body: str, *, meta: dict[str, Any] | None = None) -> None:
        full_body = body.rstrip()
        if meta is not None:
            full_body = f"{full_body}\n\n{encode_meta_comment(meta)}" if full_body else encode_meta_comment(meta)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="otw-comment-", suffix=".md", delete=False
            ) as handle:
                handle.write(full_body)
                tmp_path = Path(handle.name)
            for attempt in range(len(_TRANSIENT_WRITE_BACKOFF) + 1):
                try:
                    self._call("issue", "comment", str(number), "-R", self.repository, "--body-file", str(tmp_path))
                    return
                except GitHubApiError as exc:
                    if attempt >= len(_TRANSIENT_WRITE_BACKOFF) or not is_transient_network_error(exc):
                        raise
                    time.sleep(_TRANSIENT_WRITE_BACKOFF[attempt])
                    try:
                        fresh = self.get_issue(number, refresh=True)
                        if any((c.get("body") or "").strip() == full_body.strip() for c in (fresh.get("comments") or ())):
                            return
                    except Exception:
                        pass
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    # --- Pull Requests ---
    def list_prs(self, *, head: str | None = None, base: str | None = None, state: str = "all", limit: int = 50) -> list[dict[str, Any]]:
        args = [
            "pr", "list", "-R", self.repository,
            "--state", state, "--limit", str(limit),
            "--json", "number,title,state,url,headRefName,baseRefName,headRefOid,mergeable,mergeStateStatus,mergedAt,mergeCommit,createdAt,updatedAt",
        ]
        if head:
            args.extend(["--head", head])
        if base:
            args.extend(["--base", base])
        return list(self._call(*args, expect_json=True) or [])

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        return self._call(
            "pr", "view", str(pr_number), "-R", self.repository,
            "--json", "number,title,state,url,headRefName,baseRefName,headRefOid,mergeable,mergeStateStatus,mergedAt,mergeCommit,statusCheckRollup,reviewDecision",
            expect_json=True,
        )

    def create_pr(self, *, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="otw-pr-", suffix=".md", delete=False
            ) as handle:
                handle.write(body)
                tmp_path = Path(handle.name)
            created_number: int | None = None
            last_exc: Exception | None = None
            for attempt in range(len(_TRANSIENT_WRITE_BACKOFF) + 1):
                try:
                    url = self._call(
                        "pr", "create", "-R", self.repository,
                        "--head", head, "--base", base,
                        "--title", title, "--body-file", str(tmp_path),
                    ).splitlines()[-1].strip()
                    created_number = int(url.rstrip("/").split("/")[-1])
                    break
                except GitHubApiError as exc:
                    last_exc = exc
                    if attempt >= len(_TRANSIENT_WRITE_BACKOFF) or not is_transient_network_error(exc):
                        raise
                    time.sleep(_TRANSIENT_WRITE_BACKOFF[attempt])
                    session = current_session()
                    if session is not None:
                        session.invalidate(f"gh:{self.repository.casefold()}:pr")
                    try:
                        found = self.list_prs(head=head, base=base, state="open")
                        if found:
                            created_number = int(found[0]["number"])
                            break
                    except Exception:
                        pass
            if created_number is None:
                assert last_exc is not None
                raise last_exc
            return self.get_pr(created_number)
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def merge_pr(self, pr_number: int, *, method: str = "merge", match_head_sha: str | None = None) -> str:
        flag = {"merge": "--merge", "squash": "--squash", "rebase": "--rebase"}.get(method)
        if not flag:
            raise ValueError(f"Unsupported merge method: {method!r}")
        args = ["pr", "merge", str(pr_number), "-R", self.repository, flag]
        if match_head_sha:
            args.extend(["--match-head-commit", match_head_sha])
        return self._call(*args, timeout=90)

    # --- Actions / Workflow Runs ---
    def list_workflow_runs(self, *, branch: str | None = None, event: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        args = [
            "run", "list", "-R", self.repository, "--limit", str(limit),
            "--json", "databaseId,displayTitle,name,headBranch,headSha,event,status,conclusion,url,createdAt,updatedAt",
        ]
        if branch:
            args.extend(["--branch", branch])
        if event:
            args.extend(["--event", event])
        return list(self._call(*args, expect_json=True) or [])

    def rerun_failed_workflow(self, run_id: int) -> str:
        return self._call("run", "rerun", str(run_id), "-R", self.repository, "--failed", timeout=60)

    @staticmethod
    def _normalize_issue(raw: dict[str, Any]) -> dict[str, Any]:
        item = dict(raw or {})
        labels = item.get("labels") or []
        item["label_names"] = [
            lbl["name"] if isinstance(lbl, dict) else str(lbl)
            for lbl in labels
        ]
        item["state"] = (item.get("state") or "OPEN").upper()
        return item
