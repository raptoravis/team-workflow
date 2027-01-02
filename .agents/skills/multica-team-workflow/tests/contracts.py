"""Disjoint, balanced contract shards with parallel execution across CPU cores."""
import argparse
import concurrent.futures
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from itertools import zip_longest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from env_isolation import (  # noqa: E402
    AMBIENT_MULTICA_KEYS as _AMBIENT_MULTICA_KEYS,  # noqa: F401 - exposed to environment isolation checks
    isolate_test_env as _isolate_test_env,
)

ADMIN_MODULES = {
    "test_quota_recovery",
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
    "test_codex_accounts",
    "test_bot_avatars",
    "test_avatar_palettes",
    "test_wizard",
    "test_password_gate",
    "test_cleanup",
    "test_cleanup_worktrees",
    "test_shared_cleanup",
    "test_work_window",
    "test_work_schedule_windows",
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


def _worker_init(tests_dir_str, verified_runtime="", template=None):
    _isolate_test_env()
    for folder in (str(Path(tests_dir_str).parent / "scripts"), tests_dir_str):
        if folder not in sys.path:
            sys.path.insert(0, folder)
    if verified_runtime:
        import runtime_bundle
        runtime_bundle.mark_verified(verified_runtime)
    if template:
        import repo_fixture
        repo_fixture.use_seed(template)


def _preverify_runtime():
    """Verify the exact source that the workers will use."""
    import runtime_bundle
    with tempfile.TemporaryDirectory() as verify_tmp:
        scripts = runtime_bundle.runtime_scripts(Path(verify_tmp), apply=True)
        version = scripts.parent.name
    runtime_bundle.mark_verified(version)
    return version


class _LogTail(io.TextIOBase):
    """Keep the last 4000 characters of the combined output after strip()."""

    _limit = 4000

    def __init__(self):
        super().__init__()
        self._buffer = io.StringIO()
        self._tail = ""
        self._pending = ""

    def writable(self):
        return True

    def write(self, text):
        if not isinstance(text, str):
            raise TypeError("expected str")
        # Batch small writes so a single character doesn't copy the whole tail.
        if len(text) < self._limit:
            size = self._buffer.write(text)
            if self._buffer.tell() >= self._limit:
                self._drain()
            return size
        self._drain()
        # Once leading whitespace is settled, a full tail can replace all prior output.
        if not text[-1].isspace() and (self._tail or not text[0].isspace()):
            self._tail = text[-self._limit:]
            self._pending = ""
            return len(text)
        # Bound temporary slices too, even for a single very large write.
        for start in range(0, len(text), self._limit):
            self._append(text[start:start + self._limit])
        return len(text)

    def _drain(self):
        if self._buffer.tell():
            self._append(self._buffer.getvalue())
            self._buffer = io.StringIO()

    def _append(self, block):
        if not self._tail:
            block = block.lstrip()
        content = block.rstrip()
        # Trailing whitespace becomes internal only when more content arrives.
        if content:
            self._tail = (self._tail + self._pending + content)[-self._limit:]
            self._pending = block[len(content):]
        else:
            self._pending = (self._pending + block)[-self._limit:]

    def getvalue(self):
        self._drain()
        return self._tail


def _run_chunk(test_ids):
    t0 = time.perf_counter()
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite()
    for test_id in test_ids:
        suite.addTests(loader.loadTestsFromName(test_id))
    runner_out = io.StringIO()
    captured = _LogTail()
    with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
        result = unittest.TextTestRunner(stream=runner_out, verbosity=1).run(suite)
    dt = time.perf_counter() - t0
    report = ""
    if not result.wasSuccessful():
        parts = [runner_out.getvalue()]
        logs = captured.getvalue()
        if logs:
            parts.append(f"--- captured output ---\n{logs}")
        report = "\n".join(parts)
    return result.testsRun, len(result.skipped), result.wasSuccessful(), report, dt, test_ids[0]


def _build_chunks(suite):
    by_class = {}
    for case in cases(suite):
        test_id = case.id()
        test_class = test_id.rsplit(".", 1)[0]
        by_class.setdefault(test_class, []).append(test_id)
    # Timings affect scheduling only. New classes default to independent cases;
    # known cheap classes are batched to avoid importing them in every process.
    cost_file = TESTS_DIR / "contract_costs.json"
    costs = json.loads(cost_file.read_text(encoding="utf-8")) if cost_file.is_file() else {}
    groups = []
    for name, ids in by_class.items():
        group, pending = [], []
        for test_id in ids:
            if costs.get(test_id, costs.get(name, 1.0)) >= 0.5:
                if pending:
                    group.append(pending)
                    pending = []
                group.append([test_id])
            else:
                pending.append(test_id)
                if len(pending) == 8:
                    group.append(pending)
                    pending = []
        if pending:
            group.append(pending)
        groups.append(group)
    chunks = [chunk for group in zip_longest(*groups) for chunk in group if chunk]
    # Start expensive work early; stable ties keep the class interleaving.
    return sorted(chunks, key=lambda chunk: sum(costs.get(name, costs.get(name.rsplit(".", 1)[0], 1.0))
                                               for name in chunk),
                  reverse=True)


def _git_path():
    """Avoid spawning Git for Windows' cmd/git.exe launcher for every local operation."""
    path = os.environ.get("PATH", "")
    git = shutil.which("git") if sys.platform == "win32" else None
    if git and Path(git).parent.name.lower() == "cmd":
        binary_dir = Path(git).parents[1] / "mingw64" / "bin"
        if (binary_dir / "git.exe").is_file():
            return str(binary_dir) + os.pathsep + path
    return path


def _git_env(root):
    """Disposable Git settings, without sample hooks or background maintenance."""
    template = root / "git-template"
    (template / "info").mkdir(parents=True)
    config = root / "gitconfig"
    config.write_text(
        "[user]\n name = Workflow Fixture\n email = fixture@localhost\n"
        "[commit]\n gpgSign = false\n[gc]\n auto = 0\n"
        "[maintenance]\n auto = false\n[init]\n defaultBranch = main\n"
        f"[core]\n autocrlf = {'true' if sys.platform == 'win32' else 'false'}\n"
        " fscache = true\n longpaths = true\n fsync = none\n"
        + (" symlinks = false\n" if sys.platform == "win32" else ""), encoding="utf8")
    return dict(PATH=_git_path(), GIT_TEMPLATE_DIR=str(template),
                GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")


def main(argv=None):
    _isolate_test_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("core", "install", "admin", "all"))
    parser.add_argument("-j", "--jobs", type=int, default=None, help="Parallel worker count (1 for serial)")
    parser.add_argument("--timings", action="store_true", help="显示最慢分片及含准备、清理的总耗时")
    parser.add_argument("--progress", action="store_true", help="每个测试分片完成后立即显示结果")
    parser.add_argument("--runtime-receipt", type=Path, help="完整套件成功后将已校验的运行时版本写入新文件")
    args = parser.parse_args(argv)
    if args.runtime_receipt and args.suite != "all":
        parser.error("--runtime-receipt 仅适用于 all")
    start = time.perf_counter()
    # A concurrent save must not mix revisions across workers or invalidate a
    # preverified release halfway through hundreds of installation tests.
    with tempfile.TemporaryDirectory(prefix="mtw-suite-") as tmp:
        root = Path(tmp).resolve()
        source = TESTS_DIR.parent
        kit = root / "skills" / source.name
        shutil.copytree(source, kit, symlinks=True, copy_function=shutil.copyfile,
                        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".ruff_cache",
                                                      ".git", ".venv", "node_modules"))
        git_env = _git_env(root)
        old_env = {key: os.environ.get(key) for key in git_env}
        os.environ.update(git_env)
        try:
            verified_runtime = _run(args, kit / "tests", root)
        finally:
            for key, value in old_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    if args.timings:
        print(f"Total including setup and cleanup: {time.perf_counter() - start:.2f}s", flush=True)
    if verified_runtime and args.runtime_receipt:
        with args.runtime_receipt.open("x", encoding="ascii") as receipt:
            receipt.write(verified_runtime)
    raise SystemExit(0 if verified_runtime else 1)


def _run(args, tests_dir, root):
    _worker_init(str(tests_dir))
    import repo_fixture
    jobs = args.jobs if args.jobs is not None else min(os.cpu_count() or 4, 28)
    if jobs > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            runtime = pool.submit(_preverify_runtime)
            seed = pool.submit(repo_fixture.create_seed, root, TESTS_DIR.parent)
            selected = _discover(args.suite, tests_dir)
            verified_runtime, template = runtime.result(), seed.result()
    else:
        selected = _discover(args.suite, tests_dir)
        verified_runtime = _preverify_runtime()
        template = repo_fixture.create_seed(root, TESTS_DIR.parent)
    repo_fixture.use_seed(template)
    if jobs <= 1:
        success = unittest.TextTestRunner(verbosity=2 if args.progress else 1).run(selected).wasSuccessful()
    else:
        success = _run_parallel(selected, tests_dir, jobs, verified_runtime, template, args.timings, args.progress)
    return verified_runtime if success else None


def _discover(suite, tests_dir):
    loader = unittest.defaultTestLoader
    selected = unittest.TestSuite()
    for path in sorted(tests_dir.glob("test*.py")):
        if suite == "all" or shard(path.stem) == suite:
            selected.addTests(loader.loadTestsFromName(path.stem))
    if loader.errors:
        raise SystemExit("\n".join(loader.errors))
    if not selected.countTestCases():
        raise SystemExit("Empty test shard")
    return selected


def _run_parallel(selected, tests_dir, jobs, verified_runtime, template, show_timings, show_progress):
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
        initargs=(str(tests_dir), verified_runtime, template),
    ) as pool:
        if show_progress:
            futures = [pool.submit(_run_chunk, chunk) for chunk in chunks]
            results = (f.result() for f in concurrent.futures.as_completed(futures))
        else:
            results = pool.map(_run_chunk, chunks)
        for ran, skipped, ok, report, dt, first_id in results:
            total_ran += ran
            total_skipped += skipped
            if show_progress:
                print(f"{'OK' if ok else 'FAILED'} {first_id} batch={ran} skipped={skipped} "
                      f"elapsed={dt:.2f}s total={total_ran}", flush=True)
            timings.append((dt, ran, first_id))
            if not ok:
                all_ok = False
                if show_progress:
                    print(report, file=sys.stderr, flush=True)
                else:
                    failures.append(report)
    elapsed = time.perf_counter() - t0
    for report in failures:
        sys.stderr.write(report + "\n")
    if show_timings:
        for dt, ran, first_id in sorted(timings, reverse=True)[:10]:
            print(f"  {dt:6.2f}s ({ran} tests) {first_id}", flush=True)
        by_module = {}
        for dt, _, first_id in timings:
            module = first_id.split(".", 1)[0]
            by_module[module] = by_module.get(module, 0) + dt
        print("Slowest modules (sum of worker time):", flush=True)
        for module, dt in sorted(by_module.items(), key=lambda item: item[1], reverse=True)[:10]:
            print(f"  {dt:6.2f}s {module}", flush=True)
    if total_ran != selected.countTestCases():
        print(f"Expected {selected.countTestCases()} tests, ran {total_ran}", file=sys.stderr)
        all_ok = False
    print(f"Ran {total_ran} tests in {elapsed:.2f}s ({workers} workers)"
          + (f" (skipped={total_skipped})" if total_skipped else ""), flush=True)
    print("OK" if all_ok else "FAILED", flush=True)
    return all_ok


if __name__ == "__main__":
    main()
