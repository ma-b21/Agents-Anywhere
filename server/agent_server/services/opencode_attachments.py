"""Validation used for both the initial inline files and later scoped uploads."""

from __future__ import annotations

import re

MAX_TOTAL_BYTES = 1024 * 1024


def validate_file(
    name: str, media_type: str, size: int, data: bytes | None = None
) -> str:
    mime = (
        media_type.split(";", 1)[0].strip().lower()
        if isinstance(media_type, str)
        else ""
    )
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= 512
        or name.strip() in {"", ".", ".."}
        or re.search(r"[/\\:\x00-\x1f\x7f-\x9f\ud800-\udfff\u2028\u2029]", name)
        or type(size) is not int
        or size < 1
        or mime not in {"text/plain", "image/png", "image/jpeg"}
    ):
        raise ValueError(
            "Invalid OpenCode attachment. Use a PNG, JPEG or UTF-8 text file."
        )
    if size > MAX_TOTAL_BYTES:
        raise ValueError("OpenCode attachments exceed 1 MiB in total")
    if data is None:
        return mime
    if mime == "text/plain":
        try:
            if b"\0" in data or not data.decode("utf-8"):
                raise ValueError("OpenCode text files must be UTF-8")
        except UnicodeError:
            raise ValueError("OpenCode text files must be UTF-8") from None
    elif mime == "image/png" and not (
        data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(b"IEND\xaeB\x60\x82")
    ):
        raise ValueError("Invalid OpenCode PNG attachment")
    elif mime == "image/jpeg" and not (
        data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
    ):
        raise ValueError("Invalid OpenCode JPEG attachment")
    return mime
