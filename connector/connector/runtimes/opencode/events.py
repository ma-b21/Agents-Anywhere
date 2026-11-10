"""Bounded live-only SSE parsing; no event replay or invented native fields."""

from __future__ import annotations

import json
import math
from collections.abc import AsyncIterator
from typing import Any

from .errors import OpenCodeProtocolError, OpenCodeStreamEnded

MAX_EVENT_BYTES = 2 * 1024 * 1024
MAX_JSON_DEPTH = 128


def decode_json(data: bytes) -> dict[str, Any] | list[Any]:
    """Strict UTF-8 JSON with finite numbers and no ambiguous duplicate keys."""
    invalid = False
    depth = 0
    quoted = False
    escaped = False
    for byte in data:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise OpenCodeProtocolError()
        elif byte in (93, 125):
            depth -= 1

    def finite_float(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("nonfinite JSON")
        return number

    def constant(_value: str) -> None:
        raise ValueError("nonfinite JSON")

    def pairs(values: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in values:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(
            data.decode("utf-8"),
            parse_float=finite_float,
            parse_constant=constant,
            object_pairs_hook=pairs,
        )
        # Reject escaped lone surrogates too, not only invalid wire UTF-8.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        invalid = True
    if invalid or not isinstance(value, (dict, list)):
        # Raise outside the handler: original JSON errors retain prompt content
        # in .doc and must not survive as this exception's __context__.
        raise OpenCodeProtocolError()
    return value


class _Frame:
    def __init__(self) -> None:
        self.data: list[bytes] = []
        self.first_line = True

    def line(self, line: bytes) -> dict[str, Any] | None:
        if self.first_line:
            line = line.removeprefix(b"\xef\xbb\xbf")
            self.first_line = False
        invalid = False
        try:
            line.decode("utf-8")
        except UnicodeError:
            invalid = True
        if invalid:
            raise OpenCodeProtocolError()
        if not line:
            if not self.data:
                return None
            payload = decode_json(b"\n".join(self.data))
            self.data.clear()
            if (
                not isinstance(payload, dict)
                or not isinstance(payload.get("type"), str)
                or not payload["type"]
                or "data" not in payload
            ):
                raise OpenCodeProtocolError()
            return payload
        if line.startswith(b":"):
            return None
        field, separator, value = line.partition(b":")
        if separator and value.startswith(b" "):
            value = value[1:]
        if field == b"data":
            self.data.append(value)
        # event/id/retry/unknown fields do not change the native envelope. In
        # particular, an SSE id never establishes Last-Event-ID replay support.
        return None


async def parse_events(
    chunks: AsyncIterator[bytes], *, max_event_bytes: int = MAX_EVENT_BYTES
) -> AsyncIterator[dict[str, Any]]:
    if type(max_event_bytes) is not int or max_event_bytes < 1:
        raise ValueError("Invalid SSE frame budget")
    frame = _Frame()
    line = bytearray()
    frame_bytes = 0
    pending_cr = False
    async for chunk in chunks:
        if not isinstance(chunk, bytes):
            raise OpenCodeProtocolError()
        for byte in chunk:
            if pending_cr:
                pending_cr = False
                if byte == 10:
                    frame_bytes += 1
                    if frame_bytes > max_event_bytes:
                        raise OpenCodeProtocolError()
                    value = frame.line(bytes(line))
                    blank = not line
                    line.clear()
                    if blank:
                        frame_bytes = 0
                    if value is not None:
                        yield value
                    continue
                value = frame.line(bytes(line))
                blank = not line
                line.clear()
                if blank:
                    frame_bytes = 0
                if value is not None:
                    yield value
            frame_bytes += 1
            if frame_bytes > max_event_bytes:
                raise OpenCodeProtocolError()
            if byte == 13:
                pending_cr = True
            elif byte == 10:
                value = frame.line(bytes(line))
                blank = not line
                line.clear()
                if blank:
                    frame_bytes = 0
                if value is not None:
                    yield value
            else:
                line.append(byte)
    if pending_cr:
        value = frame.line(bytes(line))
        line.clear()
        if value is not None:
            yield value
    elif line:
        # Check an incomplete UTF-8 tail even though no partial event is emitted.
        invalid = False
        try:
            line.decode("utf-8")
        except UnicodeError:
            invalid = True
        if invalid:
            raise OpenCodeProtocolError()
    raise OpenCodeStreamEnded()
