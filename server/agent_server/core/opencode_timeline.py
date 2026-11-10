"""OpenCode-only projection decisions; never change the legacy Runtime policy."""

from __future__ import annotations

import json

from agent_server.core.models import TimelineItem, TimelineItemIn
from agent_server.core.protocol import PROTOCOL_MAX_REVISION

# The shared PostgreSQL order_seq column is INTEGER, not BIGINT. SQLite alone
# would incorrectly let a JS-safe value through to a later PG overflow.
OPENCODE_MAX_ORDER_SEQ = 2_147_483_647


class OpenCodeTimelineError(ValueError):
    def __init__(self, reason: str) -> None:
        messages = {
            "binding": "OpenCode timeline does not match the immutable session binding",
            "scope": "OpenCode timeline item has an invalid native scope",
            "revision": "OpenCode timeline revision is invalid",
            "stale": "OpenCode timeline revision is stale; reconcile native facts",
            "conflict": "OpenCode timeline revision conflicts; reconcile native facts",
            "duplicate": "OpenCode timeline items must have unique IDs and ordering slots",
            "snapshot": "OpenCode complete snapshots require a protected rebase contract",
            "budget": "OpenCode timeline batch exceeds its bounded projection budget",
        }
        super().__init__(messages[reason])


def validate_batch(items: list[TimelineItemIn]) -> None:
    if len(items) > 100:
        raise OpenCodeTimelineError("budget")
    size = 0
    failed = False
    try:
        for chunk in json.JSONEncoder(
            ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).iterencode([item.model_dump(mode="python") for item in items]):
            if len(chunk) > 500 * 1024:
                raise OpenCodeTimelineError("budget")
            size += len(chunk.encode("utf-8"))
            # Leave headroom for the notification's scope/envelope (strict cap
            # is 512 KiB). Connector strict transport caps its full request;
            # this is only Server's per-notification canonical projection cap.
            if size > 500 * 1024:
                raise OpenCodeTimelineError("budget")
    except OpenCodeTimelineError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        failed = True
    if failed:
        raise OpenCodeTimelineError("budget")


def same_projection(existing: TimelineItem, incoming: TimelineItemIn) -> bool:
    """Compare canonical Runtime-owned fields, not Server sequence/clock fields.

    Missing created/updated times ask Server to fill them; they are not changes
    to a timestamp already filled by Server. No metadata is inferred from a hash.
    """
    return (
        all(
            getattr(existing, key) == getattr(incoming, key)
            for key in (
                "type",
                "status",
                "role",
                "source",
                "orderSeq",
                "contentHash",
                "completedAt",
            )
        )
        and json.dumps(
            existing.content,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
            separators=(",", ":"),
        )
        == json.dumps(
            incoming.content,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
            separators=(",", ":"),
        )
        and all(
            getattr(incoming, key) is None
            or getattr(existing, key) == getattr(incoming, key)
            for key in ("createdAt", "updatedAt")
        )
    )


def projection_changed(existing: TimelineItem | None, incoming: TimelineItemIn) -> bool:
    if (
        type(incoming.revision) is not int
        or not 1 <= incoming.revision <= PROTOCOL_MAX_REVISION
        or type(incoming.orderSeq) is not int
        or not 0 <= incoming.orderSeq <= OPENCODE_MAX_ORDER_SEQ
    ):
        raise OpenCodeTimelineError("revision")
    if existing is None:
        return True
    if existing.source.runtime != "opencode":
        raise OpenCodeTimelineError("scope")
    if incoming.revision < existing.revision:
        raise OpenCodeTimelineError("stale")
    same = same_projection(existing, incoming)
    if incoming.revision == existing.revision and not same:
        raise OpenCodeTimelineError("conflict")
    return not same
