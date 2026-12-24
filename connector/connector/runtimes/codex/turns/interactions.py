from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from connector.logging import logger
from connector.runtime_protocol import (
    RuntimeConflictError,
    RuntimeInvalidRequestError,
    RuntimeOperationResult,
    RuntimeSessionStateCache,
    RuntimeUnsupportedError,
)
from connector.runtime_protocol.host import RuntimeHostClient
from connector.runtimes.codex.domain.approvals import approval_response_from_interaction
from connector.runtimes.codex.domain.input_requests import INPUT_PREFIX, NOTICE_PREFIX
from connector.runtimes.codex.domain.notices import CodexNoticeRegistry
from connector.runtimes.codex.sdk.runtime_client import CodexRuntimeClient

EnsureStarted = Callable[[], Awaitable[None]]


@dataclass(slots=True)
class CodexInteractionController:
    host: RuntimeHostClient
    client: CodexRuntimeClient | None
    session_states: RuntimeSessionStateCache
    active_turn_ids: dict[str, str]
    notices: CodexNoticeRegistry
    ensure_started: EnsureStarted

    async def respond_interaction(
        self,
        session_id: str,
        notice_id: str,
        action_id: str,
        input_data: Mapping[str, Any] | None = None,
    ) -> RuntimeOperationResult:
        if self.client is None:
            raise RuntimeUnsupportedError("respond_interaction")
        data = dict(input_data or {})
        if notice_id.startswith(NOTICE_PREFIX):
            # Cancelling the HTTP request cannot undo an in-flight stdio write.
            # Finish the notice transition once and never reopen a sent answer.
            task = asyncio.create_task(
                self._respond_input(session_id, notice_id, action_id, data)
            )
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await asyncio.gather(task, return_exceptions=True)
                raise
        request_id = data.get("requestId")
        if not isinstance(request_id, str | int):
            approval_source = data.get("approvalSource")
            if isinstance(approval_source, dict):
                request_id = approval_source.get("requestId")
        if not isinstance(request_id, str | int):
            raise TypeError("requestId is required to respond to a Codex interaction")
        if str(request_id).startswith(INPUT_PREFIX):
            raise RuntimeInvalidRequestError("Unexpected Codex input context")
        notice_context = self.notice_context_for_response(notice_id)
        response_context = interaction_response_context(notice_context, data)
        response = approval_response_from_interaction(
            action_id,
            response_context,
        )
        logger.info(
            "codex approval respond started session_id={} notice_id={} action_id={} request_id={} decision={} payload_keys={} notice_context_found={}",
            session_id,
            notice_id,
            action_id,
            request_id,
            response.decision,
            sorted(response.payload.keys()),
            bool(notice_context),
        )
        await self.ensure_started()
        await self._notice_responding(
            notice_id=notice_id,
            action_id=action_id,
            decision=response.decision,
        )
        try:
            await self.client.respond(request_id, response.payload)
        except Exception as exc:
            logger.warning(
                "codex approval respond failed session_id={} notice_id={} action_id={} request_id={} decision={} error_type={} error={}",
                session_id,
                notice_id,
                action_id,
                request_id,
                response.decision,
                exc.__class__.__name__,
                str(exc) or exc.__class__.__name__,
            )
            await self._notice_response_failed(
                session_id=session_id,
                notice_id=notice_id,
                action_id=action_id,
                decision=response.decision,
                exc=exc,
            )
            raise
        logger.info(
            "codex approval respond completed session_id={} notice_id={} action_id={} request_id={} decision={}",
            session_id,
            notice_id,
            action_id,
            request_id,
            response.decision,
        )
        await self._notice_resolved(
            notice_id=notice_id,
            action_id=action_id,
            decision=response.decision,
            response_payload=response.payload,
        )
        cached_state = self.session_states.get(session_id)
        if cached_state is not None:
            next_status = (
                "waiting_approval"
                if self.notices.open_blocking_for_session(session_id)
                else "running"
                if self.active_turn_ids.get(session_id) is not None
                else "idle"
            )
            await self.session_states.update(
                session_id=session_id,
                external_session_id=cached_state.external_session_id,
                status=next_status,
                metadata={
                    "source": "codex.approval/responded",
                    "notice_id": notice_id,
                    "decision": response.decision,
                },
            )
        return RuntimeOperationResult(
            ok=True,
            result={
                "resolved": True,
                "noticeId": notice_id,
                "sessionId": session_id,
                "decision": response.decision,
                "response": response.payload,
            },
        )

    async def _respond_input(
        self,
        session_id: str,
        notice_id: str,
        action_id: str,
        data: Mapping[str, Any],
    ) -> RuntimeOperationResult:
        notice = self.notices.get(notice_id)
        request = self.notices.input_request(notice_id)
        if (
            not notice
            or not request
            or notice.session_id != session_id
            or notice.status != "open"
            or self.client is None
        ):
            raise RuntimeConflictError("Codex input is no longer available")
        request_id = notice.context["requestId"]
        turn_id = notice.context["turnId"]
        if (
            self.active_turn_ids.get(session_id) != turn_id
            or data.get("requestId", request_id) != request_id
            or data.get("turnId", turn_id) != turn_id
        ):
            raise RuntimeConflictError("Codex question changed")
        result = request.response(action_id, data)
        # Claim before the first await. Other clients can only submit an open notice.
        claimed = self.notices.transition(
            notice_id, "responding", context={"inputStatus": "responding"}
        )
        if claimed is None:
            raise RuntimeConflictError("Codex input already handled")
        try:
            await self.client.respond(request_id, result)
        except Exception:
            if self.notices.get(notice_id) is claimed:
                self.notices.upsert(notice)
            raise
        if self.notices.get(notice_id) is claimed:
            status = "cancelled" if action_id == "cancel" else "resolved"
            closed = self.notices.transition(
                notice_id,
                status,
                response_required=False,
                blocking=None,
                actions=(),
                context={"inputStatus": status, "responseActionId": action_id},
            )
            if closed is not None:
                await self.host.notice_upsert(closed)
            current = self.session_states.get(session_id)
            if (
                current
                and current.status == "waiting_approval"
                and not self.notices.open_blocking_for_session(session_id)
            ):
                await self.session_states.update(
                    session_id=session_id,
                    external_session_id=current.external_session_id,
                    status="running" if session_id in self.active_turn_ids else "idle",
                    metadata={
                        "source": "codex.input/responded",
                        "notice_id": notice_id,
                    },
                )
        # Never echo form answers through operation results, notices or logs.
        return RuntimeOperationResult(
            ok=True,
            result={
                "resolved": True,
                "noticeId": notice_id,
                "sessionId": session_id,
            },
        )

    def notice_context_for_response(self, notice_id: str) -> Mapping[str, Any]:
        notice = self.notices.get(notice_id)
        if notice is None:
            return {}
        return notice.context

    async def _notice_responding(
        self,
        notice_id: str,
        action_id: str,
        decision: str,
    ) -> None:
        notice = self.notices.transition(
            notice_id,
            status="responding",
            context={
                "approvalStatus": "responding",
                "responseActionId": action_id,
                "decision": decision,
            },
            metadata={"source": "codex.approval/responding"},
        )
        if notice is not None:
            await self.host.notice_upsert(notice)

    async def _notice_resolved(
        self,
        notice_id: str,
        action_id: str,
        decision: str,
        response_payload: Mapping[str, Any],
    ) -> None:
        notice = self.notices.transition(
            notice_id,
            status="resolved",
            response_required=False,
            blocking=None,
            actions=(),
            context={
                "approvalStatus": "resolved",
                "responseActionId": action_id,
                "decision": decision,
                "responsePayload": response_payload,
            },
            metadata={"source": "codex.approval/responded"},
        )
        if notice is not None:
            await self.host.notice_upsert(notice)

    async def _notice_response_failed(
        self,
        session_id: str,
        notice_id: str,
        action_id: str,
        decision: str,
        exc: Exception,
    ) -> None:
        notice = self.notices.transition(
            notice_id,
            status="open",
            response_required=True,
            context={
                "approvalStatus": "pending",
                "responseActionId": action_id,
                "decision": decision,
            },
            metadata={
                "source": "codex.approval/respond_failed",
                "error": {
                    "code": exc.__class__.__name__,
                    "message": str(exc) or exc.__class__.__name__,
                },
                "retryable": True,
            },
        )
        if notice is not None:
            await self.host.notice_upsert(notice)
        cached_state = self.session_states.get(session_id)
        if cached_state is not None:
            await self.session_states.update(
                session_id=session_id,
                external_session_id=cached_state.external_session_id,
                status="waiting_approval",
                metadata={
                    "source": "codex.approval/respond_failed",
                    "notice_id": notice_id,
                },
            )


def interaction_response_context(
    notice_context: Mapping[str, Any],
    input_data: Mapping[str, Any],
) -> Mapping[str, Any]:
    notice_approval_source = notice_context.get("approvalSource")
    input_approval_source = input_data.get("approvalSource")
    if isinstance(notice_approval_source, Mapping) and isinstance(
        input_approval_source,
        Mapping,
    ):
        approval_source = {**notice_approval_source, **input_approval_source}
        return {
            **notice_context,
            **input_data,
            "approvalSource": approval_source,
        }
    return {**notice_context, **input_data}
