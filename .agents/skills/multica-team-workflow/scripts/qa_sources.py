"""Read business test templates only from a disposable export of the tested commit."""
import re
import hashlib
import subprocess
from pathlib import Path

from qa_setup import SetupError

DIRECTORY = ".mtw/qa/scripts"
MAX_BYTES = 128 * 1024


def text(snapshot, name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*\.(?:py|tsx?|[cm]js)", name):
        raise SetupError("Invalid QA script name")
    root = Path(snapshot).resolve()
    path = root / DIRECTORY / name
    try:
        if (path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1
                or not 0 < path.stat().st_size <= MAX_BYTES):
            raise ValueError
        data = path.read_text(encoding="utf8")
        if "\0" in data or not data.strip():
            raise ValueError
        return data
    except (OSError, ValueError, RuntimeError) as exc:
        raise SetupError(f"Missing or invalid {DIRECTORY}/{name}") from exc


# Historical review trees predate .mtw/qa/scripts. Only the identical reviewed
# payload may be used for both sides, regardless of later project changes.
PINS = {
    "replay-315.py": "f092cfa5efe200ab7098a308a33d8bef31464475ebca393617f4e30dbf313e07",
    "replay-330.py": "4f8896d64d7263477edb2531cff6e5c70ff243ed683bd5746f2f23ab9dfdec6e"
}


def pinned(repo, name):
    from project_policy import LIVE_DOKI
    from setup_workflow import git
    if name not in PINS:
        raise SetupError("Unknown protected replay")
    tip = git(repo, "--no-replace-objects", "rev-parse", "--verify",
              "refs/remotes/origin/" + LIVE_DOKI[1] + "^{commit}")
    rel = DIRECTORY + "/" + name
    entry = git(repo, "--no-replace-objects", "ls-tree", "-l", tip, "--", rel).split()
    if entry[:2] != ["100644", "blob"] or int(entry[3]) > MAX_BYTES:
        raise SetupError("Missing protected replay")
    raw = subprocess.check_output(["git", "--no-replace-objects", "cat-file", "blob", entry[2]],
                                  cwd=repo, timeout=20, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if hashlib.sha256(raw).hexdigest() != PINS[name]:
        raise SetupError("Protected replay changed")
    return raw.decode("utf8")
