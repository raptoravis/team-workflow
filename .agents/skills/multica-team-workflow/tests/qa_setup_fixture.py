"""Minimal target-owned setup for disposable QA trees."""

import json

import qa_setup


def write_setup(snapshot, **profiles):
    path = snapshot / qa_setup.PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": qa_setup.FORMAT, "profiles": profiles}), encoding="utf8")
    return path
