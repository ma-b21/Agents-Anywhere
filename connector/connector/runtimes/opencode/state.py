"""Pure projection of reconciled native state; events alone are not a baseline."""

from __future__ import annotations

from dataclasses import dataclass

from connector.runtime_protocol import SessionState
from connector.runtimes.opencode.errors import OpenCodeProtocolError
from connector.runtimes.opencode.identity import SourceIdentityStore, VerifiedSource
from connector.runtimes.opencode.sessions import NativeSession, project_session_meta


@dataclass(frozen=True, slots=True)
class ActivityObservation:
    # None is unknown, never equivalent to an empty active/inbox/pending set.
    active: bool | None = None
    inbox_count: int | None = None
    blocking_pending: bool | None = None
    stable_window: bool = False
    declined_tool: bool = False

    def __post_init__(self) -> None:
        if (
            (self.active is not None and type(self.active) is not bool)
            or (
                self.blocking_pending is not None
                and type(self.blocking_pending) is not bool
            )
            or type(self.stable_window) is not bool
            or type(self.declined_tool) is not bool
            or (
                self.inbox_count is not None
                and (
                    type(self.inbox_count) is not int
                    or not 0 <= self.inbox_count <= 100000
                )
            )
        ):
            raise OpenCodeProtocolError()

    @property
    def complete(self) -> bool:
        return (
            self.stable_window
            and self.active is not None
            and self.inbox_count is not None
            and self.blocking_pending is not None
        )


def project_session_state(
    native: NativeSession,
    activity: ActivityObservation,
    *,
    identity: SourceIdentityStore,
    source: VerifiedSource,
    runtime_id: str,
) -> SessionState:
    meta = project_session_meta(
        native, identity=identity, source=source, runtime_id=runtime_id
    )
    stamp = native.stamp
    status = "disconnected"
    reason = "opencode_state_uncertain"
    error = None
    if activity.complete:
        if activity.blocking_pending:
            status, reason = "waiting_approval", "opencode_pending_interaction"
        elif (
            activity.declined_tool
            and not activity.active
            and not activity.inbox_count
            and stamp.busy_outstanding
        ):
            status, reason = "idle", "opencode_execution_interrupted"
        elif activity.active or stamp.busy_outstanding:
            # /active describes this process only. Its absence cannot erase a
            # newer busy stamp or prove an independent TUI has finished.
            status, reason = "running", "opencode_execution_running"
        elif activity.inbox_count:
            status, reason = "pending", "opencode_inbox_pending"
        elif stamp.busy is not None and stamp.busy == stamp.idle:
            # Millisecond ties cannot order a new busy against an older idle.
            # The /active absence is process-local, not a tie-breaking proof.
            pass
        elif stamp.outcome is not None and stamp.idle is None:
            # An unanchored historical outcome is not a current terminal fact.
            pass
        elif stamp.outcome == "failed":
            status, reason = "error", "opencode_execution_failed"
            error = {
                "code": reason,
                "message": "OpenCode execution failed; details are available in the native client",
            }
        else:
            status = "idle"
            reason = (
                "opencode_execution_" + stamp.outcome
                if stamp.outcome
                else "opencode_idle"
            )
    return SessionState(
        session_id=meta.session_id,
        external_session_id=meta.external_session_id,
        runtime="opencode",
        runtime_id=runtime_id,
        status=status,
        status_reason=reason,
        selections=native.selections,
        error=error,
        metadata={
            **meta.metadata,
            "activityCalibrated": activity.complete,
            "stateCalibrated": status != "disconnected",
            "processActive": activity.active,
            "inboxCount": activity.inbox_count,
            "blockingPending": activity.blocking_pending,
        },
    )
