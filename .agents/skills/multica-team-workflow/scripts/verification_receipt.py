"""Local acceptance proof shared by the run-checks and finalize processes."""

import json
from pathlib import Path

from check_runtime import _atomic, _file_hash, digest


class Receipt:
    def __init__(self, worker, ctx):
        root = Path(worker.runtime_home or (Path.home() / ".cache" / "multica-workflow")).expanduser().resolve()
        key = digest(["verify", worker.scope, worker.issue_id, worker.agent_id])
        self.worktree_root = Path(ctx["worktree"]).resolve()
        self.path = root / "verify-cache" / key / "receipt.json"
        if self.path.is_symlink() or self.path.resolve() != self.path or self.path.is_relative_to(self.worktree_root):
            raise ValueError("Unsafe verification receipt path")
        self.trusted = root / "checks.json" if worker.runtime_home else None
        self.identity = digest([key, ctx["ticket"], ctx["stage"], ctx["claim"], ctx["worktree"],
                                ctx["meta"].get("mtw_candidate"), ctx["meta"].get("mtw_native_preflight"),
                                Path(__file__).resolve().parents[1].name])
        if ctx["stage"] == "mtw:verify:stage-2":
            publication = [ctx["meta"].get(k) for k in ("mtw_pr", "mtw_published", "mtw_remote", "mtw_merged")]
            self.identity = digest([self.identity, publication])

    def read(self, *, expected_spec=None, expected_hash=None):
        data = self._validated(expected_spec=expected_spec, expected_hash=expected_hash)
        return data["rows"] if data else []

    def _validated(self, *, expected_spec=None, expected_hash=None):
        try:
            data = json.loads(self.path.read_text(encoding="utf8"))
            if not isinstance(data, dict) or data.get("identity") != self.identity:
                return None
            spec = Path(data["spec"])
            if ((self.trusted and spec != self.trusted) or spec.is_symlink() or spec.resolve() != spec
                    or _file_hash(spec) != data["hash"]):
                return None
            if expected_spec is not None and spec != Path(expected_spec).absolute():
                return None
            if expected_hash is not None and data["hash"] != expected_hash:
                return None
            rows = data["rows"]
            if not isinstance(rows, list) or len(rows) > 2:
                return None
            for row in rows:
                if not row["logs"] or not row["commands"] or not row["head"] or not row["tree"]:
                    return None
                for path, expected in row["logs"]:
                    log_path = Path(path)
                    if (log_path.is_symlink() or not log_path.is_file()
                            or _file_hash(log_path) != expected):
                        return None
            return data
        except (KeyError, OSError, TypeError, ValueError):
            return None

    def update_replay(self, key, *, phase, binding, expected=None):
        """Only the installed adapter may advance the last checked target's replay."""
        stamp = _file_hash(self.path)
        data = self._validated()
        if not data or not data["rows"] or (expected is not None and stamp != expected):
            raise ValueError("Stale replay receipt")
        row = data["rows"][-1]
        if not key or (row["head"], row["tree"]) != (key["head"], key["tree"]):
            raise ValueError("Replay target changed")
        marker = digest([key, binding])
        if phase == "begin":
            row.pop("replay", None)
            row.pop("pending_replay", None)
        elif phase == "tested" and expected is not None:
            row["pending_replay"] = marker
        elif phase == "confirm" and row.pop("pending_replay", None) == marker:
            row["replay"] = key
        else:
            raise ValueError("Missing or stale replay result")
        if _file_hash(self.path) != stamp:
            raise ValueError("Concurrent check changed receipt")
        _atomic(self.path, data)
        return _file_hash(self.path)

    def reset(self):
        self.path.unlink(missing_ok=True)

    def retain(self, path, fingerprint, rows):
        if not rows:
            self.reset()
            return
        if _file_hash(path) != fingerprint:
            raise ValueError("Checks changed before receipt")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic(self.path, dict(identity=self.identity, spec=str(path), hash=fingerprint, rows=list(rows)))

    def record(self, path, fingerprint, previous, snapshot, results, *, upstream_failed=None, expected_logs=None):
        if _file_hash(path) != fingerprint or not results:
            raise ValueError("Checks changed before receipt")
        if upstream_failed:
            allowed = {tuple(cmd) for cmd in upstream_failed}
            bad = [r for r in results if not (r["passed"] and r["exit_code"] == 0)]
            if not bad or any(tuple(r["command"]) not in allowed for r in bad):
                raise ValueError("Checks changed before receipt")
        elif not all(r["passed"] and r["exit_code"] == 0 for r in results):
            raise ValueError("Checks changed before receipt")
        logs = [[str(Path(r["log_file"]).absolute()), _file_hash(Path(r["log_file"]))] for r in results]
        if expected_logs is not None and logs != expected_logs:
            raise ValueError("Restored check logs changed before receipt")
        row = dict(head=snapshot["head"], tree=snapshot["tree"], logs=logs,
                   commands=digest([r["command"] for r in results]))
        if upstream_failed:
            row["upstream_failed"] = [list(cmd) for cmd in upstream_failed]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic(self.path, dict(identity=self.identity, spec=str(path), hash=fingerprint, rows=previous + [row]))
        return logs
