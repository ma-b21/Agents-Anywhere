"""Small, allowlisted session facts; no native configuration/secret passthrough."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from connector.runtime_protocol import SessionMeta, SessionSourceState
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityStore, VerifiedSource

MAX_SESSION_TEXT = 32768
MAX_TIMESTAMP_MS = 253402300799000


def _text(
    value: Any, *, limit: int = 512, empty: bool = False, multiline: bool = False
) -> str:
    valid = isinstance(value, str) and (empty or bool(value)) and len(value) <= limit
    if valid:
        try:
            value.encode("utf-8")
        except UnicodeError:
            valid = False
    if not valid or any(
        (ord(char) < 32 and not (multiline and char in "\r\n\t")) or ord(char) == 127
        for char in value
    ):
        raise OpenCodeProtocolError()
    return value


def _timestamp(value: Any) -> int | float:
    if (
        type(value) not in (int, float)
        or not 0 <= value <= MAX_TIMESTAMP_MS
        or not math.isfinite(value)
    ):
        raise OpenCodeProtocolError()
    return value


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def model_selection_id(provider_id: str, model_id: str, variant: str | None) -> str:
    """Opaque, collision-free tuple; catalogs/actions must use this same encoding."""
    values = [
        _text(provider_id),
        _text(model_id),
        None if variant is None else _text(variant),
    ]
    return "opencode-model:" + json.dumps(
        values, ensure_ascii=False, separators=(",", ":")
    )


@dataclass(frozen=True, slots=True)
class SessionStamp:
    created: int | float
    updated: int | float
    busy: int | float | None
    idle: int | float | None
    outcome: str | None

    @property
    def busy_outstanding(self) -> bool:
        return self.busy is not None and (self.idle is None or self.busy > self.idle)

    def to_mapping(self) -> dict[str, Any]:
        return {
            "created": self.created,
            "updated": self.updated,
            "busy": self.busy,
            "idle": self.idle,
            "outcome": self.outcome,
        }


@dataclass(frozen=True, slots=True)
class NativeSession:
    native_id: str
    stamp: SessionStamp
    title: str | None
    cwd: str
    parent_id: str | None
    archived_at: int | float | None
    agent: str | None
    model: tuple[str, str, str | None] | None

    @property
    def selections(self) -> dict[str, str | None]:
        return {
            "agent": self.agent,
            "model": model_selection_id(*self.model) if self.model else None,
        }

    @property
    def revision(self) -> str:
        # Includes every projected metadata/selection/state fact, not arbitrary
        # native metadata. Not an ordering token and not a publication ACK.
        return _digest(
            [
                self.native_id,
                self.stamp.to_mapping(),
                self.title,
                self.cwd,
                self.parent_id,
                self.archived_at,
                self.agent,
                self.model,
            ]
        )


def parse_native_session(
    value: Any, *, expected_id: str | None = None
) -> NativeSession:
    """Extract the used fields from an inner Session.Info, never an HTTP envelope.

    This is a bounded projection validator, not a replacement for the entire
    upstream schema. Unused cost/tokens/configuration/metadata are not copied.
    """
    if not isinstance(value, dict):
        raise OpenCodeProtocolError()
    native_id = _text(value.get("id"))
    if not native_id.startswith("ses") or (
        expected_id is not None and native_id != expected_id
    ):
        raise OpenCodeProtocolError()
    time = value.get("time")
    location = value.get("location")
    if not isinstance(time, dict) or not isinstance(location, dict):
        raise OpenCodeProtocolError()
    created = _timestamp(time.get("created"))
    updated = _timestamp(time.get("updated"))
    busy = _timestamp(time["busy"]) if "busy" in time else None
    idle = _timestamp(time["idle"]) if "idle" in time else None
    archived = _timestamp(time["archived"]) if "archived" in time else None
    outcome = value.get("outcome")
    if "outcome" in value and outcome not in ("succeeded", "failed", "interrupted"):
        raise OpenCodeProtocolError()
    parent = _text(value["parentID"]) if "parentID" in value else None
    if parent is not None and not parent.startswith("ses"):
        raise OpenCodeProtocolError()
    model = None
    if "model" in value:
        raw_model = value["model"]
        if not isinstance(raw_model, dict):
            raise OpenCodeProtocolError()
        model = (
            _text(raw_model.get("providerID")),
            _text(raw_model.get("id")),
            _text(raw_model["variant"]) if "variant" in raw_model else None,
        )
    return NativeSession(
        native_id=native_id,
        stamp=SessionStamp(created, updated, busy, idle, outcome),
        title=_text(value["title"], limit=MAX_SESSION_TEXT, empty=True, multiline=True)
        if "title" in value
        else None,
        cwd=_text(location.get("directory"), limit=MAX_SESSION_TEXT),
        parent_id=parent,
        archived_at=archived,
        agent=_text(value["agent"]) if "agent" in value else None,
        model=model,
    )


def project_session_meta(
    native: NativeSession,
    *,
    identity: SourceIdentityStore,
    source: VerifiedSource,
    runtime_id: str,
) -> SessionMeta:
    session_id = identity.session_id(source, native.native_id)
    # Range was checked before converting; no local clock or timezone involved.
    ordering_time = (
        datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=native.stamp.updated)
    ).isoformat(timespec="milliseconds")
    return SessionMeta(
        session_id=session_id,
        external_session_id=native.native_id,
        runtime="opencode",
        runtime_id=runtime_id,
        title=native.title,
        cwd=native.cwd,
        ordering_time=ordering_time,
        source_state=SessionSourceState(
            availability="archived" if native.archived_at is not None else "available",
            observation_origin="inventory",
        ),
        metadata={
            "sourceGeneration": source.generation,
            "nativeRevision": native.revision,
            "nativeStamp": native.stamp.to_mapping(),
            "nativeParentId": native.parent_id,
            "nativeArchivedAt": native.archived_at,
            "readOnly": not bool(
                (
                    identity.controls.binding(source.generation, native.native_id) or {}
                ).get("takeover")
            ),
        },
    )
