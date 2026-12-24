"""Interactive & non-interactive installer, updater, force reconciler, and uninstaller for Orca Team Workflow."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contracts import (
    ALL_ROLES,
    CI_DELIVERY_POLICIES,
    CI_MODES,
    DEFAULT_CONCURRENCY,
    MERGE_POLICIES,
    PARALLEL_ROLES,
    SCAN_PUBLISH_MODES,
    TEST_PUBLISH_MODES,
    WORKFLOW_VERSION,
    WORK_WINDOW_DEFAULT_TIMEZONE,
    build_work_schedule,
    ci_settings,
    format_utc,
    render_template,
    scope_digest,
    valid_concurrency,
)
from github_api import GitHubClient
from installation_lock import installation_lock
from installation_sets import resolve_installation_set, write_set_descriptor
from local_tools import ensure_local_tools
from model_settings import (
    MODEL_TIERS,
    apply_engine_switches,
    canonical_engine,
    parse_engine_switches,
    resolve_tiered_role_models,
)
from model_trial import load_trial_policy
from orca_cli import OrcaClient
from publisher_check import check_git_identity, detect_default_branch, git, repo_origin
from session_cache import api_session, parallel_calls, parallel_reads
from state_store import (
    SKILL_ROOT,
    ensure_safe_path,
    load_config,
    load_ledger,
    load_runtime_state,
    publish_release,
    read_json,
    save_config,
    save_ledger,
    save_runtime_state,
)
from work_window import default_work_window_doc, load_work_window, save_work_window


class ChoiceRequired(Exception):
    """Raised in non-interactive mode when required explicit options are missing (exit code 2)."""


def _parse_role_models(items: list[str]) -> dict[str, dict[str, str]]:
    """Parse --role-model entries like 'dev=codex:gpt-5:high' or 'review=claude'."""
    result: dict[str, dict[str, str]] = {}
    for raw in items:
        role, sep, spec = raw.partition("=")
        role = role.strip().lower()
        if not sep or role not in ALL_ROLES:
            raise ValueError(f"Invalid --role-model {raw!r}; expected <role>=<agent>[:<model>[:<effort>]]")
        parts = [p.strip() for p in spec.split(":")]
        cfg: dict[str, str] = {}
        if parts and parts[0]:
            cfg["agent"] = canonical_engine(parts[0])
        if len(parts) >= 2 and parts[1]:
            cfg["model"] = parts[1]
        if len(parts) >= 3 and parts[2]:
            cfg["effort"] = parts[2]
        if not cfg.get("agent"):
            raise ValueError(f"Missing agent in --role-model {raw!r}")
        if cfg.get("effort") and not cfg.get("model"):
            raise ValueError(f"--role-model {raw!r} specifies effort without model (--effort requires --model)")
        result[role] = cfg
    return result


def _parse_role_servers(items: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw in items:
        role, sep, server = raw.partition("=")
        role = role.strip().lower()
        server = server.strip()
        if not sep or role not in ALL_ROLES or not server:
            raise ValueError(f"Invalid --role-server {raw!r}; expected <role>=<orca-server-id>")
        result[role] = server
    return result


def _repo_slug(repository: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "-", repository.split("/")[-1]).strip("-").lower() or "repo"


def _precheck_command(py: str, script: Path, *extra_args: str) -> str:
    """Build a cross-shell (cmd.exe, pwsh, POSIX sh) precheck command string."""
    quoted_args = " ".join(f'"{a}"' if (" " in a or "\t" in a) else a for a in (str(script), *extra_args))
    if " " not in py:
        return f"{py} {quoted_args}"
    if os.name == "nt":
        return f'cmd /d /s /c ""{py}" {quoted_args}"'
    return f'"{py}" {quoted_args}'


def _load_and_render_template(templates_dir: Path, filename: str, replacements: dict[str, Any], fallback: str) -> str:
    candidate = templates_dir / filename
    if not candidate.is_file():
        candidate = SKILL_ROOT / "templates" / filename
    raw = candidate.read_text(encoding="utf-8").strip() if candidate.is_file() else fallback
    return render_template(raw, replacements)


def _automation_specs(
    config: dict[str, Any],
    release: dict[str, Any],
    schedule: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compile the exact set of managed Orca Automations for this installation."""
    slug = _repo_slug(config["repository"])
    prefix = f"otw:{slug}:{config['set_id']}"
    scripts_dir = Path(release["scripts_dir"])
    templates_dir = Path(release["templates_dir"])
    state_dir = config["state_dir"]
    tz_name = (schedule or {}).get("timezone") or WORK_WINDOW_DEFAULT_TIMEZONE
    py = sys.executable

    base_vars = {
        "__REPOSITORY__": config["repository"],
        "__BRANCH__": config["branch"],
        "__SCOPE__": config["scope"],
        "__STATE_DIR__": state_dir,
        "__SCRIPTS__": str(scripts_dir),
        "__TECH_LEAD__": config.get("tech_lead") or "owner",
        "__SCAN_PUBLISH__": config.get("scan_publish", "deny"),
        "__TEST_PUBLISH__": config.get("test_publish", "skip"),
        "__PLAYWRIGHT_ROOT__": str(config.get("playwright_root") or ""),
        "__PLAYWRIGHT_TEST_DIR__": str(config.get("playwright_test_dir") or "tests/e2e"),
        "__TICKET__": f"scheduled.{config['scope']}",
        "__ISSUE__": "scheduled",
        "__TITLE__": "scheduled patrol",
        "__ISSUE_URL__": "-",
        "__STAGE__": "scheduled",
        "__WORKTREE__": str(config["repo_dir"]),
        "__LOCAL_BRANCH__": config["branch"],
        "__BASE_SHA__": "HEAD",
        "__ISSUE_CONTEXT__": "(独立定时巡检模式，无特定工单上下文)",
    }

    dispatch_prompt = _load_and_render_template(
        templates_dir,
        "coordinator-dispatch.tmpl",
        base_vars,
        f'Run OTW dispatcher once and report summary:\npython "{scripts_dir / "dispatcher.py"}" --state-dir "{state_dir}"',
    )
    general_header = _load_and_render_template(
        templates_dir,
        "coordinator-general.tmpl",
        base_vars,
        "OTW General read-only reporting node.",
    )
    intake_precheck = _precheck_command(py, scripts_dir / "finding_intake.py", "--state-dir", state_dir, "--check-window")

    specs: dict[str, dict[str, Any]] = {
        "dispatch": {
            "name": f"{prefix}:dispatch",
            "trigger": "*/2 * * * *",
            "timezone": tz_name,
            "precheck": _precheck_command(py, scripts_dir / "dispatcher.py", "--state-dir", state_dir, "--precheck"),
            "prompt": dispatch_prompt,
            "role": "dispatch",
            "use_existing_workspace": True,
        },
        "watchdog": {
            "name": f"{prefix}:watchdog",
            "trigger": "*/10 * * * *",
            "timezone": tz_name,
            "precheck": _precheck_command(py, scripts_dir / "watchdog.py", "--state-dir", state_dir, "--precheck"),
            "prompt": (
                f"OTW Watchdog detected a stalled dispatcher for `{config['repository']}` (`{config['branch']}`).\n"
                f'Inspect health via: python "{scripts_dir / "health.py"}" --state-dir "{state_dir}"'
            ),
            "role": "dispatch",
            "use_existing_workspace": True,
        },
    }

    if config.get("enable_qa", True):
        specs["qa"] = {
            "name": f"{prefix}:qa",
            "trigger": "0 */2 * * *",
            "timezone": tz_name,
            "precheck": intake_precheck,
            "prompt": (
                f"Check OTW QA coverage for `{config['repository']}` (`{config['branch']}`) and queue at most one uncovered QA exploration session (prioritizing core/critical modules: P0 core > P1 important > P2 secondary; covering both bug and optimization—performance, memory, and code-quality/simplification—findings) if work window allows:\n"
                f'1. python "{scripts_dir / "general.py"}" --state-dir "{state_dir}" --mode quality\n'
                f'2. Pick the top entry from `qa_recommended_targets` (P0 core modules first; do not pick P2 secondary modules while P0/P1 core modules remain uncovered) and queue via: python "{scripts_dir / "finding_intake.py"}" --state-dir "{state_dir}" --kind qa --source qabot --title "[P0|P1|P2] <feature / path>" --body "<priority, scope & budget>"'
            ),
            "role": "qa",
            "use_existing_workspace": True,
        }

    if config.get("scan_publish") in ("split", "allow"):
        scan_wt = (
            "."
            if not config.get("bot_name")
            else str((config.get("publisher_worktrees") or {}).get("scan") or config["repo_dir"])
        )
        scan_prompt = _load_and_render_template(
            templates_dir,
            "scan-worker.tmpl",
            {**base_vars, "__WORKTREE__": scan_wt},
            f"Run OTW Scanbot incremental catalog update for {config['repository']}@{config['branch']}.",
        )
        specs["scan"] = {
            "name": f"{prefix}:scan",
            "trigger": "daily",
            "time_hhmm": "08:30",
            "timezone": tz_name,
            "precheck": _precheck_command(py, scripts_dir / "publisher_plan.py", "--state-dir", state_dir, "--role", "scan", "--precheck"),
            "prompt": scan_prompt,
            "role": "scan",
            "use_existing_workspace": False,
        }

    if config.get("test_publish") == "allow":
        test_wt = (
            "."
            if not config.get("bot_name")
            else str((config.get("publisher_worktrees") or {}).get("test") or config["repo_dir"])
        )
        test_prompt = _load_and_render_template(
            templates_dir,
            "test-worker.tmpl",
            {**base_vars, "__WORKTREE__": test_wt},
            f"Run OTW Testbot suite check for {config['repository']}@{config['branch']}.",
        )
        specs["test"] = {
            "name": f"{prefix}:test",
            "trigger": "daily",
            "time_hhmm": "08:50",
            "timezone": tz_name,
            "precheck": _precheck_command(py, scripts_dir / "publisher_plan.py", "--state-dir", state_dir, "--role", "test", "--precheck"),
            "prompt": test_prompt,
            "role": "test",
            "use_existing_workspace": False,
        }

    if config.get("generalbot"):
        notify_flag = " --notify" if config.get("general_notify") else ""
        patrol_precheck_args = ["--state-dir", state_dir, "--mode", "patrol", "--precheck"]
        if config.get("general_notify"):
            patrol_precheck_args.append("--notify")
        specs["general_patrol"] = {
            "name": f"{prefix}:general-patrol",
            "trigger": "0 */4 * * *",
            "timezone": tz_name,
            "precheck": _precheck_command(py, scripts_dir / "general.py", *patrol_precheck_args),
            "prompt": (
                f"{general_header}\n\n本次自动任务仅执行：\n"
                f'python "{scripts_dir / "general.py"}" --state-dir "{state_dir}" --mode patrol{notify_flag}'
            ),
            "role": "general",
            "use_existing_workspace": True,
        }
        specs["general_daily"] = {
            "name": f"{prefix}:general-daily",
            "trigger": "daily",
            "time_hhmm": "10:00",
            "timezone": tz_name,
            "prompt": (
                f"{general_header}\n\n本次自动任务仅执行：\n"
                f'python "{scripts_dir / "general.py"}" --state-dir "{state_dir}" --mode daily{notify_flag}'
            ),
            "role": "general",
            "use_existing_workspace": True,
        }
        specs["general_weekly"] = {
            "name": f"{prefix}:general-weekly",
            "trigger": "weekly",
            "day": 1,
            "time_hhmm": "10:10",
            "timezone": tz_name,
            "prompt": (
                f"{general_header}\n\n本次自动任务仅执行：\n"
                f'python "{scripts_dir / "general.py"}" --state-dir "{state_dir}" --mode weekly{notify_flag}'
            ),
            "role": "general",
            "use_existing_workspace": True,
        }
        specs["general_quality"] = {
            "name": f"{prefix}:general-quality",
            "trigger": "daily",
            "time_hhmm": "09:15",
            "timezone": tz_name,
            "prompt": (
                f"{general_header}\n\n本次自动任务仅执行：\n"
                f'python "{scripts_dir / "general.py"}" --state-dir "{state_dir}" --mode quality{notify_flag}'
            ),
            "role": "general",
            "use_existing_workspace": True,
        }

    return specs


def _resolve_orca_repo_id(
    orca: OrcaClient,
    repo_path: Path,
    repository: str,
    *,
    repos: list[dict[str, Any]] | None = None,
) -> str | None:
    if repos is None:
        try:
            repos = orca.repo_list()
        except Exception:
            return None
    norm_path = str(repo_path).casefold().replace("\\", "/").rstrip("/")
    for row in repos:
        if not isinstance(row, dict):
            continue
        rpath = str(row.get("path") or "").casefold().replace("\\", "/").rstrip("/")
        if rpath == norm_path:
            return row.get("id")
        remote_key = ((row.get("gitRemoteIdentity") or {}).get("canonicalKey") or "").casefold()
        if remote_key and remote_key.endswith(repository.casefold()):
            return row.get("id")
    return None


def _resolve_default_agent(
    orca: OrcaClient,
    requested: str | None,
    previous: dict[str, Any],
    *,
    installed: list[dict[str, Any]] | None = None,
) -> str:
    if requested:
        return canonical_engine(requested)
    if previous.get("default_agent"):
        return canonical_engine(previous["default_agent"])
    if installed is None:
        try:
            installed = orca.installed_agents()
        except Exception:
            installed = None
    if installed:
        for row in installed:
            if row.get("default"):
                return canonical_engine(row["id"])
        return canonical_engine(installed[0]["id"])
    return "codex"


def _sync_automations(
    config: dict[str, Any],
    release: dict[str, Any],
    schedule: dict[str, Any] | None,
    ledger: dict[str, Any],
    orca: OrcaClient,
    *,
    apply: bool,
    force: bool,
    refresh_roles: set[str] | None,
    live_list: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    desired = _automation_specs(config, release, schedule)
    slug = _repo_slug(config["repository"])
    managed_prefix = f"otw:{slug}:{config['set_id']}:"
    recorded = dict(ledger.get("automations") or {})
    recorded_bot_overrides = dict(ledger.get("bot_overrides") or {})
    recorded_schedules = dict(ledger.get("automation_schedules") or {})
    if live_list is None:
        live_list = orca.automations_list()
    live_by_id = {a["id"]: a for a in live_list if isinstance(a, dict) and a.get("id")}
    live_by_name = {a["name"]: a for a in live_list if isinstance(a, dict) and a.get("name")}

    plan: dict[str, Any] = {"create": [], "update": [], "remove_extra": [], "unchanged": [], "verified": False}
    new_recorded: dict[str, str] = {}
    new_bot_overrides: dict[str, dict[str, Any]] = {}
    new_schedules: dict[str, dict[str, Any]] = {}
    bot_name = config.get("bot_name") or None
    default_agent = canonical_engine(config["default_agent"])
    repo_selector = f"id:{config['orca_repo_id']}" if config.get("orca_repo_id") else f"path:{config['repo_dir']}"
    workspace_selector = f"path:{config['repo_dir']}"

    create_jobs: dict[str, Any] = {}
    edit_jobs: dict[str, Any] = {}
    remove_jobs: dict[str, Any] = {}

    for lane, spec in desired.items():
        role = spec["role"]
        role_cfg = (config.get("role_models") or {}).get(role) or {}
        role_agent = canonical_engine(role_cfg["agent"]) if role_cfg.get("agent") else None
        role_model = role_cfg.get("model") or None
        role_effort = role_cfg.get("effort") if role_model else None

        if refresh_roles is not None and role not in refresh_roles:
            if lane in recorded:
                new_recorded[lane] = recorded[lane]
            if lane in recorded_bot_overrides:
                new_bot_overrides[lane] = recorded_bot_overrides[lane]
            if lane in recorded_schedules:
                new_schedules[lane] = recorded_schedules[lane]
            plan["unchanged"].append(lane)
            continue

        sched_record = {
            "trigger": spec["trigger"],
            "time_hhmm": spec.get("time_hhmm"),
            "day": spec.get("day"),
            "timezone": spec.get("timezone"),
        }
        new_schedules[lane] = sched_record
        if bot_name and (role_agent or role_model or role_effort):
            new_bot_overrides[lane] = {
                "agent": role_agent,
                "model": role_model,
                "effort": role_effort,
            }

        existing_id = recorded.get(lane)
        live = live_by_id.get(existing_id) if existing_id else live_by_name.get(spec["name"])
        if live is None:
            plan["create"].append(lane)
            if apply:
                use_existing = bool(spec.get("use_existing_workspace")) and not bot_name
                create_kwargs: dict[str, Any] = {
                    "name": spec["name"],
                    "prompt": spec["prompt"],
                    "trigger": spec["trigger"],
                    "time_hhmm": spec.get("time_hhmm"),
                    "day": spec.get("day"),
                    "timezone": spec.get("timezone"),
                    "bot": bot_name,
                    "agent": role_agent if bot_name else None,
                    "model": role_model if bot_name else None,
                    "effort": role_effort if bot_name else None,
                    "provider": None if bot_name else (role_agent or default_agent),
                    "workspace": workspace_selector if use_existing else None,
                    "reuse_session": True if use_existing else False,
                    "repo": None if (bot_name or use_existing) else repo_selector,
                    "base_branch": None if (bot_name or use_existing) else config["branch"],
                    "precheck": spec.get("precheck"),
                }
                create_jobs[lane] = lambda _kw=create_kwargs: orca.automations_create(**_kw)
        else:
            aid = live["id"]
            use_existing = bool(spec.get("use_existing_workspace")) and not bot_name
            desired_base_branch = None if (bot_name or use_existing) else config["branch"]
            desired_provider = None if bot_name else (role_agent or default_agent)

            live_base_branch = (
                live.get("baseBranch")
                if "baseBranch" in live
                else live.get("base_branch", desired_base_branch)
            )
            if "provider" in live and live.get("provider") is not None:
                live_provider = canonical_engine(str(live.get("provider")))
            elif "agentId" in live and live.get("agentId") is not None:
                live_provider = canonical_engine(str(live.get("agentId")))
            else:
                live_provider = desired_provider

            prev_ovr = recorded_bot_overrides.get(lane) or {}
            live_bot = live.get("bot") if isinstance(live.get("bot"), dict) else {}
            if live.get("agent"):
                live_agent = canonical_engine(str(live["agent"]))
            elif live_bot.get("agentOverride"):
                live_agent = canonical_engine(str(live_bot["agentOverride"]))
            elif "agent" not in live:
                live_agent = canonical_engine(str(prev_ovr["agent"])) if prev_ovr.get("agent") else None
            else:
                live_agent = None

            if live.get("model"):
                live_model = str(live["model"])
            elif live_bot.get("modelOverride"):
                live_model = str(live_bot["modelOverride"])
            elif "model" not in live:
                live_model = str(prev_ovr["model"]) if prev_ovr.get("model") else None
            else:
                live_model = None

            if live.get("effort"):
                live_effort = str(live["effort"])
            elif live_bot.get("effortOverride"):
                live_effort = str(live_bot["effortOverride"])
            elif "effort" not in live:
                live_effort = str(prev_ovr["effort"]) if prev_ovr.get("effort") else None
            else:
                live_effort = None

            prev_sched = recorded_schedules.get(lane) or {}
            if "trigger" in live:
                trigger_mismatch = live.get("trigger") != spec["trigger"]
            elif "cron" in live and spec["trigger"] not in ("daily", "weekly"):
                trigger_mismatch = live.get("cron") != spec["trigger"]
            else:
                trigger_mismatch = bool(prev_sched.get("trigger") and prev_sched.get("trigger") != spec["trigger"])

            live_time = live["time"] if "time" in live else prev_sched.get("time_hhmm", spec.get("time_hhmm"))
            live_day = live["day"] if "day" in live else prev_sched.get("day", spec.get("day"))
            live_tz = live["timezone"] if "timezone" in live else prev_sched.get("timezone", spec.get("timezone"))

            needs_edit = (
                force
                or live.get("name") != spec["name"]
                or live.get("prompt") != spec["prompt"]
                or (live.get("precheck") or None) != (spec.get("precheck") or None)
                or trigger_mismatch
                or (spec.get("time_hhmm") and live_time != spec["time_hhmm"])
                or (spec.get("day") is not None and live_day != spec["day"])
                or (spec.get("timezone") and live_tz != spec["timezone"])
                or (desired_base_branch and live_base_branch != desired_base_branch)
                or (bot_name and live_agent != (role_agent or None))
                or (bot_name and live_model != (role_model or None))
                or (bot_name and live_effort != (role_effort or None))
                or (desired_provider and live_provider != desired_provider)
            )
            if needs_edit:
                plan["update"].append(lane)
                if apply:
                    needs_bot_reset = bool(
                        bot_name
                        and (
                            (live_agent and not role_agent)
                            or (live_model and not role_model)
                            or (live_effort and not role_effort)
                        )
                    )
                    has_bot_overrides = bool(bot_name and (role_agent or role_model or role_effort))
                    edit_kwargs: dict[str, Any] = {
                        "name": spec["name"],
                        "prompt": spec["prompt"],
                        "trigger": spec["trigger"],
                        "time_hhmm": spec.get("time_hhmm"),
                        "day": spec.get("day"),
                        "timezone": spec.get("timezone"),
                        "precheck": spec.get("precheck") or "",
                        "base_branch": desired_base_branch,
                        "provider": desired_provider,
                        "agent": (
                            "bot"
                            if (needs_bot_reset and not has_bot_overrides)
                            else (role_agent if bot_name else None)
                        ),
                        "model": role_model if bot_name else None,
                        "effort": role_effort if (bot_name and role_model) else None,
                    }
                    if needs_bot_reset and has_bot_overrides:
                        def _reset_and_edit(_aid: str = aid, _kw: dict[str, Any] = edit_kwargs) -> dict[str, Any]:
                            orca.automations_edit(_aid, agent="bot")
                            return orca.automations_edit(_aid, **_kw)

                        edit_jobs[lane] = _reset_and_edit
                    else:
                        edit_jobs[lane] = lambda _aid=aid, _kw=edit_kwargs: orca.automations_edit(_aid, **_kw)
            else:
                plan["unchanged"].append(lane)
            new_recorded[lane] = aid

    # Remove recorded automations whose feature was disabled on full update, plus stray prefix matches on --force.
    if refresh_roles is None:
        keep_ids = set(new_recorded.values())
        removed_ids: set[str] = set()
        for old_lane, old_id in sorted(recorded.items()):
            if old_lane not in desired and old_id and old_id in live_by_id and old_id not in keep_ids:
                plan["remove_extra"].append({"id": old_id, "name": live_by_id[old_id].get("name", old_lane)})
                removed_ids.add(old_id)
                if apply:
                    remove_jobs[old_id] = lambda _id=old_id: orca.automations_remove(_id)
        if force:
            for live in live_list:
                if not isinstance(live, dict) or not live.get("id"):
                    continue
                lid = live["id"]
                name = live.get("name") or ""
                if name.startswith(managed_prefix) and lid not in keep_ids and lid not in removed_ids:
                    plan["remove_extra"].append({"id": lid, "name": name})
                    removed_ids.add(lid)
                    if apply:
                        remove_jobs[lid] = lambda _id=lid: orca.automations_remove(_id)

    if apply:
        all_write_jobs: dict[tuple[str, str], Any] = {}
        for lane, job in create_jobs.items():
            all_write_jobs[("create", lane)] = job
        for lane, job in edit_jobs.items():
            all_write_jobs[("edit", lane)] = job
        for rid, job in remove_jobs.items():
            all_write_jobs[("remove", rid)] = job
        write_results = parallel_calls(all_write_jobs) if all_write_jobs else {}

        for lane in plan["create"]:
            created = write_results[("create", lane)]
            aid = created.get("id") or (created.get("automation") or {}).get("id")
            if not aid:
                raise RuntimeError(f"Orca did not return an automation id for lane {lane}")
            new_recorded[lane] = aid

        # Preserve deterministic lane ordering in ledger.
        ordered_recorded = {lane: new_recorded[lane] for lane in desired if lane in new_recorded}
        for lane, aid in new_recorded.items():
            if lane not in ordered_recorded:
                ordered_recorded[lane] = aid
        ledger["automations"] = ordered_recorded
        ledger["bot_overrides"] = {lane: new_bot_overrides[lane] for lane in ordered_recorded if lane in new_bot_overrides}
        ledger["automation_schedules"] = {lane: new_schedules[lane] for lane in ordered_recorded if lane in new_schedules}

        # Read-back verification when mutations occurred or any recorded ID was absent from the initial inventory.
        mutated = bool(all_write_jobs)
        if mutated or any(aid not in live_by_id for aid in ordered_recorded.values()):
            post_live = {a["id"]: a for a in orca.automations_list() if isinstance(a, dict) and a.get("id")}
            missing = [lane for lane, aid in ordered_recorded.items() if aid not in post_live]
            if missing:
                raise RuntimeError(f"Read-back verification failed; missing automations: {missing}")
        plan["verified"] = True
    return plan


def run_cleanup_uninstall(
    home: Path,
    *,
    apply: bool,
    orca: OrcaClient,
) -> dict[str, Any]:
    """Uninstall managed OTW automations and local cache (never touches repo code or business issues)."""
    config = load_config(home)
    state = load_runtime_state(home, config.get("scope", ""))
    active_issues = [
        int(num_str)
        for num_str, rec in (state.get("issues") or {}).items()
        if isinstance(rec, dict) and isinstance(rec.get("active_worker"), dict)
    ]
    def _has_uncleaned_wt(rec: dict[str, Any]) -> bool:
        candidates: list[Any] = [rec.get("workspace")]
        if isinstance(rec.get("previous_workspaces"), list):
            candidates.extend(rec["previous_workspaces"])
        return any(
            isinstance(ws, dict)
            and ws.get("state") != "cleaned"
            and ws.get("path")
            and Path(ws["path"]).exists()
            for ws in candidates
        )

    uncleaned_worktrees = [
        int(num_str)
        for num_str, rec in (state.get("issues") or {}).items()
        if isinstance(rec, dict) and _has_uncleaned_wt(rec)
    ]
    if active_issues:
        raise ValueError(f"仍有活动 Worker 在途（工单 {active_issues}），请等待结算或停止后再执行 --mode cleanup")
    if uncleaned_worktrees:
        raise ValueError(
            f"仍有未清理的工单工作树（工单 {uncleaned_worktrees}），请先使用 cleanup_worktrees.py 清理或确认归档后再卸载"
        )

    ledger = load_ledger(home)
    automations = ledger.get("automations") or {}
    live_ids = {a["id"] for a in orca.automations_list() if isinstance(a, dict) and a.get("id")}
    to_remove = [{"lane": lane, "id": aid} for lane, aid in sorted(automations.items()) if aid in live_ids]

    if apply:
        if to_remove:
            parallel_calls({
                row["id"]: (lambda _id=row["id"]: orca.automations_remove(_id))
                for row in to_remove
            })
        ledger["automations"] = {}
        ledger.pop("bot_overrides", None)
        ledger.pop("automation_schedules", None)
        ledger["uninstalled_at"] = format_utc(datetime.now(timezone.utc))
        save_ledger(home, ledger)

    return {
        "mode": "cleanup",
        "action": "apply" if apply else "preview",
        "repository": config["repository"],
        "branch": config["branch"],
        "automations_to_remove": to_remove,
        "business_issues_preserved": True,
        "repo_files_preserved": True,
    }


def run_wizard(
    args: argparse.Namespace,
    *,
    orca: OrcaClient | None = None,
    gh: GitHubClient | None = None,
) -> dict[str, Any]:
    with api_session():
        return _run_wizard_in_session(args, orca=orca, gh=gh)


def _run_wizard_in_session(
    args: argparse.Namespace,
    *,
    orca: OrcaClient | None = None,
    gh: GitHubClient | None = None,
) -> dict[str, Any]:
    home, resolved_set_id, set_base = resolve_installation_set(
        Path(args.state_dir),
        set_id=getattr(args, "set_id", None),
        new_set=bool(getattr(args, "new_set", False)),
        cleanup=(args.mode == "cleanup"),
        apply=bool(args.apply),
    )
    lock_ctx = installation_lock(home, f"wizard:{args.mode}") if args.apply else nullcontext()
    with lock_ctx:
        return _run_wizard_locked(args, home=home, resolved_set_id=resolved_set_id, set_base=set_base, orca=orca, gh=gh)


def _run_wizard_locked(
    args: argparse.Namespace,
    *,
    home: Path,
    resolved_set_id: str,
    set_base: Path,
    orca: OrcaClient | None = None,
    gh: GitHubClient | None = None,
) -> dict[str, Any]:
    orca = orca or OrcaClient(cwd=args.repo_dir)

    if args.mode == "cleanup":
        if args.force:
            raise ValueError("卸载模式 --mode cleanup 不支持 --force")
        return run_cleanup_uninstall(home, apply=args.apply, orca=orca)

    repo = ensure_safe_path(Path(git(args.repo_dir, "rev-parse", "--show-toplevel")), must_exist=True)
    previous = read_json(home / "config.json", default={}) or {}
    if args.force and not previous:
        raise ValueError("--force 需要已有的安装配置，请先正常安装")
    if args.reuse and not previous:
        raise ValueError("--reuse 需要已有的安装配置")
    if getattr(args, "switch_engine", None) and not (args.reuse or args.force or previous):
        raise ValueError("--switch-engine 需要基于已有安装配置使用（配合 --reuse）")
    if args.refresh_nodes:
        if not previous:
            raise ValueError("--refresh-nodes 需要已有的安装配置")
        disallowed_with_refresh = [
            flag for flag, val in (
                ("--verify-commit", args.verify_commit),
                ("--verify-push", args.verify_push),
                ("--verify-merge", args.verify_merge),
                ("--verify-ci-branch", args.verify_ci_branch),
                ("--scan-publish", args.scan_publish),
                ("--test-publish", args.test_publish),
                ("--ci-mode", args.ci_mode),
                ("--ci-check", bool(args.ci_check)),
                ("--merge-policy", args.merge_policy),
                ("--work-window", args.work_window),
                ("--work-days", args.work_days),
            )
            if val
        ]
        if disallowed_with_refresh:
            raise ValueError(
                f"--refresh-nodes 仅刷新指定节点指令与绑定，不可同时修改全局工作流策略: {', '.join(disallowed_with_refresh)}"
            )

    repo_meta_jobs: dict[str, Any] = {}
    if not (args.repository or previous.get("repository")):
        repo_meta_jobs["repository"] = lambda: repo_origin(repo)
    if not (args.branch or previous.get("branch")):
        repo_meta_jobs["branch"] = lambda: detect_default_branch(repo)
    repo_meta = parallel_reads(repo_meta_jobs) if repo_meta_jobs else {}

    repository = args.repository or previous.get("repository") or repo_meta["repository"]
    branch = args.branch or previous.get("branch") or repo_meta["branch"]
    set_id = (args.set_id or previous.get("set_id") or resolved_set_id or "default").strip().lower()
    scope = scope_digest(repository, branch, set_id)

    gh = gh or GitHubClient(repository, cwd=repo)

    # Validate explicit choices (exit code 2 on missing choices in non-interactive mode).
    missing_prompts: list[str] = []

    prev_auth = previous.get("verify_git_authorization") or {}
    verify_commit = args.verify_commit or prev_auth.get("commit")
    verify_push = args.verify_push or prev_auth.get("push")
    verify_merge = args.verify_merge or prev_auth.get("merge")
    for flag, val, desc in (
        ("--verify-commit", verify_commit, "提交修复到本单 otw/ 分支"),
        ("--verify-push", verify_push, "普通推送到远端 fix/otw- 分支并创建/更新 PR"),
        ("--verify-merge", verify_merge, "仅在自动合并模式下按 CI 策略合并 PR"),
    ):
        if val not in ("allow", "deny"):
            missing_prompts.append(f"请选择 {flag} allow|deny（{desc}）")

    scan_publish = args.scan_publish or previous.get("scan_publish")
    if scan_publish not in SCAN_PUBLISH_MODES:
        missing_prompts.append("请选择 --scan-publish split|allow|deny（Scanbot 功能清单写入授权）")

    test_publish = args.test_publish or previous.get("test_publish")
    if test_publish not in TEST_PUBLISH_MODES:
        missing_prompts.append("请选择 --test-publish allow|deny|skip（Testbot 自动化测试授权）")

    prev_ci = previous.get("ci_policy") or {}
    ci_mode = args.ci_mode or prev_ci.get("ci_mode") or "configured"
    ci_checks = args.ci_check if args.ci_check else list(prev_ci.get("ci_checks") or [])
    if ci_mode == "configured" and not ci_checks:
        missing_prompts.append('CI 模式为 configured，请传入 --ci-check "<实际检查名>"（可重复），或改用 --ci-mode strict|verify-only')

    if missing_prompts:
        for line in missing_prompts:
            print(line)
        raise ChoiceRequired("\n".join(missing_prompts))

    ci_pol = ci_settings(ci_mode, ci_checks)
    merge_policy = args.merge_policy or previous.get("merge_policy") or "manual"
    if merge_policy not in MERGE_POLICIES:
        raise ValueError(f"Invalid --merge-policy {merge_policy!r}")

    verify_ci_branch = args.verify_ci_branch or prev_auth.get("ci_branch") or "deny"
    if verify_ci_branch not in CI_DELIVERY_POLICIES:
        raise ValueError(f"Invalid --verify-ci-branch {verify_ci_branch!r}")

    prev_opt = prev_auth.get("optimization") or {}
    opt_auth = {
        "commit": args.verify_opt_commit or prev_opt.get("commit") or "deny",
        "push": args.verify_opt_push or prev_opt.get("push") or "deny",
        "merge": args.verify_opt_merge or prev_opt.get("merge") or "deny",
    }

    # Concurrency per parallel role.
    concurrency = dict(previous.get("concurrency") or {r: DEFAULT_CONCURRENCY for r in PARALLEL_ROLES})
    for role in PARALLEL_ROLES:
        val = getattr(args, f"{role}_concurrency", None)
        if val is not None:
            if not valid_concurrency(role, val):
                raise ValueError(f"Invalid concurrency for {role}: {val}")
            concurrency[role] = val

    bot_name = args.bot if args.bot is not None else previous.get("bot_name", "")
    role_models = dict(previous.get("role_models") or {})
    for role, model_cfg in _parse_role_models(args.role_model or []).items():
        role_models[role] = {**role_models.get(role, {}), **model_cfg}
    for role, srv in _parse_role_servers(args.role_server or []).items():
        role_models.setdefault(role, {})["on_server"] = srv

    # Work schedule (defaults to Mon-Fri 09:00-17:00 Asia/Shanghai on fresh install).
    existing_ww = load_work_window(home) if (home / "work-window.json").exists() else None
    if args.work_window is not None or args.work_days is not None or args.work_timezone is not None:
        schedule = build_work_schedule(
            args.work_window,
            days=args.work_days,
            timezone_name=args.work_timezone,
            previous=(existing_ww or {}).get("schedule"),
        )
    elif existing_ww and isinstance(existing_ww.get("schedule"), dict):
        schedule = existing_ww["schedule"]
    else:
        schedule = build_work_schedule("default", timezone_name=WORK_WINDOW_DEFAULT_TIMEZONE)

    # Refresh-nodes parsing.
    refresh_roles: set[str] | None = None
    if args.refresh_nodes:
        raw_roles = [r.strip().lower() for r in args.refresh_nodes.split(",") if r.strip()]
        if "all" not in raw_roles:
            unknown = [r for r in raw_roles if r not in ALL_ROLES]
            if unknown:
                raise ValueError(f"Unknown roles in --refresh-nodes: {unknown}")
            refresh_roles = set(raw_roles)

    sync_labels = (refresh_roles is None) or bool(args.force)

    # Wave-1 parallel prefetch across Orca, GitHub, and local Git.
    def _safe_repo_list() -> list[dict[str, Any]] | None:
        try:
            return orca.repo_list()
        except Exception:
            return None

    def _safe_installed_agents() -> list[dict[str, Any]] | None:
        try:
            return orca.installed_agents()
        except Exception:
            return None

    wave1_jobs: dict[str, Any] = {
        "repos": _safe_repo_list,
        "automations": orca.automations_list,
        "git_identity": lambda: check_git_identity(repo),
    }
    if bot_name:
        wave1_jobs["bots"] = orca.bot_list
    if not args.agent and not previous.get("default_agent"):
        wave1_jobs["installed_agents"] = _safe_installed_agents
    if sync_labels and hasattr(gh, "list_labels"):
        wave1_jobs["labels"] = gh.list_labels

    prefetched = parallel_reads(wave1_jobs)

    if bot_name:
        bots = prefetched["bots"]
        if bots and not any(b.get("name") == bot_name for b in bots):
            raise ValueError(f"Orca bot {bot_name!r} not found in `orca bot list`")

    default_agent = _resolve_default_agent(
        orca, args.agent, previous, installed=prefetched.get("installed_agents")
    )
    switches = parse_engine_switches(getattr(args, "switch_engine", None))
    if switches:
        default_agent, role_models = apply_engine_switches(default_agent, role_models, switches)
    effective_tier = getattr(args, "model_tier", None)
    if effective_tier is None and switches:
        effective_tier = previous.get("model_tier") or None
    role_models = resolve_tiered_role_models(
        default_agent,
        role_models,
        models_raw=getattr(args, "models", None),
        efforts_raw=getattr(args, "efforts", None),
        model_tier=effective_tier,
    )

    model_trial_policy = previous.get("model_trial")
    raw_trial = getattr(args, "model_trial", None)
    if raw_trial is not None:
        if raw_trial.strip().lower() == "off":
            model_trial_policy = None
        else:
            model_trial_policy = load_trial_policy(raw_trial)

    playwright_root = (
        args.playwright_root
        if getattr(args, "playwright_root", None) is not None
        else previous.get("playwright_root", "")
    )
    playwright_test_dir = (
        args.playwright_test_dir
        if getattr(args, "playwright_test_dir", None) is not None
        else previous.get("playwright_test_dir", "tests/e2e")
    )
    if getattr(args, "check_tools", False):
        test_eng = ((role_models.get("test") or {}).get("agent") or default_agent)
        ensure_local_tools(
            include_playwright=(test_publish in ("allow", "deny")),
            repo_dir=repo,
            playwright_root=playwright_root,
            test_engine=test_eng,
        )

    orca_repo_id = _resolve_orca_repo_id(orca, repo, repository, repos=prefetched["repos"])
    git_identity = prefetched["git_identity"]
    release = publish_release(home, source_root=SKILL_ROOT, apply=args.apply)

    enable_qa = previous.get("enable_qa", True) if args.enable_qa is None else bool(args.enable_qa)
    generalbot = previous.get("generalbot", False) if args.generalbot is None else bool(args.generalbot)
    general_notify = previous.get("general_notify", False)
    if args.general_notify is True:
        general_notify = True
    elif args.general_notify is False:
        general_notify = False

    verify_commands = (
        [c.strip() for c in args.verify_check if c.strip()]
        if args.verify_check
        else list(previous.get("verify_commands") or [])
    )

    issue_prompt_path = home / "coordinator-issue-prompt.md"
    config = {
        "version": WORKFLOW_VERSION,
        "repository": repository,
        "repo_dir": str(repo),
        "branch": branch,
        "set_id": set_id,
        "scope": scope,
        "state_dir": str(home),
        "worktree_root": args.worktree_root or previous.get("worktree_root") or "",
        "tech_lead": args.tech_lead or previous.get("tech_lead") or "",
        "bot_name": bot_name,
        "default_agent": default_agent,
        "orca_repo_id": orca_repo_id,
        "role_models": role_models,
        "model_tier": getattr(args, "model_tier", None) or previous.get("model_tier") or "",
        "model_trial": model_trial_policy,
        "playwright_root": playwright_root,
        "playwright_test_dir": playwright_test_dir,
        "concurrency": concurrency,
        "ci_policy": ci_pol,
        "verify_commands": verify_commands,
        "merge_policy": merge_policy,
        "merge_method": args.merge_method or previous.get("merge_method") or "merge",
        "verify_git_authorization": {
            "commit": verify_commit,
            "push": verify_push,
            "merge": verify_merge,
            "ci_branch": verify_ci_branch,
            "optimization": opt_auth,
        },
        "scan_publish": scan_publish,
        "test_publish": test_publish,
        "auto_probe_intake": bool(previous.get("auto_probe_intake", True)),
        "enable_qa": enable_qa,
        "generalbot": generalbot,
        "general_notify": general_notify,
        "excluded_labels": previous.get("excluded_labels") or ["ai-fix"],
        "release_version": release["version"],
        "release_scripts_dir": release["scripts_dir"],
        "release_templates_dir": release["templates_dir"],
        "coordinator_issue_prompt_file": str(issue_prompt_path),
        "updated_at": format_utc(datetime.now(timezone.utc)),
    }

    ledger = load_ledger(home)

    # Reconcile GitHub labels, Orca automations, and repo worktree visibility concurrently.
    sync_jobs: dict[str, Any] = {
        "automations": lambda: _sync_automations(
            config,
            release,
            schedule,
            ledger,
            orca,
            apply=args.apply,
            force=bool(args.force),
            refresh_roles=refresh_roles,
            live_list=prefetched["automations"],
        ),
    }
    if sync_labels:
        sync_jobs["labels"] = lambda: gh.sync_managed_labels(apply=args.apply)
    if args.apply and orca_repo_id and hasattr(orca, "repo_set_external_worktree_visibility"):
        def _set_visibility() -> None:
            try:
                orca.repo_set_external_worktree_visibility(orca_repo_id, "show")
            except Exception:
                pass
        sync_jobs["visibility"] = _set_visibility

    sync_results = parallel_calls(sync_jobs)
    labels_plan = sync_results.get("labels", {"skipped": True})
    auto_plan = sync_results["automations"]

    if args.apply:
        home.mkdir(parents=True, exist_ok=True)
        issue_prompt = _load_and_render_template(
            Path(release["templates_dir"]),
            "coordinator-issue.tmpl",
            {
                "__REPOSITORY__": repository,
                "__BRANCH__": branch,
                "__SCOPE__": scope,
                "__STATE_DIR__": str(home),
                "__SCRIPTS__": release["scripts_dir"],
                "__TECH_LEAD__": config["tech_lead"] or "owner",
            },
            "OTW Issue Intake Coordinator",
        )
        issue_prompt_path.write_text(issue_prompt + "\n", encoding="utf-8")
        save_config(home, config)
        save_ledger(home, ledger)
        write_set_descriptor(home, set_id=set_id, base_dir=set_base, config=config, provisioning=False)
        if not (home / "state.json").exists():
            save_runtime_state(home, load_runtime_state(home, scope))
        ww_doc = existing_ww or default_work_window_doc(schedule)
        ww_doc["schedule"] = schedule
        save_work_window(home, ww_doc)

    return {
        "mode": "apply" if args.apply else "preview",
        "force": bool(args.force),
        "refresh_nodes": sorted(refresh_roles) if refresh_roles is not None else "all",
        "repository": repository,
        "branch": branch,
        "scope": scope,
        "bot_name": bot_name or None,
        "default_agent": default_agent,
        "orca_repo_id": orca_repo_id,
        "git_identity_ok": git_identity["ok"],
        "git_identity_note": "本机 worktree 沿用全局 Git 个人身份，不披露凭据。",
        "release": release,
        "work_schedule": schedule,
        "labels": labels_plan,
        "automations": auto_plan,
        "verify_git_authorization": config["verify_git_authorization"],
        "ci_policy": ci_pol,
        "merge_policy": merge_policy,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Install, update, force-reconcile, or uninstall Orca Team Workflow.")
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--mode", choices=("install", "cleanup"), default="install",
                        help="cleanup UNINSTALLS the managed workflow (automations and local cache). To remove finished issues' worktrees use cleanup_worktrees.py")
    parser.add_argument("--repo-dir", required=True)
    parser.add_argument("--state-dir", required=True, help="Local workflow cache directory (convention: <project>/.orca/cache/<repo-code>)")
    parser.add_argument("--repository", help="GitHub owner/repo (defaults to origin)")
    parser.add_argument("--branch", help="Target branch (defaults to origin HEAD)")
    parser.add_argument("--set", dest="set_id", default=None)
    parser.add_argument("--new-set", action="store_true", help="Create a new isolated installation set (<cache>--<set>) without overwriting existing sets")
    parser.add_argument("--worktree-root")
    parser.add_argument("--tech-lead")
    parser.add_argument("--bot", default=None, help="Existing Orca Bot name for coordinator automations")
    parser.add_argument("--agent", help="Default Orca agent id (e.g. codex, claude, antigravity)")
    parser.add_argument("--role-model", action="append", default=[], help="role=agent[:model[:effort]]")
    parser.add_argument("--models", action="append", default=[], help="Per-role/engine model assignments: 'dev=MODEL review.codex=MODEL'")
    parser.add_argument("--efforts", action="append", default=[], help="Per-role/engine effort assignments: 'dev=high verify=low'")
    parser.add_argument("--model-tier", choices=MODEL_TIERS, default=None,
                        help="Role-tiered model & effort profile (balanced, fast, quality) across Codex/Antigravity/Claude")
    parser.add_argument("--switch-engine", action="append", default=[],
                        help="Switch role/provider engines in place (e.g. 'codex=antigravity dev.claude=codex'); clears stale provider model/effort")
    parser.add_argument("--model-trial", default=None, help="Optional single-role A/B model trial JSON policy path, or 'off' to disable")
    parser.add_argument("--playwright-root", default=None, help="Optional repo-relative Playwright package root (e.g. frontend)")
    parser.add_argument("--playwright-test-dir", default=None, help="Repo-relative Playwright E2E spec directory (default: tests/e2e)")
    parser.add_argument("--check-tools", action="store_true", help="Verify local ego-browser, cua-driver, and Playwright Test Agents before install")
    parser.add_argument("--role-server", action="append", default=[], help="role=paired-orca-server")
    for role in PARALLEL_ROLES:
        parser.add_argument(f"--{role}-concurrency", type=int, default=None)

    parser.add_argument("--verify-commit", choices=("allow", "deny"))
    parser.add_argument("--verify-push", choices=("allow", "deny"))
    parser.add_argument("--verify-merge", choices=("allow", "deny"))
    parser.add_argument("--verify-ci-branch", choices=CI_DELIVERY_POLICIES)
    parser.add_argument(
        "--verify-opt-commit",
        choices=("allow", "deny"),
        help="Independent commit authorization for optimization (performance, memory, and code-quality/simplification) delivery; defaults to deny",
    )
    parser.add_argument(
        "--verify-opt-push",
        choices=("allow", "deny"),
        help="Independent push authorization for optimization (performance, memory, and code-quality/simplification) delivery; defaults to deny",
    )
    parser.add_argument(
        "--verify-opt-merge",
        choices=("allow", "deny"),
        help="Independent merge authorization for optimization (performance, memory, and code-quality/simplification) delivery; defaults to deny",
    )

    parser.add_argument("--scan-publish", choices=SCAN_PUBLISH_MODES)
    parser.add_argument("--test-publish", choices=TEST_PUBLISH_MODES)
    parser.add_argument("--ci-mode", choices=CI_MODES)
    parser.add_argument("--ci-check", action="append", default=[])
    parser.add_argument("--verify-check", action="append", default=[], help="Trusted verification shell command (repeatable)")
    parser.add_argument("--merge-policy", choices=MERGE_POLICIES)
    parser.add_argument("--merge-method", choices=("merge", "squash", "rebase"))

    parser.add_argument("--work-window", help="HH:MM-HH:MM, default, or off")
    parser.add_argument("--work-days", help="mon-fri, daily, or comma-separated days")
    parser.add_argument("--work-timezone", default=None)

    parser.add_argument("--qa", dest="enable_qa", action="store_true", default=None)
    parser.add_argument("--no-qa", dest="enable_qa", action="store_false")
    parser.add_argument("--generalbot", dest="generalbot", action="store_true", default=None)
    parser.add_argument("--no-generalbot", dest="generalbot", action="store_false")
    parser.add_argument("--general-notify", dest="general_notify", action="store_true", default=None)
    parser.add_argument("--no-general-notify", dest="general_notify", action="store_false")

    parser.add_argument("--reuse", action="store_true")
    parser.add_argument("--refresh-nodes", help="Comma-separated roles (e.g. dispatch,qa,verify) or all")
    parser.add_argument("--force", action="store_true", help="Force-reconcile all managed automations/labels against current config and remove stray managed automations (writes require --apply)")
    parser.add_argument("--apply", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        res = run_wizard(args)
    except ChoiceRequired:
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
