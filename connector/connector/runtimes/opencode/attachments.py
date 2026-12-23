"""Bounded AA uploads -> OpenCode inline files. Never follow a supplied URL."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
from typing import Any

from connector.runtime_protocol import RuntimeAttachment, RuntimeAttachmentContent
from connector.runtime_protocol.errors import (
    RuntimeInvalidRequestError,
    RuntimeUnavailableError,
)
from connector.runtimes.opencode.control_store import digest

MAX_BYTES = 1024 * 1024
MAX_FILES = 10
MIME_TYPES = ("text/plain", "image/png", "image/jpeg")
_FILE_ID = re.compile(r"file_[a-zA-Z0-9_-]{1,40}")
_SHA = re.compile(r"[a-f0-9]{64}")


def capability_metadata():
    return {
        "allowedMimeTypes": list(MIME_TYPES),
        "maxTotalBytes": MAX_BYTES,
        "maxFiles": MAX_FILES,
    }


def _mime(value):
    return value.split(";", 1)[0].strip().lower() if isinstance(value, str) else ""


def _valid_name(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= 512
        and value.strip() not in ("", ".", "..")
        and not re.search(r"[/\\:\x00-\x1f\x7f-\x9f\ud800-\udfff\u2028\u2029]", value)
    )


def manifest(attachments) -> list[dict[str, Any]]:
    """Fingerprint the ordered contents, independent of ephemeral upload IDs."""
    if not isinstance(attachments, (list, tuple)) or len(attachments) > MAX_FILES:
        raise RuntimeInvalidRequestError("OpenCode accepts up to 10 attachments")
    result = []
    used = set()
    total = 0
    for ref in attachments:
        if (
            not isinstance(ref, RuntimeAttachment)
            or not isinstance(ref.file_id, str)
            or not _FILE_ID.fullmatch(ref.file_id)
            or ref.file_id in used
            or not _valid_name(ref.name)
            or _mime(ref.media_type) not in MIME_TYPES
            or type(ref.size) is not int
            or ref.size < 1
            or not isinstance(ref.sha256, str)
            or not _SHA.fullmatch(ref.sha256)
        ):
            raise RuntimeInvalidRequestError("Invalid OpenCode attachment metadata")
        used.add(ref.file_id)
        total += ref.size
        if total > MAX_BYTES:
            raise RuntimeInvalidRequestError(
                "OpenCode attachments exceed 1 MiB in total"
            )
        result.append(
            {
                "name": ref.name,
                "mediaType": _mime(ref.media_type),
                "size": ref.size,
                "sha256": ref.sha256,
            }
        )
    return result


def _valid_content(data, mime):
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(
            b"IEND\xaeB\x60\x82"
        )
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
    try:
        return mime == "text/plain" and b"\0" not in data and bool(data.decode("utf-8"))
    except UnicodeDecodeError:
        return False


async def inline_files(download, check, aa, attachments, descriptors):
    if not attachments:
        return []
    if download is None or not re.fullmatch(r"[a-zA-Z0-9_-]{1,512}", aa):
        raise RuntimeInvalidRequestError("OpenCode attachment download unavailable")
    files = []
    deadline = asyncio.get_running_loop().time() + 20
    for ref, item in zip(attachments, descriptors, strict=True):
        check()
        try:
            async with asyncio.timeout_at(deadline):
                received = await download(aa, ref.file_id)
        except Exception:  # noqa: BLE001 -- Never expose an authenticated download error or URL.
            raise RuntimeUnavailableError(
                "OpenCode attachment download failed"
            ) from None
        check()
        mime = item["mediaType"]
        if (
            not isinstance(received, RuntimeAttachmentContent)
            or received.file_id != ref.file_id
            or _mime(received.media_type) != mime
            or not isinstance(received.content, bytes)
            or len(received.content) != ref.size
            or hashlib.sha256(received.content).hexdigest() != ref.sha256
            or not _valid_content(received.content, mime)
        ):
            raise RuntimeInvalidRequestError(
                "Invalid OpenCode attachment content or MIME type"
            )
        data = base64.b64encode(received.content).decode("ascii")
        # The transfer response may use an ASCII-only X-File-Name. The
        # authenticated RPC carries the original Unicode filename.
        files.append(
            {
                "name": ref.name,
                "source": {"type": "inline"},
                "uri": f"data:{mime};base64,{data}",
            }
        )
    return files


def native_manifest(files):
    """Verify the native inline payload before associating any AA file ID."""
    if not isinstance(files, list) or len(files) > MAX_FILES:
        return None
    result = []
    total = 0
    for file in files:
        if (
            not isinstance(file, dict)
            or file.get("source") != {"type": "inline"}
            or file.get("mime") not in MIME_TYPES
            or not _valid_name(file.get("name"))
            or not isinstance(file.get("data"), str)
            or not 0 < len(file["data"]) <= 4 * ((MAX_BYTES + 2) // 3)
        ):
            return None
        try:
            data = base64.b64decode(file["data"], validate=True)
        except ValueError:
            return None
        total += len(data)
        if total > MAX_BYTES:
            return None
        result.append(
            {
                "name": file["name"],
                "mediaType": file["mime"],
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return result


def linked_files(store, generation, native, msg, files):
    link = store.operation(generation, native, "files-" + msg)
    if not link or link["kind"] != "options" or not link.get("clientId"):
        return None
    ids = link["clientId"].split(",")
    descriptors = native_manifest(files)
    if (
        not descriptors
        or len(ids) != len(descriptors)
        or not all(_FILE_ID.fullmatch(key) for key in ids)
        or link["fingerprint"] != digest(descriptors)
    ):
        return None
    return [dict(item, fileId=key) for item, key in zip(descriptors, ids, strict=True)]
