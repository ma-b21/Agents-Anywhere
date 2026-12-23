import asyncio

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_opencode_session_control import (
    create_payload,
    live_capabilities,
    make_service,
    session_view,
)

from agent_server.api.sessions import (
    execute_session_command,
    list_session_runtime_commands,
)
from agent_server.core.models import SessionCommandRequest
from agent_server.services.session_run import SessionRunInvalidConfigError

REQUEST = SessionCommandRequest(
    command="summary", args=["a", "b"], raw="/summary a  b", clientCommandId="cmd_1"
)


def commands(*, result=None, available=True, takeover=True, timeout=False):
    _, store, manager = make_service()
    store.get_session.side_effect = None
    store.get_session.return_value = session_view(takeover=takeover)

    async def request(connector, method, params, **kwargs):
        assert connector == "connector_owned"
        assert (
            params["externalSessionId"] == "ses_native"
            and params["runtimeId"] == "rti_owned"
        )
        assert params["sessionId"] == "platform_session"
        if method == "session.capabilities":
            return live_capabilities(
                scope="session",
                sessionId="platform_session",
                capabilityId="session.commands",
                available=available,
            )
        if timeout:
            raise TimeoutError
        if method == "session.commands":
            return {
                "commands": [
                    {"id": "summary", "title": "Summary", "acceptsArgs": True},
                    {"id": "goal", "title": "goal", "enabled": False},
                ]
            }
        assert method == "session.command.execute"
        if result is not None:
            return result
        return {
            "command": "summary",
            "ok": True,
            "result": {"deliveryStatus": "accepted"},
        }

    manager.request.side_effect = request
    return store, manager


def test_command_list_and_execution_have_live_capability_binding_and_request_id():
    async def run():
        store, manager = commands()
        catalog = await list_session_runtime_commands(
            "platform_session", "owner", store, manager
        )
        assert [(item.id, item.enabled) for item in catalog.commands] == [
            ("summary", True),
            ("goal", False),
        ]
        response = await execute_session_command(
            "platform_session", REQUEST, "owner", store, manager
        )
        assert response.ok and response.command == "summary"
        assert [c.args[1] for c in manager.request.await_args_list] == [
            "session.capabilities",
            "session.commands",
            "session.capabilities",
            "session.command.execute",
        ]
        sent = manager.request.await_args.args[2]
        for field, value in REQUEST.model_dump().items():
            assert sent[field] == value

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["no-id", "read-only", "unavailable"])
def test_old_or_readonly_clients_do_not_execute_commands(mode):
    store, manager = commands(
        available=mode != "unavailable", takeover=mode != "read-only"
    )
    payload = (
        REQUEST.model_copy(update={"clientCommandId": None})
        if mode == "no-id"
        else REQUEST
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            execute_session_command(
                "platform_session", payload, "owner", store, manager
            )
        )
    assert error.value.status_code in (409, 422)
    assert all(
        call.args[1] != "session.command.execute"
        for call in manager.request.await_args_list
    )


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"ok": True, "command": "different"},
        {"command": "summary", "ok": "false"},
        {"command": "summary", "ok": True, "result": {"deliveryStatus": "unknown"}},
    ],
)
def test_incomplete_command_reply_cannot_clear_an_opencode_draft(result):
    store, manager = commands(result=result)
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            execute_session_command(
                "platform_session", REQUEST, "owner", store, manager
            )
        )
    assert error.value.status_code == 502


def test_unknown_result_is_not_accepted():
    store, manager = commands(
        result={
            "command": "summary",
            "ok": False,
            "code": "opencode_command_unknown",
            "result": {"deliveryStatus": "unknown"},
        }
    )
    response = asyncio.run(
        execute_session_command("platform_session", REQUEST, "owner", store, manager)
    )
    assert not response.ok and response.code == "opencode_command_unknown"


def test_slash_command_cannot_be_submitted_on_the_prompt_route():
    with pytest.raises(ValidationError):
        SessionCommandRequest(command="test", clientCommandId="a/b")
    for raw in ("/share", "  /unknown\nmore", "/compact"):
        service, store, manager = make_service()
        with pytest.raises(SessionRunInvalidConfigError):
            asyncio.run(
                service.create_and_start_session(
                    create_payload().model_copy(update={"content": raw}),
                    user_id="owner",
                )
            )
        store.create_session.assert_not_awaited()
        manager.request.assert_not_awaited()


@pytest.mark.parametrize("catalog", [True, False])
def test_command_timeout_reports_unknown_delivery_without_replay(catalog):
    store, manager = commands(timeout=True)
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            list_session_runtime_commands("platform_session", "owner", store, manager)
            if catalog
            else execute_session_command(
                "platform_session", REQUEST, "owner", store, manager
            )
        )
    assert error.value.status_code == 504
    assert manager.request.await_count == 2
    if not catalog:
        assert "unknown" in error.value.detail
        assert "clientCommandId" in error.value.detail


def test_archived_platform_session_cannot_run_commands_on_idle_native_session():
    store, manager = commands()
    store.get_session.return_value = session_view().model_copy(
        update={"archived": True}
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            execute_session_command(
                "platform_session", REQUEST, "owner", store, manager
            )
        )
    assert error.value.status_code == 409
    manager.request.assert_not_awaited()
