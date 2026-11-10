"""Dedicated strict HTTP notice delivery; never uses the fallback ingest queue."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import httpx

from connector.runtime_protocol.notice_delivery import (
    NoticeDeliveryProtocolError,
    delivery_request,
    validate_delivery_response,
)
from connector.server.auth import ConnectorAuthenticationError
from connector.server.errors import ConnectorNetworkError
from connector.server.ingest import (
    AccessTokenProvider,
    HttpClientFactory,
    HttpClientGetter,
)
from connector.server.urls import api_v2_url


class ConnectorNoticeDeliveryClient:
    def __init__(
        self,
        server_url: str,
        access_token_provider: AccessTokenProvider,
        http_client_getter: HttpClientGetter,
        http_client_factory: HttpClientFactory,
    ) -> None:
        self._server_url = server_url
        self._access_token_provider = access_token_provider
        self._http_client_getter = http_client_getter
        self._http_client_factory = http_client_factory
        self._post_lock = asyncio.Lock()

    async def deliver(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        items = copy.deepcopy(items)
        payload = delivery_request(items)
        async with self._post_lock:
            token = await self._access_token_provider(False)
            client = self._http_client_getter()
            owned = client is None
            if client is None:
                client = self._http_client_factory(60)
            try:
                for attempt in range(2):
                    try:
                        response = await client.post(
                            api_v2_url(self._server_url, "/connector/notice-delivery"),
                            headers={"Authorization": f"Bearer {token}"},
                            json=payload,
                            timeout=60,
                        )
                    except httpx.RequestError as exc:
                        raise ConnectorNetworkError(
                            "backend notice delivery request failed"
                        ) from exc
                    if response.status_code != 401:
                        break
                    if attempt:
                        raise ConnectorAuthenticationError(
                            "connector credential no longer valid"
                        )
                    token = await self._access_token_provider(True)
                if response.status_code in {408, 429} or response.status_code >= 500:
                    raise ConnectorNetworkError(
                        f"backend notice delivery temporarily unavailable: HTTP {response.status_code}"
                    )
                response.raise_for_status()
                try:
                    receipt = response.json()
                except ValueError as exc:
                    raise NoticeDeliveryProtocolError(
                        "Invalid notice delivery acknowledgement JSON"
                    ) from exc
                return validate_delivery_response(receipt, items)
            finally:
                if owned:
                    await client.aclose()
