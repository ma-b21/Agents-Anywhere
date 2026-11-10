from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from connector.runtime_protocol import AgentRuntime, RuntimeIdentity, SessionState
from connector.server.runtime_session_rpc import read_session_state


@pytest.mark.parametrize("sync_mode", ["polling", "events"])
@pytest.mark.parametrize("has_state", [False, True])
def test_state_read_preserves_polling_publication_but_not_event_legacy_resend(
    sync_mode, has_state
):
    class Runtime(AgentRuntime):
        @property
        def identity(self):
            return RuntimeIdentity(
                runtime="opencode", runtime_version="2.2.5", runtime_id="rti_open"
            )

        async def get_session_state(self, session_id, external_session_id=None):
            assert (session_id, external_session_id) == ("session-id", "ses_native")
            return (
                SessionState(
                    session_id=session_id,
                    external_session_id=external_session_id,
                    runtime="opencode",
                    runtime_id="rti_open",
                    status="running",
                    selections={"agent": "build"},
                    metadata={"strictlyPublished": True},
                )
                if has_state
                else None
            )

    Runtime.sync_mode = property(lambda _self: sync_mode)
    host = AsyncMock()
    result = asyncio.run(
        read_session_state(
            Runtime(),
            host,
            {"sessionId": "session-id", "externalSessionId": "ses_native"},
        )
    )
    assert (result["state"] is not None) is has_state
    if has_state and sync_mode == "polling":
        host.session_state_update.assert_awaited_once()
        assert host.session_state_update.await_args.kwargs["status"] == "running"
    else:
        host.session_state_update.assert_not_awaited()
    if has_state:
        assert result["state"]["status"] == "running"
        assert result["state"]["metadata"] == {"strictlyPublished": True}
