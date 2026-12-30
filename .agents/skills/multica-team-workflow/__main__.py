"""Noninteractive entry point for an installed skill, independent of the checkout layout."""
import argparse
import json
from pathlib import Path
import re
import sys


def cached_repositories(project: Path) -> list[dict[str, str]]:
    cache = project.resolve() / ".multica" / "cache"
    if cache.resolve() != cache:
        raise ValueError("Redirected cache directory")
    rows = []
    for home in sorted(cache.iterdir()) if cache.exists() else ():
        if not home.is_dir() or home.resolve() != home:
            continue
        path = home / "set.json"
        if path.resolve() != path or not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf8"))
        except ValueError:
            raise ValueError(f"Invalid installation descriptor in {home.name}") from None
        repo = data.get("repo_dir") if isinstance(data, dict) else None
        if not isinstance(repo, str) or not repo.strip():
            raise ValueError(f"Missing repository in {home.name}")
        rows.append({"repo_code": home.name, "repo_dir": repo})
    return rows


def command_argv(operation: str, repo: Path, home: Path, issues: list[str]) -> list[str]:
    scripts = Path(__file__).resolve().parent / "scripts"
    state = ["--state-dir", str(home)]
    if operation in ("local-preview", "local-apply"):
        if not issues or any(not issue.strip() or issue.startswith("-") for issue in issues):
            raise ValueError("Local cleanup requires explicit --issue identifiers")
        selected = [arg for issue in issues for arg in ("--issue", issue)]
        return [sys.executable, str(scripts / "cleanup_worktrees.py"), *state, "--local-only",
                *selected, *(["--apply"] if operation == "local-apply" else [])]
    if issues:
        raise ValueError("--issue is only valid for local cleanup")
    flags = {"admin-preview": ["--mode", "admin"], "force-preview": ["--reuse", "--force"]}
    return [sys.executable, str(scripts / "wizard.py"), "--non-interactive", "--repo-dir",
            str(repo.resolve()), *state, *flags[operation]]


def arguments(argv: list[str]) -> list[str]:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--list-sets", action="store_true", help="List cached repositories without starting the wizard")
    parser.add_argument("--print-argv", choices=("admin-preview", "force-preview", "local-preview", "local-apply"),
                        help="Print a JSON command without executing it. For local cleanup repeat --issue ID.")
    parser.add_argument("--repo-dir", type=Path)
    parser.add_argument("--project-dir", type=Path, required=True)
    parser.add_argument("--repo-code", help="Select the external .multica/cache/<code> directory")
    parser.add_argument("--state-dir", help=argparse.SUPPRESS)
    options, remaining = parser.parse_known_args(argv)
    if options.state_dir is not None:
        parser.error("Use wizard.py directly for an explicit state directory")
    if options.list_sets:
        if remaining or options.repo_dir is not None or options.repo_code is not None or options.print_argv:
            parser.error("--list-sets accepts only --project-dir")
        try:
            print(json.dumps(cached_repositories(options.project_dir), ensure_ascii=False))
        except (ValueError, OSError) as error:
            parser.error(str(error))
        parser.exit()
    if options.repo_dir is None or not options.repo_code:
        parser.error("--repo-dir and --repo-code are required for installation")
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", options.repo_code) or options.repo_code.endswith("."):
        parser.error("Expected a repository code, not a path")
    home = options.project_dir.resolve() / ".multica" / "cache" / options.repo_code
    if home != home.resolve():
        parser.error("Redirected cache directory")
    if options.print_argv:
        plan = argparse.ArgumentParser(allow_abbrev=False, add_help=False)
        plan.add_argument("--issue", action="append", default=[])
        issues = plan.parse_args(remaining).issue
        try:
            print(json.dumps(command_argv(options.print_argv, options.repo_dir, home, issues), ensure_ascii=False))
        except ValueError as error:
            parser.error(str(error))
        parser.exit()
    if remaining[:1] == ["--workflow-access"]:
        return [*remaining, "--state-dir", str(home)]
    return [*remaining, "--non-interactive", "--repo-dir", str(options.repo_dir.resolve()), "--state-dir", str(home)]


if __name__ == "__main__":
    flags = arguments(sys.argv[1:])
    sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
    import wizard

    wizard.main(flags)
