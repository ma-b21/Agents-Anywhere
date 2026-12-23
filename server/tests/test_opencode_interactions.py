from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from test_opencode_session_control import session_view

from agent_server.api import sessions
from agent_server.core.models import InteractionRespondRequest
from agent_server.core.typed_forms import parse_typed_form, typed_form_action


def notice(*, permission=False):
    form = parse_typed_form(
        {
            "component": "typedForm",
            "version": 1,
            "fields": [
                {"type": "integer", "key": "n", "required": True},
                {"type": "boolean", "key": "ok", "required": True},
            ],
        }
    )
    return {
        "noticeId": "oc-id",
        "sessionId": "platform_session",
        "type": "interaction",
        "title": "Local",
        "responseRequired": True,
        "status": "open",
        "source": {"runtime": "opencode", "runtimeId": "rti_owned"},
        "interactionType": "approval" if permission else "input_request",
        "actions": [{"actionId": "once", "label": "Allow once"}]
        if permission
        else [typed_form_action(form)],
        "context": {"private": "must not be sent"},
    }


def request(monkeypatch, card, action, data, **changes):
    session = session_view()
    db = SimpleNamespace(get_session=AsyncMock(return_value=session))
    response = {
        "sessionId": session.id,
        "runtime": "opencode",
        "runtimeId": session.runtimeId,
        "externalSessionId": session.externalSessionId,
        "noticeId": "oc-id",
        "accepted": True,
        **changes,
    }
    manager = SimpleNamespace(
        request=AsyncMock(side_effect=[{"notices": [card]}, response])
    )
    monkeypatch.setattr(sessions, "_require_session_action_capability", AsyncMock())
    monkeypatch.setattr(
        sessions, "_best_effort_publish_session_protocol_update", AsyncMock()
    )
    res = asyncio.run(
        sessions.respond_interaction(
            session.id,
            "oc-id",
            InteractionRespondRequest(actionId=action, input=data),
            user_id="owner",
            db=db,
            manager=manager,
        )
    )
    assert res.ok
    assert manager.request.await_args.args[1] == "interaction.respond"
    assert manager.request.await_args.args[2]["inputData"] == data


def test_server_forwards_typed_answers_without_merging_notice_context(monkeypatch):
    request(monkeypatch, notice(), "submit", {"answers": {"n": 0, "ok": False}})
    request(monkeypatch, notice(permission=True), "once", {})


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"answers": {"ok": False}},
        {"answers": {"n": "0", "ok": False}},
        {"answers": {"ok": True, "n": 0, "injected": "x"}},
    ],
)
def test_server_rejects_missing_answers_and_extra_fields(monkeypatch, data):
    with pytest.raises(HTTPException) as exc:
        request(monkeypatch, notice(), "submit", data)
    assert exc.value.status_code == 422


@pytest.mark.parametrize(
    "change",
    [
        {"runtimeId": "other"},
        {"accepted": False},
        {"externalSessionId": "other"},
        {"sessionId": "other"},
        {"noticeId": "stale"},
        {"ok": False},
    ],
)
def test_server_rejects_mismatched_ack(monkeypatch, change):
    with pytest.raises(HTTPException) as exc:
        request(monkeypatch, notice(permission=True), "once", {}, **change)
    assert exc.value.status_code == 409


@pytest.mark.parametrize(
    "change",
    [
        {"sessionId": "other"},
        {"responseRequired": False},
        {"source": {"runtime": "opencode", "runtimeId": "other"}},
        {"status": "resolved"},
    ],
)
def test_closed_or_foreign_card_cannot_reply(monkeypatch, change):
    with pytest.raises(HTTPException) as exc:
        request(monkeypatch, {**notice(permission=True), **change}, "once", {})
    assert exc.value.status_code == 409
