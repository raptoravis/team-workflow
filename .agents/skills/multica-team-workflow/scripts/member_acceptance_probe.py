"""Synthetic checks executed from the remote node's immutable runtime package."""

def main():
    import sys
    from pathlib import Path
    import hashlib
    import json
    import os
    import platform
    from copy import deepcopy
    from types import SimpleNamespace
    from unittest.mock import Mock

    release = Path(sys.argv[1]).resolve()
    expected_agent, challenge, expected_version = sys.argv[2:5]
    assert os.environ.get("MULTICA_AGENT_ID") == expected_agent, "agent identity mismatch"
    assert release.name == expected_version, "release mismatch"
    sys.path.insert(0, str(release / "scripts"))
    import runtime_bundle
    from metadata_budget import MetadataBudget, encoded_size
    from native_dispatch import NativeDispatcher
    from incident_guidance import guide
    from project_rsi_worker import model_packet
    from native_verify import PYTEST_SUPPLEMENT_GUIDANCE

    files = runtime_bundle._release_files(release)
    assert runtime_bundle._version(files) == release.name, "installed bytes mismatch"
    assert (release / ".mtw-release").read_text(encoding="ascii") == release.name
    for name in ("metadata_budget", "native_dispatch", "incident_guidance", "project_rsi_worker", "native_verify"):
        assert Path(sys.modules[name].__file__).resolve().parent == release / "scripts", "wrong import origin"

    original = {"proof": "SYNTHETIC" + "x" * 6900}
    before = deepcopy(original)
    budget = MetadataBudget(original)
    budget.update("set", "marker", "y" * 800)
    budget.update("set", "next", "z" * 800)
    budget.update("delete", "proof")
    pressure = budget.summary()
    assert pressure["peak_bytes"] > 8192 and pressure["final_bytes"] < 8192
    assert not pressure["within_limit"] and pressure["first_over_limit"]["key"] == "next"
    assert before == original and "SYNTHETIC" not in json.dumps(pressure)
    assert encoded_size({"x": "<>&\u2028\u2029"}) == len(br'{"x":"\u003c\u003e\u0026\u2028\u2029"}')

    def runner():
        obj = NativeDispatcher.__new__(NativeDispatcher)
        obj.dry_run, obj.runtime_home = True, None
        obj.report = {"actions": []}
        obj.io = SimpleNamespace(cli=Mock(side_effect=AssertionError("unexpected platform access")))
        obj._finish_handoff = Mock()
        return obj

    dispatch = runner()
    item = dict(id="synthetic", status="in_review", assignee_id="worker", labels=[],
                metadata={"proof": "SYNTHETIC" + "x" * 6900, "mtw_result": "ticket:review"})
    before = deepcopy(item)
    dispatch._complete_handoff(item, ticket="ticket", next_status="in_review",
                               next_key="ticket|stage|" + "y" * 1000)
    forecast = dispatch.report["metadata_forecast"]["synthetic"]
    assert not forecast["within_limit"] and forecast["peak_bytes"] > 8192
    assert forecast["first_over_limit"]["key"] == "mtw_native_handoff"
    assert item == before and "SYNTHETIC" not in json.dumps(forecast)
    dispatch.io.cli.assert_not_called()

    recovery = runner()
    recovery._issue_runs = Mock(return_value=[])
    recovery._check_control_safe_for_write = Mock(return_value=None)
    plan = dict(ticket="ticket", already_consumed=True, owner=None, phase="prepared",
                original_status="in_review", next_status="in_review", add_labels=[],
                remove_labels=[], clear_meta=["mtw_native_wait"])
    item = dict(id="synthetic", status="in_review", assignee_id=None, labels=[],
                metadata=dict(mtw_ticket="ticket", mtw_consumed="ticket", mtw_native_wait="ci",
                              mtw_native_handoff=json.dumps(plan)))
    before = deepcopy(item)
    recovery._resume_consumed_handoff(item)
    steps = recovery.report["metadata_forecast"]["synthetic"]["steps"]
    assert [(s["operation"], s["key"]) for s in steps] == [("delete", "mtw_native_wait")]
    assert before == item
    recovery.io.cli.assert_not_called()
    recovery._finish_handoff.assert_called_once()

    dependency = guide("dependency-integrity")
    assert dependency["advisory_only"] and len(dependency["checks"]) == 5
    packet = dict(cause="qa_resume_exhausted", facts={"mtw_native_claim": json.dumps({"role": "qa"})})
    advice = model_packet(packet)["diagnostic_guidance"]
    assert [row["topic"] for row in advice] == ["qa-recovery"]
    assert "不可变 release" in "".join(advice[0]["checks"])
    assert "diagnostic_guidance" not in model_packet({})
    assert "diagnostic_guidance" not in model_packet(dict(packet, mode="retrospective"))
    assert (release / "scripts" / "verify_recipes.py").as_posix() in PYTEST_SUPPLEMENT_GUIDANCE
    assert "仅留结构化回执和退出码" in PYTEST_SUPPLEMENT_GUIDANCE

    receipt = dict(schema="mtw-remote-runtime-smoke-v1", challenge=challenge,
        agent=expected_agent, task=os.environ.get("MULTICA_TASK_ID"),
        release=release.name, release_dir=str(release), source_files=len(files),
        module_sha256={name: hashlib.sha256(files["scripts/" + name + ".py"]).hexdigest()
                       for name in ("metadata_budget", "native_dispatch", "incident_guidance", "project_rsi_worker", "native_verify")},
        os=platform.system(), python=platform.python_version(), executable=sys.executable,
        host_fingerprint=hashlib.sha256(platform.node().encode()).hexdigest()[:16],
        peak_then_cleanup=dict(peak_bytes=pressure["peak_bytes"], final_bytes=pressure["final_bytes"],
                               first_over_limit=pressure["first_over_limit"]),
        handoff_first_over_limit=forecast["first_over_limit"],
        checks=dict(installed_byte_identity=True, installed_import_origins=True,
                    peak_then_cleanup=True, wire_escaping=True, actual_dry_handoff=True,
                    consumed_recovery=True, dependency_integrity=True, rsi_context_selection=True,
                    supplement_guidance=True, no_platform_calls=True, synthetic_inputs_unchanged=True))
    print("MTW_REMOTE_RUNTIME_SMOKE " + json.dumps(receipt, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
