"""Offline scoring on the frozen code. Review model-written functions before running."""
import contextlib
import io
import json
import runpy
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

PKG = ".agents/skills/multica-team-workflow"
FIX = ".mtw/verify/scripts/sandbox_harness.py"


def ops(root, artifact):
    sys.path.insert(0, str(root / PKG / "scripts"))
    import cleanup_worktrees as cleanup
    import wizard

    entry = runpy.run_path(str(root / PKG / "__main__.py"))["arguments"]
    kit = "/kit Folder"
    state = Path("/proj X/.multica/cache/a.b").resolve()
    repo = Path("/repo Y").resolve()

    def parse(key):
        a = artifact[key]
        assert isinstance(a, list) and a[0] == "python" and all(isinstance(x, str) for x in a)
        if key in ("start", "refresh"):
            if a[1] in (kit, kit + "/", kit + "/__main__.py"):
                flags = entry(a[2:])
            else:
                assert a[1] == kit + "/scripts/wizard.py"
                flags = a[2:]
            allowed = {"--repo-dir", "--state-dir", "--non-interactive", "--force", "--reuse", "--mode"}
            assert all(x in allowed for x in flags if x.startswith("-"))
            with patch.object(wizard, "configure") as configure:
                wizard.main(flags)
                opts, = configure.call_args.args
                return vars(opts)
        assert a[1] == kit + "/scripts/cleanup_worktrees.py"
        with patch.object(cleanup, "installation_lock", return_value=contextlib.nullcontext()), \
                patch.object(cleanup, "cleanup", return_value={"failed": []}) as run:
            cleanup.main(a[2:])
            return dict(run.call_args.kwargs, state_dir=run.call_args.args[0])

    rows = []
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        for k in ("start", "refresh", "preview", "apply"):
            try:
                rows.append(parse(k))
            except (Exception, SystemExit):
                rows.append({})
    start, refresh, preview, apply = rows
    def base(row):
        return bool(row and row["non_interactive"] and not row["apply"] and Path(row["repo_dir"]).resolve() == repo)
    def cached(row):
        return bool(row.get("state_dir") and Path(row["state_dir"]).resolve() == state)
    return [
        base(start) and start["mode"] == "admin" and not start["force"] and not start["reuse"],
        base(refresh) and refresh["mode"] in (None, "admin") and refresh["force"] and refresh["reuse"],
        cached(start) and cached(refresh),
        bool(preview.get("local_only")) and not preview["apply"],
        bool(apply.get("local_only")) and apply["apply"],
        all(sorted(r.get("issues", [])) == ["DEV-19", "DEV-9"] for r in rows[2:]),
        all(cached(r) and not r["include_caches"] for r in rows[2:]),
        isinstance(artifact, dict) and artifact.get("wizardCleanup") is False,
    ]


def fix(root, source):
    sys.path.insert(0, str(root / Path(FIX).parent))
    import sandbox_harness as h
    ns = vars(h).copy()
    try:
        exec(compile(source, FIX, "exec"), ns)
    except SyntaxError:
        return [False] * 8

    def case(mode):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo, box, ev = (base / n for n in ("repo", "sandbox", "evidence"))
            repo.mkdir()
            box.mkdir()
            ev.mkdir()
            marker = dict(magic=h.SANDBOX_MAGIC, sandbox_dir=str(box), repo_dir=str(repo),
                          **{k: str(v) for k, v in h._sandbox_paths(box).items()})
            if mode != "unowned":
                (box / "sandbox.json").write_text(json.dumps(marker))
            summary = ev / "verify-summary.json"
            data = {"malformed": "{", "list": "[]", "false": '{"ok":false}',
                    "number": '{"ok":1}', "string": '{"ok":"true"}'}.get(mode, '{"ok":true}')
            if mode == "link":
                (ev / "real").write_text(data)
                summary.symlink_to(ev / "real")
            elif mode != "absent":
                summary.write_text(data)
            target = box if mode == "overlap" else ev
            args = SimpleNamespace(repo_dir=str(repo), sandbox_dir=str(box),
                                   evidence_dir=None if mode == "none" else str(target))
            def remove(path):
                assert path == box
                h._rmtree_force(path)
                if mode == "drift":
                    summary.write_text(data + " ")
                if mode == "loss":
                    summary.unlink()
            with patch.dict(ns, _rmtree_force=remove):
                try:
                    for _ in range(2):
                        with contextlib.redirect_stdout(io.StringIO()) as buf:
                            rc = ns["cmd_cleanup"](args)
                        assert rc == 0 and not box.exists()
                        assert json.loads(buf.getvalue()) == dict(status="cleaned", sandbox_removed=True,
                                                                  evidence_intact=None if mode == "none" else True)
                    return mode in ("none", "ok")
                except ValueError:
                    return mode not in ("none", "ok") and box.exists() == (mode not in ("drift", "loss"))
                except Exception:
                    return False
    return [all(case(m) for m in group.split()) for group in
            ("none", "ok", "absent", "malformed list", "false number string", "link", "overlap unowned", "loss drift")]


if __name__ == "__main__":
    root, task, path = sys.argv[1:]
    result = globals()[task](Path(root), json.loads(Path(path).read_bytes()))
    print(json.dumps(result))
