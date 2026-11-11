from __future__ import annotations

import asyncio
import copy

from agent_server.api.shares import _without_live_preview
from agent_server.core.models import TimelineItemIn
from test_backend_mvp import create_connector_and_session, make_client


def test_preview_sanitation_is_copy_on_write_and_preserves_canonical_fields():
    raw = {
        "revision": 3,
        "contentHash": "original",
        "content": {
            "text": "canonical",
            "opencodeProjection": {"version": 1, "livePreview": {"text": "secret"}},
        },
    }
    before = copy.deepcopy(raw)
    clean = _without_live_preview(raw)
    assert raw == before
    assert clean == {
        **raw,
        "content": {"text": "canonical", "opencodeProjection": {"version": 1}},
    }
    assert _without_live_preview(
        {"content": {"text": "ok", "opencodeProjection": []}}
    ) == {"content": {"text": "ok"}}


def test_new_and_legacy_public_shares_never_expose_live_prefix(tmp_path):
    client = make_client(tmp_path)
    _, _, session_id, headers = create_connector_and_session(client)
    raw = {
        "id": "tl_preview",
        "sessionId": session_id,
        "type": "message",
        "role": "assistant",
        "status": "running",
        "orderSeq": 1,
        "revision": 1,
        "contentHash": "sha256:original",
        "content": {
            "text": "canonical",
            "opencodeProjection": {
                "version": 1,
                "livePreview": {"text": "private prefix"},
            },
        },
        "source": {"runtime": "codex", "sessionId": "thr_test", "itemId": "tl_preview"},
    }
    store = client.app.state.store
    asyncio.run(
        store.upsert_timeline_item(
            session_id=session_id, item=TimelineItemIn.model_validate(raw)
        )
    )
    response = client.post(
        f"/sessions/{session_id}/shares",
        headers=headers,
        json={"scope": "message", "itemIds": ["tl_preview"]},
    )
    assert response.status_code == 201, response.text
    share_id = response.json()["shareId"]
    public = client.get(f"/api/v2/public/shares/{share_id}")
    assert public.status_code == 200
    assert "livePreview" not in public.text and "private prefix" not in public.text

    async def legacy():
        share = await store.create_session_share(
            user_id=(await store.get_session_share(share_id))["userId"],
            session_id=session_id,
            scope="session",
            snapshot={
                "session": {
                    "id": session_id,
                    "title": "legacy",
                    "runtime": "codex",
                    "cwd": "/tmp",
                },
                "items": [
                    (await store.timeline.read(session_id))[0].model_dump(
                        mode="json", exclude_none=True
                    )
                ],
            },
            allowed_file_ids=[],
        )
        return share["id"]

    legacy_id = asyncio.run(legacy())
    public = client.get(f"/api/v2/public/shares/{legacy_id}")
    assert public.status_code == 200, public.text
    assert "livePreview" not in public.text and "private prefix" not in public.text
    timeline = asyncio.run(store.timeline.read(session_id))
    assert (
        timeline[0].content["opencodeProjection"]["livePreview"]["text"]
        == "private prefix"
    )
