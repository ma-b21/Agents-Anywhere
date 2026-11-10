"""Fail-closed v2.2.5 ephemeral classification, never a live content reducer."""

from __future__ import annotations

import math
import sys
from typing import Any

from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtimes.opencode.client import OpenCodeClient

EPHEMERAL_TYPES = frozenset(
    {
        "session.text.delta",
        "session.reasoning.delta",
        "session.tool.input.delta",
        "session.tool.progress",
    }
)
_REQUIRED = {"id", "created", "type", "data"}
_OPTIONAL = {"location", "metadata"}
_BASE = {"sessionID", "assistantMessageID"}


def ephemeral_session(event: Any) -> str | None:
    """Return a verified hint only for the four source-evidenced native shapes.

    Input must have passed bounded encoding and strict JSON decoding first, so
    nested values are finite JSON, Unicode-valid and detached from the caller.
    Additional fields deliberately fall back to conservative invalidation.
    Omitting durable alone proves nothing; any present durable key (including
    None or an empty map) prevents this narrow exemption.
    """
    if (
        not isinstance(event, dict)
        or event.get("type") not in EPHEMERAL_TYPES
        or not _REQUIRED <= event.keys() <= _REQUIRED | _OPTIONAL
        or not isinstance(event["id"], str)
        or not event["id"].startswith("evt_")
        or type(event["created"]) not in (int, float)
        or not -sys.float_info.max <= event["created"] <= sys.float_info.max
        or not math.isfinite(event["created"])
        or "metadata" in event
        and not isinstance(event["metadata"], dict)
    ):
        return None
    if "location" in event:
        location = event["location"]
        if (
            not isinstance(location, dict)
            or not {"directory"} <= location.keys() <= {"directory", "workspaceID"}
            or not isinstance(location["directory"], str)
            or "workspaceID" in location
            and (
                not isinstance(location["workspaceID"], str)
                or not location["workspaceID"].startswith("wrk")
            )
        ):
            return None
    data = event["data"]
    if not isinstance(data, dict):
        return None
    kind = event["type"]
    text = kind in {"session.text.delta", "session.reasoning.delta"}
    fields = (
        {"ordinal", "delta"}
        if text
        else {"id", "metadata" if kind == "session.tool.progress" else "delta"}
    )
    if (
        data.keys() != _BASE | fields
        or not isinstance(data["assistantMessageID"], str)
        or not data["assistantMessageID"].startswith("msg_")
    ):
        return None
    if text:
        if (
            type(data["ordinal"]) is not int
            or not 0 <= data["ordinal"] <= sys.float_info.max
        ):
            return None
    elif not isinstance(data["id"], str):
        return None
    if kind == "session.tool.progress":
        if not isinstance(data["metadata"], dict):
            return None
    elif not isinstance(data["delta"], str):
        return None
    try:
        OpenCodeClient._session_path(data["sessionID"])
    except RuntimeInvalidRequestError:
        return None
    return data["sessionID"]
