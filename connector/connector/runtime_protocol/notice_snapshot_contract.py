# Generated; do not edit. Run: python -m scripts.export_notice_snapshot_module
# Source: server/agent_server/core/notice_snapshot_contract.py
# Source SHA256 (LF): 58fe314a072f49e2ce7cc326f283685fc9f9171d0713b22ae56a0df1b9c80b76
"""Standalone noticeSnapshot v1 validation, also shipped in the Connector.

This is a complete pending set plus sticky identity facts, not an event cursor
or durable Server notice storage. Validate before coercion/default injection.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
MAX_SNAPSHOT_NOTICES = 512
MAX_SNAPSHOT_WATERMARKS = 512 + 4096
MAX_SAFE_REVISION = 2**53 - 1
SETTLED_STATUSES = frozenset({"resolved", "closed", "expired", "cancelled", "failed"})
_LEASE = re.compile(r"[a-f0-9]{64}\Z", re.ASCII)


class NoticeSnapshotError(ValueError):
    """Invalid, incomplete or out-of-budget authority envelope."""


def _text(value: Any) -> bool:
    return isinstance(value, str) and 1 <= len(value) <= 256


def _revision(value: Any) -> bool:
    return type(value) is int and 1 <= value <= MAX_SAFE_REVISION


def snapshot_json(value: Any) -> bytes:
    def check(item: Any, depth: int = 0) -> None:
        if depth > 128:
            raise NoticeSnapshotError("Notice snapshot exceeds JSON depth budget")
        if item is None or isinstance(item, (str, bool, int)):
            return
        if isinstance(item, float) and math.isfinite(item):
            return
        if isinstance(item, list):
            for child in item:
                check(child, depth + 1)
            return
        if isinstance(item, dict) and all(isinstance(key, str) for key in item):
            for child in item.values():
                check(child, depth + 1)
            return
        raise NoticeSnapshotError("Notice snapshot requires finite JSON")

    try:
        check(value)
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (UnicodeError, TypeError, ValueError, RecursionError):
        pass
    # Outside the handler: even __context__ must not retain raw remote JSON.
    raise NoticeSnapshotError("Invalid notice snapshot JSON")


def validate_notice_snapshot(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or value.keys()
        != {"version", "scope", "leaseId", "complete", "notices", "watermarks"}
        or type(value["version"]) is not int
        or value["version"] != 1
        or value["complete"] is not True
        or not isinstance(value["leaseId"], str)
        or not _LEASE.fullmatch(value["leaseId"])
    ):
        raise NoticeSnapshotError("Invalid notice snapshot envelope")
    scope = value["scope"]
    if (
        not isinstance(scope, dict)
        or scope.keys() != {"runtime", "runtimeId", "sessionId", "sourceNamespace"}
        or scope["runtime"] != "opencode"
        or not all(
            _text(scope[key]) for key in ("runtimeId", "sessionId", "sourceNamespace")
        )
    ):
        raise NoticeSnapshotError("Invalid notice snapshot scope")
    notices, watermarks = value["notices"], value["watermarks"]
    if (
        not isinstance(notices, list)
        or len(notices) > MAX_SNAPSHOT_NOTICES
        or not isinstance(watermarks, list)
        or len(watermarks) > MAX_SNAPSHOT_WATERMARKS
    ):
        raise NoticeSnapshotError("Notice snapshot exceeds identity budget")
    facts = {}
    for fact in watermarks:
        if (
            not isinstance(fact, dict)
            or fact.keys() != {"noticeId", "revision", "settled"}
            or not _text(fact["noticeId"])
            or not _revision(fact["revision"])
            or type(fact["settled"]) is not bool
            or fact["noticeId"] in facts
        ):
            raise NoticeSnapshotError("Invalid notice snapshot watermark")
        facts[fact["noticeId"]] = fact
    pending = set()
    for notice in notices:
        if (
            not isinstance(notice, dict)
            or not _text(notice.get("noticeId"))
            or notice["noticeId"] in pending
            or notice.get("sessionId") != scope["sessionId"]
            or not isinstance(notice.get("source"), dict)
            or notice["source"].get("runtime") != scope["runtime"]
            or notice["source"].get("runtimeId") != scope["runtimeId"]
            or not isinstance(notice.get("status"), str)
            or notice["status"]
            not in {"open", "responding", "response_accepted", "resolving"}
            or not _revision(notice.get("revision"))
        ):
            raise NoticeSnapshotError("Invalid notice snapshot pending notice")
        fact = facts.get(notice["noticeId"])
        if fact is None or fact["settled"] or fact["revision"] != notice["revision"]:
            raise NoticeSnapshotError("Pending notice does not match its watermark")
        if len(snapshot_json(notice)) > 128 * 1024:
            raise NoticeSnapshotError("Notice snapshot item exceeds byte budget")
        pending.add(notice["noticeId"])
    if pending != {key for key, fact in facts.items() if not fact["settled"]}:
        raise NoticeSnapshotError("Notice snapshot pending set is incomplete")
    if len(snapshot_json(value)) > MAX_SNAPSHOT_BYTES:
        raise NoticeSnapshotError("Notice snapshot exceeds byte budget")
    return value
