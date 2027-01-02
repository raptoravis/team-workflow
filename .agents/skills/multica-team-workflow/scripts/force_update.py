"""Durable force-update evidence and narrowly scoped scheduling recovery.

Snapshots are evidence, not rollback images: business records, resource ledgers and
partially published configuration are never restored from them.
"""

from contextlib import contextmanager
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import uuid

import multica_api
from native_contract import (
    BOT_PAUSE_PREFIX, CONTROL_HOLDS, MERGE_SLOT_KEY, WORK_WINDOW_KEY,
    WORK_WINDOW_HOLD_VALUE, matches_control, scope_digest,
)
from resources import admin_owned, check_trigger_owners


SCOPE = ("owner", "workspace", "project", "repository", "branch")
CACHE = "force-updates"
# Deliberately not a recursive directory backup. In particular, never visit task
# environments, authentication files, Feishu configuration or old releases.
CONFIG_FILES = (
    "set.json", "team.json", "native.json", "dispatch-config.json", "bindings.json",
    "resources.json", "checks.json", "watchdog-binding.json", "general-patrol-binding.json",
)
CONFIG_FIELDS = frozenset({
    *SCOPE, "repo_dir", "set_id", "installation_mode", "hostname", "machine", "member",
    "workflow_version", "profile", "tech_lead", "dispatch_backend", "control_issue",
    "agents", "retired_agents", "bindings", "embedded", "activation", "status", "operator_hold",
    "paused_for_update", "paused_for_update_ids", "pause_protection", "work_window",
    "work_schedule", "merge_policy", "worker_limits", "issue_concurrency", "qa_surface",
    "created", "pending", "legacy_untracked", "kind", "id", "name", "details",
    "role", "agent_id", "agent_name", "engine", "model", "effort", "runtime_id",
    "working_directory", "max_concurrent_tasks", "permission_mode", "public_to_workspace",
    "runtime_version", "runtime_release", "scripts", "scripts_dir", "release", "autopilot", "agent",
    "dispatcher", "description", "title", "assignee_id", "execution_mode", "cron",
    "timezone", "instructions", "dev", "review", "qa", "verify", "dispatch", "issuebot",
    "explorebot", "featurebot", "scanbot", "testbot", "testcasebot", "generalbot",
    "mode", "days", "windows", "start", "end", "version", "enabled", "interval",
    "general_patrol_agent_id", "activation_rollback_pending", "pending_registration",
    "legacy_run_fence", "autopilot_id", "run_ids",
    "pending_runtime_updates", "owner_id", "workspace_id", "project_id",
    "mtw_native_work_schedule_synced", "mtw_general_workspace_synced",
    "protocol", "native_scope", "workspace_mode", "ci_workers", "qa_deploy_precheck",
    "unified_intake", "scan_publish", "test_publish", "dispatcher_agent", "explore_agent",
    "qa_bug_source_label", "issue_bug_source_label", "test_bug_source_label", "verify_bug_source_label",
    "qa_origin_agent_ids", "issue_origin_agent_ids", "test_origin_agent_ids", "verify_origin_agent_ids",
    "excluded_labels", "pools", "scan", "testcase", "issuebot_agent", "audit_modules",
    "ci_mode", "ci_checks", "ci_branch", "branch_ci", "model_trial",
})
AGENT_FIELDS = frozenset({
    "id", "name", "owner_id", "created_by_id", "created_by_type", "creator_id",
    "creator_type", "workspace_id", "runtime_id", "status", "instructions", "model",
    "effort", "thinking_level", "working_directory", "max_concurrent_tasks", "permission_mode",
    "public_to_workspace", "public_to_member_ids", "invocation_targets", "updated_at", "archived_at",
})
RULE_FIELDS = frozenset({
    "id", "workspace_id", "project_id", "owner_id", "created_by_id", "created_by_type",
    "creator_id", "creator_type", "assignee_id", "assignee_type", "title", "description",
    "execution_mode", "status", "updated_at", "created_at",
})
TRIGGER_FIELDS = frozenset({
    "id", "autopilot_id", "kind", "enabled", "cron_expression", "timezone",
    "event_filters", "created_by_id", "created_by_type", "owner_id", "updated_at",
    "next_run_at", "last_fired_at",
})
RUN_FIELDS = frozenset({
    "id", "issue_id", "agent_id", "assignee_id", "autopilot_id", "status", "source",
    "trigger_id", "created_at", "started_at", "completed_at", "finished_at", "updated_at",
})
META_FIELDS = frozenset({
    *CONTROL_HOLDS, MERGE_SLOT_KEY, WORK_WINDOW_KEY, "mtw_native_scope", "mtw_native_owner",
    "mtw_native_activation", "mtw_native_work_schedule", "mtw_native_work_mode",
    "mtw_native_explore_paused", "mtw_native_qa_resumed_at",
    "mtw_native_pause_protection", "mtw_native_backlog_pause", "mtw_native_quota_pause",
    "mtw_claim", "mtw_ticket", "mtw_consumed", "mtw_wake", "mtw_result", "mtw_stage",
    "mtw_verify_result", "mtw_qa_result", "mtw_merge_result", "mtw_pr_request",
    "mtw_human_action", "mtw_qa_action", "mtw_human_recovery", "mtw_dispatch_claim",
    "mtw_native_claim", "mtw_native_handoff", "mtw_native_wake", "mtw_native_retries",
    "mtw_quota_ticket", "mtw_merged", "mtw_fast_forward", "mtw_next", "mtw_dispatcher_id",
    "mtw_native_health", "mtw_native_deploy_wait", "mtw_native_work_mode",
})
_ID = re.compile(r"[0-9a-f]{32}")
_NODE = re.compile(r"local-node-[A-Za-z0-9_-]+\.json")
_GATE = threading.RLock()
_ACTIVE = {}


def _now():
    return datetime.now(timezone.utc).isoformat()


def _safe(path, *, root=None):
    path = Path(path).absolute()
    if root is not None and not path.is_relative_to(root):
        raise ValueError("Force-update path leaves installation cache")
    # resolve alone misses some Windows reparse points. Inspect every existing
    # component, including ancestors of the selected cache.
    for entry in (*reversed(path.parents), path):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ValueError("Redirected force-update path")
    if path.resolve() != path:
        raise ValueError("Redirected force-update path")
    return path


def _private_windows(path):
    """Protect evidence with an inheritable, current-user-only Windows DACL."""
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    pointer = ctypes.c_void_p
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, pointer, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.DWORD)]
    advapi.GetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
                                           ctypes.POINTER(pointer), pointer, pointer, pointer,
                                           ctypes.POINTER(pointer)]
    advapi.EqualSid.argtypes = [pointer, pointer]
    advapi.ConvertSidToStringSidW.argtypes = [pointer, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(pointer), pointer]
    advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, pointer]
    kernel.LocalFree.argtypes = [pointer]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    token, old_descriptor, descriptor = wintypes.HANDLE(), pointer(), pointer()
    sid_text = wintypes.LPWSTR()
    try:
        if not advapi.OpenProcessToken(wintypes.HANDLE(-1), 8, ctypes.byref(token)):
            raise ctypes.WinError(ctypes.get_last_error())
        needed = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buffer, needed, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        user_sid = pointer.from_buffer(buffer)
        owner = pointer()
        code = advapi.GetNamedSecurityInfoW(str(path), 1, 1, ctypes.byref(owner), None, None, None,
                                            ctypes.byref(old_descriptor))
        if code:
            raise ctypes.WinError(code)
        if not advapi.EqualSid(owner, user_sid):
            raise ValueError("Force-update evidence belongs to another user")
        if not advapi.ConvertSidToStringSidW(user_sid, ctypes.byref(sid_text)):
            raise ctypes.WinError(ctypes.get_last_error())
        sddl = "D:P(A;OICI;FA;;;" + sid_text.value + ")"
        if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if not advapi.SetFileSecurityW(str(path), 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        for value in (old_descriptor, descriptor, sid_text):
            if value:
                kernel.LocalFree(value)
        if token:
            kernel.CloseHandle(token)


def _private(path, *, directory=False):
    info = path.stat()
    if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
        raise ValueError("Force-update evidence belongs to another user")
    os.chmod(path, 0o700 if directory else 0o600)
    if os.name == "nt" and directory:
        _private_windows(path)


def _directory(path, root):
    _safe(path, root=root)
    path.mkdir(mode=0o700, exist_ok=True)
    _safe(path, root=root)
    _private(path, directory=True)


def _sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _atomic(path, value):
    _safe(path)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".write-", suffix=".tmp")
    temporary = Path(name)
    try:
        _private(temporary)
        with os.fdopen(fd, "w", encoding="utf8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        _safe(path)
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _read(path):
    _safe(path)
    with path.open(encoding="utf8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError("Invalid force-update record")
    return value


def _pick(value, fields):
    return {key: val for key, val in value.items() if key in fields}


def _config(value):
    if isinstance(value, dict):
        return {key: ({name: binding for name, binding in val.items() if isinstance(binding, str)}
                      if key == "bindings" and isinstance(val, dict) else _config(val))
                for key, val in value.items()
                if key in CONFIG_FIELDS or key.endswith("_autopilot_id")}
    if isinstance(value, list):
        return [_config(item) for item in value]
    return value


def _metadata(value):
    return {key: val for key, val in (value or {}).items()
            if key in META_FIELDS or key.startswith(BOT_PAUSE_PREFIX)}


def _detail(value):
    return dict(autopilot=_pick(value["autopilot"], RULE_FIELDS),
                triggers=[_pick(row, TRIGGER_FIELDS) for row in value.get("triggers", [])],
                shared=bool(value.get("collaborators") or value.get("subscribers")))


def _rule_ids(state, *, retired=True):
    return {value for key, value in state.items()
            if (key == "autopilot_id" or key.endswith("_autopilot_id"))
            and (retired or not key.startswith("retired_")) and isinstance(value, str) and value}


def _agent_ids(documents):
    result = set()
    for doc in documents:
        for node in (*doc.get("agents", []), *doc.get("retired_agents", [])):
            if isinstance(node, dict) and node.get("agent_id"):
                result.add(node["agent_id"])
        if doc.get("general_patrol_agent_id"):
            result.add(doc["general_patrol_agent_id"])
        for key in ("agent", "agent_id"):
            if isinstance(doc.get(key), str) and doc[key]:
                result.add(doc[key])
    return result


def _team_agent_records(documents):
    """Separate shared worker-pool evidence from locally managed identities."""
    from setup_workflow import ROLES

    state, team = documents.get("native.json", {}), documents.get("team.json", {})
    roles, records = {}, {}
    for document in (team, state):
        for role in ROLES:
            for aid in document.get(role, []):
                roles.setdefault(aid, set()).add(role)
        for role, pool in document.get("embedded", document).get("pools", {}).items():
            if role not in ROLES:
                continue
            for node in pool:
                aid = node["id"]
                roles.setdefault(aid, set()).add(role)
                records.setdefault(aid, []).append(node)
    return roles, records


def _validate_team_agent(row, aid, roles, records, scope, documents):
    from setup_workflow import matches_scope

    state, team = documents.get("native.json", {}), documents.get("team.json", {})
    config = dict(scope, workflow_version=state.get("workflow_version", team.get("workflow_version")))
    owner = row.get("owner_id")
    owned = admin_owned(row, scope["owner"], workspace=scope["workspace"])
    if (row.get("id") != aid or row.get("workspace_id", scope["workspace"] if owned else None) != scope["workspace"]
            or not isinstance(owner, str) or not owner
            or (not records and not admin_owned(row, scope["owner"], workspace=scope["workspace"]))
            or any(not record.get("name") or not record.get("runtime_id")
                   or row.get("name") != record["name"] or row.get("runtime_id") != record["runtime_id"]
                   for record in records)
            or not all(matches_scope(config, row, role) for role in roles)):
        raise ValueError("Registered team worker identity changed")


def _same_scope(state, scope):
    return all(state.get(key) == scope[key] for key in SCOPE)


def _trigger_identity(detail):
    # Run/schedule cursors naturally advance while an installation is updating.
    return sorted(({
        key: value for key, value in row.items()
        if key not in ("next_run_at", "last_fired_at", "updated_at")
    } for row in detail["triggers"]), key=lambda row: row.get("id", ""))


_MUTABLE_RULE = frozenset({"title", "description", "assignee_id", "execution_mode"})
_MUTABLE_TRIGGER = frozenset({"kind", "cron_expression", "timezone", "enabled", "event_filters"})


def _mutation_expectation(expected):
    if expected is None:
        return None
    if not isinstance(expected, dict) or len(expected) != 1:
        raise ValueError("Invalid managed automation mutation expectation")
    operation, value = next(iter(expected.items()))
    if operation == "trigger_delete":
        valid = isinstance(value, str) and bool(value)
    elif operation in ("rule", "trigger_update", "trigger_add"):
        allowed = _MUTABLE_RULE if operation == "rule" else _MUTABLE_TRIGGER | ({"id"} if operation == "trigger_update" else set())
        valid = isinstance(value, dict) and bool(value) and not (value.keys() - allowed)
        if valid and operation == "trigger_update":
            valid = isinstance(value.get("id"), str) and bool(value["id"])
        if valid and operation == "trigger_add":
            valid = value.get("kind") in ("schedule", "webhook")
    else:
        valid = False
    if not valid:
        raise ValueError("Invalid managed automation mutation expectation")
    return copy.deepcopy(expected)


def _mutation_triggers(before, after, operation, value):
    old = {row.get("id"): row for row in before}
    new = {row.get("id"): row for row in after}
    if None in old or None in new or len(old) != len(before) or len(new) != len(after):
        return False
    if operation == "trigger_delete":
        if value not in old:
            return False
        old.pop(value)
    elif operation == "trigger_update":
        if value["id"] not in old:
            return False
        old[value["id"]].update(value)
    elif operation == "trigger_add":
        added = new.keys() - old.keys()
        if len(added) != 1:
            return False
        trigger = new[next(iter(added))]
        if any(trigger.get(key) != value.get(key) for key in _MUTABLE_TRIGGER):
            return False
        old[trigger["id"]] = trigger
    return old == new


def _confirmed_mutation(detail, baseline, expected):
    if (not baseline or not baseline["autopilot"].get("updated_at")
            or not detail["autopilot"].get("updated_at") or detail["autopilot"].get("status") != "paused"):
        return False
    before, after = _trigger_identity(baseline), _trigger_identity(detail)
    if detail["autopilot"] == baseline["autopilot"] and before == after:
        return True
    if not expected:
        return False
    rule = {key: value for key, value in baseline["autopilot"].items() if key != "updated_at"}
    current = {key: value for key, value in detail["autopilot"].items() if key != "updated_at"}
    operation, value = next(iter(expected.items()))
    if operation == "rule":
        rule.update(value)
        return rule == current and before == after
    return rule == current and _mutation_triggers(before, after, operation, value)


class ExecutionCheckpoint:
    def __init__(self, home, scope, api, directory, manifest, snapshot):
        self.home, self.scope, self.api = home, scope, api
        self.directory, self.manifest, self.snapshot = directory, manifest, snapshot
        self.lock = threading.RLock()
        self.users = 0
        self.failed = False

    @property
    def path(self):
        return self.directory / "manifest.json"

    def _save(self):
        self.manifest["updated_at"] = _now()
        _atomic(self.path, self.manifest)

    def record_mutation(self, rule_id, expected=None):
        """Persist an uncertain managed-definition write before sending it."""
        with self.lock:
            initial = self.snapshot["autopilots"].get(rule_id)
            if not initial or initial["autopilot"].get("status") != "active":
                return
            entry = self.manifest.setdefault("pauses", {}).setdefault(rule_id, {})
            if entry.get("mutation_pending"):
                raise ValueError("Previous managed automation write is unconfirmed")
            entry["mutation_expected"] = _mutation_expectation(expected)
            entry["mutation_pending"] = True
            self._save()

    def record_pause(self, rule_id, fresh_detail):
        """Journal pre-pause intent and confirmed post-write identity, from any worker."""
        with self.lock:
            initial = self.snapshot["autopilots"].get(rule_id)
            if not initial or initial["autopilot"].get("status") != "active":
                return  # Never turn an initially manually paused rule on.
            detail = _detail(fresh_detail)
            self._owned(detail)
            if detail["autopilot"].get("id") != rule_id:
                raise ValueError("Force-update pause identity changed")
            entry = self.manifest.setdefault("pauses", {}).setdefault(rule_id, {})
            entry["intent"] = True
            if detail["autopilot"].get("status") == "paused":
                entry["receipt"] = detail
                entry.pop("mutation_pending", None)
                entry.pop("mutation_expected", None)
            elif detail["autopilot"].get("status") != "active":
                raise ValueError("Unconfirmed force-update pause")
            self._save()

    def _owned(self, detail):
        rule = detail["autopilot"]
        if (not admin_owned(rule, self.scope["owner"], workspace=self.scope["workspace"])
                or rule.get("project_id") != self.scope["project"]
                or rule.get("created_by_type") != "member"
                or rule.get("created_by_id") != self.scope["owner"]
                or rule.get("execution_mode") != "run_only" or detail["shared"]):
            raise ValueError("Force-update automation ownership changed")
        check_trigger_owners(detail["triggers"], self.scope["owner"], rule["id"])

    def recover(self, *, reentry=False):
        """Resume only our confirmed temporary pauses; never replay configuration."""
        with self.lock, multica_api.uncached_reads():
            self.manifest["phase"] = "recovering"
            self._save()
            pending, resumed, preserved, errors = [], [], {}, {}
            try:
                state = _read(self.home / "native.json") if (self.home / "native.json").exists() else {}
                pauses = self.manifest.get("pauses", {})
                intents = set(state.get("paused_for_update_ids", [])) | set(pauses)
                if state.get("paused_for_update"):
                    intents.add(state.get("autopilot_id"))
                candidates = {rid for rid in intents
                              if rid in self.snapshot["autopilots"]
                              and self.snapshot["autopilots"][rid]["autopilot"].get("status") == "active"}
                if not candidates:
                    self.manifest["recovery"] = dict(pending=[], resumed=[], preserved={}, errors={})
                    self.manifest["phase"] = "failed" if self.failed else "completed"
                    self.manifest["settled"] = True
                    self._save()
                    return
                if not _same_scope(state, self.scope):
                    raise ValueError("Installation identity changed during force update")
                for rid in sorted(candidates):
                    try:
                        state = _read(self.home / "native.json")
                        control = self.api("issue", "get", state["control_issue"])
                        meta = control.get("metadata") or {}
                        control_valid = (
                            _same_scope(state, self.scope)
                            and state["control_issue"] == self.snapshot["control"]["id"]
                            and matches_control(control, state["control_issue"], self.scope["project"], scope_digest(self.scope))
                            and control.get("workspace_id", self.scope["workspace"]) == self.scope["workspace"]
                            and admin_owned(control, self.scope["owner"], recorded=True)
                            and meta.get("mtw_native_scope") == scope_digest(self.scope)
                        )
                        if not control_valid:
                            preserved[rid] = "control_identity_changed"
                            continue
                        if rid not in _rule_ids(state, retired=False):
                            preserved[rid] = "rule_retired_or_unbound"
                            continue
                        original = self.snapshot["autopilots"][rid]
                        detail = _detail(self.api("autopilot", "get", rid))
                        rule = detail["autopilot"]
                        try:
                            self._owned(detail)
                        except ValueError:
                            preserved[rid] = "ownership_changed"
                            continue
                        entry = pauses.get(rid, {})
                        if entry.get("mutation_pending"):
                            if not reentry or not _confirmed_mutation(detail, entry.get("receipt"), entry.get("mutation_expected")):
                                raise ValueError("Managed automation write has no confirmed receipt")
                            entry["receipt"] = detail
                            entry.pop("mutation_pending", None)
                            entry.pop("mutation_expected", None)
                            entry["mutation_reconciled_at"] = _now()
                            self._save()
                        receipt = entry.get("receipt")
                        expected = receipt or original
                        if (rule.get("id") != rid
                                or rule.get("assignee_id") != expected["autopilot"].get("assignee_id")
                                or rule.get("assignee_id") not in _agent_ids([state])):
                            preserved[rid] = "identity_changed"
                            continue
                        if (state.get("operator_hold") or any(meta.get(key) for key in CONTROL_HOLDS)
                                or meta.get(WORK_WINDOW_KEY) == WORK_WINDOW_HOLD_VALUE
                                or meta.get(BOT_PAUSE_PREFIX + rule.get("assignee_id", ""))
                                or meta.get("mtw_native_pause_protection")
                                or meta.get("mtw_native_backlog_pause") or meta.get("mtw_native_quota_pause")):
                            preserved[rid] = "current_hold"
                            continue
                        if rule.get("status") == "active":
                            resumed.append(rid)
                            continue
                        if not receipt or not receipt["autopilot"].get("updated_at"):
                            raise ValueError("Versioned pause acknowledgement missing; preserve unconfirmed rule")
                        if (rule != receipt["autopilot"]
                                or _trigger_identity(detail) != _trigger_identity(receipt)):
                            preserved[rid] = "operator_or_identity_change"
                            continue
                        # Record the uncertain-write window before the request. A lost
                        # response is resolved by fresh reads on re-entry, never replayed.
                        self.manifest.setdefault("resume_intents", []).append(rid)
                        self._save()
                        self.api("autopilot", "update", rid, "--status", "active")
                        fresh = _detail(self.api("autopilot", "get", rid))
                        self._owned(fresh)
                        if fresh["autopilot"].get("id") != rid or fresh["autopilot"].get("status") != "active":
                            raise ValueError("Force-update automation resume not confirmed")
                        resumed.append(rid)
                    except Exception as error:
                        pending.append(rid)
                        errors[rid] = type(error).__name__
                    self.manifest["recovery"] = dict(pending=pending, resumed=resumed, preserved=preserved, errors=errors)
                    self._save()
            except Exception as error:
                pending = sorted(set(locals().get("candidates", ())) - set(resumed) - set(preserved))
                errors["installation"] = type(error).__name__
                if not pending:
                    pending = ["installation"]
            # Retire only the temporary scheduling intentions we have resolved.
            # Keeping them would let a later install activate an operator-paused
            # rule. Re-read the partial configuration; never restore its backup.
            resolved = set(resumed) | set(preserved)
            if resolved:
                try:
                    current = _read(self.home / "native.json")
                    if _same_scope(current, self.scope):
                        ids = current.get("paused_for_update_ids", [])
                        remaining = [rid for rid in ids if rid not in resolved]
                        changed = remaining != ids
                        if changed:
                            if remaining:
                                current["paused_for_update_ids"] = remaining
                            else:
                                current.pop("paused_for_update_ids", None)
                        if current.get("paused_for_update") and current.get("autopilot_id") in resolved:
                            current.pop("paused_for_update", None)
                            changed = True
                        if changed:
                            _atomic(self.home / "native.json", current)
                except Exception as error:
                    pending.append("pause_intents")
                    errors["pause_intents"] = type(error).__name__
            self.manifest["recovery"] = dict(pending=pending, resumed=resumed, preserved=preserved, errors=errors)
            self.manifest["settled"] = not pending
            self.manifest["phase"] = "recovery_pending" if pending else "failed" if self.failed else "completed"
            self._save()
            if pending:
                raise RuntimeError("Force-update scheduling recovery incomplete: " + ", ".join(pending)
                                   + "; checkpoint: " + str(self.directory))


def _snapshot(home, scope, api):
    documents = {}
    names = [*CONFIG_FILES, *(entry.name for entry in home.iterdir() if _NODE.fullmatch(entry.name))]
    for name in names:
        path = _safe(home / name, root=home)
        if path.exists():
            documents[name] = _read(path)
    state = documents.get("native.json", {})
    if isinstance(state.get("embedded"), dict):
        from dispatch_snapshot import config_path
        pinned = _safe(config_path(home, state["embedded"]), root=home)
        if pinned.exists():
            configuration = _read(pinned)
            if configuration != state["embedded"]:
                raise ValueError("Pinned force-update configuration changed")
            documents[pinned.relative_to(home).as_posix()] = configuration
    for name in ("team.json", "native.json"):
        if documents.get(name) and not _same_scope(documents[name], scope):
            # Older team manifests omit owner; native.json remains authoritative.
            if not (name == "team.json" and "owner" not in documents[name]
                    and all(documents[name].get(key) == scope[key] for key in SCOPE if key != "owner")):
                raise ValueError("Force-update snapshot belongs to another scope")
    agents, agent_runs, instructions, rules, issues = {}, {}, {}, {}, {}
    active_issue_ids = set()
    local_documents = [document for name, document in documents.items()
                       if name in ("set.json", "native.json") or _NODE.fullmatch(name)
                       or name in ("watchdog-binding.json", "general-patrol-binding.json")]
    for document in local_documents:
        if any(key in document and document[key] != value for key, value in scope.items()):
            raise ValueError("Force-update local node configuration changed scope")
    managed_ids = _agent_ids(local_documents)
    team_roles, team_records = _team_agent_records(documents)
    for aid in sorted(managed_ids | team_roles.keys()):
        row = api("agent", "get", aid)
        if aid in managed_ids:
            if row.get("id") != aid or not admin_owned(row, scope["owner"], workspace=scope["workspace"]):
                raise ValueError("Force-update agent ownership changed")
        else:
            _validate_team_agent(row, aid, team_roles[aid], team_records.get(aid, []), scope, documents)
        agents[aid] = _pick(row, AGENT_FIELDS)
        if row.get("status") != "archived" and not row.get("archived_at"):
            outstanding = []
            for tasks in multica_api.agent_task_pages(api, aid):
                for task in tasks:
                    if task.get("status") in {"completed", "failed", "cancelled", "canceled", "timed_out", "skipped"}:
                        continue
                    outstanding.append(_pick(task, RUN_FIELDS))
                    if isinstance(task.get("issue_id"), str) and task["issue_id"]:
                        active_issue_ids.add(task["issue_id"])
            agent_runs[aid] = outstanding
    # Only instruction paths derived from recorded node names are inspected.
    from naming import local_name
    for document in documents.values():
        for node in document.get("agents", []):
            name = node.get("agent_name")
            if not name:
                continue
            path = _safe(home / "skills" / local_name(name) / "SKILL.md", root=home)
            if path.is_file():
                instructions[path.relative_to(home).as_posix()] = path.read_text(encoding="utf8")
    rule_ids = _rule_ids(state)
    for name in ("watchdog-binding.json", "general-patrol-binding.json"):
        binding = documents.get(name, {})
        if isinstance(binding.get("autopilot"), str) and binding["autopilot"]:
            rule_ids.add(binding["autopilot"])
    for rid in sorted(rule_ids):
        detail = _detail(api("autopilot", "get", rid))
        rule = detail["autopilot"]
        if (rule.get("id") != rid or not admin_owned(rule, scope["owner"], workspace=scope["workspace"])
                or rule.get("project_id") != scope["project"] or rule.get("created_by_type") != "member"
                or rule.get("created_by_id") != scope["owner"] or detail["shared"]):
            raise ValueError("Force-update rule ownership changed")
        check_trigger_owners(detail["triggers"], scope["owner"], rid)
        rules[rid] = detail
    control, rows, slot = {}, [], None
    if state.get("control_issue"):
        row = api("issue", "get", state["control_issue"])
        if (not matches_control(row, state["control_issue"], scope["project"], scope_digest(scope))
                or (row.get("metadata") or {}).get("mtw_native_scope") != scope_digest(scope)):
            raise ValueError("Force-update CONTROL identity changed")
        control = dict(id=row["id"], metadata=_metadata(row.get("metadata")))
        # Inventory only project work, not task environments or run output. The
        # list endpoint is paginated by the established API helper.
        rows = multica_api.paginate_issues(api, project=scope["project"],
                                           statuses="todo,in_progress,in_review,blocked", retries=1)
        # A merge may finish between listing and snapshotting. Its exact CONTROL
        # reference is still evidence even if it has left the active inventory.
        raw_slot = (row.get("metadata") or {}).get(MERGE_SLOT_KEY)
        if isinstance(raw_slot, str):
            try:
                slot = json.loads(raw_slot)
            except ValueError:
                slot = None
        else:
            slot = raw_slot
    # Member-only installations have no CONTROL authority. Read only the exact
    # issue IDs established by their agents' outstanding tasks, never a board scan.
    referenced = active_issue_ids | {
        slot[key] for key in ("issue", "issue_id", "source_issue", "source_issue_id")
        if isinstance(slot, dict) and isinstance(slot.get(key), str) and slot[key]}
    listed = {item["id"] for item in rows}
    for iid in sorted(referenced - listed):
        item = api("issue", "get", iid)
        if item.get("id") != iid or item.get("project_id") != scope["project"]:
            raise ValueError("Force-update task or merge issue changed scope")
        rows.append(item)
    for item in rows:
        meta = _metadata(item.get("metadata"))
        if item.get("id") == control.get("id") or not (meta or item.get("id") in referenced
                                                      or item.get("status") in ("in_progress", "in_review")):
            continue
        iid = item["id"]
        runs = api("issue", "runs", iid)
        if not isinstance(runs, list):
            raise ValueError("Incomplete force-update issue runs")
        issues[iid] = dict(id=iid, status=item.get("status"), assignee_id=item.get("assignee_id"),
                           metadata=meta, runs=[_pick(run, RUN_FIELDS) for run in runs])
    configuration = {name: _config(doc) for name, doc in documents.items()}
    reference_text = json.dumps(configuration) + "\n" + "\n".join(instructions.values())
    reference_text += "\n" + "\n".join(row.get("instructions", "") for row in agents.values())
    releases = sorted(set(re.findall(r"[/\\\\]releases[/\\\\]([0-9a-f]{24})(?=[/\\\\])", reference_text)))
    return dict(config=configuration, agents=agents, agent_runs=agent_runs, instructions=instructions, autopilots=rules,
                control=control, issues=issues, managed_agent_ids=sorted(managed_ids),
                read_only_agent_ids=sorted(team_roles.keys() - managed_ids),
                release_references=[str(home / "releases" / version) for version in releases])


def active_checkpoint(home):
    """Return the shared in-process journal without reading or writing the cache."""
    key = os.path.normcase(str(Path(home).absolute()))
    with _GATE:
        return _ACTIVE.get(key)


@contextmanager
def execution_checkpoint(home, scope, api, *, enabled=False):
    if not enabled:
        yield None
        return
    home = _safe(home)
    identity = {key: scope[key] for key in SCOPE}
    call = api if callable(api) else api.cli
    key = os.path.normcase(str(home))
    with _GATE:
        checkpoint = _ACTIVE.get(key)
        if checkpoint is not None:
            if checkpoint.scope != identity:
                raise ValueError("Nested force update changed installation scope")
        else:
            # No existing installation means ordinary first-install semantics.
            entries = home.iterdir() if home.is_dir() else ()
            names = ["native.json", "team.json", *(entry.name for entry in entries if _NODE.fullmatch(entry.name))]
            existing = [_safe(home / name, root=home) for name in names]
            if not any(path.is_file() for path in existing):
                checkpoint = None
            else:
                root = home / CACHE
                _directory(root, home)
                ignore = _safe(root / ".gitignore", root=root)
                if not ignore.exists():
                    with ignore.open("x", encoding="ascii", newline="\n") as stream:
                        stream.write("*\n")
                        stream.flush()
                        os.fsync(stream.fileno())
                    _sync_directory(root)
                if not ignore.is_file() or ignore.read_bytes() != b"*\n":
                    raise ValueError("Force-update evidence ignore file changed")
                _private(ignore)
                for directory in sorted(root.iterdir()):
                    _safe(directory, root=root)
                    if directory.name == ".gitignore":
                        continue
                    if not _ID.fullmatch(directory.name) or not directory.is_dir():
                        raise ValueError("Unrecognized force-update checkpoint entry")
                    manifest_path = _safe(directory / "manifest.json", root=root)
                    if not manifest_path.exists():
                        # mkdir or the very first atomic manifest write may have
                        # been interrupted. No snapshot means this context could
                        # not yet have permitted an online write. Anything else
                        # is missing evidence, not permission to assume success.
                        for entry in directory.iterdir():
                            _safe(entry, root=root)
                            if not entry.is_file() or not re.fullmatch(r"\.write-[A-Za-z0-9_-]+\.tmp", entry.name):
                                raise ValueError("Incomplete force-update checkpoint; preserve evidence")
                        manifest = dict(version=1, home=str(home), scope=identity, created_at=_now(),
                                        phase="snapshot_failed", settled=True,
                                        failure={"type": "InterruptedSnapshot", "at": _now()})
                        _atomic(manifest_path, manifest)
                    else:
                        manifest = _read(manifest_path)
                    if (manifest.get("version") != 1 or manifest.get("scope") != identity
                            or manifest.get("home") != str(home)):
                        raise ValueError("Force-update checkpoint identity changed")
                    if not manifest.get("settled"):
                        if manifest.get("phase") == "snapshotting":
                            # The context had not yielded permission for any online write.
                            manifest.update(phase="failed", settled=True,
                                            failure={"type": "InterruptedSnapshot", "at": _now()})
                            _atomic(directory / "manifest.json", manifest)
                            continue
                        previous = ExecutionCheckpoint(home, identity, call, directory, manifest,
                                                       _read(directory / "snapshot.json"))
                        previous.failed = True
                        previous.recover(reentry=True)
                directory = root / uuid.uuid4().hex
                _directory(directory, home)
                manifest = dict(version=1, home=str(home), scope=identity, created_at=_now(),
                                phase="snapshotting", settled=False, pauses={}, recovery={})
                _atomic(directory / "manifest.json", manifest)
                try:
                    with multica_api.uncached_reads():
                        snapshot = _snapshot(home, identity, call)
                    # Immutable evidence precedes durable permission to start.
                    _atomic(directory / "snapshot.json", snapshot)
                except BaseException as error:
                    manifest.update(phase="snapshot_failed", settled=True,
                                    failure={"type": type(error).__name__, "at": _now()})
                    try:
                        _atomic(directory / "manifest.json", manifest)
                    except Exception:
                        error.add_note("Could not persist failed snapshot; checkpoint: " + str(directory))
                    raise
                manifest["phase"] = "running"
                checkpoint = ExecutionCheckpoint(home, identity, call, directory, manifest, snapshot)
                checkpoint._save()
                _ACTIVE[key] = checkpoint
                print("Force-update checkpoint:", directory, "running")
        if checkpoint is not None:
            checkpoint.users += 1
    error = None
    try:
        yield checkpoint
    except BaseException as caught:
        error = caught
        if checkpoint is not None:
            with checkpoint.lock:
                checkpoint.failed = True
                checkpoint.manifest["failure"] = dict(type=type(caught).__name__, at=_now())
                try:
                    checkpoint._save()
                except Exception:
                    caught.add_note("Could not persist update failure; checkpoint: " + str(checkpoint.directory))
        raise
    finally:
        if checkpoint is not None:
            with _GATE:
                checkpoint.users -= 1
                if checkpoint.users == 0:
                    try:
                        checkpoint.recover()
                    except BaseException as recovery_error:
                        if error is None:
                            raise
                        error.add_note("Scheduling recovery incomplete; checkpoint: " + str(checkpoint.directory))
                        error.add_note(str(recovery_error))
                    finally:
                        _ACTIVE.pop(key, None)
                    print("Force-update checkpoint:", checkpoint.directory, checkpoint.manifest["phase"])
