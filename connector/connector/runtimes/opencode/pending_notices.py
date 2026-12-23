"""Project bounded, session-scoped pending notices without sending replies."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from collections.abc import Callable
from dataclasses import dataclass, field

from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityStore, VerifiedSource
from connector.runtimes.opencode.interactions import public_request
from connector.runtimes.opencode.session_sync import OpenCodeCalibrationChanged
from connector.runtimes.opencode.sessions import _text
from connector.runtimes.opencode.window import LiveEventWindow, WindowTicket

MAX_PENDING_NOTICES = 512
MAX_PENDING_BYTES = 512 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_NATIVE_TEXT_BYTES = 32768
MAX_PENDING_COMPONENTS = 8192


def _native_string(value):
    """Unused native strings may be empty/multiline; never copy them to wire."""
    valid = isinstance(value, str) and len(value) <= MAX_NATIVE_TEXT_BYTES
    if valid:
        try:
            valid = len(value.encode("utf-8")) <= MAX_NATIVE_TEXT_BYTES
        except UnicodeError:
            valid = False
    if not valid:
        raise OpenCodeProtocolError()
    return value


def pending_notice_id(session_id: str, kind: str, native_id: str) -> str:
    """Shared future interaction identity; never deduplicate by title/body."""
    _text(session_id)
    _text(native_id)
    if not isinstance(kind, str) or kind not in {"permission", "form"}:
        raise OpenCodeProtocolError()
    key = json.dumps(
        [session_id, kind, native_id], ensure_ascii=False, separators=(",", ":")
    )
    return "opencode-notice-" + hashlib.sha256(key.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class PendingReadResult:
    session_id: str
    permission_count: int
    form_count: int
    payload: bytes = field(repr=False)

    def notices(self) -> list[dict]:
        """Fresh public values, not native definitions or a delivery receipt."""
        return json.loads(self.payload)


class PendingNoticeReader:
    """Expose typed controls only on supported, locally owned requests.

    The caller supplies the original read ticket, bounded task admission and
    later outbox fences. This helper performs two GETs and does not publish,
    persist, clear dirty, create tasks or certify noticeSnapshot readiness.
    """

    def __init__(
        self,
        *,
        client: OpenCodeClient,
        identity: SourceIdentityStore,
        source: VerifiedSource,
        window: LiveEventWindow,
        runtime_id: str,
        interactions_enabled=False,
    ):
        self._interactions_enabled = interactions_enabled
        self._client = client
        self._identity = identity
        self._source = source
        self._window = window
        self._runtime_id = _text(runtime_id, limit=128)
        self._check_client()
        self._original_client = client
        self._original_endpoint = client.endpoint
        self._original_limits = client.limits

    def _check_client(self):
        if not isinstance(self._client, OpenCodeClient):
            raise TypeError("OpenCode pending reads require the bounded native client")
        if (
            not isinstance(self._client.limits, OpenCodeClientLimits)
            or self._client.limits.max_json_bytes > MAX_RESPONSE_BYTES
        ):
            raise ValueError("OpenCode pending client exceeds the bounded read budget")

    def _check(self, native_session_id, ticket):
        self._identity.assert_current(self._source)
        self._check_client()
        self._identity.assert_endpoint(self._source, self._client.endpoint.url)
        if (
            self._client is not self._original_client
            or self._client.endpoint is not self._original_endpoint
            or self._client.limits is not self._original_limits
            or self._client._closed
        ):
            raise OpenCodeCalibrationChanged()
        if (
            not isinstance(ticket, WindowTicket)
            or ticket.session_id != native_session_id
            or not self._window.is_current(ticket)
        ):
            raise OpenCodeCalibrationChanged()

    def _project(
        self, value, *, native_session_id, session_id, kind, budget, remaining
    ):
        if (
            not isinstance(value, dict)
            or value.keys() != {"data"}
            or not isinstance(value["data"], list)
            or len(value["data"]) > remaining
        ):
            raise OpenCodeProtocolError()
        notices, seen = [], set()
        binding = (
            self._identity.controls.binding(self._source.generation, native_session_id)
            if self._interactions_enabled and value["data"]
            else None
        )
        writable = bool(
            binding
            and binding["aa"] == session_id
            and binding["takeover"]
            and binding["confirmed"]
            and not binding["frozen"]
        )
        for row in value["data"]:
            if not isinstance(row, dict) or row.get("sessionID") != native_session_id:
                raise OpenCodeProtocolError()
            native_id = _text(row.get("id"))
            if (
                not native_id.startswith("per" if kind == "permission" else "frm_")
                or native_id in seen
            ):
                raise OpenCodeProtocolError()
            seen.add(native_id)
            if kind == "permission":
                _native_string(row.get("action"))
                components = row.get("resources")
                if not isinstance(components, list):
                    raise OpenCodeProtocolError()
            else:
                _native_string(row.get("title"))
                components = row.get("fields")
                if not isinstance(components, list) or not components:
                    raise OpenCodeProtocolError()
            budget -= len(components)
            if budget < 0:
                raise OpenCodeProtocolError()
            keys = set()
            for component in components:
                if kind == "permission":
                    _native_string(component)
                else:
                    if not isinstance(component, dict):
                        raise OpenCodeProtocolError()
                    key = _native_string(component.get("key"))
                    _native_string(component.get("type"))
                    if key in keys:
                        raise OpenCodeProtocolError()
                    keys.add(key)
            # Keep the original non-actionable fallback for unsupported fields,
            # unowned sessions and read-only connections.
            notices.append(
                {
                    "noticeId": pending_notice_id(session_id, kind, native_id),
                    "sessionId": session_id,
                    "source": {
                        "runtime": "opencode",
                        "runtimeId": self._runtime_id,
                    },
                    "type": "notification",
                    "title": "OpenCode is waiting for permission"
                    if kind == "permission"
                    else "OpenCode is waiting for input",
                    "message": "Handle this request in the native OpenCode client. "
                    "Agents Anywhere is read-only for this request.",
                    "severity": "info",
                    "status": "open",
                    "revision": 1,  # The reliable outbox owns actual revisions.
                    "responseRequired": False,
                    "actions": [],
                    "blocking": None,
                    "interactionType": None,
                    "context": {},
                    "metadata": {
                        "sourceGeneration": self._source.generation,
                        "opencodePendingKind": kind,
                        "readOnly": True,
                    },
                }
            )
            if writable and (public := public_request(kind, row, session_id)):
                notices[-1].update(public)
                notices[-1]["metadata"]["readOnly"] = False
        return notices, budget

    async def read(
        self,
        native_session_id: str,
        *,
        ticket: WindowTicket,
        guard: Callable[[], None] | None = None,
    ) -> PendingReadResult:
        def check():
            self._check(native_session_id, ticket)
            if guard is not None:
                if not callable(guard):
                    raise TypeError(
                        "OpenCode pending reads require a synchronous read guard"
                    )
                result = guard()
                if result is not None:
                    if inspect.iscoroutine(result):
                        result.close()
                    raise ValueError(
                        "OpenCode pending reads require a synchronous read guard"
                    )
                self._check(native_session_id, ticket)

        OpenCodeClient._session_path(native_session_id)
        check()
        session_id = self._identity.session_id(self._source, native_session_id)
        # Projection consumes/releases the raw permission result before form GET.
        raw = await self._client.pending_permissions(native_session_id)
        check()
        permissions, budget = self._project(
            raw,
            native_session_id=native_session_id,
            session_id=session_id,
            kind="permission",
            budget=MAX_PENDING_COMPONENTS,
            remaining=MAX_PENDING_NOTICES,
        )
        del raw
        raw = await self._client.pending_forms(native_session_id)
        check()
        forms, _ = self._project(
            raw,
            native_session_id=native_session_id,
            session_id=session_id,
            kind="form",
            budget=budget,
            remaining=MAX_PENDING_NOTICES - len(permissions),
        )
        del raw
        if len(permissions) + len(forms) > MAX_PENDING_NOTICES:
            raise OpenCodeProtocolError()
        payload = json.dumps(
            [*permissions, *forms],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        if len(payload) > MAX_PENDING_BYTES:
            raise OpenCodeProtocolError()
        await asyncio.sleep(0)
        check()
        return PendingReadResult(session_id, len(permissions), len(forms), payload)
