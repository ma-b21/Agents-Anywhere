"""Strict, independent OpenCode notice delivery v1 wire helpers.

This is deliberately not the legacy ``notice.upsert``/bulk ingest contract.
An acknowledgement means ordered server publication, not durable server storage
or delivery to a frontend. RuntimeLive recovery still requires native reconcile.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

DELIVERY_VERSION = 1
MAX_DELIVERY_ITEMS = 64
MAX_DELIVERY_BYTES = 512 * 1024
MAX_NOTICE_BYTES = 128 * 1024
MAX_SAFE_INTEGER = 2**53 - 1
SETTLED_NOTICE_STATUSES = frozenset(
    {"resolved", "closed", "expired", "cancelled", "failed"}
)
_DELIVERY_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}\Z", re.ASCII)
_DIGEST = re.compile(r"[a-f0-9]{64}\Z", re.ASCII)


class NoticeDeliveryProtocolError(ValueError):
    """Invalid request or ambiguous/malformed acknowledgement; retain intent."""


def canonical_json(value: Any) -> bytes:
    """Canonical UTF-8 representation shared with the dedicated server route."""

    def check(item: Any) -> None:
        if item is None or isinstance(item, (str, bool, int)):
            return
        if isinstance(item, float) and math.isfinite(item):
            return
        if isinstance(item, list):
            for child in item:
                check(child)
            return
        if isinstance(item, dict) and all(isinstance(key, str) for key in item):
            for child in item.values():
                check(child)
            return
        raise NoticeDeliveryProtocolError(
            "Notice delivery requires finite JSON values and string object keys"
        )

    try:
        check(value)
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (UnicodeError, TypeError, ValueError, RecursionError) as exc:
        raise NoticeDeliveryProtocolError(
            "Notice delivery is not canonical JSON"
        ) from exc


def request_digest(item: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(item)).hexdigest()


def validate_delivery_item(item: Any) -> dict[str, Any]:
    required = {
        "deliveryId",
        "operation",
        "runtime",
        "runtimeId",
        "sessionId",
        "sourceNamespace",
    }
    if (
        not isinstance(item, dict)
        or not required <= item.keys()
        or item.keys() - required - {"leaseId", "notice"}
    ):
        raise NoticeDeliveryProtocolError("Invalid notice delivery item fields")
    if not isinstance(item["deliveryId"], str) or not _DELIVERY_ID.fullmatch(
        item["deliveryId"]
    ):
        raise NoticeDeliveryProtocolError("Invalid notice delivery ID")
    for key in ("runtimeId", "sessionId", "sourceNamespace"):
        if not isinstance(item[key], str) or not 1 <= len(item[key]) <= 256:
            raise NoticeDeliveryProtocolError(f"Invalid notice delivery {key}")
    if (
        item["runtime"] != "opencode"
        or not isinstance(item["operation"], str)
        or item["operation"] not in {"admit", "reset", "upsert"}
    ):
        raise NoticeDeliveryProtocolError(
            "Unsupported notice delivery runtime or operation"
        )
    operation = item["operation"]
    if operation == "admit":
        if "leaseId" in item or "notice" in item:
            raise NoticeDeliveryProtocolError(
                "Admission cannot contain a lease or notice"
            )
    else:
        if not isinstance(item.get("leaseId"), str) or not _DIGEST.fullmatch(
            item["leaseId"]
        ):
            raise NoticeDeliveryProtocolError("Invalid notice delivery lease")
        if operation == "reset" and "notice" in item:
            raise NoticeDeliveryProtocolError("Lease reset cannot contain a notice")
    if operation == "upsert":
        validate_notice(item.get("notice"), item["sessionId"])
    canonical_json(item)
    return item


def validate_notice(notice: Any, session_id: str) -> dict[str, Any]:
    if (
        not isinstance(notice, dict)
        or not isinstance(notice.get("noticeId"), str)
        or not 1 <= len(notice["noticeId"]) <= 256
    ):
        raise NoticeDeliveryProtocolError("Invalid notice identity")
    if (
        notice.get("sessionId") != session_id
        or not isinstance(notice.get("source"), dict)
        or notice["source"].get("runtime") != "opencode"
    ):
        raise NoticeDeliveryProtocolError("Notice does not match delivery scope")
    revision = notice.get("revision")
    if type(revision) is not int or not 1 <= revision <= MAX_SAFE_INTEGER:
        raise NoticeDeliveryProtocolError(
            "Notice revision must be a positive safe integer"
        )
    if not isinstance(notice.get("status"), str):
        raise NoticeDeliveryProtocolError("Invalid notice status")
    if notice["status"] in SETTLED_NOTICE_STATUSES and (
        notice.get("actions") != []
        or notice.get("responseRequired") is not False
        or notice.get("blocking") is not None
    ):
        raise NoticeDeliveryProtocolError(
            "Settled notices must not expose actionable controls"
        )
    if len(canonical_json(notice)) > MAX_NOTICE_BYTES:
        raise NoticeDeliveryProtocolError("Notice exceeds the delivery size limit")
    return notice


def delivery_request(items: list[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_DELIVERY_ITEMS:
        raise NoticeDeliveryProtocolError("Notice delivery requires 1..64 items")
    for item in items:
        validate_delivery_item(item)
    if len({item["deliveryId"] for item in items}) != len(items):
        raise NoticeDeliveryProtocolError("Duplicate notice delivery IDs")
    payload = {"deliveryVersion": DELIVERY_VERSION, "items": items}
    if len(canonical_json(payload)) > MAX_DELIVERY_BYTES:
        raise NoticeDeliveryProtocolError(
            "Notice delivery exceeds the batch size limit"
        )
    return payload


def validate_delivery_response(
    payload: Any, items: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Validate the *entire* receipt before a caller may checkpoint any item."""
    if (
        not isinstance(payload, dict)
        or payload.keys() != {"deliveryVersion", "results"}
        or type(payload["deliveryVersion"]) is not int
        or payload["deliveryVersion"] != DELIVERY_VERSION
    ):
        raise NoticeDeliveryProtocolError(
            "Invalid notice delivery acknowledgement version or fields"
        )
    results = payload["results"]
    if not isinstance(results, list) or len(results) != len(items):
        raise NoticeDeliveryProtocolError("Incomplete notice delivery acknowledgement")
    required = {"index", "deliveryId", "requestDigest", "outcome"}
    for index, (result, item) in enumerate(zip(results, items, strict=True)):
        if (
            not isinstance(result, dict)
            or not required <= result.keys()
            or result.keys() - required - {"leaseId", "code"}
        ):
            raise NoticeDeliveryProtocolError("Invalid notice delivery result fields")
        if (
            type(result["index"]) is not int
            or result["index"] != index
            or result["deliveryId"] != item["deliveryId"]
            or result["requestDigest"] != request_digest(item)
        ):
            raise NoticeDeliveryProtocolError(
                "Notice delivery acknowledgement does not match request"
            )
        outcome = result["outcome"]
        if not isinstance(outcome, str) or outcome not in {
            "admitted",
            "published",
            "duplicate",
            "superseded",
            "rejected",
        }:
            raise NoticeDeliveryProtocolError("Invalid notice delivery outcome")
        if outcome == "admitted":
            if (
                item["operation"] not in {"admit", "reset"}
                or not isinstance(result.get("leaseId"), str)
                or not _DIGEST.fullmatch(result["leaseId"])
            ):
                raise NoticeDeliveryProtocolError(
                    "Invalid notice delivery admission receipt"
                )
        elif outcome != "rejected" and item["operation"] != "upsert":
            raise NoticeDeliveryProtocolError(
                "Unexpected notice delivery operation receipt"
            )
        elif outcome != "rejected" and result.get("leaseId") != item["leaseId"]:
            raise NoticeDeliveryProtocolError(
                "Notice delivery acknowledgement belongs to another lease"
            )
        if "leaseId" in result and (
            not isinstance(result["leaseId"], str)
            or not _DIGEST.fullmatch(result["leaseId"])
        ):
            raise NoticeDeliveryProtocolError("Invalid notice delivery receipt lease")
        if "code" in result and (
            not isinstance(result["code"], str) or not 1 <= len(result["code"]) <= 128
        ):
            raise NoticeDeliveryProtocolError("Invalid notice delivery rejection code")
        if outcome == "rejected" and "code" not in result:
            raise NoticeDeliveryProtocolError("Missing notice delivery rejection code")
    return results
