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


def run_gh(*args: str, cwd: str | Path | None = None, timeout: int = 60, expect_json: bool = False) -> Any:
    cmd = [*_gh_prefix(), *args]
    max_attempts = 3 if _is_readonly_gh(args) else 1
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


class GitHubClient:
    """Repository-scoped GitHub Issues, PR, Labels, and Actions helper."""

    def __init__(self, repository: str, *, cwd: str | Path | None = None):
        self.repository = canonical_repo(repository)
        self.cwd = cwd

    def _call(self, *args: str, expect_json: bool = False, timeout: int = 60) -> Any:
        return run_gh(*args, cwd=self.cwd, timeout=timeout, expect_json=expect_json)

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
        to_create = []
        to_update = []
        unchanged = []
        for name, (color, description) in sorted(MANAGED_LABELS.items()):
            cur = existing.get(name)
            if cur is None:
                to_create.append(name)
                if apply:
                    self._call(
                        "label", "create", name,
                        "-R", self.repository,
                        "--color", color,
                        "--description", description,
                    )
            elif (cur.get("color") or "").lower() != color.lower() or (cur.get("description") or "") != description:
                to_update.append(name)
                if apply:
                    self._call(
                        "label", "edit", name,
                        "-R", self.repository,
                        "--color", color,
                        "--description", description,
                    )
            else:
                unchanged.append(name)
        return {"created": to_create, "updated": to_update, "unchanged": unchanged, "applied": apply}

    # --- Issues ---
    def list_issues(
        self,
        *,
        state: str = "open",
        labels: list[str] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        args = [
            "issue", "list", "-R", self.repository,
            "--state", state,
            "--limit", str(limit),
            "--json", "number,title,state,labels,assignees,author,createdAt,updatedAt,closedAt,url,body",
        ]
        for label in labels or ():
            args.extend(["--label", label])
        data = self._call(*args, expect_json=True)
        return [self._normalize_issue(item) for item in (data or [])]

    def get_issue(self, number: int) -> dict[str, Any]:
        data = self._call(
            "issue", "view", str(number), "-R", self.repository,
            "--json", "number,title,state,labels,assignees,author,createdAt,updatedAt,closedAt,url,body,comments",
            expect_json=True,
        )
        return self._normalize_issue(data)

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
            url = self._call(*args).splitlines()[-1].strip()
            number = int(url.rstrip("/").split("/")[-1])
            return self.get_issue(number)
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
        if len(args) > 5:
            self._call(*args)

    def close_issue(self, number: int, *, comment: str | None = None, reason: str = "completed") -> None:
        args = ["issue", "close", str(number), "-R", self.repository, "--reason", reason]
        if comment:
            args.extend(["--comment", comment])
        self._call(*args)

    def reopen_issue(self, number: int, *, comment: str | None = None) -> None:
        args = ["issue", "reopen", str(number), "-R", self.repository]
        if comment:
            args.extend(["--comment", comment])
        self._call(*args)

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
            self._call("issue", "comment", str(number), "-R", self.repository, "--body-file", str(tmp_path))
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
            url = self._call(
                "pr", "create", "-R", self.repository,
                "--head", head, "--base", base,
                "--title", title, "--body-file", str(tmp_path),
            ).splitlines()[-1].strip()
            number = int(url.rstrip("/").split("/")[-1])
            return self.get_pr(number)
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
