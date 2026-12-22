"""Noninteractive entry point for an installed skill, independent of the checkout layout."""
import argparse
from pathlib import Path
import re
import sys


def arguments(argv: list[str]) -> list[str]:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--repo-dir", type=Path, required=True)
    parser.add_argument("--project-dir", type=Path, required=True)
    parser.add_argument("--repo-code", required=True)
    parser.add_argument("--state-dir", help=argparse.SUPPRESS)
    options, remaining = parser.parse_known_args(argv)
    if options.state_dir is not None:
        parser.error("Use wizard.py directly for an explicit state directory")
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", options.repo_code) or options.repo_code.endswith("."):
        parser.error("Expected a repository code, not a path")
    home = options.project_dir.resolve() / ".multica" / "cache" / options.repo_code
    if home != home.resolve():
        parser.error("Redirected cache directory")
    if remaining[:1] == ["--workflow-access"]:
        return [*remaining, "--state-dir", str(home)]
    return [*remaining, "--non-interactive", "--repo-dir", str(options.repo_dir.resolve()), "--state-dir", str(home)]


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
    import wizard

    wizard.main(arguments(sys.argv[1:]))
