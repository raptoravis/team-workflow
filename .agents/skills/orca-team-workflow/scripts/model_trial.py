"""Opt-in, issue-stable A/B model trials for OTW without extra worker runs or risky path exposure."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from statistics import median
from typing import Any

from contracts import LABEL_NEED_HUMAN, LABEL_REGRESSION, TYPE_BUG, parse_utc
from model_settings import canonical_engine
from state_store import ensure_safe_path, read_json, write_json

ROLES = ("dev", "review", "verify")
GOALS = {
    "dev": "review",
    "review": "approved",
    "verify": "tested",
}
VALID_EFFORTS = ("low", "medium", "high", "xhigh")
PROTECTED_RE = re.compile(
    r"auth|permission|password|token|billing|payment|migration|schema|deploy|security|"
    r"权限|认证|鉴权|凭据|密钥|支付|计费|迁移|部署|安全|并发|死锁|数据丢失",
    re.IGNORECASE,
)


def policy_digest(policy: dict[str, Any]) -> str:
    canonical = normalize_policy(policy)
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def _normalize_arm(conf: Any) -> dict[str, str]:
    if not isinstance(conf, dict):
        raise ValueError("Invalid trial arm configuration")
    allowed_keys = {"model", "effort", "thinking_level"}
    if not set(conf).issubset(allowed_keys) or "model" not in conf:
        raise ValueError("Trial arm must specify 'model' and 'effort' (or 'thinking_level')")
    effort = conf.get("effort") if conf.get("effort") is not None else conf.get("thinking_level")
    model = conf.get("model")
    if not isinstance(model, str) or not re.fullmatch(r"[a-zA-Z0-9_./:-]{1,100}", model):
        raise ValueError(f"Invalid model in trial arm: {model!r}")
    if effort not in VALID_EFFORTS:
        raise ValueError(f"Invalid effort in trial arm: {effort!r}; expected one of {VALID_EFFORTS}")
    return {"model": model, "effort": str(effort), "thinking_level": str(effort)}


def normalize_policy(policy: dict[str, Any]) -> dict[str, Any]:
    required_keys = {"name", "role", "percent", "control", "variant"}
    allowed_keys = required_keys | {"agent"}
    if (
        not isinstance(policy, dict)
        or not required_keys.issubset(set(policy))
        or not set(policy).issubset(allowed_keys)
        or not isinstance(policy.get("name"), str)
        or not re.fullmatch(r"[\w-]{1,50}", policy["name"])
        or policy.get("role") not in ROLES
        or type(policy.get("percent")) is not int
        or not (1 <= policy["percent"] <= 99)
    ):
        raise ValueError("Invalid model trial identity, role, or allocation percent (1-99)")
    raw_agent = policy.get("agent")
    norm_agent: str | None = None
    if raw_agent is not None:
        if not isinstance(raw_agent, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", raw_agent.strip()):
            raise ValueError(f"Invalid agent in model trial policy: {raw_agent!r}")
        norm_agent = canonical_engine(raw_agent)
    ctrl = _normalize_arm(policy["control"])
    var = _normalize_arm(policy["variant"])
    if (ctrl["model"], ctrl["effort"]) == (var["model"], var["effort"]):
        raise ValueError("Trial control and variant arms must differ")
    out: dict[str, Any] = {
        "name": policy["name"],
        "role": policy["role"],
        "percent": policy["percent"],
        "control": ctrl,
        "variant": var,
    }
    if norm_agent:
        out["agent"] = norm_agent
    return out


def _model_compatible_with_agent(model: str, agent_id: str | None, policy_agent: str | None = None) -> bool:
    if agent_id is None or not str(agent_id).strip():
        return True
    eng = canonical_engine(agent_id)
    if policy_agent and canonical_engine(policy_agent) != eng:
        return False
    m_low = (model or "").strip().lower()
    is_gpt = m_low.startswith(("gpt-", "o1-", "o1", "o3-", "o3", "o4-", "o4", "codex-"))
    is_claude = m_low.startswith("claude-")
    is_gemini = m_low.startswith("gemini-")
    if eng == "codex" and (is_claude or is_gemini):
        return False
    if eng == "claude" and (is_gpt or is_gemini):
        return False
    if eng == "antigravity" and (is_gpt or is_claude):
        return False
    return True


def load_trial_policy(path: str | Path) -> dict[str, Any]:
    safe = ensure_safe_path(Path(path).expanduser(), must_exist=True)
    raw = json.loads(safe.read_text(encoding="utf-8-sig"))
    return normalize_policy(raw)


def is_ordinary_bug(issue: dict[str, Any], entry: dict[str, Any], role: str) -> bool:
    labels = set(issue.get("label_names") or ())
    types = {lbl for lbl in labels if lbl.startswith("otw:type:")}
    if types != {TYPE_BUG}:
        return False
    if labels & {LABEL_REGRESSION, LABEL_NEED_HUMAN, "ai-fix"}:
        return False
    if any(lbl.startswith("otw:attempt:") and lbl != "otw:attempt:0" for lbl in labels):
        return False
    title = str(issue.get("title") or "").strip()
    if not title or PROTECTED_RE.search(title):
        return False
    cand = entry.get("candidate") if isinstance(entry, dict) else None
    paths = list((cand or {}).get("staged_files") or ())
    if role != "dev" and not paths:
        return False
    if len(paths) > 10 or any(PROTECTED_RE.search(p) or p.startswith((".github/", "deploy/")) for p in paths):
        return False
    return True


def bucket(policy: dict[str, Any], scope: str, issue_number: int) -> int:
    raw = f"{scope}/{policy['name']}/{issue_number}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big") % 100


def choose_trial_model(
    policy: dict[str, Any] | None,
    scope: str,
    issue: dict[str, Any],
    entry: dict[str, Any],
    role: str,
    default_model: str | None,
    default_effort: str | None,
    *,
    agent_id: str | None = None,
) -> tuple[str | None, str | None, dict[str, Any] | None]:
    """Select control or variant model/effort when an opt-in trial applies to this worker role."""
    if not policy:
        return default_model, default_effort, None
    norm = normalize_policy(policy)
    if norm["role"] != role:
        return default_model, default_effort, None

    policy_agent = norm.get("agent")
    if agent_id and (
        not _model_compatible_with_agent(norm["control"]["model"], agent_id, policy_agent)
        or not _model_compatible_with_agent(norm["variant"]["model"], agent_id, policy_agent)
    ):
        info_unavail = {
            "name": norm["name"],
            "role": norm["role"],
            "arm": "unavailable",
            "policy": policy_digest(norm),
            "model": default_model,
            "effort": default_effort,
        }
        return default_model, default_effort, info_unavail

    issue_num = int(issue["number"])
    ordinary = is_ordinary_bug(issue, entry, role)
    arm = ("variant" if bucket(norm, scope, issue_num) < norm["percent"] else "control") if ordinary else "protected"
    chosen = norm["variant"] if arm == "variant" else norm["control"]
    info = {
        "name": norm["name"],
        "role": norm["role"],
        "arm": arm,
        "policy": policy_digest(norm),
        "model": chosen["model"],
        "effort": chosen["effort"],
    }
    return chosen["model"], chosen["effort"], info


def _ticket_hash(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()[:24]


def record_trial_observation(
    home: Path,
    policy: dict[str, Any] | None,
    *,
    issue_number: int,
    active_worker: dict[str, Any],
    outcome: str | None,
    completed_at_utc: str,
    usage: dict[str, int] | None = None,
) -> Path | None:
    """Persist one idempotent trial observation record per ticket under <home>/trial-results/."""
    if not policy or not isinstance(active_worker, dict):
        return None
    norm = normalize_policy(policy)
    p_hash = policy_digest(norm)
    root = ensure_safe_path(Path(home) / "trial-results")
    trial_info = active_worker.get("trial")
    ticket = str(active_worker.get("ticket") or "")

    if isinstance(trial_info, dict) and trial_info.get("policy") == p_hash and ticket:
        root.mkdir(parents=True, exist_ok=True)
        elapsed: float | None = None
        started_raw = active_worker.get("started_at")
        if isinstance(started_raw, str) and started_raw:
            try:
                elapsed = max(0.0, (parse_utc(completed_at_utc) - parse_utc(started_raw)).total_seconds())
            except ValueError:
                elapsed = None
        t_hash = _ticket_hash(ticket)
        path = root / f"{t_hash}.json"
        if not path.exists() or read_json(path, default={}).get("result") is None:
            row = {
                **trial_info,
                "issue": hashlib.sha256(str(issue_number).encode("utf-8")).hexdigest()[:16],
                "ticket": t_hash,
                "result": outcome,
                "seconds": elapsed,
                "usage": usage,
                "model_mismatch": False,
            }
            return write_json(path, row)
        return path

    return None


def record_downstream_trial_outcome(
    home: Path,
    policy: dict[str, Any] | None,
    *,
    issue_number: int,
    upstream_ticket: str | None,
    downstream_role: str,
    downstream_outcome: str,
) -> bool:
    """Join the first downstream Review/Verify verdict back onto the upstream trial ticket."""
    if not policy or not upstream_ticket:
        return False
    norm = normalize_policy(policy)
    expected_downstream = {"dev": "review", "review": "verify"}.get(norm["role"])
    if expected_downstream != downstream_role or downstream_outcome not in ("approved", "tested", "reject"):
        return False
    root = ensure_safe_path(Path(home) / "trial-results")
    path = root / f"{_ticket_hash(upstream_ticket)}.json"
    if not path.is_file():
        return False
    prev = read_json(path, default={})
    issue_digest = hashlib.sha256(str(issue_number).encode("utf-8")).hexdigest()[:16]
    if (
        isinstance(prev, dict)
        and prev.get("policy") == policy_digest(norm)
        and prev.get("issue") == issue_digest
        and "downstream" not in prev
    ):
        write_json(path, {**prev, "downstream": downstream_outcome})
        return True
    return False


def summarize_trial(policy: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    norm = normalize_policy(policy)
    p_hash = policy_digest(norm)
    matching = [r for r in rows if isinstance(r, dict) and r.get("policy") == p_hash]
    report: dict[str, Any] = {"name": norm["name"], "role": norm["role"], "total": len(matching)}
    for arm in ("protected", "unavailable", "control", "variant"):
        group = [r for r in matching if r.get("arm") == arm]
        if arm in ("protected", "unavailable"):
            report[arm] = len(group)
            continue
        valid = [r for r in group if not r.get("model_mismatch")]
        measured = [r["usage"] for r in valid if isinstance(r.get("usage"), dict) and r["usage"]]
        seconds = [float(r["seconds"]) for r in valid if isinstance(r.get("seconds"), (int, float))]
        reviewed = [r["downstream"] for r in valid if "downstream" in r]
        goal = GOALS[norm["role"]]
        report[arm] = {
            "runs": len(group),
            "model_mismatch": len(group) - len(valid),
            "metered": len(measured),
            "median_seconds": median(seconds) if seconds else None,
            "medians": (
                {k: median(u[k] for u in measured if k in u) for k in measured[0]}
                if measured
                else None
            ),
            "success": sum(r.get("result") == goal for r in valid),
            "downstream_checked": len(reviewed),
            "downstream_rejected": reviewed.count("reject"),
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize OTW opt-in A/B model trial observations.")
    parser.add_argument("policy", type=Path, help="Path to model trial JSON file")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--results", type=Path, help="Path to trial-results directory")
    target.add_argument("--state-dir", type=Path, help="OTW installation state directory")
    args = parser.parse_args(argv)
    policy = load_trial_policy(args.policy)
    results_dir = args.results if args.results else (Path(args.state_dir).expanduser().resolve() / "trial-results")
    rows = (
        [read_json(p) for p in sorted(results_dir.glob("*.json"))]
        if results_dir.is_dir()
        else []
    )
    print(json.dumps(summarize_trial(policy, [r for r in rows if isinstance(r, dict)]), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
