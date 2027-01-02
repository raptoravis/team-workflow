"""Unit and integration tests for runtime_bundle immutable snapshot releases and pre-publish gates."""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import env_isolation  # noqa: E402,F401
import runtime_bundle as bundle  # noqa: E402


def _copy_skill_tree(source: Path, dest: Path) -> Path:
    for folder, pattern in (("scripts", "*.py"), ("scripts", "*.mjs"), ("templates", "*.tmpl"), ("avatars", "*.png")):
        out_dir = dest / folder
        out_dir.mkdir(parents=True, exist_ok=True)
        for item in sorted((source / folder).glob(pattern)):
            (out_dir / item.name).write_bytes(item.read_bytes())
    return dest


def _write_minimal_source(dest: Path, *, py_body: str = "VALUE = 1\n", mjs_body: str = "export const v = 1;\n",
                          tmpl_body: str = "hello __NAME__\n") -> Path:
    (dest / "scripts").mkdir(parents=True, exist_ok=True)
    (dest / "templates").mkdir(parents=True, exist_ok=True)
    (dest / "scripts" / "alpha.py").write_text(py_body, encoding="utf-8", newline="\n")
    (dest / "scripts" / "helper.mjs").write_text(mjs_body, encoding="utf-8", newline="\n")
    (dest / "templates" / "worker.tmpl").write_text(tmpl_body, encoding="utf-8", newline="\n")
    return dest


def _write_importable_source(dest):
    """Small real package for failure injection; the cold-publish test uses the full skill.

    Every required import is a real file, so removing one or importing an absent
    export still fails in the isolated interpreter rather than a mocked probe.
    """
    _write_minimal_source(dest)
    modules = (
        "native_dispatch native_verify cleanup_worktrees feature_catalog playwright_agents "
        "dispatch_runtime check_runtime dev_checks model_trial finding_intake intake_handoff "
        "external_intake testbot_gate publisher_plan dispatch_entry worker_context "
        "doki_local_server general_patrol_runtime general_patrol_entry general_patrol_identity "
        "general_patrol_setup watchdog_runtime watchdog_entry watchdog_identity watchdog_verify "
        "watchdog_setup native_contract"
    ).split()
    for name in modules:
        (dest / "scripts" / f"{name}.py").write_text("VALUE = 1\n", encoding="utf8")
    (dest / "scripts/worker_context.py").write_text(
        "import argparse\n"
        "if __name__ == '__main__':\n"
        "    parser = argparse.ArgumentParser()\n"
        "    parser.add_argument('--workspace')\n"
        "    parser.parse_args()\n", encoding="utf8")
    return dest


class RuntimeBundleUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        saved_cache = dict(bundle._SOURCE_CACHE)
        self.addCleanup(lambda: (bundle._SOURCE_CACHE.clear(), bundle._SOURCE_CACHE.update(saved_cache)))

    def test_import_probe_uses_supplied_environment_and_staging_directory(self):
        src = _write_minimal_source(self.root / "src")
        env = {"HOME": str(self.root)}
        with patch.object(bundle.subprocess, "run") as run:
            scripts = bundle.runtime_scripts(self.root / "home", apply=True, source=src, import_env=env)
        self.assertEqual(run.call_args.kwargs["env"], env)
        self.assertEqual(run.call_args.kwargs["cwd"], Path(run.call_args.args[0][-1]).parent)
        self.assertEqual(run.call_args.kwargs["cwd"].name, scripts.parent.name)

    def test_publish_checks_new_release_contents_after_import_probe(self):
        src = _write_minimal_source(self.root / "src")
        def change_source(args, **kwargs):
            (Path(args[-1]) / "alpha.py").write_bytes(b"changed")

        with patch.object(bundle.subprocess, "run", side_effect=change_source):
            with self.assertRaisesRegex(ValueError, "Runtime snapshot changed"):
                bundle.runtime_scripts(self.root / "home", apply=True, source=src)

    def test_publish_retries_transient_windows_rename_but_not_permanent_errors(self):
        src = _write_minimal_source(self.root / "src")
        original = Path.rename
        for code, attempts in ((5, 4), (32, 4), (87, 1)):
            home = self.root / str(code)
            error = PermissionError("busy")
            error.winerror = code
            with patch.object(bundle.subprocess, "run"), patch.object(bundle.time, "sleep"), \
                    patch.object(Path, "rename", side_effect=error) as rename:
                with self.assertRaises(PermissionError):
                    bundle.runtime_scripts(home, apply=True, source=src)
                self.assertEqual(rename.call_count, attempts)
                self.assertFalse(any(p.is_dir() for p in (home / "releases").iterdir()))

        attempts = []
        def busy_once(path, target):
            attempts.append(path)
            if len(attempts) == 1:
                transient = PermissionError("busy")
                transient.winerror = 5
                raise transient
            return original(path, target)

        with patch.object(bundle.subprocess, "run"), patch.object(bundle.time, "sleep"), \
                patch.object(Path, "rename", busy_once):
            scripts = bundle.runtime_scripts(self.root / "retry", apply=True, source=src)
        self.assertEqual(len(attempts), 2)
        self.assertEqual((scripts / "alpha.py").read_bytes(), (src / "scripts/alpha.py").read_bytes())

    def test_version_hash_determinism_sensitivity_and_ignored_entries(self):
        src_a = _write_minimal_source(self.root / "src-a")
        src_b = _write_minimal_source(self.root / "src-b")
        # Non-bundle files and timestamps must not affect snapshot digest.
        (src_a / "SKILL.md").write_text("skill docs\n", encoding="utf-8")
        (src_a / "README.md").write_text("readme\n", encoding="utf-8")
        (src_a / "scripts" / "notes.txt").write_text("ignored\n", encoding="utf-8")
        (src_a / "templates" / "notes.md").write_text("ignored\n", encoding="utf-8")
        os.utime(src_b / "scripts" / "alpha.py", (1_700_000_000, 1_700_000_000))

        files_a = bundle._files(src_a, use_cache=False)
        files_b = bundle._files(src_b, use_cache=False)
        self.assertEqual(sorted(files_a.keys()), ["scripts/alpha.py", "scripts/helper.mjs", "templates/worker.tmpl"])
        self.assertEqual(files_a, files_b)

        ver_a = bundle._version(files_a)
        ver_b = bundle._version(files_b)
        self.assertEqual(ver_a, ver_b)
        self.assertRegex(ver_a, r"^[0-9a-f]{24}$")

        seen = {ver_a}
        for mutate in (
            lambda d: (d / "scripts" / "alpha.py").write_text("VALUE = 2\n", encoding="utf-8"),
            lambda d: (d / "scripts" / "helper.mjs").write_text("export const v = 2;\n", encoding="utf-8"),
            lambda d: (d / "templates" / "worker.tmpl").write_text("hi __NAME__\n", encoding="utf-8"),
            lambda d: (d / "scripts" / "extra.py").write_text("EXTRA = True\n", encoding="utf-8"),
            lambda d: (d / "scripts" / "helper.mjs").unlink(),
        ):
            variant = _write_minimal_source(self.root / f"variant-{len(seen)}")
            mutate(variant)
            ver = bundle._version(bundle._files(variant, use_cache=False))
            self.assertRegex(ver, r"^[0-9a-f]{24}$")
            self.assertNotIn(ver, seen)
            seen.add(ver)

    def test_source_cache_defensive_copy_invalidation_and_bounded_eviction(self):
        bundle._SOURCE_CACHE.clear()
        src = _write_minimal_source(self.root / "cached-src")
        first = bundle._files(src, use_cache=True)
        self.assertIn(src, bundle._SOURCE_CACHE)
        first["scripts/alpha.py"] = b"CORRUPTED"
        first["injected.py"] = b"1"
        second = bundle._files(src, use_cache=True)
        self.assertEqual(second["scripts/alpha.py"], b"VALUE = 1\n")
        self.assertNotIn("injected.py", second)

        # Same byte length with updated mtime_ns must invalidate cached snapshot bytes.
        alpha = src / "scripts" / "alpha.py"
        old_stat = alpha.stat()
        alpha.write_bytes(b"VALUE = 9\n")
        os.utime(alpha, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000))
        updated = bundle._files(src, use_cache=True)
        self.assertEqual(updated["scripts/alpha.py"], b"VALUE = 9\n")

        # use_cache=False must not populate _SOURCE_CACHE.
        bundle._SOURCE_CACHE.clear()
        uncached = bundle._files(src, use_cache=False)
        self.assertEqual(uncached["scripts/alpha.py"], b"VALUE = 9\n")
        self.assertEqual(len(bundle._SOURCE_CACHE), 0)

        # Scanning >8 distinct roots keeps _SOURCE_CACHE bounded at <= 8 entries.
        for idx in range(12):
            root_i = _write_minimal_source(self.root / f"pool-{idx}", py_body=f"V = {idx}\n")
            bundle._files(root_i, use_cache=True)
            self.assertLessEqual(len(bundle._SOURCE_CACHE), 8)

    def test_check_undefined_names_across_scopes_closures_classes_globals_and_imports(self):
        self.assertEqual(
            bundle.check_undefined_names("x = missing_top + 1\n", "m.py"),
            [("top", "missing_top")],
        )
        self.assertEqual(
            bundle.check_undefined_names("def fn():\n    return missing_fn()\n", "m.py"),
            [("fn", "missing_fn")],
        )
        self.assertEqual(
            bundle.check_undefined_names(
                "def outer(seed):\n"
                "    local_val = seed + 1\n"
                "    def inner():\n"
                "        return local_val\n"
                "    return inner\n",
                "closure.py",
            ),
            [],
        )
        self.assertEqual(
            bundle.check_undefined_names(
                "def outer():\n"
                "    def inner():\n"
                "        return missing_nested\n"
                "    return inner\n",
                "nested.py",
            ),
            [("inner", "missing_nested")],
        )
        self.assertEqual(
            bundle.check_undefined_names("class Cls:\n    attr = missing_cls_var\n", "cls.py"),
            [("Cls", "missing_cls_var")],
        )
        # Class body can reference an earlier attribute in the same class body,
        # whereas unqualified reference inside a method is an unbound global at runtime.
        self.assertEqual(
            bundle.check_undefined_names(
                "class Cls:\n"
                "    A = 1\n"
                "    B = A + 1\n"
                "    META = (__qualname__, __module__)\n",
                "cls_ok.py",
            ),
            [],
        )
        self.assertEqual(
            bundle.check_undefined_names(
                "class Cls:\n"
                "    A = 1\n"
                "    def method(self):\n"
                "        return A\n",
                "cls_leak.py",
            ),
            [("method", "A")],
        )
        # global assignment or global import in one function satisfies reader functions,
        # while a bare `global G` without assignment anywhere is still undefined.
        self.assertEqual(
            bundle.check_undefined_names(
                "def init():\n"
                "    global G, JMOD\n"
                "    import json as JMOD\n"
                "    G = 42\n"
                "def reader():\n"
                "    return G, JMOD.dumps({})\n",
                "globals_ok.py",
            ),
            [],
        )
        self.assertEqual(
            bundle.check_undefined_names(
                "def reader():\n"
                "    global UNASSIGNED_GLOBAL\n"
                "    return UNASSIGNED_GLOBAL\n",
                "globals_bad.py",
            ),
            [("reader", "UNASSIGNED_GLOBAL")],
        )
        # A local import inside fn_a must not mask a missing import in sibling fn_b.
        self.assertEqual(
            bundle.check_undefined_names(
                "def fn_a():\n"
                "    import math\n"
                "    return math.pi\n"
                "def fn_b():\n"
                "    return math.e\n",
                "sibling_import.py",
            ),
            [("fn_b", "math")],
        )
        comp_missing = bundle.check_undefined_names("items = [missing_comp for _ in range(3)]\n", "comp.py")
        self.assertEqual([ident for _, ident in comp_missing], ["missing_comp"])
        self.assertEqual(
            bundle.check_undefined_names(
                "from __future__ import annotations\n"
                "def typed(arg: NonExistentType) -> ReturnGhost:\n"
                "    return 1\n",
                "future_ann.py",
            ),
            [],
        )
        self.assertEqual(
            bundle.check_undefined_names("from math import *\nval = cos(0)\n", "star.py"),
            [],
        )

    def test_redirected_and_non_regular_paths_fail_closed(self):
        bad_src = _write_minimal_source(self.root / "bad-src")
        (bad_src / "scripts" / "dir_as_script.py").mkdir()
        with self.assertRaisesRegex(ValueError, "Redirected runtime source"):
            bundle._files(bad_src, use_cache=False)

        good_src = _write_minimal_source(self.root / "good-src")
        (self.root / "nested").mkdir()
        dotdot_src = self.root / "nested" / ".." / "good-src"
        with self.assertRaisesRegex(ValueError, "Redirected runtime source"):
            bundle._files(dotdot_src, use_cache=False)

        outside_py = self.root / "outside.py"
        outside_py.write_text("OUTSIDE = 1\n", encoding="utf-8")
        sym_src = _write_minimal_source(self.root / "sym-src")
        sym_link = sym_src / "scripts" / "linked.py"
        try:
            sym_link.symlink_to(outside_py)
        except OSError:
            sym_link = None
        if sym_link is not None:
            with self.assertRaisesRegex(ValueError, "Redirected runtime source"):
                bundle._files(sym_src, use_cache=False)

        dotdot_home = self.root / "nested" / ".." / "home"
        for apply_flag in (False, True):
            with self.assertRaisesRegex(ValueError, "Redirected runtime destination"):
                bundle.runtime_scripts(dotdot_home, apply=apply_flag, source=good_src)

    def test_installed_home_and_release_tree_integrity(self):
        src = _write_minimal_source(self.root / "src")
        home = self.root / "state"
        with patch.object(bundle, "_VERIFIED_SOURCES", set()), patch.object(bundle.subprocess, "run") as run_mock:
            scripts = bundle.runtime_scripts(home, apply=True, source=src)
        run_mock.assert_called_once()
        release_dir = scripts.parent
        self.assertEqual(bundle.installed_home(scripts / "alpha.py"), home)
        self.assertIsNone(bundle.installed_home(src / "scripts" / "alpha.py"))

        pycache = scripts / "__pycache__"
        pycache.mkdir()
        for valid_pyc in (
            "alpha.cpython-312.pyc",
            "alpha.cpython-313t.opt-1.pyc",
            "alpha.pypy-310.opt-2.pyc",
        ):
            pyc_path = pycache / valid_pyc
            pyc_path.write_bytes(b"pyc")
            self.assertIn("scripts/alpha.py", bundle._release_files(release_dir))
            pyc_path.unlink()

        # Orphan bytecode or directory masquerading as bytecode must be rejected.
        orphan = pycache / "ghost.cpython-312.pyc"
        orphan.write_bytes(b"pyc")
        with self.assertRaisesRegex(ValueError, "Unknown runtime entry"):
            bundle._release_files(release_dir)
        orphan.unlink()

        fake_pyc_dir = pycache / "alpha.cpython-312.pyc"
        fake_pyc_dir.mkdir()
        with self.assertRaisesRegex(ValueError, "Unknown runtime entry"):
            bundle._release_files(release_dir)
        fake_pyc_dir.rmdir()

        # Tampered .mtw-release marker fails both installed_home and idempotent republish.
        marker = release_dir / ".mtw-release"
        original_marker = marker.read_text(encoding="ascii")
        marker.write_text("0" * 24, encoding="ascii")
        with self.assertRaisesRegex(ValueError, "Invalid MTW runtime release"):
            bundle.installed_home(scripts / "alpha.py")
        with self.assertRaisesRegex(ValueError, "snapshot changed"):
            bundle.runtime_scripts(home, apply=True, source=src)
        marker.write_text(original_marker, encoding="ascii")
        self.assertEqual(bundle.installed_home(scripts / "alpha.py"), home)

    def test_validate_cache_entry_enforces_releases_and_evidence_contracts(self):
        src = _write_minimal_source(self.root / "src")
        home = self.root / "home"
        with patch.object(bundle, "_VERIFIED_SOURCES", set()), patch.object(bundle.subprocess, "run"):
            scripts = bundle.runtime_scripts(home, apply=True, source=src)
        releases = home / "releases"
        bundle.validate_cache_entry(releases)

        # Reject non-directory or non-canonical cache entry.
        plain_file = self.root / "not-a-dir"
        plain_file.write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unrecognized runtime cache"):
            bundle.validate_cache_entry(plain_file)
        (home / "nested").mkdir()
        with self.assertRaisesRegex(ValueError, "Unrecognized runtime cache"):
            bundle.validate_cache_entry(home / "nested" / ".." / "releases")

        # Tampered script content inside an installed release is caught via content hash mismatch.
        alpha = scripts / "alpha.py"
        original_alpha = alpha.read_bytes()
        alpha.write_bytes(b"VALUE = 999\n")
        with self.assertRaisesRegex(ValueError, "Modified runtime release"):
            bundle.validate_cache_entry(releases)
        alpha.write_bytes(original_alpha)
        bundle.validate_cache_entry(releases)

        # Tampered .gitignore or malformed directory names inside releases/ fail validation.
        gitignore = releases / ".gitignore"
        gitignore.write_text("!*\n", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "Unknown runtime cache directory"):
            bundle.validate_cache_entry(releases)
        gitignore.write_text("*\n", encoding="ascii")

        for bad_dir_name in ("short", "A" * 24, "g" * 24):
            bad_dir = releases / bad_dir_name
            bad_dir.mkdir()
            with self.assertRaisesRegex(ValueError, "Unknown runtime cache directory"):
                bundle.validate_cache_entry(releases)
            bad_dir.rmdir()

        # Verify-cache requires 64-char hex directories with only npm.json / checks.json / receipt.json.
        vcache = home / "verify-cache"
        slot = vcache / ("a1b2c3d4" * 8)
        slot.mkdir(parents=True)
        for allowed in ("npm.json", "checks.json", "receipt.json"):
            (slot / allowed).write_text("{}", encoding="utf-8")
        bundle.validate_cache_entry(vcache)

        rogue_file = slot / "rogue.json"
        rogue_file.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Unknown cached evidence"):
            bundle.validate_cache_entry(vcache)
        rogue_file.unlink()

        rogue_sub = slot / "npm.json.dir"
        rogue_sub.mkdir()
        with self.assertRaisesRegex(ValueError, "Unknown cached evidence"):
            bundle.validate_cache_entry(vcache)
        rogue_sub.rmdir()

        wrong_len_slot = vcache / ("f" * 24)
        wrong_len_slot.mkdir()
        with self.assertRaisesRegex(ValueError, "Unknown runtime cache directory"):
            bundle.validate_cache_entry(vcache)
        wrong_len_slot.rmdir()
        bundle.validate_cache_entry(vcache)

    def test_mark_verified_scopes_skip_to_exact_version_and_interpreter(self):
        src = _write_minimal_source(self.root / "src")
        ver = bundle._version(bundle._files(src, use_cache=False))
        with patch.object(bundle, "_VERIFIED_SOURCES", {(ver, "/nonexistent/other-python")}):
            with patch.object(bundle.subprocess, "run") as run_other_interp:
                bundle.runtime_scripts(self.root / "h1", apply=True, source=src)
            run_other_interp.assert_called_once()

        with patch.object(bundle, "_VERIFIED_SOURCES", set()):
            bundle.mark_verified(ver)
            self.assertIn((ver, sys.executable), bundle._VERIFIED_SOURCES)
            with patch.object(bundle.subprocess, "run") as run_same:
                bundle.runtime_scripts(self.root / "h2", apply=True, source=src)
            run_same.assert_not_called()

            # Mutating 1 byte changes version digest and forces full pre-publish verification again.
            (src / "scripts" / "alpha.py").write_text("VALUE = 2\n", encoding="utf-8")
            with patch.object(bundle.subprocess, "run") as run_mutated:
                bundle.runtime_scripts(self.root / "h3", apply=True, source=src)
            run_mutated.assert_called_once()


class RuntimeBundleIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        saved_cache = dict(bundle._SOURCE_CACHE)
        self.addCleanup(lambda: (bundle._SOURCE_CACHE.clear(), bundle._SOURCE_CACHE.update(saved_cache)))

    def test_cold_publish_runs_real_ast_symtable_and_isolated_25_module_import_and_decouples_snapshots(self):
        skill_copy = _copy_skill_tree(bundle.SOURCE, self.root / "skill-copy")
        home = self.root / "runtime-home"

        with patch.object(bundle, "_VERIFIED_SOURCES", set()):
            preview = bundle.runtime_scripts(home, apply=False, source=skill_copy)
            self.assertFalse(home.exists())

            published_v1 = bundle.runtime_scripts(home, apply=True, source=skill_copy)
            self.assertEqual(published_v1, preview)
            v1_hash = published_v1.parent.name
            self.assertTrue(re.fullmatch(r"[0-9a-f]{24}", v1_hash))
            self.assertEqual((home / "releases" / ".gitignore").read_text(encoding="ascii"), "*\n")
            self.assertEqual((published_v1.parent / ".mtw-release").read_text(encoding="ascii"), v1_hash)
            # Isolated `-I -B` import probe must not pollute the published snapshot with __pycache__.
            self.assertFalse((published_v1 / "__pycache__").exists())

            v1_worker_bytes = (published_v1 / "worker_context.py").read_bytes()
            (skill_copy / "scripts" / "worker_context.py").write_bytes(
                v1_worker_bytes + b"\n# working-tree drift after v1 publish\n"
            )
            # Published v1 snapshot stays immutable when working tree changes.
            self.assertEqual((published_v1 / "worker_context.py").read_bytes(), v1_worker_bytes)

            published_v2 = bundle.runtime_scripts(home, apply=True, source=skill_copy)
            v2_hash = published_v2.parent.name
            self.assertNotEqual(v1_hash, v2_hash)
            self.assertTrue(re.fullmatch(r"[0-9a-f]{24}", v2_hash))
            self.assertEqual(bundle.installed_home(published_v1 / "worker_context.py"), home)
            self.assertEqual(bundle.installed_home(published_v2 / "worker_context.py"), home)
            bundle.validate_cache_entry(home / "releases")

    def test_broken_bundle_syntax_undefined_symbol_and_isolated_import_failures_preserve_installed_release(self):
        skill_copy = _write_importable_source(self.root / "skill-copy")
        home = self.root / "runtime-home"

        with patch.object(bundle, "_VERIFIED_SOURCES", set()):
            published_v1 = bundle.runtime_scripts(home, apply=True, source=skill_copy)
            v1_hash = published_v1.parent.name
            releases_dir = home / "releases"
            expected_entries = {".gitignore", v1_hash}
            target_script = skill_copy / "scripts" / "worker_context.py"
            clean_worker = target_script.read_bytes()
            installed_worker = (published_v1 / "worker_context.py").read_bytes()

            def assert_v1_untouched():
                self.assertEqual({p.name for p in releases_dir.iterdir()}, expected_entries)
                self.assertEqual((published_v1 / "worker_context.py").read_bytes(), installed_worker)
                self.assertEqual(bundle.installed_home(published_v1 / "worker_context.py"), home)
                bundle.validate_cache_entry(releases_dir)

            # 1. SyntaxError gate
            target_script.write_bytes(clean_worker + b"\ndef broken_syntax(:\n")
            with self.assertRaises(SyntaxError):
                bundle.runtime_scripts(home, apply=True, source=skill_copy)
            target_script.write_bytes(clean_worker)
            assert_v1_untouched()

            # 2. Undefined global symbol gate (AST valid, caught by symtable before subprocess)
            target_script.write_bytes(
                clean_worker + b"\ndef _ermt9_gate_probe():\n    return ERMT9_UNDEFINED_GLOBAL_SENTINEL\n"
            )
            with self.assertRaisesRegex(NameError, r"_ermt9_gate_probe:ERMT9_UNDEFINED_GLOBAL_SENTINEL"):
                bundle.runtime_scripts(home, apply=True, source=skill_copy)
            target_script.write_bytes(clean_worker)
            assert_v1_untouched()

            # 3. Isolated subprocess cross-module symbol ImportError (passes AST + symtable, fails `-I -B` import)
            target_script.write_bytes(
                b"from native_contract import ERMT9_NONEXISTENT_EXPORT\n" + clean_worker
            )
            self.assertEqual(
                bundle.check_undefined_names(target_script.read_text(encoding="utf-8"), "worker_context.py"),
                [],
            )
            with self.assertRaises(subprocess.CalledProcessError):
                bundle.runtime_scripts(home, apply=True, source=skill_copy)
            target_script.write_bytes(clean_worker)
            assert_v1_untouched()

            # 4. Missing required core module in isolated subprocess 25-module import list
            watchdog_setup = skill_copy / "scripts" / "watchdog_setup.py"
            saved_watchdog = watchdog_setup.read_bytes()
            watchdog_setup.unlink()
            with self.assertRaises(subprocess.CalledProcessError):
                bundle.runtime_scripts(home, apply=True, source=skill_copy)
            watchdog_setup.write_bytes(saved_watchdog)
            assert_v1_untouched()

        proc = subprocess.run(
            [sys.executable, "-B", str(published_v1 / "worker_context.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--workspace", proc.stdout)


if __name__ == "__main__":
    unittest.main()
