"""Multica 0.15 JSON interface. Use a dedicated, fixed CLI profile."""

import copy
import functools
import json
import os
import re
import subprocess
import sys
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from pathlib import Path

if sys.platform == "win32":
    os.environ.setdefault("GODEBUG", "tlsmlkem=0")

workspace_id = ContextVar("workspace_id", default=None)
profile = ContextVar("profile", default=None)
_api_session = ContextVar("api_session", default=None)

# A failed handshake must never replay a mutation (even after a lost response).
_RETRYABLE_READS = {
    ("agent", "get"), ("agent", "list"), ("agent", "tasks"), ("agent", "env", "get"),
    ("autopilot", "get"), ("autopilot", "list"), ("autopilot", "runs"),
    ("issue", "get"), ("issue", "list"), ("issue", "runs"), ("issue", "timeline"), ("issue", "comment", "list"),
    ("issue", "run-messages"),
    ("runtime", "list"), ("runtime", "profile", "list"),
    ("workspace", "get"), ("workspace", "member", "list"), ("workspace", "list"),
    ("project", "get"), ("project", "list"), ("project", "workflow", "get"),
    ("workflow", "get"), ("workflow", "list"),
    ("user", "profile", "get"),
    ("label", "list"), ("view", "get"), ("view", "list"),
}

_SESSION_CACHEABLE_READS = {
    ("workspace", "list"), ("workspace", "get"), ("workspace", "member", "list"),
    ("user", "profile", "get"),
    ("project", "list"), ("project", "get"), ("project", "workflow", "get"),
    ("runtime", "list"), ("runtime", "profile", "list"),
    ("agent", "list"), ("agent", "get"),
    ("autopilot", "list"), ("autopilot", "get"),
    ("label", "list"),
    ("view", "list"), ("view", "get"),
    ("workflow", "list"), ("workflow", "get"),
    ("issue", "get"),
}


def _mutation_target(args, *, nested=()):
    """Extract the target resource ID from flat or nested CLI mutation args."""
    idx = 3 if len(args) >= 2 and args[1] in nested else 2
    target = args[idx] if len(args) > idx else None
    return None if not target or target.startswith("-") else target


class ApiSession:
    """Thread-safe per-run read cache with single-flight deduplication and write invalidation."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {}
        self.inflight = {}
        self.versions = defaultdict(int)
        self.project_issues = {}
        self.git_fetched = set()
        self.common_dir = {}
        self.worktrees = {}
        self.worktrees_verified = {}
        self.catalog_summaries = {}
        self.repo_ids = {}
        self.toplevels = {}
        self.checked_branches = set()

    def invalidate_for(self, args):
        res = args[0] if args else ""
        with self.lock:
            self.versions[res] += 1
            if res == "agent":
                target = _mutation_target(args, nested=("env",))
                for k in [k for k in self.cache if k[2][:2] == ("agent", "list") or (
                    k[2][:2] == ("agent", "get") and (target is None or k[2][2:3] == (target,))
                )]:
                    self.cache.pop(k, None)
            elif res == "autopilot":
                target = _mutation_target(args)
                for k in [k for k in self.cache if k[2][:2] == ("autopilot", "list") or (
                    k[2][:2] == ("autopilot", "get") and (target is None or k[2][2:3] == (target,))
                )]:
                    self.cache.pop(k, None)
            elif res == "issue":
                self.project_issues.clear()
                target = _mutation_target(args, nested=("comment", "label", "metadata"))
                for k in [k for k in self.cache if k[2][:2] == ("issue", "get") and (
                    target is None or k[2][2:3] == (target,)
                )]:
                    self.cache.pop(k, None)
            elif res == "label":
                self.versions["view"] += 1
                for k in [k for k in self.cache if k[2][:1] in (("label",), ("view",))]:
                    self.cache.pop(k, None)
            elif res == "view":
                for k in [k for k in self.cache if k[2][:1] == ("view",)]:
                    self.cache.pop(k, None)
            elif res in ("workflow", "project"):
                self.versions["workflow"] += 1
                self.versions["project"] += 1
                for k in [k for k in self.cache if k[2][:1] in (("workflow",), ("project",))]:
                    self.cache.pop(k, None)
            elif res in ("runtime", "workspace"):
                for k in [k for k in self.cache if k[2][:1] == (res,)]:
                    self.cache.pop(k, None)
            else:
                self.cache.clear()
                self.project_issues.clear()


def restore_api_context(fn):
    """Run ``fn`` and restore the workspace/profile ContextVars it set."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        ws_token = workspace_id.set(workspace_id.get())
        prof_token = profile.set(profile.get())
        try:
            return fn(*args, **kwargs)
        finally:
            profile.reset(prof_token)
            workspace_id.reset(ws_token)
    return wrapper


def current_session():
    return _api_session.get()


@contextmanager
def uncached_reads():
    """Keep live authorization checks separate from the caller's preview cache."""
    token = _api_session.set(None)
    try:
        yield
    finally:
        _api_session.reset(token)


@contextmanager
def api_session():
    existing = _api_session.get()
    if existing is not None:
        yield existing
        return
    session = ApiSession()
    token = _api_session.set(session)
    try:
        yield session
    finally:
        _api_session.reset(token)


def parallel_calls(jobs, *, max_workers=8):
    """Run independent tasks concurrently with isolated ContextVar copies."""
    if len(jobs) < 2:
        return {key: copy_context().run(job) for key, job in jobs.items()}
    pool = ThreadPoolExecutor(max_workers=min(len(jobs), max_workers))
    try:
        pending = {key: pool.submit(copy_context().run, job) for key, job in jobs.items()}
        results = {key: future.result() for key, future in pending.items()}
    except BaseException:
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)
        return results


def parallel_reads(jobs, *, max_workers=8):
    """One independent context per read. Never schedule writes on this executor."""
    return parallel_calls(jobs, max_workers=max_workers)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def cli_command(*args, json_output=True):
    prof = ["--profile", profile.get()] if profile.get() else []
    scope = ["--workspace-id", workspace_id.get()] if workspace_id.get() else []
    return ["multica", *prof, *scope, *args, *(["--output", "json"] if json_output else [])]


def check_command_length(command):
    # CreateProcessW counts UTF-16 code units, including quoting and the terminating NUL.
    if sys.platform == "win32" and len(subprocess.list2cmdline(command).encode("utf-16-le")) // 2 >= 32767:
        raise ValueError("Multica command exceeds the Windows command-line limit (32767 UTF-16 units including NUL)")


_TRANSIENT_READ_ERRORS = (
    "tls handshake timed out",
    "tls handshake timeout",
    "ssl/tls",
    "schannel",
    "could not reach the multica server",
    "connection reset",
    "connection refused",
    "unexpected eof",
    "i/o timeout",
    "timed out",
    "500 internal server error",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "429 too many requests",
    "too many requests",
    "rate limit",
    "remote end hung up",
)
_TRANSIENT_READ_BACKOFF = (0.3, 1.0, 2.5)


def is_transient_transport_error(text):
    lower = str(text or "").strip().lower()
    if not lower:
        return False
    if lower.endswith(" eof") or lower == "eof":
        return True
    return any(marker in lower for marker in _TRANSIENT_READ_ERRORS)


def cli(*args, stdin=None, json_output=True):
    import time

    command = cli_command(*args, json_output=json_output)
    check_command_length(command)
    kwargs = {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    retryable = stdin is None and (args[:2] in _RETRYABLE_READS or args[:3] in _RETRYABLE_READS)
    session = _api_session.get()
    cacheable = bool(
        session is not None
        and stdin is None
        and json_output
        and (args[:2] in _SESSION_CACHEABLE_READS or args[:3] in _SESSION_CACHEABLE_READS)
    )

    def invoke():
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=60, **kwargs)
        if result.returncode and retryable:
            for delay in _TRANSIENT_READ_BACKOFF:
                if not is_transient_transport_error(result.stderr):
                    break
                time.sleep(delay)
                result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=60, **kwargs)
                if not result.returncode:
                    break
        if result.returncode:
            raise RuntimeError(f"{args[:2]}: {result.stderr.strip()}")
        if args[:2] in (("issue", "timeline"), ("issue", "run-messages")) and json_output and (result.stderr or "").strip():
            # A capped history can exit successfully with its truncation warning on stderr.
            raise ValueError("Issue history returned warnings and may be incomplete")
        if not json_output:
            return result.stdout.strip()
        return json.loads(result.stdout) if result.stdout.strip() else None

    if session is None:
        return invoke()

    if not cacheable:
        if not retryable:
            session.invalidate_for(args)
            try:
                return invoke()
            finally:
                session.invalidate_for(args)
        return invoke()

    key = (profile.get(), workspace_id.get(), args)
    res = args[0] if args else ""
    while True:
        leader = False
        with session.lock:
            if key in session.cache:
                return copy.deepcopy(session.cache[key])
            entry = session.inflight.get(key)
            if entry is None:
                event = threading.Event()
                entry = {"event": event, "value": None, "error": None, "ver": session.versions[res]}
                session.inflight[key] = entry
                leader = True
        if not leader:
            entry["event"].wait()
            if entry["error"] is not None:
                raise entry["error"]
            # If a concurrent mutation invalidated during flight, retry fresh.
            with session.lock:
                if key in session.cache:
                    return copy.deepcopy(session.cache[key])
            continue
        try:
            data = invoke()
            with session.lock:
                current = session.versions[res] == entry["ver"]
                if current:
                    session.cache[key] = copy.deepcopy(data)
                    if isinstance(data, list):
                        if args == ("agent", "list"):
                            for item in data:
                                if (isinstance(item, dict) and item.get("id")
                                        and "custom_args" in item and "invocation_targets" in item
                                        and isinstance(item.get("instructions"), str)):
                                    session.cache[(key[0], key[1], ("agent", "get", item["id"]))] = copy.deepcopy(item)
                        elif args == ("view", "list"):
                            for item in data:
                                if (isinstance(item, dict) and item.get("id")
                                        and "query" in item and "scope_id" in item):
                                    session.cache[(key[0], key[1], ("view", "get", item["id"]))] = copy.deepcopy(item)
                        elif args == ("workflow", "list"):
                            for item in data:
                                if isinstance(item, dict) and item.get("id") and "steps" in item:
                                    session.cache[(key[0], key[1], ("workflow", "get", item["id"]))] = copy.deepcopy(item)
            entry["value"] = data
            # The leader must obey the same invalidation rule as its waiters.
            # A concurrent write can change ownership or permissions while a
            # read is in flight; neither caller may act on that old snapshot.
            if current:
                return data
        except BaseException as exc:
            entry["error"] = exc
            raise
        finally:
            with session.lock:
                if session.inflight.get(key) is entry:
                    session.inflight.pop(key, None)
            entry["event"].set()


_REAL_CLI = cli


def is_real_cli(fn):
    if fn is _REAL_CLI or getattr(fn, "_is_real_cli", False) is True:
        return True
    owner = getattr(fn, "__self__", None)
    if owner is not None and getattr(fn, "__name__", "") == "cli" and hasattr(owner, "_cli"):
        inner = getattr(owner, "_cli")
        return inner is None or is_real_cli(inner)
    return False


def _hydrate_text_field(rows, api, *, field, resource, predicate=None, fetcher=None, parallel=None):
    by_id = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        rid = row.get("id")
        if not rid or isinstance(row.get(field), str):
            continue
        if predicate is not None and not predicate(row):
            continue
        by_id.setdefault(rid, []).append(row)
    if not by_id:
        return rows
    read = fetcher or (lambda rid: api(resource, "get", rid))
    use_parallel = is_real_cli(api) if parallel is None else bool(parallel)
    if use_parallel and len(by_id) > 1:
        fetched = parallel_reads({rid: (lambda i=rid: read(i)) for rid in by_id})
    else:
        fetched = {rid: read(rid) for rid in by_id}
    for rid, group in by_id.items():
        detail = fetched.get(rid)
        if isinstance(detail, dict):
            value = detail.get(field)
            text = value if isinstance(value, str) else ""
            for row in group:
                row[field] = text
    return rows


def hydrate_descriptions(rows, api, *, predicate=None, fetcher=None, parallel=None):
    """Fill missing issue descriptions via `issue get <id>`.

    Multica's `issue list` endpoint no longer returns `description` and rejects
    `--fields` containing `description`. Rows that already carry a string
    `description` (for example from a prior `issue get` or unit-test fakes)
    are left untouched.
    """
    return _hydrate_text_field(
        rows, api, field="description", resource="issue",
        predicate=predicate, fetcher=fetcher, parallel=parallel,
    )


def hydrate_instructions(rows, api, *, predicate=None, fetcher=None, parallel=None):
    """Fill missing agent instructions via `agent get <id>`.

    Multica's `agent list` endpoint omits each agent's `instructions`. Rows that
    already carry a string `instructions` (from `agent get` or unit-test fakes)
    are left untouched.
    """
    return _hydrate_text_field(
        rows, api, field="instructions", resource="agent",
        predicate=predicate, fetcher=fetcher, parallel=parallel,
    )


def check_scope(config):
    import uuid

    if "profile" in config:
        profile.set(config["profile"] or None)
    try:
        workspace_id.set(str(uuid.UUID(config["workspace"])))
    except ValueError:
        workspace_id.set(None)  # Legacy manifests used the current workspace name.
    workspace = cli("workspace", "get")
    if config["workspace"] not in (workspace["id"], workspace["slug"], workspace["name"]):
        raise ValueError("Wrong active Multica workspace")
    workspace_id.set(workspace["id"])
    project = cli("project", "get", config["project"])
    if (
        project["id"] != config["project"]
        or project["workspace_id"] != workspace["id"]
        or project.get("archived_at")
    ):
        raise ValueError("Expected active project UUID in current workspace")
    return workspace["id"]


def agent_task_pages(api, agent_id, *, with_more=False):
    """Read both paged and bare-list CLI responses without looping on a stale cursor."""
    before = ()
    cursors = set()
    limit = 200
    while True:
        page = api("agent", "tasks", agent_id, "--limit", str(limit), *before)
        wrapped = isinstance(page, dict)
        rows = page.get("tasks") if wrapped else page
        more = page.get("has_more") if wrapped else None
        cursor = page.get("next_cursor") if wrapped else None
        if (not isinstance(rows, list) or (more is not None and type(more) is not bool)
                or (not rows and (more or cursor))):
            raise RuntimeError("Incomplete agent task history")
        finished = more is False or (more is None and not cursor and len(rows) < limit)
        yield (rows, not finished) if with_more else rows
        if finished:
            return
        if not cursor:
            tail = rows[-1]
            if not isinstance(tail, dict) or not tail.get("created_at") or not tail.get("id"):
                raise RuntimeError("Missing agent task cursor")
            cursor = f"{tail['created_at']}|{tail['id']}"
        if not isinstance(cursor, str) or not cursor.strip() or cursor in cursors:
            raise RuntimeError("Invalid agent task cursor")
        cursors.add(cursor)
        before = ("--before", cursor)


def paginate_issues(
    api_fn, *, project=None, include_closed=False, statuses=None,
    fields=None, sort=None, direction=None, retries=4, parallel_pages=False,
    verify_project=True, strict_page=False, error_cls=RuntimeError, project_error_cls=None,
):
    """Fetch all pages from `multica issue list` with drift/duplicate retry and optional parallel paging."""
    if retries < 1:
        raise ValueError("retries must be >= 1")
    project_err = error_cls if project_error_cls is None else project_error_cls
    base_args = ["issue", "list"]
    if project is not None:
        base_args.extend(["--project", project])
    if include_closed:
        base_args.append("--include-closed")
    elif statuses is not None:
        base_args.extend(["--status", statuses])
    for flag, val in (("--fields", fields), ("--sort", sort), ("--direction", direction)):
        if val is not None:
            base_args.extend([flag, val])
    base_args.extend(["--limit", "100", "--offset"])

    use_parallel = bool(parallel_pages) and is_real_cli(api_fn)
    last_attempt = retries - 1
    for attempt in range(retries):
        seen, rows, total, shifted = set(), [], None, False

        def _retry_or_raise(msg):
            nonlocal shifted
            if attempt < last_attempt:
                shifted = True
                return
            raise error_cls(msg)

        def _consume(expected_offset, page):
            nonlocal total
            if not isinstance(page, dict) or not isinstance(page.get("issues"), list):
                raise error_cls("Incomplete issue list response")
            raw_has_more = page.get("has_more")
            if (strict_page and type(raw_has_more) is not bool) or page.get("offset", expected_offset) != expected_offset:
                raise error_cls("Incomplete project issue inventory")
            batch, has_more = page["issues"], bool(raw_has_more)
            if has_more and not batch:
                raise error_cls("Empty paginated issue page")
            page_total = page.get("total")
            if strict_page and "total" in page and (type(page_total) is not int or page_total < 0):
                raise error_cls("Invalid issue inventory total")
            if total is None:
                if expected_offset == 0 or (page_total is not None and not strict_page):
                    total = page_total
                elif page_total is not None:
                    _retry_or_raise("Issue inventory changed during pagination")
                    return batch, has_more
            elif page_total != total and (strict_page or page_total is not None):
                _retry_or_raise("Issue inventory changed during pagination")
                return batch, has_more
            for item in batch:
                if not isinstance(item, dict):
                    raise error_cls("Invalid issue row")
                if project is not None and verify_project and item.get("project_id") != project:
                    raise project_err("Project mismatch")
                iid = item.get("id")
                if not iid:
                    raise error_cls("Invalid issue row")
                if iid in seen:
                    _retry_or_raise("Duplicate issue page detected")
                    return batch, has_more
                seen.add(iid)
                rows.append(item)
            return batch, has_more

        first_batch, last_has_more = _consume(0, api_fn(*base_args, "0"))
        if shifted:
            continue
        if last_has_more:
            step = len(first_batch)
            if use_parallel and type(total) is int and total > step:
                # A changing inventory must not enqueue an unbounded number of
                # CLI processes or accept a short intermediate page as complete.
                for start in range(step, total, step * 8):
                    offsets = range(start, min(start + step * 8, total), step)
                    fetched = parallel_reads({off: (lambda o=off: api_fn(*base_args, str(o))) for off in offsets})
                    for off in offsets:
                        batch, last_has_more = _consume(off, fetched[off])
                        if shifted:
                            break
                        if len(batch) != min(step, total - off) or (off + step < total and not last_has_more):
                            _retry_or_raise("Issue inventory changed during pagination")
                            break
                    if shifted:
                        break
                if not shifted and last_has_more and len(seen) == total:
                    # Some servers advertise another page on an exact multiple.
                    # Confirm its empty tail, exactly as for sequential reads.
                    _, last_has_more = _consume(total, api_fn(*base_args, str(total)))
            else:
                offset = step
                while True:
                    batch, last_has_more = _consume(offset, api_fn(*base_args, str(offset)))
                    if shifted or not last_has_more:
                        break
                    offset += len(batch)
        if shifted:
            continue
        if last_has_more or (total is not None and len(seen) != total):
            if attempt < last_attempt:
                continue
            raise error_cls("Incomplete issue inventory")
        return rows
    raise error_cls("Incomplete issue inventory")


def issues(project, statuses="todo,in_progress,in_review"):
    yield from paginate_issues(
        cli, project=project, statuses=statuses,
        error_cls=RuntimeError, project_error_cls=ValueError,
    )


def tags(item):
    return {x["name"] for x in item.get("labels") or []}


def labels():
    return {
        x["name"]: x["id"]
        for x in (cli("label", "list") or [])
        if x.get("resource_type", "issue") == "issue"
    }


class InvalidMetadata(ValueError):
    """An issue field has the wrong type, independent of CLI availability."""


def meta(item, key):
    data = item.get("metadata")
    if data is None:
        return ""
    if not isinstance(data, dict) or not isinstance(data.get("mtw_" + key, ""), str):
        raise InvalidMetadata(f"Invalid mtw_{key} on issue {item.get('id')}")
    return data.get("mtw_" + key, "")


def put(issue, key, value):
    cli(
        "issue",
        "metadata",
        "set",
        issue,
        "--key",
        "mtw_" + key,
        "--type",
        "string",
        "--value",
        value,
    )


ISSUE_KINDS = ("bug", "opt", "feature", "testcase", "catalog", "explore", "qa", "ci", "control")
LEGACY_ISSUE_KINDS = ("refactor", "test")
ISSUE_PREFIX = re.compile(r"^\[(" + "|".join((*ISSUE_KINDS, *LEGACY_ISSUE_KINDS)) + r"|QA Session|CI Repair)\]\s*")
# Older sessions put the dispatch date before the feature or refactor target.
QA_DATE_PREFIX = r"\d{4}-\d{2}-\d{2}[ \t]+(?=[^\s/])"
QA_TITLE_PREFIX = rf"\[(?:explore|qa|QA Session)\][ \t]+(?:{QA_DATE_PREFIX})?"


def issue_title(title, kind):
    """Format an MTW issue without stacking current or legacy type markers."""
    if kind not in ISSUE_KINDS:
        raise ValueError("Unknown MTW issue kind")
    body = " ".join(title.splitlines()).strip()
    while True:
        prev = body
        while body.startswith(("mtw:", "mtw-")):
            body = body[4:].lstrip()
        body = ISSUE_PREFIX.sub("", body).lstrip()
        if body == prev:
            break
    if kind in ("qa", "explore"):
        body = re.sub("^" + QA_DATE_PREFIX, "", body)
    if not body:
        raise ValueError("Missing MTW issue title")
    return f"mtw:[{kind}] {body}"


def enqueue(project, qa, title, description, *, scope, priority=None):
    from native_contract import resolve_issue_priority
    from queue_drain import IntakeClosed, reserve_intake
    kind = "mtw:type:explore" if qa else "mtw:type:bug"
    resolved_priority = resolve_issue_priority(priority, kind="explore" if qa else "bug")
    if qa:
        queue = list(issues(project, "backlog,todo,in_progress,in_review,blocked"))
        if any(tags(i) & {"mtw:type:explore", "mtw:type:qa-session"} for i in queue) or sum("mtw:type:bug" in tags(i) for i in queue) >= 15:
            return
    catalog = labels()
    required = [kind] if qa else ["mtw:attempt:0", kind]
    ids = [catalog[x] for x in required]
    title = issue_title(title, "explore" if qa else "bug")
    try:
        with reserve_intake(cli, project, scope, require_control=False):
            if qa:
                queue = list(issues(project, "backlog,todo,in_progress,in_review,blocked"))
                if any(tags(i) & {"mtw:type:explore", "mtw:type:qa-session"} for i in queue) or sum("mtw:type:bug" in tags(i) for i in queue) >= 15:
                    return
            item = cli("issue", "create", "--project", project, "--title", title, "--priority", resolved_priority,
                       "--description-stdin", "--status", "todo", "--pr-auto-complete", "off", stdin=description)
            print(item["id"], flush=True)
            for label in ids:  # Apply the dispatchable type last.
                cli("issue", "label", "add", item["id"], label)
    except IntakeClosed:
        return
