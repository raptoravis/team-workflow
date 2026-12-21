"""Issuebot's only creation operation, using its current task identity."""
import argparse
import json
import re
import sys

import multica_api
from queue_drain import IntakeClosed, reserve_intake, marked_body


def create(cli, project, scope, title, body):
    if not re.fullmatch(r"mtw:\[(bug|feature|opt|refactor)\] .+", title) or not body.strip():
        raise ValueError("Invalid issue title or description")
    try:
        with reserve_intake(cli, project, scope) as nonce:
            body = marked_body(body, 'MTW_ISSUE ' + nonce, scope, title)
            item = cli("issue", "create", "--project", project, "--status", "backlog", "--title", title,
                       "--description-stdin", "--pr-auto-complete", "off", stdin=body)
            if not isinstance(item, dict) or not item.get("id"):
                raise RuntimeError("Unconfirmed issue creation")
            return item
    except IntakeClosed:
        return {"status": "draining"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("workspace-id", "project", "scope", "title"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--description-stdin", action="store_true", required=True)
    args = parser.parse_args()
    multica_api.workspace_id.set(args.workspace_id)
    result = create(multica_api.cli, args.project, args.scope, args.title, sys.stdin.buffer.read().decode("utf-8-sig"))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
