"""Pytest supplement: rejection HTTP calls must preserve isolated draft pointers."""
import json
import os
from pathlib import Path
import re

import pytest


@pytest.fixture(autouse=True)
def publish_rejection_state(monkeypatch):
    from fastapi.testclient import TestClient
    from app.storage import Pack
    original = TestClient.request

    def checked(client, method, url, *args, **kwargs):
        match = re.fullmatch(r"/api/creator/packs/([A-Za-z0-9_-]+)/publish", str(url))
        if method.upper() != "POST" or not match:
            return original(client, method, url, *args, **kwargs)
        pack_id = match[1]

        def snapshot():
            with client.app.state.sessions() as session:
                pack = session.get(Pack, pack_id)
                assert pack is not None and pack.visibility == "private"
                return (pack.visibility, pack.current_version_id, pack.draft_version_id)

        before = snapshot()
        response = original(client, method, url, *args, **kwargs)
        assert response.status_code == 409
        assert snapshot() == before, "rejected publish mutated draft pointers"
        code = response.json()["detail"]["code"]
        assert code in {"creator_runtime_incompatible", "creator_missing_media_fallback",
                        "creator_draft_validation_required", "creator_publish_content_not_materialized"}
        record = dict(status=409, code=code, language=response.headers["content-language"], draft_unchanged=True)
        with Path(os.environ["MTW_PUBLISH_PROOF"]).open("a", encoding="utf8") as output:
            output.write(json.dumps(record) + "\n")
        return response

    monkeypatch.setattr(TestClient, "request", checked)
