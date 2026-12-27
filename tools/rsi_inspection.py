"""Fixed Multica entry point for the two RSI inspection runtimes."""
import json
import re
import runpy
import sys
from pathlib import Path

SCRIPTS = {"watchdog_runtime.py": "watchdog", "general_patrol_runtime.py": "general-patrol"}


def resolve_script(entry, name):
    controller = entry.parent.parent
    root = controller.parent.parent
    home = root / "state"
    if (name not in SCRIPTS or controller.parent.name != "controllers"
            or not re.fullmatch("[0-9a-f]{24}", controller.name)):
        raise ValueError("Invalid inspection runtime")
    file = home / (SCRIPTS[name] + "-binding.json")
    if file.resolve() != file:
        raise ValueError("Redirected inspection binding")
    binding = json.loads(file.read_text(encoding="utf-8-sig"))
    release = binding["release"]
    if (binding.get("repository") != "github.com/raptoravis/team-workflow" or binding.get("branch") != "rsi"
            or not re.fullmatch("[0-9a-f]{24}", release)):
        raise ValueError("Invalid inspection scope")
    tree = home / "releases" / release
    script = tree / "scripts" / name
    bundle = runpy.run_path(str(controller / ".agents/skills/multica-team-workflow/scripts/runtime_bundle.py"))
    if (script.resolve() != script or bundle["installed_home"](script) != home
            or bundle["_version"](bundle["_release_files"](tree)) != release):
        raise ValueError("Unverified inspection release")
    return script


if __name__ == "__main__":
    if not sys.flags.isolated or len(sys.argv) < 2:
        raise SystemExit(2)
    # Only a fixed runner name is accepted. Each runner verifies its own online
    # agent, trigger, task and Run before doing any work.
    script = resolve_script(Path(__file__).resolve(), sys.argv.pop(1))
    runpy.run_path(str(script), run_name="__main__")
