"""Bounded, origin-bound REST/SSE transport for OpenCode APIs. No retries."""

from __future__ import annotations

import json
import math
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from typing import Any, Self
from urllib.parse import quote_plus

import httpx

from connector.runtime_protocol.errors import RuntimeInvalidRequestError

from .endpoint import OpenCodeEndpoint
from .errors import (
    OpenCodeHTTPError,
    OpenCodeIncompleteError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
from .events import decode_json, parse_events

_PATH = re.compile(r"/api(?:/[A-Za-z0-9._~-]+)+\Z", re.ASCII)
_SESSION = re.compile(r"ses[A-Za-z0-9_-]{0,253}\Z", re.ASCII)


class _ResponseTooLarge(OpenCodeProtocolError):
    """Only GET message pages can be split without replaying a mutation."""

    code = "opencode_response_too_large"


@dataclass(frozen=True, slots=True)
class OpenCodeClientLimits:
    max_json_bytes: int = 8 * 1024 * 1024
    max_event_bytes: int = 2 * 1024 * 1024
    max_pages: int = 1000
    max_items: int = 100000
    max_url_bytes: int = 64 * 1024
    max_query_items: int = 128
    connect_timeout: float = 5.0
    read_timeout: float = 30.0
    stream_read_timeout: float = 90.0
    write_timeout: float = 5.0
    pool_timeout: float = 5.0

    def __post_init__(self) -> None:
        for name in (
            "max_json_bytes",
            "max_event_bytes",
            "max_pages",
            "max_items",
            "max_url_bytes",
            "max_query_items",
        ):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError("Invalid OpenCode transport budget")
        for name in (
            "connect_timeout",
            "read_timeout",
            "stream_read_timeout",
            "write_timeout",
            "pool_timeout",
        ):
            value = getattr(self, name)
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError("Invalid OpenCode transport timeout")


class OpenCodeClient:
    def __init__(
        self,
        endpoint: OpenCodeEndpoint,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        limits: OpenCodeClientLimits | None = None,
    ) -> None:
        self._endpoint = endpoint
        self.limits = limits or OpenCodeClientLimits()
        self._timeout = httpx.Timeout(
            connect=self.limits.connect_timeout,
            read=self.limits.read_timeout,
            write=self.limits.write_timeout,
            pool=self.limits.pool_timeout,
        )
        self._stream_timeout = httpx.Timeout(
            connect=self.limits.connect_timeout,
            read=self.limits.stream_read_timeout,
            write=self.limits.write_timeout,
            pool=self.limits.pool_timeout,
        )
        auth = (
            None
            if endpoint.username is None
            else httpx.BasicAuth(endpoint.username, endpoint.password or "")
        )
        self._http = httpx.AsyncClient(
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=self._timeout,
            auth=auth,
            headers={"Accept-Encoding": "identity"},
        )
        self._responses: set[httpx.Response] = set()
        self._closed = False

    @property
    def endpoint(self) -> OpenCodeEndpoint:
        return self._endpoint

    async def __aenter__(self) -> Self:
        self._ensure_open()
        return self

    async def __aexit__(self, *_args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        failed = False
        # Cleanup can raise unwrapped transport exceptions. Continue closing
        # resources and expose only a safe error; BaseException cancellation
        # must still propagate.
        for response in tuple(self._responses):
            try:
                await response.aclose()
            except Exception:  # noqa: BLE001
                failed = True
            finally:
                self._responses.discard(response)
        try:
            await self._http.aclose()
        except Exception:  # noqa: BLE001
            failed = True
        if failed:
            raise OpenCodeTransportError()

    async def read_json(
        self, path: str, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any] | list[Any]:
        return await self._request_json("GET", path, params=params)

    async def write_json(self, path: str, body: Mapping[str, Any], *, params=None):
        invalid = False
        try:
            encoded = json.dumps(
                dict(body), ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
            invalid = len(encoded) > self.limits.max_json_bytes
        except (ValueError, TypeError, UnicodeError, RecursionError):
            invalid = True
        if invalid:
            raise RuntimeInvalidRequestError("Invalid or oversized OpenCode input")
        return await self._request_json("POST", path, params=params, body=encoded)

    async def clear_revert(self, session_id: str) -> None:
        await self._request_json("DELETE", self._session_path(session_id, "/revert"))

    async def _request_json(self, method, path, *, params=None, body=None):
        self._ensure_open()
        url = self._url(path)
        params = self._query(params, len(url))
        failure = None
        primary = None
        try:
            async with self._http.stream(
                method,
                url,
                params=params,
                content=body,
                headers={
                    "Accept": "application/json",
                    **(
                        {"Content-Type": "application/json"} if body is not None else {}
                    ),
                },
            ) as response:
                self._responses.add(response)
                try:
                    try:
                        if method in {"POST", "DELETE"} and response.status_code == 204:
                            value = None
                        else:
                            self._validate_response(response, "application/json")
                            value = await self._read_json_body(response)
                    except BaseException as exc:
                        # Preserve safe body/header errors and cancellation
                        # before the HTTP context invokes response cleanup.
                        primary = exc
                        raise
                finally:
                    self._responses.discard(response)
        except httpx.TimeoutException:
            failure = OpenCodeTransportError("timeout")
        except httpx.HTTPError:
            failure = OpenCodeTransportError()
        except Exception:  # noqa: BLE001 -- sanitize arbitrary close failures
            failure = OpenCodeTransportError()
        # Do not attach httpx exceptions: request headers may contain Basic
        # credentials and the URL/query can contain private directory names.
        if primary is not None:
            raise primary
        if failure is not None:
            raise failure
        return value

    async def _read_json_body(self, response):
        # Sanitize before crossing HTTP cleanup; never preserve raw private
        # httpx errors as the primary exception above.
        failure = None
        try:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > self.limits.max_json_bytes:
                    raise _ResponseTooLarge()
                body.extend(chunk)
            return decode_json(bytes(body))
        except OpenCodeProtocolError:
            raise
        except httpx.TimeoutException:
            failure = OpenCodeTransportError("timeout")
        except Exception:  # noqa: BLE001 -- no native response/credential echo
            failure = OpenCodeTransportError()
        raise failure

    async def info(self) -> dict[str, Any]:
        value = await self.read_json("/api/info")
        if not isinstance(value, dict):
            raise OpenCodeProtocolError()
        return value

    async def session_page(
        self, limit: int = 100, cursor: str | None = None
    ) -> dict[str, Any] | list[Any]:
        return await self.read_json(
            "/api/session", self._page_params(limit, cursor, "desc")
        )

    async def message_page(
        self, session_id: str, limit: int = 100, cursor: str | None = None
    ) -> dict[str, Any] | list[Any]:
        return await self.read_json(
            self._session_path(session_id, "/message"),
            self._page_params(limit, cursor, "asc"),
        )

    async def active(self) -> dict[str, Any] | list[Any]:
        return await self.read_json("/api/session/active")

    async def session_detail(self, session_id: str) -> dict[str, Any] | list[Any]:
        return await self.read_json(self._session_path(session_id))

    async def inbox(self, session_id: str) -> dict[str, Any] | list[Any]:
        return await self.read_json(self._session_path(session_id, "/inbox"))

    async def message(self, session_id: str, message_id: str):
        if not isinstance(message_id, str) or not re.fullmatch(
            r"msg_[A-Za-z0-9_-]{1,250}", message_id
        ):
            raise RuntimeInvalidRequestError("Invalid OpenCode message identifier")
        return await self.read_json(
            self._session_path(session_id, "/message/" + message_id)
        )

    async def pending_permissions(self, session_id: str) -> dict[str, Any] | list[Any]:
        return await self.read_json(self._session_path(session_id, "/permission"))

    async def pending_forms(self, session_id: str) -> dict[str, Any] | list[Any]:
        return await self.read_json(self._session_path(session_id, "/form"))

    async def iter_session_pages(
        self, limit: int = 100, cursor: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        async with aclosing(self._pages(None, limit, cursor)) as pages:
            async for value in pages:
                yield value

    async def iter_message_pages(
        self, session_id: str, limit: int = 100, cursor: str | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        self._session_path(session_id)
        async with aclosing(self._pages(session_id, limit, cursor)) as pages:
            async for value in pages:
                yield value

    async def _pages(
        self, session_id: str | None, limit: int, cursor: str | None
    ) -> AsyncIterator[dict[str, Any]]:
        self._page_params(limit, cursor, "desc")
        seen: set[str] = set()
        count = 0
        for _page in range(self.limits.max_pages):
            if cursor is not None:
                if cursor in seen:
                    raise OpenCodeIncompleteError()
                seen.add(cursor)
            failure = None
            try:
                # Native history includes base64. Keep the same cursor and
                # byte ceiling when a page contains several large images.
                if session_id is None:
                    value = await self.session_page(limit, cursor)
                else:
                    page_limit = limit
                    while True:
                        try:
                            value = await self.message_page(
                                session_id, page_limit, cursor
                            )
                            break
                        except _ResponseTooLarge:
                            if page_limit <= 1:
                                raise
                            page_limit = max(1, page_limit // 2)
            except (
                OpenCodeHTTPError,
                OpenCodeTransportError,
                OpenCodeProtocolError,
            ) as exc:
                failure = OpenCodeIncompleteError(
                    upstream_code=exc.code,
                    status_code=exc.status_code
                    if isinstance(exc, OpenCodeHTTPError)
                    else None,
                )
            if failure is not None:
                raise failure
            if (
                not isinstance(value, dict)
                or value.keys() != {"data", "cursor"}
                or not isinstance(value.get("data"), list)
                or not isinstance(value.get("cursor"), dict)
                or value["cursor"].keys() - {"next", "previous"}
            ):
                raise OpenCodeIncompleteError()
            # Both absent and null cursors are valid terminal encodings in the
            # pinned SessionsResponse/SessionMessagesResponse OpenAPI schemas.
            next_cursor = value["cursor"].get("next")
            for page_cursor in value["cursor"].values():
                if page_cursor is not None and (
                    not isinstance(page_cursor, str)
                    or not page_cursor
                    or len(page_cursor) > 8192
                ):
                    raise OpenCodeIncompleteError()
            if next_cursor is not None:
                invalid_cursor = False
                try:
                    path = (
                        "/api/session"
                        if session_id is None
                        else self._session_path(session_id, "/message")
                    )
                    self._query(
                        self._page_params(limit, next_cursor, "desc"),
                        len(self._url(path)),
                    )
                except RuntimeInvalidRequestError:
                    invalid_cursor = True
                if invalid_cursor:
                    raise OpenCodeIncompleteError()
            count += len(value["data"])
            if count > self.limits.max_items:
                raise OpenCodeIncompleteError()
            yield value
            if next_cursor is None:
                return
            cursor = next_cursor
        raise OpenCodeIncompleteError()

    @asynccontextmanager
    async def event_subscription(self) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        """Enter only after validated HTTP headers; caller owns stream lifetime."""
        self._ensure_open()
        failure = None
        primary = None
        try:
            async with self._http.stream(
                "GET",
                self._url("/api/event"),
                headers={"Accept": "text/event-stream"},
                timeout=self._stream_timeout,
            ) as response:
                self._responses.add(response)
                try:
                    try:
                        self._validate_response(response, "text/event-stream")
                        async with aclosing(self._event_stream(response)) as events:
                            try:
                                yield events
                            except BaseException as exc:
                                # Preserve cancellation before parser cleanup.
                                primary = exc
                                raise
                    except BaseException as exc:
                        # Preserve header rejection too, before HTTP cleanup.
                        if primary is None:
                            primary = exc
                        raise
                finally:
                    self._responses.discard(response)
        except httpx.TimeoutException:
            failure = OpenCodeTransportError("timeout")
        except httpx.HTTPError:
            failure = OpenCodeTransportError()
        except Exception:  # noqa: BLE001 -- sanitize close errors, preserve body
            failure = OpenCodeTransportError()
        if primary is not None:
            raise primary
        if failure is not None:
            raise failure

    async def _event_stream(self, response) -> AsyncIterator[dict[str, Any]]:
        # Sanitize while consuming here, not only around the contextmanager's
        # yield: athrow from __aexit__ otherwise reattaches the original private
        # transport error as the new exception's __context__.
        failure = None
        try:
            async with aclosing(
                parse_events(
                    response.aiter_bytes(),
                    max_event_bytes=self.limits.max_event_bytes,
                )
            ) as events:
                async for event in events:
                    yield event
        except httpx.TimeoutException:
            failure = OpenCodeTransportError("timeout")
        except httpx.HTTPError:
            failure = OpenCodeTransportError()
        if failure is not None:
            raise failure

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """Compatibility iterator; aclose also closes parser and HTTP response."""
        async with self.event_subscription() as events:
            async for event in events:
                yield event

    def _ensure_open(self) -> None:
        if self._closed:
            raise OpenCodeTransportError("closed")

    def _url(self, path: str) -> str:
        if (
            not isinstance(path, str)
            or len(path) + len(self.endpoint.url) > self.limits.max_url_bytes
            or not _PATH.fullmatch(path)
            or any(part in {".", ".."} for part in path.split("/"))
        ):
            raise RuntimeInvalidRequestError("Invalid OpenCode API path")
        return self.endpoint.url + path

    def _query(
        self, params: Mapping[str, Any] | None, url_bytes: int
    ) -> httpx.QueryParams | None:
        if params is None:
            return None
        if not isinstance(params, Mapping) or len(params) > self.limits.max_query_items:
            raise RuntimeInvalidRequestError("Invalid OpenCode query parameters")
        invalid = False
        pairs: list[tuple[str, str]] = []
        encoded_bytes = url_bytes
        try:
            for key, values in params.items():
                if not isinstance(key, str) or len(key) > self.limits.max_url_bytes:
                    raise ValueError("query key")
                encoded_key = quote_plus(key)
                values = values if isinstance(values, (list, tuple)) else [values]
                if len(pairs) + len(values) > self.limits.max_query_items:
                    raise ValueError("query count")
                for value in values:
                    if value is None:
                        rendered = ""
                    elif type(value) is bool:
                        rendered = str(value).lower()
                    elif (
                        type(value) is int
                        or type(value) is float
                        and math.isfinite(value)
                    ):
                        rendered = str(value)
                    elif isinstance(value, str):
                        rendered = value
                    else:
                        raise ValueError("query value")
                    if len(rendered) > self.limits.max_url_bytes:
                        raise ValueError("query size")
                    encoded_bytes += len(encoded_key) + len(quote_plus(rendered)) + 2
                    if encoded_bytes > self.limits.max_url_bytes:
                        raise ValueError("query size")
                    pairs.append((key, rendered))
            query = httpx.QueryParams(pairs)
            if (
                url_bytes + (len(str(query)) + 1 if pairs else 0)
                > self.limits.max_url_bytes
            ):
                raise ValueError("query size")
        except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
            invalid = True
        if invalid:
            raise RuntimeInvalidRequestError("Invalid OpenCode query parameters")
        return query

    @staticmethod
    def _session_path(session_id: str, suffix: str = "") -> str:
        if not isinstance(session_id, str) or not _SESSION.fullmatch(session_id):
            raise RuntimeInvalidRequestError("Invalid OpenCode session identifier")
        return "/api/session/" + session_id + suffix

    @staticmethod
    def _page_params(limit: int, cursor: str | None, order: str) -> dict[str, str]:
        if (
            type(limit) is not int
            or not 1 <= limit <= 1000
            or cursor is not None
            and (not isinstance(cursor, str) or not cursor or len(cursor) > 8192)
        ):
            raise RuntimeInvalidRequestError("Invalid OpenCode pagination parameters")
        return (
            {"limit": str(limit), "order": order}
            if cursor is None
            else {"limit": str(limit), "cursor": cursor}
        )

    @staticmethod
    def _validate_response(response: httpx.Response, expected: str) -> None:
        # Error bodies are never read at all: bounded at zero, never copied into
        # diagnostics, and the surrounding stream context always closes them.
        if not 200 <= response.status_code < 300:
            raise OpenCodeHTTPError(response.status_code)
        media, *parameters = response.headers.get("content-type", "").split(";")
        media = media.strip().lower()
        if expected == "application/json":
            valid = (
                media == expected
                or media.startswith("application/")
                and media.endswith("+json")
            )
        else:
            valid = media == expected
        for parameter in parameters:
            key, _, value = parameter.partition("=")
            if key.strip().lower() == "charset" and value.strip().strip(
                '"'
            ).lower() not in {"utf-8", "utf8"}:
                valid = False
        if (
            not valid
            or response.headers.get("content-encoding", "identity").lower()
            != "identity"
        ):
            raise OpenCodeProtocolError()
