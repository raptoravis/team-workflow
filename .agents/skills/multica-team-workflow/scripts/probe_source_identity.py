"""Read-only source comparison against a pinned Git commit; never a release verifier."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess

MAX_SOURCE_BYTES = 2 * 1024 * 1024
SOURCE_SUFFIXES = frozenset({".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"})


class IdentityError(ValueError):
    pass


def _relative(value):
    text = str(value).replace("\\", "/")
    rel = PurePosixPath(text)
    if (not text or rel.is_absolute() or ":" in text or ".." in rel.parts
            or any(ord(char) < 32 for char in text)
            or rel.suffix.lower() not in SOURCE_SUFFIXES
            or any(part.startswith(".env") or part in {".git", ".ssh", ".aws", ".azure"}
                   for part in rel.parts)):
        raise IdentityError("unsafe_source_path")
    return rel.as_posix()


def _git(repo, *args):
    try:
        result = subprocess.run(["git", "--no-replace-objects", "--no-lazy-fetch", "--no-optional-locks",
                                 "-C", str(repo), *args], capture_output=True, timeout=20, check=False,
                                env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    except (OSError, subprocess.TimeoutExpired) as error:
        raise IdentityError("reference_read_failed") from error
    if result.returncode:
        if result.returncode == 129 and b"no-lazy-fetch" in result.stderr:
            raise IdentityError("git_local_object_reads_required")
        raise IdentityError("reference_unavailable")
    return result.stdout


def _source_bytes(root, rel):
    path = root
    try:
        for part in PurePosixPath(rel).parts:
            path = path / part
            info = path.lstat()
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024)):
                raise IdentityError("redirected_source_path")
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SOURCE_BYTES:
            raise IdentityError("invalid_source_file")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                raise IdentityError("source_changed_during_read")
            data = stream.read(MAX_SOURCE_BYTES + 1)
            after = os.fstat(stream.fileno())
        if len(data) > MAX_SOURCE_BYTES:
            raise IdentityError("invalid_source_file")
        if (opened.st_mtime_ns, opened.st_size) != (after.st_mtime_ns, after.st_size):
            raise IdentityError("source_changed_during_read")
        return data
    except OSError as error:
        raise IdentityError("source_unavailable") from error


def _reference_bytes(repo, sha, rel):
    entry = _git(repo, "ls-tree", "-z", sha, "--", rel).rstrip(b"\0")
    try:
        header, name = entry.split(b"\t", 1)
        mode, kind, oid = header.split()
        if name.decode("utf8") != rel or mode not in {b"100644", b"100755"} or kind != b"blob":
            raise ValueError
        size = int(_git(repo, "cat-file", "-s", oid.decode("ascii")))
        if not 0 <= size <= MAX_SOURCE_BYTES:
            raise ValueError
    except (ValueError, UnicodeError) as error:
        raise IdentityError("invalid_reference_file") from error
    data = _git(repo, "cat-file", "blob", oid.decode("ascii"))
    if len(data) != size:
        raise IdentityError("reference_changed_during_read")
    return data, oid.decode("ascii")


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def compare_sources(repo, sha, source_root, paths):
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise IdentityError("full_commit_required")
    repo = Path(repo).resolve()
    root = Path(source_root if source_root is not None else repo).resolve()
    if not root.is_dir() or not repo.is_dir():
        raise IdentityError("source_root_unavailable")
    relatives = list(dict.fromkeys(_relative(path) for path in paths))
    if not relatives:
        raise IdentityError("source_paths_required")
    if _git(repo, "cat-file", "-t", sha).strip() != b"commit":
        raise IdentityError("commit_reference_required")
    rows = []
    for rel in relatives:
        observed = _source_bytes(root, rel)
        reference, oid = _reference_bytes(repo, sha, rel)
        observed_lf = observed.replace(b"\r\n", b"\n")
        reference_lf = reference.replace(b"\r\n", b"\n")
        rows.append(dict(path=rel, reference_blob=oid,
                         raw_sha256=_digest(observed), reference_raw_sha256=_digest(reference),
                         lf_sha256=_digest(observed_lf), reference_lf_sha256=_digest(reference_lf),
                         raw_matches_ref=observed == reference,
                         matches_ref=observed_lf == reference_lf))
    return dict(sha=sha, advisory_only=True, normalization="CRLF-to-LF only; raw hashes retained",
                files=rows, matches=all(row["matches_ref"] for row in rows))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--sha", required=True, help="Full pinned Git commit, without fetching")
    parser.add_argument("--source-root", type=Path, help="Exported source tree; defaults to repo")
    parser.add_argument("--path", action="append", required=True, help="Relative source path; repeat for more files")
    args = parser.parse_args(argv)
    try:
        result = compare_sources(args.repo, args.sha, args.source_root, args.path)
    except IdentityError as error:
        print(json.dumps(dict(advisory_only=True, error=str(error))))
        return 1
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0 if result["matches"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
