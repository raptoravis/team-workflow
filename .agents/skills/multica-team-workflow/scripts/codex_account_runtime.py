"""Private Codex profile launcher. Copied into one installation's account-runtime."""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent


def prepare(pin, environment, root=ROOT):
    source = Path(pin["codex_home"]) / "auth.json"
    account = (json.loads(source.read_text(encoding="utf-8-sig")).get("tokens") or {}).get("account_id", "")
    if not account or hashlib.sha256(account.encode()).hexdigest()[:16] != pin["account_fingerprint"]:
        raise ValueError("Pinned Codex account changed")
    if not environment.get("MULTICA_TASK_ID"):
        environment["CODEX_HOME"] = pin["codex_home"]
        return
    if (environment.get("MULTICA_WORKSPACE_ID") != pin["workspace"]
            or environment.get("MULTICA_AGENT_ID") not in pin["agent_ids"]):
        raise ValueError("Runtime restricted to its installation")
    raw = environment.get("CODEX_HOME", "")
    home = Path(raw)
    if (not raw or not home.is_absolute() or not home.is_dir() or home.resolve() != home
            or home.name != "codex-home" or home == source.parent or home == Path.home() / ".codex"):
        raise ValueError("Missing isolated task home")
    target = home / "auth.json"
    if target.resolve() != source.resolve():
        staging = home / f"auth-account-{os.getpid()}.tmp"
        try:
            staging.symlink_to(source)
            staging.replace(target)
        finally:
            if staging.is_symlink():
                staging.unlink()
    if target.resolve() != source.resolve():
        raise ValueError("Task account link mismatch")
    proof = dict(task_id=environment["MULTICA_TASK_ID"], agent_id=environment["MULTICA_AGENT_ID"],
                 workspace=pin["workspace"], account_fingerprint=pin["account_fingerprint"],
                 epoch=pin.get("epoch", pin["account_fingerprint"]),
                 auth_resolved_path=str(target.resolve()), codex_home=str(home),
                 verified_at=datetime.now(timezone.utc).isoformat())
    with (root / "account-evidence.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(proof) + "\n")


def main():
    pin = json.loads((ROOT / "binding.json").read_text(encoding="utf-8"))
    environment = dict(os.environ)
    prepare(pin, environment)
    return subprocess.call([pin["codex_executable"], *sys.argv[1:]], env=environment)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError) as error:
        print(f"Codex account runtime refused launch: {type(error).__name__}", file=sys.stderr)
        sys.exit(2)
