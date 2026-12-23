from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx

from connector.logging import logger
from connector.server.auth import ConnectorAuthenticationError
from connector.server.errors import ConnectorNetworkError
from connector.server.urls import api_v2_url

AccessTokenProvider = Callable[..., Any]
HttpClientFactory = Callable[[httpx.Timeout | float], httpx.AsyncClient]


async def download_attachment(
    server_url: str,
    session_id: str,
    file_id: str,
    access_token_provider: AccessTokenProvider,
    http_client_factory: HttpClientFactory,
) -> tuple[bytes, str, str]:
    """Pull a user-uploaded attachment by session_id and file_id."""
    if session_id.startswith("opencode-"):
        return await _bounded_opencode_attachment(
            server_url, session_id, file_id, access_token_provider, http_client_factory
        )
    access_token = await access_token_provider()
    timeout = httpx.Timeout(300.0, connect=30.0)
    async with http_client_factory(timeout) as client:
        try:
            response = await client.get(
                api_v2_url(
                    server_url,
                    f"/connector/sessions/{session_id}/attachments/{file_id}/content",
                ),
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except httpx.RequestError as exc:
            raise ConnectorNetworkError(
                f"attachment download failed file_id={file_id}: {exc}"
            ) from exc
        if getattr(response, "status_code", None) == 401:
            access_token = await access_token_provider(force=True)
            try:
                response = await client.get(
                    api_v2_url(
                        server_url,
                        f"/connector/sessions/{session_id}/attachments/{file_id}/content",
                    ),
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            except httpx.RequestError as exc:
                raise ConnectorNetworkError(
                    f"attachment download retry failed file_id={file_id}: {exc}"
                ) from exc
            if getattr(response, "status_code", None) == 401:
                raise ConnectorAuthenticationError(
                    "connector credential no longer valid"
                )
        response.raise_for_status()
        name = response.headers.get("X-File-Name") or file_id
        media_type = response.headers.get("Content-Type") or "application/octet-stream"
        logger.info(
            "downloaded user attachment file_id={} size={} mediaType={}",
            file_id,
            len(response.content),
            media_type,
        )
        return response.content, name, media_type


async def _bounded_opencode_attachment(
    server_url, session_id, file_id, access_token_provider, http_client_factory
):
    """Inline OpenCode prompts are bounded even if the HTTP response lies."""
    from connector.runtimes.opencode.attachments import MAX_BYTES

    url = api_v2_url(server_url, f"/connector/sessions/{session_id}/attachments/{file_id}/content")
    async with http_client_factory(httpx.Timeout(20.0)) as client:
        for retry in (False, True):
            token = await access_token_provider(force=True) if retry else await access_token_provider()
            async with client.stream(
                "GET", url, headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"},
                follow_redirects=False,
            ) as response:
                if response.status_code == 401:
                    continue
                if response.status_code != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise ConnectorNetworkError("OpenCode attachment download failed")
                data = bytearray()
                async for chunk in response.aiter_bytes(65536):
                    if len(data) + len(chunk) > MAX_BYTES:
                        raise ConnectorNetworkError("OpenCode attachment exceeds transfer limit")
                    data.extend(chunk)
                return bytes(data), file_id, response.headers.get("Content-Type", "")
    raise ConnectorAuthenticationError("connector credential no longer valid")


async def upload_prepared_download(
    server_url: str,
    prepared_path: str,
    params: dict[str, Any],
    access_token_provider: AccessTokenProvider,
    http_client_factory: HttpClientFactory,
) -> dict[str, Any]:
    transfer_id = params.get("transferId")
    token = params.get("token")
    upload_url = params.get("uploadUrl")
    if not isinstance(transfer_id, str) or not transfer_id:
        raise ValueError("transferId is required")
    if not isinstance(token, str) or not token:
        raise ValueError("token is required")
    if not isinstance(upload_url, str) or not upload_url:
        raise ValueError("uploadUrl is required")
    path = Path(prepared_path)
    if not path.is_file():
        raise FileNotFoundError(f"file not found: {path}")
    access_token = await access_token_provider()
    timeout = httpx.Timeout(300.0, connect=30.0)
    target = api_v2_url(server_url, upload_url)
    headers = {"Authorization": f"Bearer {access_token}"}
    params_query = {"token": token}
    async with http_client_factory(timeout) as client:
        try:
            response = await client.put(
                target,
                params=params_query,
                headers=headers,
                content=file_chunks(path),
            )
        except httpx.RequestError as exc:
            raise ConnectorNetworkError(
                f"prepared download upload failed transfer_id={transfer_id}: {exc}"
            ) from exc
        if getattr(response, "status_code", None) == 401:
            access_token = await access_token_provider(force=True)
            headers = {"Authorization": f"Bearer {access_token}"}
            try:
                response = await client.put(
                    target,
                    params=params_query,
                    headers=headers,
                    content=file_chunks(path),
                )
            except httpx.RequestError as exc:
                raise ConnectorNetworkError(
                    f"prepared download upload retry failed transfer_id={transfer_id}: {exc}"
                ) from exc
            if getattr(response, "status_code", None) == 401:
                raise ConnectorAuthenticationError(
                    "connector credential no longer valid"
                )
        response.raise_for_status()
    return {"transferId": transfer_id, "uploaded": True}


async def file_chunks(
    path: Path, chunk_size: int = 1024 * 1024
) -> AsyncIterator[bytes]:
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            yield chunk
