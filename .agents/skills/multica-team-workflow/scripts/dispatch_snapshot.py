"""Content-addressed dispatch configuration; published files are never replaced."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile


DIRECTORY = "dispatch-configs"


def _body(config):
    if not isinstance(config, dict):
        raise ValueError("Invalid embedded dispatch configuration")
    return (json.dumps(config, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                       allow_nan=False) + "\n").encode("utf-8")


def config_path(home, config):
    """Compute the absolute immutable filename without touching the filesystem."""
    return Path(home).absolute() / DIRECTORY / (hashlib.sha256(_body(config)).hexdigest() + ".json")


def _safe(path):
    # lstat every component: resolve alone misses junctions pointing at themselves.
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("Redirected dispatch configuration path")
    if path.resolve() != path:
        raise ValueError("Escaping dispatch configuration path")


def _read(path):
    _safe(path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Unsafe dispatch configuration file")
    body = path.read_bytes()
    _safe(path)
    return body


def _sync_directory(path):
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def write_config(home, config):
    """Durably publish once, validating rather than overwriting existing files."""
    body = _body(config)
    path = config_path(home, config)
    _safe(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _safe(path)
    if path.exists():
        if _read(path) != body:
            raise ValueError("Conflicting dispatch configuration snapshot")
        return path
    descriptor, temporary = tempfile.mkstemp(prefix=".dispatch-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        _safe(path)
        try:
            # A hard-link publication is atomic and cannot replace a concurrent writer.
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(temporary)
    _sync_directory(path.parent)
    _sync_directory(path.parent.parent)
    if _read(path) != body:
        raise ValueError("Conflicting dispatch configuration snapshot")
    return path


def config_home(config_file):
    """Validate a pinned CLI config and recover its installation directory."""
    path = Path(config_file).absolute()
    if path.parent.name != DIRECTORY or not re.fullmatch(r"[a-f0-9]{64}\.json", path.name):
        raise ValueError("Requires immutable dispatch configuration; run a full update (--force --apply)")
    try:
        body = _read(path)
    except FileNotFoundError as error:
        raise ValueError("Missing dispatch snapshot; run a full update (--force --apply)") from error
    if hashlib.sha256(body).hexdigest() != path.stem:
        raise ValueError("Tampered dispatch configuration snapshot")
    config = json.loads(body)
    if _body(config) != body:
        raise ValueError("Noncanonical dispatch configuration snapshot")
    return path.parent.parent


def read_config(home, state):
    """Read only the snapshot identified by this installation's embedded config."""
    config = state["embedded"]
    path = config_path(home, config)
    config_home(path)
    body = _read(path)
    if body != _body(config):
        raise ValueError("Inconsistent dispatch configuration snapshot")
    return json.loads(body)
