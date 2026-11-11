from __future__ import annotations

import asyncio
import copy
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.ingest_receipt import (
    MAX_STRICT_INGEST_BYTES,
    IngestReceiptProtocolError,
    strict_ingest_request,
    validate_ingest_response,
)
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.server.auth import ConnectorAuthenticationError
from connector.server.errors import ConnectorNetworkError
from connector.server.runtime_host import ConnectorRuntimeHost
from connector.server.strict_ingest import ConnectorStrictIngestClient


def notification(method="session.state.updated", **params):
    return {
        "method": method,
        "params": {
            "runtime": "opencode",
            "runtimeId": "rti_open",
            "sessionId": "aa_session",
            **params,
        },
    }


def test_strict_receipt_returns_complete_ordered_per_unit_results():
    sent = [notification(), notification("timeline.sync"), notification()]
    receipts = validate_ingest_response(
        {
            "accepted": 1,
            "rejected": [
                {
                    "index": 2,
                    "method": sent[2]["method"],
                    "code": "runtime_not_configured",
                    "message": "synthetic-private-content",
                },
                {"index": 0, "method": sent[0]["method"], "code": "invalid_state"},
            ],
            "serverTime": "ignored",
        },
        sent,
    )
    assert [(row.index, row.method, row.accepted) for row in receipts] == [
        (0, "session.state.updated", False),
        (1, "timeline.sync", True),
        (2, "session.state.updated", False),
    ]
    assert receipts[2].rejection_code == "runtime_not_configured"
    assert "synthetic-private-content" not in repr(receipts)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"accepted": 2},
        {"rejected": []},
        {"accepted": True, "rejected": []},
        {"accepted": 2.0, "rejected": []},
        {"accepted": -1, "rejected": []},
        {"accepted": 3, "rejected": []},
        {"accepted": 1, "rejected": []},
        {"accepted": 2, "rejected": None},
        {"accepted": 1, "rejected": [None]},
        {
            "accepted": 1,
            "rejected": [
                {"index": False, "method": "session.state.updated", "code": "bad"}
            ],
        },
        {
            "accepted": 1,
            "rejected": [
                {"index": -1, "method": "session.state.updated", "code": "bad"}
            ],
        },
        {
            "accepted": 1,
            "rejected": [
                {"index": 2, "method": "session.state.updated", "code": "bad"}
            ],
        },
        {
            "accepted": 1,
            "rejected": [{"index": 0, "method": "wrong.method", "code": "bad"}],
        },
        {"accepted": 1, "rejected": [{"index": 0, "method": "session.state.updated"}]},
        {
            "accepted": 1,
            "rejected": [
                {
                    "index": 0,
                    "method": "session.state.updated",
                    "code": "synthetic private content",
                }
            ],
        },
        {
            "accepted": 0,
            "rejected": [
                {"index": 0, "method": "session.state.updated", "code": "bad"},
                {"index": 0, "method": "session.state.updated", "code": "bad"},
            ],
        },
    ],
)
def test_malformed_receipt_authorizes_no_checkpoints(payload):
    with pytest.raises(IngestReceiptProtocolError) as caught:
        validate_ingest_response(
            payload, [notification(), notification("timeline.sync")]
        )
    assert "synthetic private content" not in str(caught.value)


@pytest.mark.parametrize(
    "batch",
    [
        [],
        [notification()] * 101,
        [None],
        [{"method": "session.state.updated"}],
        [notification("notice.upsert")],
        [notification("notice.delivery")],
        [notification(runtime="codex")],
        [notification(runtimeId=None)],
        [notification(extra=float("nan"))],
        [notification(extra=float("inf"))],
        [notification(extra={1: "non-string key"})],
        [notification(extra="\ud800")],
        [notification(extra="x" * MAX_STRICT_INGEST_BYTES)],
    ],
)
def test_request_rejects_invalid_unsafe_and_over_budget_units(batch):
    with pytest.raises(IngestReceiptProtocolError):
        strict_ingest_request(batch)


def test_request_is_frozen_and_rejects_nested_or_cyclic_json():
    batch = [notification(content={"text": "original"})]
    frozen = strict_ingest_request(batch)
    batch[0]["params"]["content"]["text"] = "changed"
    assert frozen["notifications"][0]["params"]["content"]["text"] == "original"
    nested = []
    for _ in range(129):
        nested = [nested]
    with pytest.raises(IngestReceiptProtocolError):
        strict_ingest_request([notification(extra=nested)])
    cycle = []
    cycle.append(cycle)
    with pytest.raises(IngestReceiptProtocolError):
        strict_ingest_request([notification(extra=cycle)])


def test_http_keeps_duplicate_upserts_and_binds_partial_rejection_to_wire_index():
    async def run():
        seen = []

        async def handler(request):
            batch = json.loads(request.content)["notifications"]
            seen.append(batch)
            assert request.url.path == "/api/v2/connector/ingest"
            assert request.headers["authorization"] == "Bearer token"
            return httpx.Response(
                200,
                json={
                    "accepted": 1,
                    "rejected": [
                        {
                            "index": 1,
                            "method": "timeline.itemUpsert",
                            "code": "invalid_revision",
                        }
                    ],
                },
            )

        token = AsyncMock(return_value="token")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test", token, lambda: http, lambda _: None
            )
            batch = [
                notification("timeline.itemUpsert", item={"id": "same", "text": text})
                for text in ["first", "second"]
            ]
            raw = await client.ingest(batch)
            units = validate_ingest_response(raw, batch)
            assert [row.accepted for row in units] == [True, False]
            assert len(seen) == 1 and seen[0] == batch
            assert not http.is_closed

    asyncio.run(run())


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"[]",
        b"null",
        b"{}",
        b'{"accepted":2}',
        b'{"accepted":2,"accepted":0,"rejected":[]}',
        b'{"accepted":NaN,"rejected":[]}',
        b'{"accepted":1,"rejected":[]}',
        b"synthetic-private-content",
        b'{"accepted":2,"rejected":[]}' + b" " * MAX_STRICT_INGEST_BYTES,
    ],
    ids=lambda body: f"bytes-{len(body)}",
)
def test_http_bad_200_has_no_receipt_and_is_not_automatically_retried(body):
    async def run():
        handler = AsyncMock(return_value=httpx.Response(200, content=body))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test",
                AsyncMock(return_value="token"),
                lambda: http,
                lambda _: None,
            )
            with pytest.raises(IngestReceiptProtocolError) as caught:
                await client.ingest([notification(), notification()])
            assert "synthetic-private-content" not in str(caught.value)
            assert caught.value.__context__ is None
            assert caught.value.__cause__ is None
            assert handler.await_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("second", [200, 401])
def test_auth_refresh_retries_exact_batch_once(second):
    async def run():
        requests = []

        async def handler(request):
            requests.append(request)
            return httpx.Response(
                401 if len(requests) == 1 else second,
                json={"accepted": 1, "rejected": []},
            )

        token = AsyncMock(side_effect=["old-token", "new-token"])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test", token, lambda: http, lambda _: None
            )
            if second == 200:
                assert (await client.ingest([notification()]))["accepted"] == 1
            else:
                with pytest.raises(ConnectorAuthenticationError):
                    await client.ingest([notification()])
            assert [call.args[0] for call in token.await_args_list] == [False, True]
            assert len(requests) == 2 and requests[0].content == requests[1].content
            assert requests[1].headers["authorization"] == "Bearer new-token"

    asyncio.run(run())


class UnreadableBody(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        pytest.fail("Non-200 error bodies must never be read")
        yield b""

    async def aclose(self):
        self.closed = True


@pytest.mark.parametrize(
    "status,error",
    [
        (302, IngestReceiptProtocolError),
        (400, IngestReceiptProtocolError),
        (408, ConnectorNetworkError),
        (429, ConnectorNetworkError),
        (503, ConnectorNetworkError),
    ],
)
def test_error_body_not_read_redirect_not_followed_or_retried(status, error):
    async def run():
        stream = UnreadableBody()
        handler = AsyncMock(
            return_value=httpx.Response(
                status, stream=stream, headers={"location": "https://elsewhere.invalid"}
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test",
                AsyncMock(return_value="token"),
                lambda: http,
                lambda _: None,
            )
            with pytest.raises(error):
                await client.ingest([notification()])
            assert handler.await_count == 1 and stream.closed

    asyncio.run(run())


def test_network_failure_does_not_replay_or_propagate_sensitive_exception_chain():
    async def run():
        async def handler(request):
            raise httpx.ConnectError("synthetic-private-credential", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test",
                AsyncMock(return_value="token"),
                lambda: http,
                lambda _: None,
            )
            with pytest.raises(ConnectorNetworkError) as caught:
                await client.ingest([notification()])
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert "synthetic-private-credential" not in str(caught.value)

    asyncio.run(run())


def test_host_callback_is_opt_in_scoped_frozen_and_revalidated():
    async def run():
        legacy, notifier = AsyncMock(), AsyncMock()
        seen = []

        async def strict(items):
            seen.append(copy.deepcopy(items))
            items[0]["method"] = "mutated"
            return {"accepted": 1, "rejected": []}

        base = ConnectorRuntimeHost(
            "conn_test",
            notifier,
            AsyncMock(),
            ingest_notifications=legacy,
            strict_ingest_notifications=strict,
        )
        host = RuntimeInstanceHost(
            base, RuntimeInstanceSpec("rti_bound", "opencode", "Open")
        )
        sent = [
            notification(
                runtimeId="spoofed", runtime="codex", turnId="runtime-owned-turn"
            )
        ]
        original = copy.deepcopy(sent)
        units = await host.publish_runtime_notifications_strict(
            "opencode", sent, runtime_id="spoofed"
        )
        assert units[0].accepted and units[0].method == "session.state.updated"
        assert seen[0][0]["params"]["runtimeId"] == "rti_bound"
        assert seen[0][0]["params"]["runtime"] == "opencode"
        assert "turnId" not in seen[0][0]["params"]
        assert sent == original
        legacy.assert_not_awaited()
        notifier.assert_not_awaited()
        with pytest.raises(ValueError):
            await host.publish_runtime_notifications_strict("codex", sent)
        bad = RuntimeInstanceHost(
            base, RuntimeInstanceSpec("rti_codex", "codex", "Codex")
        )
        with pytest.raises(ValueError):
            await bad.publish_runtime_notifications_strict("codex", sent)
        base._strict_ingest_notifications = AsyncMock(return_value={})
        with pytest.raises(IngestReceiptProtocolError):
            await host.publish_runtime_notifications_strict("opencode", sent)
        old = ConnectorRuntimeHost(
            "conn_test", notifier, AsyncMock(), ingest_notifications=legacy
        )
        with pytest.raises(RuntimeError, match="unavailable"):
            await old.publish_runtime_notifications_strict("opencode", sent)
        legacy.assert_not_awaited()

    asyncio.run(run())


def test_owned_http_pool_closes_on_cancellation():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"accepted": 1, "rejected": []})

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = ConnectorStrictIngestClient(
            "https://server.test",
            AsyncMock(return_value="token"),
            lambda: None,
            lambda _: http,
        )
        task = asyncio.create_task(client.ingest([notification()]))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        cleanup = client._close_task
        assert cleanup is not None
        release.set()
        await cleanup
        assert http.is_closed

    asyncio.run(run())


def test_request_freezes_before_waiting_for_authentication():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def token(force):
            entered.set()
            await release.wait()
            return "token"

        async def handler(request):
            seen.append(json.loads(request.content)["notifications"])
            return httpx.Response(200, json={"accepted": 1, "rejected": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test", token, lambda: http, lambda _: None
            )
            batch = [notification(content={"text": "original"})]
            task = asyncio.create_task(client.ingest(batch))
            await entered.wait()
            batch[0]["method"] = "mutated"
            batch[0]["params"]["content"]["text"] = "changed"
            release.set()
            await task
            assert seen[0][0]["method"] == "session.state.updated"
            assert seen[0][0]["params"]["content"]["text"] == "original"

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["oversize", "depth", "nonfinite", "unicode"])
def test_custom_receipt_obeys_response_budgets(kind):
    extra = "small"
    if kind == "oversize":
        extra = "x" * MAX_STRICT_INGEST_BYTES
    elif kind == "depth":
        for _ in range(129):
            extra = [extra]
    elif kind == "nonfinite":
        extra = float("nan")
    else:
        extra = "\ud800"
    with pytest.raises(IngestReceiptProtocolError):
        validate_ingest_response(
            {"accepted": 1, "rejected": [], "extra": extra}, [notification()]
        )


def test_owned_pool_close_remains_managed_after_second_cancellation():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            return httpx.Response(200, json={"accepted": 1, "rejected": []})

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        original_close = http.aclose

        async def close():
            entered.set()
            await release.wait()
            await original_close()

        http.aclose = close
        client = ConnectorStrictIngestClient(
            "https://server.test",
            AsyncMock(return_value="token"),
            lambda: None,
            lambda _: http,
        )
        task = asyncio.create_task(client.ingest([notification()]))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        cleanup = client._close_task
        assert cleanup is not None and not cleanup.cancelled()
        release.set()
        await cleanup
        assert http.is_closed and client._close_task is None

    asyncio.run(run())


def test_shutdown_during_token_wait_prevents_new_http_admission():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def token(_force):
            entered.set()
            await release.wait()
            return "token"

        handler = AsyncMock()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test", token, lambda: http, lambda _: None
            )
            send = asyncio.create_task(client.ingest([notification()]))
            await entered.wait()
            shutdown = asyncio.create_task(client.aclose())
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(IngestReceiptProtocolError, match="closed"):
                await send
            await shutdown
            handler.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "identity, gzip"])
def test_compressed_success_response_is_rejected_before_any_body_read(encoding):
    async def run():
        stream = UnreadableBody()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, stream=stream, headers={"content-encoding": encoding}
                )
            )
        ) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test",
                AsyncMock(return_value="token"),
                lambda: http,
                lambda _: None,
            )
            with pytest.raises(IngestReceiptProtocolError):
                await client.ingest([notification()])
            assert stream.closed

    asyncio.run(run())


def test_shared_response_close_error_is_sanitized_without_exception_chain():
    class FailingClose(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"accepted":1,"rejected":[]}'

        async def aclose(self):
            raise OSError("synthetic-private-close-detail")

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, stream=FailingClose())
            )
        ) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test",
                AsyncMock(return_value="token"),
                lambda: http,
                lambda _: None,
            )
            with pytest.raises(ConnectorNetworkError) as caught:
                await client.ingest([notification()])
            assert "synthetic-private" not in str(caught.value)
            assert caught.value.__context__ is None and caught.value.__cause__ is None

    asyncio.run(run())


def test_shared_response_cleanup_stays_owned_and_next_request_joins_it():
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        closed, seen = [], []

        class BlockedClose(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'{"accepted":1,"rejected":[]}'

            async def aclose(self):
                entered.set()
                await release.wait()
                closed.append(True)

        async def handler(request):
            seen.append(request)
            if len(seen) == 1:
                return httpx.Response(200, stream=BlockedClose())
            return httpx.Response(200, json={"accepted": 1, "rejected": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test",
                AsyncMock(return_value="token"),
                lambda: http,
                lambda _: None,
            )
            first = asyncio.create_task(client.ingest([notification()]))
            await entered.wait()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert (
                client._request_task is not None
                and not client._request_task.cancelled()
            )
            second = asyncio.create_task(client.ingest([notification()]))
            await asyncio.sleep(0)
            assert len(seen) == 1 and not second.done()
            release.set()
            assert (await second)["accepted"] == 1
            assert closed == [True] and not http.is_closed
            await client.aclose()
            await client.aclose()
            with pytest.raises(IngestReceiptProtocolError, match="closed"):
                await client.ingest([notification()])
            assert len(seen) == 2 and not http.is_closed

    asyncio.run(run())


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("error", [RuntimeError, ConnectorAuthenticationError])
def test_auth_provider_errors_are_sanitized_without_chains(force, error):
    async def run():
        async def token(refresh):
            if refresh == force:
                raise error("synthetic-private-auth-detail")
            return "token"

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(401))
        ) as http:
            client = ConnectorStrictIngestClient(
                "https://server.test", token, lambda: http, lambda _: None
            )
            expected = (
                ConnectorAuthenticationError
                if error is ConnectorAuthenticationError
                else ConnectorNetworkError
            )
            with pytest.raises(expected) as caught:
                await client.ingest([notification()])
            assert "synthetic-private" not in str(caught.value)
            assert caught.value.__context__ is None and caught.value.__cause__ is None

    asyncio.run(run())


def test_backend_client_wires_strict_callback_with_readonly_opencode_registered(
    tmp_path, monkeypatch
):
    async def run():
        from connector.core.config import ConnectorConfig
        from connector.server.client import BackendRpcClient

        monkeypatch.setenv("AGENT_CONNECTOR_DATA_DIR", str(tmp_path))
        config = ConnectorConfig(
            server_url="http://localhost:8000",
            connector_id="conn_test",
            connector_token="synthetic-token",
        )
        client = BackendRpcClient(config)
        assert "opencode" in client.agent_runtime_supervisor.runtime_types
        client._strict_ingest.ingest = AsyncMock(
            return_value={"accepted": 1, "rejected": []}
        )
        units = await client.agent_runtime_host.publish_runtime_notifications_strict(
            "opencode", [notification()], runtime_id="rti_open"
        )
        assert units[0].accepted
        client._strict_ingest.ingest.assert_awaited_once()

    asyncio.run(run())
