from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agent_server.api import sessions
from agent_server.core.models import InteractionRespondRequest
from fastapi import HTTPException


def request(monkeypatch, action, data, **changes):
    session = SimpleNamespace(
        id="s",
        runtime="codex",
        runtimeId="rti_work",
        connectorId="c",
        externalSessionId="t",
    )
    db = SimpleNamespace(get_session=AsyncMock(return_value=session))
    notice_id = "notice_codex_input_abc"
    response = {
        "resolved": True,
        "sessionId": "s",
        "runtime": "codex",
        "runtimeId": "rti_work",
        "noticeId": notice_id,
        "input": data,
        **changes,
    }
    manager = SimpleNamespace(request=AsyncMock(return_value=response))
    monkeypatch.setattr(sessions, "_require_session_action_capability", AsyncMock())
    monkeypatch.setattr(
        sessions, "_best_effort_publish_session_protocol_update", AsyncMock()
    )
    result = asyncio.run(
        sessions.respond_interaction(
            session.id,
            notice_id,
            InteractionRespondRequest(actionId=action, input=data),
            user_id="owner",
            db=db,
            manager=manager,
        )
    )
    assert manager.request.await_count == 1
    assert manager.request.await_args.args == (
        "c",
        "interaction.respond",
        {
            "sessionId": "s",
            "runtime": "codex",
            "runtimeId": "rti_work",
            "noticeId": notice_id,
            "actionId": action,
            "inputData": data,
            "externalSessionId": "t",
        },
    )
    assert result.ok and result.result == {
        "resolved": True,
        "noticeId": notice_id,
        "sessionId": "s",
    }


def test_scoped_input_does_not_echo_answers_or_override_context(monkeypatch):
    request(monkeypatch, "submit", {"answers": {"q_0": {"customText": "my answer"}}})
    request(monkeypatch, "cancel", {})


@pytest.mark.parametrize(
    ("action", "payload"),
    [
        ("approve", {}),
        ("cancel", {"answers": {}}),
        ("submit", {"requestId": "fake", "answers": {}}),
    ],
)
def test_invalid_actions_do_not_reach_rpc(monkeypatch, action, payload):
    with pytest.raises(HTTPException) as error:
        request(monkeypatch, action, payload)
    assert error.value.status_code == 422


@pytest.mark.parametrize(
    "override",
    [
        {"runtimeId": "other"},
        {"sessionId": "other"},
        {"resolved": False},
        {"noticeId": "other"},
    ],
)
def test_missing_or_unscoped_ack_is_not_success(monkeypatch, override):
    with pytest.raises(HTTPException) as error:
        request(monkeypatch, "cancel", {}, **override)
    assert error.value.status_code == 409
