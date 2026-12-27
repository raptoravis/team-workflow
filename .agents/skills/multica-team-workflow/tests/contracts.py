"""Disjoint, balanced contract shards with parallel execution across CPU cores."""
import argparse
import concurrent.futures
import contextlib
import io
import os
import sys
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from env_isolation import (  # noqa: E402
    AMBIENT_MULTICA_KEYS as _AMBIENT_MULTICA_KEYS,
    isolate_test_env as _isolate_test_env,
)

ADMIN_MODULES = {
    "test_native",
    "test_native_health",
    "test_workflow_access",
    "test_workflow_admin",
    "test_admin_switch",
    "test_force_reconcile",
    "test_generalbot",
    "test_general_control",
    "test_general_patrol_optimization",
    "test_general_v2",
    "test_feishu_notify",
    "test_watchdog_identity",
    "test_watchdog_monitor",
    "test_watchdog_setup",
    "test_health_false_positives",
}

INSTALL_MODULES = {
    "test_wizard",
    "test_password_gate",
    "test_cleanup",
    "test_cleanup_worktrees",
    "test_shared_cleanup",
    "test_work_window",
    "test_node_refresh",
    "test_runtime_bundle",
    "test_runtime_release",
    "test_runtime_auth",
    "test_runtime_arguments",
    "test_codex_binding",
    "test_engine_switch",
    "test_model_settings",
    "test_installation_sets",
    "test_installation_lock",
    "test_local_tools",
    "test_task_environment",
    "test_resource_prefix",
    "test_label_migration",
    "test_issue_views",
    "test_naming",
    "test_instructions",
    "test_cli_contracts",
}

_HEAVY_MODULES = frozenset({
    "test_wizard",
    "test_native",
    "test_native_health",
    "test_native_dispatch",
    "test_work_window",
    "test_general_patrol_optimization",
    "test_testbot",
    "test_runtime_bundle",
    "test_runtime_release",
    "test_issue_workspace",
    "test_qa_paths",
    "test_unified_intake",
    "test_workflow",
    "test_native_verify",
    "test_cleanup",
    "test_cleanup_worktrees",
    "test_verify_skill",
    "test_resilience",
    "test_automatic_progress",
    "test_gate",
    "test_publisher_check",
    "test_dispatch_efficiency",
    "test_watchdog_setup",
    "test_node_refresh",
    "test_feature_catalog",
})


def cases(suite):
    for entry in suite:
        if isinstance(entry, unittest.TestSuite):
            yield from cases(entry)
        else:
            yield entry


def shard(module):
    if module in ADMIN_MODULES:
        return "admin"
    if module in INSTALL_MODULES:
        return "install"
    return "core"


def _worker_init(tests_dir_str, verified_runtime=""):
    _isolate_test_env()
    for folder in (str(Path(tests_dir_str).parent / "scripts"), tests_dir_str):
        if folder not in sys.path:
            sys.path.insert(0, folder)
    if verified_runtime:
        import runtime_bundle
        runtime_bundle.mark_verified(verified_runtime)


def _preverify_runtime(tests_dir):
    """Run the full release checks once on the real skill source; return its version."""
    import tempfile
    scripts_dir = str(tests_dir.parent / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import runtime_bundle
    with tempfile.TemporaryDirectory() as verify_tmp:
        runtime_bundle.runtime_scripts(Path(verify_tmp), apply=True)
    version = runtime_bundle._version(runtime_bundle._files(runtime_bundle.SOURCE))
    runtime_bundle.mark_verified(version)
    return version


def _run_chunk(test_ids):
    t0 = time.perf_counter()
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite()
    for test_id in test_ids:
        suite.addTests(loader.loadTestsFromName(test_id))
    runner_out = io.StringIO()
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
        result = unittest.TextTestRunner(stream=runner_out, verbosity=1).run(suite)
    dt = time.perf_counter() - t0
    report = ""
    if not result.wasSuccessful():
        parts = [runner_out.getvalue()]
        logs = captured.getvalue().strip()
        if logs:
            parts.append(f"--- captured output ---\n{logs[-4000:]}")
        report = "\n".join(parts)
    return result.testsRun, len(result.skipped), result.wasSuccessful(), report, dt, test_ids[0]


def _build_chunks(suite):
    by_module = {}
    for case in cases(suite):
        test_id = case.id()
        mod = test_id.split(".", 1)[0]
        by_module.setdefault(mod, []).append(test_id)
    heavy_chunks = []
    light_chunks = []
    for mod, ids in by_module.items():
        if mod in _HEAVY_MODULES:
            step = 2
            for i in range(0, len(ids), step):
                heavy_chunks.append(ids[i:i + step])
        else:
            step = 8
            for i in range(0, len(ids), step):
                light_chunks.append(ids[i:i + step])
    return heavy_chunks + light_chunks


def main(argv=None):
    _isolate_test_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("core", "install", "admin", "all"))
    parser.add_argument("-j", "--jobs", type=int, default=None, help="Parallel worker count (1 for serial)")
    parser.add_argument("--timings", action="store_true", help="Print slowest test chunks")
    parser.add_argument("--progress", action="store_true", help="Flush each test batch result as it finishes")
    args = parser.parse_args(argv)
    tests_dir = TESTS_DIR
    if str(tests_dir) not in sys.path:
        sys.path.insert(0, str(tests_dir))
    loader = unittest.defaultTestLoader
    selected = unittest.TestSuite()
    for path in sorted(tests_dir.glob("test*.py")):
        if args.suite == "all" or shard(path.stem) == args.suite:
            selected.addTests(loader.loadTestsFromName(path.stem))
    if loader.errors:
        raise SystemExit("\n".join(loader.errors))
    if not selected.countTestCases():
        raise SystemExit("Empty test shard")
    jobs = args.jobs if args.jobs is not None else min(os.cpu_count() or 4, 14)
    verified_runtime = _preverify_runtime(tests_dir)
    if jobs <= 1:
        raise SystemExit(not unittest.TextTestRunner(verbosity=2 if args.progress else 1).run(selected).wasSuccessful())
    chunks = _build_chunks(selected)
    workers = max(1, min(jobs, len(chunks)))
    t0 = time.perf_counter()
    total_ran = 0
    total_skipped = 0
    all_ok = True
    failures = []
    timings = []
    with concurrent.futures.ProcessPoolExecutor(
        max_workers=workers,
        initializer=_worker_init,
        initargs=(str(tests_dir), verified_runtime),
    ) as pool:
        if args.progress:
            futures = [pool.submit(_run_chunk, chunk) for chunk in chunks]
            results = (f.result() for f in concurrent.futures.as_completed(futures))
        else:
            results = pool.map(_run_chunk, chunks)
        for ran, skipped, ok, report, dt, first_id in results:
            total_ran += ran
            total_skipped += skipped
            if args.progress:
                print(f"{'OK' if ok else 'FAILED'} {first_id} batch={ran} skipped={skipped} "
                      f"elapsed={dt:.2f}s total={total_ran}", flush=True)
            timings.append((dt, ran, first_id))
            if not ok:
                all_ok = False
                failures.append(report)
    elapsed = time.perf_counter() - t0
    for report in failures:
        sys.stderr.write(report + "\n")
    if args.timings:
        for dt, ran, first_id in sorted(timings, reverse=True)[:10]:
            print(f"  {dt:6.2f}s ({ran} tests) {first_id}", flush=True)
    print(f"Ran {total_ran} tests in {elapsed:.2f}s ({workers} workers)"
          + (f" (skipped={total_skipped})" if total_skipped else ""), flush=True)
    print("OK" if all_ok else "FAILED", flush=True)
    raise SystemExit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
