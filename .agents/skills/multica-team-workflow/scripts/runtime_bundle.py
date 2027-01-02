"""Publish self-contained local runtime snapshots without changing a running release."""

import ast
import builtins
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess
import symtable
import sys
import tempfile
import time


SOURCE = Path(__file__).resolve().parents[1]
_SOURCE_CACHE = {}
# Release versions whose compile/undefined-name/import checks already passed in this
# process. Only filled explicitly by mark_verified(); publishing never adds to it.
_VERIFIED_SOURCES = set()


def mark_verified(version):
    """Record that ``version`` passed the full pre-publish checks with this interpreter."""
    _VERIFIED_SOURCES.add((version, sys.executable))

_IMPLICIT_NAMES = frozenset(dir(builtins)) | frozenset({
    "__name__", "__file__", "__doc__", "__package__", "__loader__",
    "__spec__", "__annotations__", "__builtins__", "__cached__", "__path__",
    "__all__", "__class__", "__qualname__", "__module__", "__conditional_annotations__",
    "__firstlineno__", "__static_attributes__",  # Python 3.13+ class-body implicit names.
})


def check_undefined_names(source, filename="<string>"):
    """Fail fast on undefined global/free names inside module, class, or function bodies."""
    tree = ast.parse(source, filename=filename, mode="exec")
    if any(isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names)
           for node in ast.walk(tree)):
        return []
    root = symtable.symtable(source, filename, "exec")
    defined = set(_IMPLICIT_NAMES)
    for sym in root.get_symbols():
        if sym.is_assigned() or sym.is_imported() or sym.is_namespace():
            defined.add(sym.get_name())

    def collect_global_assigns(tbl):
        for sym in tbl.get_symbols():
            if sym.is_declared_global() and (sym.is_assigned() or sym.is_imported()):
                defined.add(sym.get_name())
        for child in tbl.get_children():
            collect_global_assigns(child)

    collect_global_assigns(root)
    missing = []

    def walk(tbl):
        if tbl.get_type() == "annotation":
            return
        for sym in tbl.get_symbols():
            name = sym.get_name()
            if name in defined:
                continue
            if tbl.get_type() == "module":
                if sym.is_referenced() and not (sym.is_assigned() or sym.is_imported() or sym.is_namespace()):
                    missing.append((tbl.get_name(), name))
            elif sym.is_global() and sym.is_referenced() and not (sym.is_assigned() or sym.is_imported()):
                missing.append((tbl.get_name(), name))
        for child in tbl.get_children():
            walk(child)

    walk(root)
    return sorted(set(missing))


def _file_stat(path):
    """The parent is already resolved. Reject links and Windows reparse points at the leaf."""
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f"Redirected runtime source: {path}")
    return info


def _files(root, *, use_cache=True):
    root_path = Path(root)
    paths = []
    sig = []
    for folder, suffixes in (("scripts", (".py", ".mjs")), ("templates", (".tmpl",)), ("avatars", (".png",))):
        directory = root_path / folder
        if directory.is_symlink() or directory.resolve() != directory:
            raise ValueError(f"Redirected runtime source: {directory}")
        if not directory.exists():
            continue
        for path in sorted(directory.iterdir()):
            if not any(path.match("*" + suffix) for suffix in suffixes):
                continue
            st = _file_stat(path)
            rel = path.relative_to(root_path).as_posix()
            paths.append((rel, path))
            sig.append((rel, st.st_mtime_ns, st.st_size))
    sig_key = tuple(sig)
    if use_cache:
        cached = _SOURCE_CACHE.get(root_path)
        if cached and cached[0] == sig_key:
            return dict(cached[1])
    result = {rel: path.read_bytes() for rel, path in paths}
    if use_cache:
        if root_path not in _SOURCE_CACHE and len(_SOURCE_CACHE) >= 8:
            _SOURCE_CACHE.pop(next(iter(_SOURCE_CACHE)))
        _SOURCE_CACHE[root_path] = (sig_key, dict(result), _version(result))
    return result


def _files_and_version(root, *, use_cache=True):
    root_path = Path(root)
    files = _files(root_path, use_cache=use_cache)
    if use_cache:
        cached = _SOURCE_CACHE.get(root_path)
        if cached and len(cached) >= 3 and cached[1] == files:
            return files, cached[2]
    return files, _version(files)


def _version(files):
    manifest = {name: hashlib.sha256(body).hexdigest() for name, body in files.items()}
    return _manifest_version(manifest)


def _manifest_version(manifest):
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()[:24]


def _release_files(root):
    """Account for the entire installed tree, including generated bytecode."""
    files = _files(root, use_cache=False)
    directories = {"scripts", "templates", "avatars", "scripts/__pycache__"}
    pending = list(root.iterdir())
    while pending:
        path = pending.pop()
        name = path.relative_to(root).as_posix()
        if name in files:
            _file_stat(path)
            continue
        if path.is_symlink() or path.resolve() != path:
            raise ValueError(f"Redirected runtime entry: {path}")
        if name in directories and path.is_dir():
            pending.extend(path.iterdir())
            continue
        if name == ".mtw-release" and path.is_file():
            continue
        bytecode = re.fullmatch(r"scripts/__pycache__/(\w+)\.(?:cpython|pypy)-\d+t?(?:\.opt-[12])?\.pyc", name)
        if bytecode and f"scripts/{bytecode[1]}.py" in files and path.is_file():
            continue
        raise ValueError(f"Unknown runtime entry: {path}")
    return files


def installed_home(script):
    release = Path(script).resolve().parents[1]
    if release.parent.name != "releases":
        return None
    if (release / ".mtw-release").read_text(encoding="ascii") != release.name:
        raise ValueError("Invalid MTW runtime release")
    return release.parent.parent


def runtime_scripts(home, *, apply, source=SOURCE, import_env=None, expected_version=None):
    """Preview only computes the path. Publish complete trees by same-volume rename."""
    releases = Path(home).absolute() / "releases"
    use_cache = expected_version is None
    files, version = _files_and_version(source, use_cache=use_cache)
    if expected_version is not None and version != expected_version:
        raise ValueError("运行代码与已验证版本不符")
    target = releases / version
    if target.resolve() != target:
        raise ValueError("Redirected runtime destination")
    if not apply:
        return target / "scripts"
    releases.mkdir(parents=True, exist_ok=True)
    ignore = releases / ".gitignore"
    if ignore.resolve() != ignore:
        raise ValueError("Redirected release ignore file")
    if not ignore.exists():
        ignore.write_text("*\n", encoding="ascii")
    if not target.exists():
        already_verified = (version, sys.executable) in _VERIFIED_SOURCES
        with tempfile.TemporaryDirectory(dir=releases) as tmp:
            stage = Path(tmp) / version
            for folder in {Path(name).parent for name in files}:
                (stage / folder).mkdir(parents=True, exist_ok=True)
            for name, body in files.items():
                path = stage / name
                path.write_bytes(body)
                if not already_verified and name.endswith(".py"):
                    compile(body, name, "exec")
                    undefined = check_undefined_names(body.decode("utf8"), name)
                    if undefined:
                        detail = ", ".join(f"{scope}:{ident}" for scope, ident in undefined)
                        raise NameError(f"Undefined names in {name}: {detail}")
            (stage / ".mtw-release").write_text(version, encoding="ascii")
            if not already_verified:
                # Catch inconsistent imports before any agent gets this path.
                subprocess.run(
                    [sys.executable, "-I", "-B", "-c",
                     "import sys; sys.path.insert(0,sys.argv[1]); "
                     "import native_dispatch,native_verify,cleanup_worktrees,feature_catalog,playwright_agents,"
                     "dispatch_runtime,check_runtime,dev_checks,model_trial,finding_intake,intake_handoff,external_intake,testbot_gate,publisher_plan,dispatch_entry,worker_context,"
                     "doki_local_server,general_patrol_runtime,general_patrol_entry,general_patrol_identity,general_patrol_setup,"
                     "watchdog_runtime,watchdog_entry,watchdog_identity,watchdog_verify,watchdog_setup", str(stage / "scripts")],
                    check=True, timeout=30, capture_output=True, env=import_env,
                    cwd=stage if import_env is not None else None,
                )
            for delay in (0.05, 0.15, 0.4, None):
                try:
                    stage.rename(target)
                    break
                except OSError as exc:
                    if target.is_dir():
                        break  # A concurrent publisher won. Verify its contents below.
                    if getattr(exc, "winerror", None) not in (5, 32) or delay is None:
                        raise
                    time.sleep(delay)
    if (target.resolve() != target or _release_files(target) != files
            or (target / ".mtw-release").read_text(encoding="ascii") != version):
        raise ValueError("Runtime snapshot changed; refusing to overwrite it")
    return target / "scripts"


def validate_cache_entry(entry):
    """Cleanup must never adopt an unrelated directory by name alone."""
    if not entry.is_dir() or entry.resolve() != entry:
        raise ValueError(f"Unrecognized runtime cache: {entry}")
    for folder in entry.iterdir():
        if folder.resolve() != folder:
            raise ValueError(f"Redirected runtime cache: {folder}")
        if folder.name == ".gitignore" and folder.read_text(encoding="ascii").strip() == "*":
            continue
        size = 24 if entry.name == "releases" else 64
        if (not folder.is_dir() or len(folder.name) != size
                or any(c not in "0123456789abcdef" for c in folder.name)):
            raise ValueError(f"Unknown runtime cache directory: {folder}")
        if entry.name == "releases":
            marker = folder / ".mtw-release"
            if not marker.is_file() or marker.read_text(encoding="ascii") != folder.name:
                raise ValueError(f"Invalid runtime release: {folder}")
            if _version(_release_files(folder)) != folder.name:
                raise ValueError(f"Modified runtime release: {folder}")
        elif any(p.name not in {"npm.json", "checks.json", "receipt.json", "dev-progress.json"}
                 or not p.is_file() or p.resolve() != p for p in folder.iterdir()):
            raise ValueError(f"Unknown cached evidence: {folder}")
