"""Opt-in strict bulk-ingest receipts, without legacy queue/coalescing semantics.

The existing server returns an accepted count and indexed rejections. Only a
complete, consistent partition authorizes per-unit checkpoints. An accepted unit
means server handling/admission under the existing notification path, not a
guaranteed database commit, delivery to a frontend or native completeness.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

MAX_STRICT_INGEST_ITEMS = 100
MAX_STRICT_INGEST_BYTES = 512 * 1024
MAX_STRICT_INGEST_DEPTH = 128
STRICT_INGEST_METHODS = frozenset(
    {
        "session.meta.upsert",
        "session.source.updated",
        "session.state.updated",
        "session.turnEnded",
        "session.inventory.begin",
        "session.inventory.complete",
        "timeline.sync",
        "timeline.itemUpsert",
    }
)


class IngestReceiptProtocolError(ValueError):
    """Malformed or ambiguous acknowledgement; checkpoint no units."""


@dataclass(frozen=True, slots=True)
class IngestUnitReceipt:
    index: int
    method: str
    accepted: bool
    rejection_code: str | None = None


def _check_json(value: Any, depth: int = 0) -> None:
    if depth > MAX_STRICT_INGEST_DEPTH:
        raise IngestReceiptProtocolError(
            "Strict ingest JSON nesting exceeds its budget"
        )
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float) and math.isfinite(value):
        return
    if isinstance(value, list):
        for item in value:
            _check_json(item, depth + 1)
        return
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        for item in value.values():
            _check_json(item, depth + 1)
        return
    raise IngestReceiptProtocolError("Strict ingest requires finite JSON values")


def strict_ingest_request(notifications: Any) -> dict[str, Any]:
    if (
        not isinstance(notifications, list)
        or not 1 <= len(notifications) <= MAX_STRICT_INGEST_ITEMS
    ):
        raise IngestReceiptProtocolError("Invalid strict ingest batch size")
    for item in notifications:
        if (
            not isinstance(item, dict)
            or set(item) != {"method", "params"}
            or not isinstance(item["method"], str)
            or item["method"] not in STRICT_INGEST_METHODS
            or not isinstance(item["params"], dict)
            or item["params"].get("runtime") != "opencode"
            or not isinstance(item["params"].get("runtimeId"), str)
            or not 1 <= len(item["params"]["runtimeId"]) <= 128
        ):
            raise IngestReceiptProtocolError(
                "Invalid strict OpenCode ingest notification"
            )
    payload = {"notifications": notifications}
    _check_json(payload)
    invalid = False
    try:
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (ValueError, UnicodeError, TypeError, RecursionError):
        invalid = True
    if invalid:
        raise IngestReceiptProtocolError("Invalid strict ingest JSON")
    if len(encoded) > MAX_STRICT_INGEST_BYTES:
        raise IngestReceiptProtocolError("Strict ingest batch exceeds its byte budget")
    # Detach the request before the first network await; index identity is frozen.
    return json.loads(encoded)


def validate_ingest_response(
    payload: Any, notifications: list[dict[str, Any]]
) -> tuple[IngestUnitReceipt, ...]:
    _check_json(payload)
    invalid = False
    try:
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (ValueError, UnicodeError, TypeError, RecursionError):
        invalid = True
    if invalid or len(encoded) > MAX_STRICT_INGEST_BYTES:
        raise IngestReceiptProtocolError("Invalid strict ingest acknowledgement JSON")
    if not isinstance(payload, dict) or not {"accepted", "rejected"} <= payload.keys():
        raise IngestReceiptProtocolError("Invalid strict ingest acknowledgement")
    accepted, rejected = payload["accepted"], payload["rejected"]
    if (
        type(accepted) is not int
        or not 0 <= accepted <= len(notifications)
        or not isinstance(rejected, list)
        or len(rejected) != len(notifications) - accepted
    ):
        raise IngestReceiptProtocolError("Incomplete strict ingest acknowledgement")
    rejections = {}
    for item in rejected:
        if not isinstance(item, dict):
            raise IngestReceiptProtocolError("Invalid strict ingest rejection")
        index, method, code = item.get("index"), item.get("method"), item.get("code")
        if (
            type(index) is not int
            or not 0 <= index < len(notifications)
            or index in rejections
            or method != notifications[index]["method"]
            or not isinstance(code, str)
            or not 1 <= len(code) <= 128
            or not code.isascii()
            or any(not (char.isalnum() or char in "_.-") for char in code)
        ):
            raise IngestReceiptProtocolError("Unbound strict ingest rejection")
        rejections[index] = code
    # Validate every row before returning any accepted units. Server messages and
    # error details may echo private data and are deliberately not propagated.
    return tuple(
        IngestUnitReceipt(
            index, item["method"], index not in rejections, rejections.get(index)
        )
        for index, item in enumerate(notifications)
    )
