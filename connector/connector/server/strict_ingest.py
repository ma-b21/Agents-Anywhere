"""OpenCode opt-in synchronous ingest: no legacy queue and no coalescing."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from typing import Any

import httpx

from connector.runtime_protocol.ingest_receipt import (
    MAX_STRICT_INGEST_BYTES,
    IngestReceiptProtocolError,
    strict_ingest_request,
    validate_ingest_response,
)
from connector.server.auth import ConnectorAuthenticationError
from connector.server.errors import ConnectorNetworkError
from connector.server.ingest import (
    AccessTokenProvider,
    HttpClientFactory,
    HttpClientGetter,
)
from connector.server.urls import api_v2_url


class ConnectorStrictIngestClient:
    def __init__(
        self,
        server_url: str,
        access_token_provider: AccessTokenProvider,
        http_client_getter: HttpClientGetter,
        http_client_factory: HttpClientFactory,
    ) -> None:
        self._server_url = server_url
        self._token = access_token_provider
        self._client_getter = http_client_getter
        self._client_factory = http_client_factory
        self._lock = asyncio.Lock()
        self._close_task: asyncio.Task[None] | None = None
        self._request_task: asyncio.Task[tuple[int, Any]] | None = None
        self._closed = False

    async def ingest(self, notifications: list[dict[str, Any]]) -> dict[str, Any]:
        payload = strict_ingest_request(notifications)
        async with self._lock:
            if self._closed:
                raise IngestReceiptProtocolError("Strict ingest is closed")
            if self._close_task is not None:
                await asyncio.shield(self._close_task)
            if self._request_task is not None:
                # A cancelled previous caller owns no ACK, but its one bounded
                # in-flight request still owns/finishes response cleanup.
                with suppress(Exception):
                    await asyncio.shield(self._request_task)
            if self._closed:
                raise IngestReceiptProtocolError("Strict ingest is closed")
            token = await self._safe_token(False)
            if self._closed:
                raise IngestReceiptProtocolError("Strict ingest is closed")
            client = self._client_getter()
            owned = client is None
            if client is None:
                client = self._client_factory(60)
            failed = False
            cancelled = False
            try:
                for attempt in range(2):
                    if self._closed:
                        raise IngestReceiptProtocolError("Strict ingest is closed")
                    task = asyncio.create_task(self._post_once(client, token, payload))
                    self._request_task = task
                    task.add_done_callback(_observe_cleanup)
                    status, receipt = await asyncio.shield(task)
                    if self._closed:
                        raise IngestReceiptProtocolError("Strict ingest is closed")
                    if status != 401:
                        validate_ingest_response(receipt, payload["notifications"])
                        return receipt
                    if attempt:
                        raise ConnectorAuthenticationError(
                            "Connector credential is no longer valid"
                        )
                    token = await self._safe_token(True)
            except asyncio.CancelledError:
                cancelled = True
                raise
            except BaseException:
                failed = True
                raise
            finally:
                if owned:
                    task = self._begin_pool_close(client)
                    if cancelled:
                        # Cancellation returns promptly. The strongly owned
                        # task joins response cleanup before closing the pool.
                        pass
                    elif failed:
                        with suppress(Exception):
                            await asyncio.shield(task)
                    else:
                        await asyncio.shield(task)
        raise IngestReceiptProtocolError("Strict ingest has no acknowledgement")

    async def aclose(self) -> None:
        """Stop admission and join owned responses before the shared pool closes."""
        self._closed = True
        async with self._lock:
            for task in (self._request_task, self._close_task):
                if task is not None:
                    with suppress(Exception):
                        await asyncio.shield(task)

    async def _safe_token(self, force: bool) -> str:
        failure = None
        try:
            token = await self._token(force)
        except ConnectorAuthenticationError:
            failure = ConnectorAuthenticationError("Connector authentication failed")
        except Exception:  # noqa: BLE001
            failure = ConnectorNetworkError(
                "Backend strict ingest authentication is unavailable"
            )
        if failure is not None:
            raise failure
        if (
            not isinstance(token, str)
            or not token
            or any(ord(char) < 32 or ord(char) == 127 for char in token)
        ):
            raise ConnectorAuthenticationError(
                "Connector authentication returned an invalid token"
            )
        return token

    async def _post_once(
        self, client: httpx.AsyncClient, token: str, payload: dict[str, Any]
    ) -> tuple[int, Any]:
        failure = None
        receipt = None
        try:
            async with client.stream(
                "POST",
                api_v2_url(self._server_url, "/connector/ingest"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept-Encoding": "identity",
                },
                json=payload,
                timeout=60,
                follow_redirects=False,
            ) as response:
                status = response.status_code
                if status == 401:
                    pass
                elif status in {408, 429} or status >= 500:
                    failure = ConnectorNetworkError(
                        "Backend strict ingest is temporarily unavailable"
                    )
                elif status != 200:
                    failure = IngestReceiptProtocolError(
                        "Backend strict ingest rejected the request"
                    )
                else:
                    if (
                        response.headers.get("content-encoding", "identity")
                        .strip()
                        .lower()
                        != "identity"
                    ):
                        raise IngestReceiptProtocolError(
                            "Compressed strict ingest acknowledgements are not supported"
                        )
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > MAX_STRICT_INGEST_BYTES:
                            raise IngestReceiptProtocolError(
                                "Strict ingest acknowledgement exceeds its budget"
                            )
                        body.extend(chunk)
                    receipt = _decode_receipt(bytes(body))
        except IngestReceiptProtocolError:
            failure = IngestReceiptProtocolError("Invalid strict ingest HTTP response")
        except Exception:  # noqa: BLE001
            failure = ConnectorNetworkError("Backend strict ingest request failed")
        finally:
            self._request_task = None
        # Raise outside handlers: even response aclose may contain private data.
        if failure is not None:
            raise failure
        return status, receipt

    def _begin_pool_close(self, client: httpx.AsyncClient) -> asyncio.Task[None]:
        task = asyncio.create_task(self._finish_pool_close(client))
        self._close_task = task
        task.add_done_callback(_observe_cleanup)
        return task

    async def _finish_pool_close(self, client: httpx.AsyncClient) -> None:
        failed = False
        try:
            if self._request_task is not None:
                with suppress(Exception):
                    await asyncio.shield(self._request_task)
            try:
                await client.aclose()
            except Exception:  # noqa: BLE001
                failed = True
            if failed:
                raise ConnectorNetworkError("Backend strict ingest HTTP cleanup failed")
        finally:
            self._close_task = None


def _decode_receipt(raw: bytes) -> dict[str, Any]:
    invalid = False
    try:
        result = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (ValueError, UnicodeError, RecursionError):
        invalid = True
    if invalid:
        raise IngestReceiptProtocolError("Invalid strict ingest acknowledgement JSON")
    return result


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    raise ValueError


def _observe_cleanup(task: asyncio.Task[None]) -> None:
    if not task.cancelled():
        task.exception()
