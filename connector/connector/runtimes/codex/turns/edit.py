"""Only the most recent ordinary user turn can be replaced, never a steer."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from functools import wraps
from typing import TYPE_CHECKING

from connector.runtime_protocol import (
    RuntimeAttachment,
    RuntimeConflictError,
    RuntimeInvalidRequestError,
    RuntimeOperationResult,
    RuntimeUnsupportedError,
)

if TYPE_CHECKING:
    from connector.runtimes.codex.runtime import CodexRuntime


def serialized_write(method):
    """Keep the native head check, revert and admission in one session write."""

    @wraps(method)
    async def guarded(self, session_id, *args, **kwargs):
        lock = self._write_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            return await method(self, session_id, *args, **kwargs)

    return guarded


async def latest_turn(
    runtime: CodexRuntime, session: str, thread: str, target: str, *, stop: bool
) -> str:
    state = runtime._session_states.get(session)
    if state is not None and state.external_session_id not in (None, thread):
        raise RuntimeConflictError("The Codex session binding has changed")
    page = getattr(runtime.client, "list_thread_turns_page", None)
    if (
        not callable(page)
        or not callable(getattr(runtime.client, "resume_for_edit", None))
        or not callable(getattr(runtime.client, "revert_thread", None))
    ):
        raise RuntimeUnsupportedError("edit_last_message")
    turns = (await page(thread, limit=1)).turns
    if len(turns) != 1 or not isinstance(turns[0], Mapping):
        raise RuntimeConflictError("No editable Codex turn")
    turn = turns[0]
    turn_id = turn.get("id")
    raw = turn.get("items")
    if not isinstance(turn_id, str) or not turn_id or not isinstance(raw, list):
        raise RuntimeConflictError("Incomplete Codex turn")
    # A single turn can contain additional user inputs (including steer).
    # Reverting it would silently remove those inputs as well.
    inputs = [
        item
        for item in raw
        if isinstance(item, Mapping)
        and (
            item.get("type") in {"userMessage", "steeringUserMessage"}
            or item.get("role") == "user"
        )
    ]
    if len(inputs) != 1 or inputs[0].get("type") != "userMessage":
        raise RuntimeConflictError("Only a single ordinary Codex input can be edited")
    projected = runtime._timeline.items_from_thread_snapshot(
        session_id=session,
        external_session_id=thread,
        thread={"id": thread, "turns": [dict(turn)]},
        limit=None,
    )
    users = [item for item in projected if item.role == "user"]
    if (
        len(users) != 1
        or users[0].id != target
        or users[0].turn_id != turn_id
        or "codexReplyIds" in users[0].content
    ):
        raise RuntimeConflictError("The latest Codex message has changed")
    parts = inputs[0].get("content") or inputs[0].get("input")
    supported = {"text", "localImage", "mention"}
    files = users[0].content.get("attachments", [])
    if (
        not isinstance(parts, list)
        or not parts
        or any(
            not isinstance(part, Mapping) or part.get("type") not in supported
            for part in parts
        )
        or any(not str(file.get("fileId", "")).startswith("file_") for file in files)
        or (not files and any(part.get("type") != "text" for part in parts))
    ):
        raise RuntimeConflictError("This Codex prompt contains unsupported inputs")
    active = runtime._active_turn_ids.get(session)
    if stop:
        if active != turn_id:
            raise RuntimeConflictError("This Codex turn is no longer active")
    elif active is not None or turn.get("status") not in {
        "completed",
        "failed",
        "interrupted",
    }:
        raise RuntimeConflictError("Wait for the Codex turn to stop")
    return turn_id


async def _sync_reverted_history(
    runtime: CodexRuntime, session: str, thread: str, target: str
) -> None:
    # Leave a durable rescan request even if this publish fails or the edit
    # precedes the first inventory. A concurrent scan may replace the marker,
    # so force this particular publication independently of the checkpoint.
    await runtime.host.sync_state_write(
        f"codex/timeline-sync/{thread}", {"version": "reverted", "sessionId": session}
    )
    prepared = await runtime._session_reader.prepare_session_timeline_sync(
        session, thread, force_replace=True
    )
    snapshot = prepared.snapshot
    if (
        snapshot is None
        or not snapshot.complete
        or any(i.id == target for i in snapshot.items)
    ):
        raise RuntimeConflictError("Could not reconcile the reverted Codex history")
    await runtime.host.timeline_sync(
        session_id=session,
        runtime="codex",
        external_session_id=thread,
        items=snapshot.items,
        complete=True,
        metadata=snapshot.metadata,
    )
    if prepared.commit is not None:
        await prepared.commit()


async def replace_last_turn(
    runtime: CodexRuntime,
    session: str,
    thread: str,
    target: str,
    content: str,
    client_id: str | None,
    attachments: tuple[RuntimeAttachment, ...],
    cwd: str | None,
) -> RuntimeOperationResult:
    if not client_id or not client_id.strip() or not (content.strip() or attachments):
        raise RuntimeInvalidRequestError(
            "Missing replacement input or client message ID"
        )
    reverted = False

    async def replace() -> None:
        nonlocal reverted
        # Acquiring the native writer can load newer turns from outside AA.
        resume = getattr(runtime.client, "resume_for_edit", None)
        if not callable(resume):
            raise RuntimeUnsupportedError("edit_last_message")
        await resume(thread)
        turn_id = await latest_turn(runtime, session, thread, target, stop=False)
        if runtime._pending_messages.match_by_client_message_id(thread, client_id):
            raise RuntimeConflictError("The Codex replacement ID is already in use")
        await runtime.client.revert_thread(thread, turn_id)
        reverted = True
        await _sync_reverted_history(runtime, session, thread, target)

    try:
        result = await runtime._turns.actions.start_turn(
            session,
            thread,
            content,
            None,
            attachments,
            client_id,
            cwd,
            before_replace=replace,
        )
        if result.ok or not reverted:
            return result
    except Exception:
        if not reverted:
            raise
    # A second revert or automatic send could affect a different turn. Keep
    # the draft and tell the caller explicitly which operation succeeded.
    return RuntimeOperationResult(
        ok=False,
        code="codex_edit_reverted",
        message="原回合已撤回，新消息尚未确认。请检查会话，若没有新消息，请复制修改后的内容作为新消息发送。",
        result={"externalSessionId": thread, "reverted": True},
    )
