from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from connector.logging import logger
from connector.runtime_protocol import RuntimeSessionStateCache, SessionNotice
from connector.runtime_protocol.host import RuntimeHostClient
from connector.runtimes.codex.domain import sessions as codex_sessions
from connector.runtimes.codex.domain.approvals import approval_notice_from_request
from connector.runtimes.codex.domain.input_requests import (
    INPUT_METHOD,
    INPUT_PREFIX,
    CodexInput,
)
from connector.runtimes.codex.domain.notices import CodexNoticeRegistry


@dataclass(slots=True)
class CodexNoticeHandler:
    host: RuntimeHostClient
    session_states: RuntimeSessionStateCache
    active_turn_ids: dict[str, str]
    notices: CodexNoticeRegistry

    async def handle_input_request(
        self,
        session_id: str,
        thread_id: str,
        method: str,
        params: dict[str, Any],
        request_id: Any,
    ) -> None:
        if not isinstance(request_id, str) or not request_id.startswith(INPUT_PREFIX):
            return
        notice_id = f"notice_{request_id}"
        if method != INPUT_METHOD:
            previous = self.notices.get(notice_id)
            if previous is None or previous.session_id != session_id:
                return
            closed = self.notices.transition(
                notice_id,
                status="closed",
                response_required=False,
                actions=(),
                blocking=None,
                context={"inputStatus": "closed"},
            )
            if closed is not None:
                await self.host.notice_upsert(closed)
            cached = self.session_states.get(session_id)
            if (
                cached
                and cached.status == "waiting_approval"
                and not self.notices.open_blocking_for_session(session_id)
            ):
                await self.session_states.update(
                    session_id=session_id,
                    external_session_id=thread_id,
                    status="running" if session_id in self.active_turn_ids else "idle",
                    metadata={"source": method},
                )
            return
        if self.notices.get(notice_id) is not None:
            return
        request = CodexInput.parse(params)
        turn_id = params["turnId"]
        current = self.active_turn_ids.get(session_id)
        if current is not None and current != turn_id:
            raise ValueError("Codex input belongs to an inactive turn")
        self.active_turn_ids[session_id] = turn_id
        notice = request.notice(session_id, params, request_id)
        self.notices.register_input(notice, request)
        await self.host.notice_upsert(notice)
        if self.notices.get(notice_id) is notice:
            await self.session_states.update(
                session_id=session_id,
                external_session_id=thread_id,
                status="waiting_approval",
                metadata={"source": method, "turn_id": turn_id, "notice_id": notice_id},
            )

    async def handle_approval_request(
        self,
        session_id: str,
        thread_id: str,
        method: str,
        params: dict[str, Any],
        request_id: Any,
    ) -> None:
        """Publish an approval notice and waiting-approval session state.

        Side effects:
        - binds the active turn id when the approval event carries one
        - upserts a SessionNotice through the host
        - updates SessionState.status to waiting_approval
        """

        turn_id = codex_sessions.turn_id_from_result(
            params
        ) or self.active_turn_ids.get(session_id)
        if turn_id is not None:
            self.active_turn_ids[session_id] = turn_id
        notice = approval_notice_from_request(
            session_id=session_id,
            thread_id=thread_id,
            method=method,
            params=params,
            request_id=request_id,
            turn_id=turn_id,
        )
        self.notices.upsert(notice)
        logger.info(
            "codex approval notice upsert method={} session_id={} thread_id={} turn_id={} notice_id={} request_id={} action_ids={}",
            method,
            session_id,
            thread_id,
            turn_id,
            notice.notice_id,
            request_id,
            [action.get("actionId") for action in notice.actions],
        )
        await self.host.notice_upsert(notice)
        await self.session_states.update(
            session_id=session_id,
            external_session_id=thread_id,
            status="waiting_approval",
            metadata={
                "source": method,
                "notice_id": notice.notice_id,
                **({"turn_id": turn_id} if turn_id else {}),
            },
        )

    async def close_blocking_notices_for_terminal_turn(
        self,
        session_id: str,
        status: str,
        reason: str,
        source: str,
    ) -> None:
        """Close blocking notices and prior execution errors for a terminal turn.

        Side effects:
        - mutates the Codex notice registry
        - publishes each closed notice through the host
        """

        for notice in self.notices.close_open_for_session(
            session_id=session_id,
            status=status,
            reason=reason,
            source=source,
        ):
            await self.host.notice_upsert(notice)

    def execution_error_notice(
        self,
        session_id: str,
        thread_id: str,
        turn_id: str | None,
        params: dict[str, Any],
    ) -> SessionNotice:
        error = error_from_params(params)
        code = str(error.get("code") or "codex_turn_failed")
        message = str(error.get("message") or "Codex turn failed.")
        notice_component = turn_id or code
        return SessionNotice(
            notice_id=f"notice_error_{session_id}_{notice_component}",
            session_id=session_id,
            runtime="codex",
            type="interaction",
            title="Codex turn failed",
            message=message,
            severity="error",
            status="open",
            interaction_type="execution_error",
            # A terminal failure is informational, not an unanswered approval.
            # Keep the error visible without preventing the next user message.
            blocking=None,
            response_required=False,
            actions=(),
            source={
                "threadId": thread_id,
                **({"turnId": turn_id} if turn_id else {}),
            },
            context={
                "kind": "execution_error",
                "error": error,
                **({"turnId": turn_id} if turn_id else {}),
            },
            metadata={"source": "codex.turn/failed"},
        )

    async def publish_execution_error_notice(self, notice: SessionNotice) -> None:
        """Publish a failed-turn execution notice.

        Side effects:
        - mutates the Codex notice registry
        - upserts the notice through the host
        """

        self.notices.upsert(notice)
        await self.host.notice_upsert(notice)


def error_from_params(params: dict[str, Any]) -> dict[str, Any]:
    raw = params.get("error")
    if not isinstance(raw, dict):
        turn = params.get("turn")
        if isinstance(turn, dict):
            raw = turn.get("error")
    if isinstance(raw, dict):
        code = raw.get("code")
        message = raw.get("message") or raw.get("detail")
        return {
            "code": str(code or "codex_turn_failed"),
            "message": str(message or "Codex turn failed."),
            "raw": raw,
        }
    message = params.get("message") or params.get("reason")
    return {
        "code": "codex_turn_failed",
        "message": str(message or "Codex turn failed."),
    }
