"""Sanitized OpenCode transport errors: never retain a request or body."""

from __future__ import annotations

from connector.runtime_protocol.errors import (
    RuntimeUnavailableError,
    RuntimeUpstreamError,
)


class OpenCodeHTTPError(RuntimeUpstreamError):
    code = "opencode_http_error"

    def __init__(self, status_code: int) -> None:
        super().__init__("OpenCode rejected a read-only request")
        self.status_code = status_code


class OpenCodeTransportError(RuntimeUnavailableError):
    code = "opencode_transport_unavailable"

    def __init__(self, reason: str = "network") -> None:
        super().__init__("OpenCode read-only transport is unavailable")
        self.reason = reason


class OpenCodeProtocolError(RuntimeUpstreamError):
    code = "opencode_invalid_response"
    reconcile_required = True

    def __init__(self) -> None:
        super().__init__("OpenCode returned an invalid or oversized response")


class OpenCodeIncompleteError(RuntimeUnavailableError):
    code = "opencode_incomplete_snapshot"
    reconcile_required = True
    incomplete = True

    def __init__(
        self, *, upstream_code: str | None = None, status_code: int | None = None
    ) -> None:
        super().__init__("OpenCode read-only pagination is incomplete")
        self.upstream_code = upstream_code
        self.status_code = status_code


class OpenCodeStreamEnded(RuntimeUnavailableError):
    code = "opencode_event_stream_ended"
    reconcile_required = True

    def __init__(self) -> None:
        super().__init__(
            "OpenCode event stream ended; native reconciliation is required"
        )
