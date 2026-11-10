from __future__ import annotations

import asyncio
import base64
import copy
import json
from pathlib import Path

import httpx
import pytest

from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeIncompleteError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)

FIXTURES = Path(__file__).parent / "fixtures" / "opencode" / "2.2.5"
CASES = json.loads((FIXTURES / "http.json").read_text(encoding="utf-8"))
ENDPOINT = OpenCodeEndpoint("http://127.0.0.1:43210")


class TrackingStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.reads = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.reads += 1
            yield chunk

    async def aclose(self):
        self.closed = True


def fixture(name):
    return copy.deepcopy(next(value for value in CASES if value["name"] == name))


def test_real_client_serializes_pinned_get_routes_and_opaque_cursor_queries():
    async def run():
        script = [
            fixture(name)
            for name in [
                "info",
                "sessions.first",
                "sessions.last",
                "session.failed",
                "active",
                "messages.first",
                "messages.last",
                "inbox",
                "forms.pending",
                "permission.pending",
                "agents",
                "models",
                "commands",
                "form.detail",
            ]
        ]
        expected = list(script)

        async def handle(request):
            step = script.pop(0)
            assert request.method == "GET" == step["request"]["method"]
            assert request.url.host == "127.0.0.1"
            assert request.url.path == step["request"]["path"]
            assert dict(request.url.params) == step["request"]["query"]
            assert not await request.aread()
            return httpx.Response(200, json=step["response"]["json"])

        async with OpenCodeClient(
            ENDPOINT, transport=httpx.MockTransport(handle)
        ) as client:
            results = [
                await client.info(),
                await client.session_page(1),
                await client.session_page(1, "fixture-next"),
                await client.session_detail("ses_fixture_a"),
                await client.active(),
                await client.message_page("ses_fixture_a", 1),
                await client.message_page("ses_fixture_a", 1, "message-next"),
                await client.inbox("ses_fixture_a"),
                await client.pending_forms("ses_fixture_a"),
                await client.pending_permissions("ses_fixture_a"),
            ]
            for step in expected[10:]:
                results.append(
                    await client.read_json(
                        step["request"]["path"], params=step["request"]["query"]
                    )
                )
        assert not script
        assert results == [step["response"]["json"] for step in expected]

    asyncio.run(run())


@pytest.mark.parametrize(
    "path",
    [
        "https://evil.invalid/api/info",
        "//evil.invalid/api/info",
        "/api/../info",
        "/api/./info",
        "/api/%2e%2e/info",
        "/api/info?password=secret",
        "/api/info#fragment",
        "/api/info\\x",
        "/api/info\r\nx: secret",
        "/api//info",
        "/api",
        "api/info",
        None,
    ],
)
def test_paths_cannot_escape_bound_origin(path):
    async def run():
        async def forbidden(_request):
            pytest.fail("Invalid path reached the transport")

        async with OpenCodeClient(
            ENDPOINT, transport=httpx.MockTransport(forbidden)
        ) as client:
            with pytest.raises(RuntimeInvalidRequestError) as caught:
                await client.read_json(path)
            assert "secret" not in str(caught.value)

    asyncio.run(run())


@pytest.mark.parametrize(
    "session_id",
    [
        "",
        "../info",
        "ses/../info",
        "ses%2Finfo",
        "ses?x=1",
        "ses#fragment",
        "ses\\info",
        "ses\r\nx: secret",
        "ses_中文",
        "ses" + "x" * 254,
        None,
    ],
)
def test_invalid_session_segments_never_get_quoted_into_routes(session_id):
    async def run():
        async def forbidden(_request):
            pytest.fail("Invalid session reached the transport")

        async with OpenCodeClient(
            ENDPOINT, transport=httpx.MockTransport(forbidden)
        ) as client:
            for method in [
                client.session_detail,
                client.inbox,
                client.pending_permissions,
                client.pending_forms,
                client.message_page,
            ]:
                with pytest.raises(RuntimeInvalidRequestError):
                    await method(session_id)

    asyncio.run(run())


@pytest.mark.parametrize(
    "limit,cursor",
    [(True, None), (0, None), (1001, None), (1, ""), (1, []), (1, "x" * 8193)],
)
def test_invalid_pagination_parameters_are_explicit(limit, cursor):
    async def run():
        async with OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(lambda _: pytest.fail("No request expected")),
        ) as client:
            with pytest.raises(RuntimeInvalidRequestError):
                await client.session_page(limit, cursor)
            with pytest.raises(RuntimeInvalidRequestError):
                async for _page in client.iter_session_pages(limit, cursor):
                    pass

    asyncio.run(run())


def test_basic_auth_origin_no_redirect_proxy_env_and_explicit_timeout(monkeypatch):
    async def run():
        calls = []
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:9999")
        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:9999")
        monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:9999")

        async def handle(request):
            calls.append(request)
            assert (
                request.headers["authorization"]
                == "Basic " + base64.b64encode(b"opencode:private-password").decode()
            )
            assert request.headers["accept-encoding"] == "identity"
            assert request.extensions["timeout"] == {
                "connect": 5.0,
                "read": 30.0,
                "write": 5.0,
                "pool": 5.0,
            }
            return httpx.Response(
                302,
                headers={"location": "http://evil.invalid/leak"},
                text="private body",
            )

        endpoint = OpenCodeEndpoint(ENDPOINT.url, "opencode", "private-password")
        async with OpenCodeClient(
            endpoint, transport=httpx.MockTransport(handle)
        ) as client:
            assert client._http._trust_env is False
            assert client.endpoint == endpoint
            with pytest.raises(AttributeError):
                client.endpoint = ENDPOINT
            with pytest.raises(OpenCodeHTTPError) as caught:
                await client.info()
            assert caught.value.status_code == 302
            assert "private" not in repr(caught.value)
            assert "password" not in repr(client.endpoint)
        assert len(calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("status", [301, 307, 401, 403, 404, 429, 500, 503])
def test_http_error_body_is_never_read_and_stream_is_closed(status):
    async def run():
        stream = TrackingStream([b"private-prompt-or-secret" * 1000000])
        async with OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(status, stream=stream)
            ),
        ) as client:
            with pytest.raises(OpenCodeHTTPError) as caught:
                await client.info()
            assert caught.value.status_code == status
            assert caught.value.__context__ is None and caught.value.__cause__ is None
        assert stream.reads == 0 and stream.closed

    asyncio.run(run())


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"content-type": "text/html"},
        {"content-type": "application/json; charset=latin-1"},
        {"content-type": "application/json", "content-encoding": "gzip"},
    ],
)
def test_success_content_type_charset_and_compression_are_not_guessed(headers):
    async def run():
        stream = TrackingStream([b"{}"])
        async with OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, headers=headers, stream=stream)
            ),
        ) as client:
            with pytest.raises(OpenCodeProtocolError):
                await client.info()
        assert stream.closed and stream.reads == 0

    asyncio.run(run())


@pytest.mark.parametrize(
    "body",
    [
        b'{"private-prompt":',
        b'{"n":NaN}',
        b'{"n":Infinity}',
        b'{"n":1e99999}',
        b'{"key":0,"key":1}',
        b'"scalar"',
        b"null",
        b'{"s":"\\ud800"}',
        b"\xff",
        b"\xff\xfe{\x00}\x00",
        b"[" * 2000 + b"]" * 2000,
    ],
    ids=lambda value: f"bytes-{len(value)}",
)
def test_invalid_json_has_no_original_body_exception_chain(body):
    async def run():
        async with OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "application/json"}, content=body
                )
            ),
        ) as client:
            with pytest.raises(OpenCodeProtocolError) as caught:
                await client.read_json("/api/info")
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert "private-prompt" not in repr(caught.value)

    asyncio.run(run())


def test_json_budget_counts_chunks_and_stops_before_reading_rest():
    async def run():
        stream = TrackingStream(
            [b'{"a":', b'"longer-than-budget"', b"}", b"never-read"]
        )
        limits = OpenCodeClientLimits(max_json_bytes=8)
        async with OpenCodeClient(
            ENDPOINT,
            limits=limits,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "application/json"}, stream=stream
                )
            ),
        ) as client:
            with pytest.raises(OpenCodeProtocolError):
                await client.info()
        assert stream.reads == 2 and stream.closed

    asyncio.run(run())


@pytest.mark.parametrize(
    "exception",
    [httpx.ConnectError, httpx.ReadError, httpx.ReadTimeout, httpx.PoolTimeout],
)
def test_network_and_timeout_errors_strip_original_secret_request(exception):
    async def run():
        async def handle(request):
            raise exception("private-password-and-prompt", request=request)

        async with OpenCodeClient(
            ENDPOINT, transport=httpx.MockTransport(handle)
        ) as client:
            with pytest.raises(OpenCodeTransportError) as caught:
                await client.read_json("/api/info", {"directory": "private-directory"})
            assert caught.value.__context__ is None and caught.value.__cause__ is None
            assert "private" not in repr(caught.value)
            assert not hasattr(caught.value, "request")

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["sessions", "messages"])
def test_page_iteration_retains_empty_intermediate_page_and_cursor_until_none(kind):
    async def run():
        queries = []
        pages = [
            {"data": [], "cursor": {"next": "opaque+/?=&", "previous": None}},
            {
                "data": [{"id": "last"}],
                "cursor": {"next": None, "previous": "previous"},
            },
        ]

        async def handle(request):
            queries.append(dict(request.url.params))
            return httpx.Response(200, json=pages[len(queries) - 1])

        async with OpenCodeClient(
            ENDPOINT, transport=httpx.MockTransport(handle)
        ) as client:
            iterator = (
                client.iter_session_pages()
                if kind == "sessions"
                else client.iter_message_pages("ses_fixture_a")
            )
            assert [page async for page in iterator] == pages
        assert queries[0] == {
            "limit": "100",
            "order": "desc" if kind == "sessions" else "asc",
        }
        assert queries[1] == {"limit": "100", "cursor": "opaque+/?=&"}

    asyncio.run(run())


@pytest.mark.parametrize(
    "pages,limits",
    [
        (
            [
                {"data": [], "cursor": {"next": "same"}},
                {"data": [], "cursor": {"next": "same"}},
            ],
            OpenCodeClientLimits(),
        ),
        ([{"data": [], "cursor": {"next": "more"}}], OpenCodeClientLimits(max_pages=1)),
        (
            [{"data": [1, 2], "cursor": {"next": None}}],
            OpenCodeClientLimits(max_items=1),
        ),
        ([{"data": [], "cursor": {"nextCursor": "typo"}}], OpenCodeClientLimits()),
        ([{"data": [], "cursor": None}], OpenCodeClientLimits()),
        ([{"data": [], "cursor": {"previous": False}}], OpenCodeClientLimits()),
        ([{"data": [], "cursor": {"next": ""}}], OpenCodeClientLimits()),
        ([{"data": {}, "cursor": {"next": None}}], OpenCodeClientLimits()),
        ([[]], OpenCodeClientLimits()),
    ],
)
def test_incomplete_pagination_never_silently_reports_completion(pages, limits):
    async def run():
        remaining = copy.deepcopy(pages)

        async def handle(_request):
            return httpx.Response(200, json=remaining.pop(0))

        async with OpenCodeClient(
            ENDPOINT, limits=limits, transport=httpx.MockTransport(handle)
        ) as client:
            with pytest.raises(OpenCodeIncompleteError) as caught:
                async for _page in client.iter_session_pages():
                    pass
            assert caught.value.incomplete and caught.value.reconcile_required
        assert not remaining

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["sessions", "messages"])
@pytest.mark.parametrize("terminal_cursor", [{}, {"previous": "prior"}, {"next": None}])
def test_pinned_schema_allows_omitted_terminal_cursor(kind, terminal_cursor):
    async def run():
        calls = []

        async def handler(request):
            calls.append(dict(request.url.params))
            return httpx.Response(200, json={"data": [], "cursor": terminal_cursor})

        async with OpenCodeClient(
            ENDPOINT, transport=httpx.MockTransport(handler)
        ) as client:
            iterator = (
                client.iter_session_pages()
                if kind == "sessions"
                else client.iter_message_pages("ses_fixture_a")
            )
            assert len([page async for page in iterator]) == 1
        assert len(calls) == 1
        assert "parentID" not in calls[0] and "archived" not in calls[0]

    asyncio.run(run())


def test_closed_client_is_explicit_and_has_no_write_or_raw_request_method():
    async def run():
        client = OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={})),
        )
        await client.aclose()
        await client.aclose()
        with pytest.raises(OpenCodeTransportError):
            await client.info()
        assert not any(
            hasattr(client, name)
            for name in ("post", "put", "delete", "patch", "request")
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_json_bytes", 0),
        ("max_event_bytes", True),
        ("max_pages", -1),
        ("max_items", 1.5),
        ("read_timeout", float("nan")),
        ("connect_timeout", float("inf")),
        ("stream_read_timeout", False),
        ("pool_timeout", 0),
        ("write_timeout", -1),
    ],
)
def test_limits_cannot_disable_budgets_or_timeouts(field, value):
    with pytest.raises(ValueError):
        OpenCodeClientLimits(**{field: value})


def test_empty_password_is_still_explicit_basic_auth_and_json_suffix_is_accepted():
    async def run():
        async def handle(request):
            assert (
                request.headers["authorization"]
                == "Basic " + base64.b64encode(b"opencode:").decode()
            )
            return httpx.Response(
                200,
                content=b'{"nested":"[not depth]","n":0,"bool":false}',
                headers={
                    "content-type": "application/vnd.opencode+json; charset=UTF-8"
                },
            )

        async with OpenCodeClient(
            OpenCodeEndpoint(ENDPOINT.url, "opencode", ""),
            transport=httpx.MockTransport(handle),
        ) as client:
            assert await client.info() == {
                "nested": "[not depth]",
                "n": 0,
                "bool": False,
            }

    asyncio.run(run())


@pytest.mark.parametrize(
    "params",
    [
        {"directory": "private-directory-\ud800"},
        {"private-key-\ud800": "value"},
        {"types": ["chat", "private-\ud800"]},
        {"key": float("nan")},
        {"key": {"unexpected": "private"}},
        {1: "invalid-key"},
        ["not mapping"],
    ],
)
def test_invalid_query_encoding_is_sanitized_before_httpx_or_network(params):
    async def run():
        async with OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(lambda _: pytest.fail("No request expected")),
        ) as client:
            with pytest.raises(RuntimeInvalidRequestError) as caught:
                await client.read_json("/api/info", params)
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            assert "private" not in repr(caught.value)
            with pytest.raises(RuntimeInvalidRequestError) as cursor_error:
                await client.session_page(cursor="private-cursor-\ud800")
            assert cursor_error.value.__context__ is None

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["401", "500", "timeout", "invalid-json"])
@pytest.mark.parametrize("kind", ["sessions", "messages"])
def test_second_page_failure_is_explicitly_incomplete_without_original_chain(
    failure, kind
):
    async def run():
        calls = []

        async def handle(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(
                    200, json={"data": [{"id": "first"}], "cursor": {"next": "second"}}
                )
            if failure == "timeout":
                raise httpx.ReadTimeout("private-password", request=request)
            if failure == "invalid-json":
                return httpx.Response(
                    200,
                    content=b'{"private-prompt":',
                    headers={"content-type": "application/json"},
                )
            return httpx.Response(int(failure), text="private-prompt")

        async with OpenCodeClient(
            ENDPOINT, transport=httpx.MockTransport(handle)
        ) as client:
            iterator = (
                client.iter_session_pages()
                if kind == "sessions"
                else client.iter_message_pages("ses_fixture_a")
            )
            assert (await anext(iterator))["data"] == [{"id": "first"}]
            with pytest.raises(OpenCodeIncompleteError) as caught:
                await anext(iterator)
            assert caught.value.incomplete
            assert caught.value.__cause__ is None and caught.value.__context__ is None
            assert caught.value.upstream_code.startswith("opencode_")
            if failure.isdigit():
                assert caught.value.status_code == int(failure)
            assert "private" not in repr(caught.value)
        assert len(calls) == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "params",
    [
        {"directory": "x" * 65537},
        {"directory": "中文" * 10000},
        {"types": ["chat"] * 129},
        {str(index): "x" for index in range(129)},
    ],
)
def test_query_size_and_item_budgets_reject_before_allocating_request(params):
    async def run():
        async with OpenCodeClient(
            ENDPOINT,
            transport=httpx.MockTransport(lambda _: pytest.fail("No request expected")),
        ) as client:
            with pytest.raises(RuntimeInvalidRequestError) as caught:
                await client.read_json("/api/info", params)
            assert caught.value.__context__ is None
            with pytest.raises(RuntimeInvalidRequestError):
                await client.read_json("/api/" + "x" * 65536)

    asyncio.run(run())


@pytest.mark.parametrize(
    "cursor",
    ["中文" * 4096, "private-\ud800"],
    ids=["encoded-over-budget", "invalid-unicode"],
)
def test_native_next_cursor_must_fit_encoding_budget_before_yielding_page(cursor):
    async def run():
        calls = []

        async def handle(request):
            calls.append(request)
            return httpx.Response(
                200,
                content=json.dumps(
                    {"data": [], "cursor": {"next": cursor}}, ensure_ascii=True
                ).encode("utf-8"),
                headers={"content-type": "application/json"},
            )

        async with OpenCodeClient(
            ENDPOINT, transport=httpx.MockTransport(handle)
        ) as client:
            with pytest.raises(OpenCodeIncompleteError) as caught:
                async for _page in client.iter_session_pages():
                    pytest.fail(
                        "A page with unusable native cursor must not imply successful progress"
                    )
            assert caught.value.__context__ is None
        assert len(calls) == 1

    asyncio.run(run())
