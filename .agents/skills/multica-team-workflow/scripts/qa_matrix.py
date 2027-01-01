"""Project-owned test selectors bound to an approved minimum set of evidence IDs."""
from contextlib import contextmanager
from contextvars import ContextVar
import re

import project_policy as policy

# Only the minimum coverage and identity set are protected. File paths, labels and
# runner settings can change without releasing a new copy of the workflow.
FLOORS = "6a9c279a6fad2da3ea9ee5becea9f4de9b73c7a067d59d084042a9b9d152c983"
IDENTITIES = "d35590b47648924c7a3c37d36fe520d3b4e266177e7360d6e30982f8a5f4db2d"
FAULT = "2f7503bfc60e6182a0928ae75195b16f04970e58b90cb2267a501299070d9e3a"
current = ContextVar("qa_execution", default={})


@contextmanager
def use(plan):
    token = current.set((plan or {}).get("execution", {}))
    try:
        yield
    finally:
        current.reset(token)


def _require(ok):
    if not ok:
        raise ValueError("Invalid or weakened QA test matrix")


def _unit(name):
    return policy.relative(name) and re.fullmatch(r"[\w./-]+\.test\.[cm]?[jt]sx?", name)


def validate(plan):
    spec = plan["execution"]
    try:
        _require(isinstance(spec, dict) and policy.digest(spec["minimums"]) == FLOORS)
        floors = spec["minimums"]
        ids = spec["coverage_ids"]
        _require(isinstance(ids, dict) and all(isinstance(row, dict) and all(
            policy.titles(v) for v in row.values()) for row in ids.values()))
        identity = {n: {k: sorted(v) for k, v in row.items()} for n, row in ids.items()}
        _require(policy.digest(identity) == IDENTITIES and policy.digest(spec["injected_403"]) == FAULT)
        for key in ("unit_root", "browser_root", "backend_root"):
            _require(policy.relative(spec[key]))
        policy.test_runner(spec)
        roles = spec["browser_files"]
        _require(set(roles) == {"account", "guest", "home", "landing", "encounter", "touch"}
                 and len(set(roles.values())) == len(roles) and all(map(policy.spec_name, roles.values())))
        suites = plan["suites"]
        _require(suites.keys() == floors["suites"].keys())
        for name, minimum in floors["suites"].items():
            row = suites[name]
            _require(row.keys() == minimum.keys())
            for kind, limit in minimum.items():
                values = row[kind]
                if kind == "browser":
                    _require(isinstance(values, dict) and values.keys() <= set(roles.values())
                             and all(policy.titles(v) for v in values.values())
                             and len(values) == len(limit)
                             and all(a >= b for a, b in zip(sorted(map(len, values.values())), limit)))
                    values = [title for titles in values.values() for title in titles]
                else:
                    _require(len(values) >= limit)
                _require(policy.titles(values) and len(values) >= len(ids[name][kind]))
                if kind == "pytest":
                    _require(all(re.fullmatch(r"(?:[\w-]+/)*test_[\w-]+\.py(?:::[\w-]+)*(?:\[[\w-]+\])?", v)
                                 and not v.startswith("-") for v in values))
                if kind == "vitest":
                    _require(all(map(_unit, values)))
        _require(set(spec["whole_file"]) == {"h5-release-sod"})
        for case, name in spec["whole_file"].items():
            _require(name in suites[case]["pytest"] and name.endswith(".py"))
        _require(spec["components"].keys() == floors["components"].keys())
        for name, (size, count) in floors["components"].items():
            row = spec["components"][name]
            _require(policy.titles(row["files"]) and len(row["files"]) >= size and all(map(_unit, row["files"]))
                     and type(row["minimum"]) is int and row["minimum"] >= count)
            if name == "h5-release-sod":
                _require(policy.titles(row["titles"]) and len(row["titles"]) >= count)
            else:
                _require(_unit(spec["generated"][name]))
        for key, minimum in floors["advisor"].items():
            _require(policy.titles(spec["advisor"][key]) and len(spec["advisor"][key]) >= minimum)
    except (TypeError, KeyError, AttributeError, IndexError) as exc:
        raise ValueError("Malformed QA test matrix") from exc


def component(name, files, minimum, generated=None):
    spec = current.get()
    if not spec:
        return files, minimum, generated
    row = spec["components"][name]
    root = spec["unit_root"] + "/"
    return ([root + f for f in row["files"]], row["minimum"],
            root + spec["generated"][name] if generated else None)


def advisor(key, legacy, plan=None):
    spec = plan.get("execution", {}) if plan else current.get()
    return spec.get("advisor", {}).get(key, legacy)


def fault_title(plan, case, selected):
    spec = (plan or {}).get("execution")
    if not spec:
        return next((v for titles in selected.values() for v in titles
                     if v.startswith("expired trial shows standard copy")), None)
    fault = spec["injected_403"]
    if fault["case"] == case:
        index = spec["coverage_ids"][case]["browser"].index(fault["id"])
        return [v for titles in selected.values() for v in titles][index]
    return None
