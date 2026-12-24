"""Codex asynchronous questions travel as ordinary assistant and user messages."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

OPEN = "<send_user_message_question_reply>"
CLOSE = "</send_user_message_question_reply>"


def question_id(item_id: str, index: int) -> str:
    # Same opaque ID as codex-rs/tui/src/bottom_pane/async_questions/state.rs.
    return json.dumps(
        ["request_user_input_async", item_id, index],
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def questions_from_item(
    item_id: str | None, questions: Any
) -> tuple[dict[str, Any], ...]:
    if not item_id or not isinstance(questions, list):
        return ()
    result = []
    for index, question in enumerate(questions):
        if isinstance(question, Mapping):
            title, options = question.get("title"), question.get("options")
        else:
            title = getattr(question, "title", None)
            options = getattr(question, "options", None)
        if options is None:
            options = []
        if (
            not _text(title)
            or not isinstance(options, list)
            or not all(map(_text, options))
        ):
            # Never change indexes by skipping one malformed question.
            return ()
        result.append(
            {"id": question_id(item_id, index), "title": title, "options": options}
        )
    return tuple(result)


def reply_content(text: str) -> dict[str, Any] | None:
    if not text.startswith(OPEN) or not text.rstrip().endswith(CLOSE):
        return None
    try:
        value = json.loads(text.rstrip()[len(OPEN) : -len(CLOSE)])
    except (ValueError, RecursionError):
        return None
    replies = [value] if isinstance(value, dict) else value
    if not isinstance(replies, list) or not replies:
        return None
    ids: list[str] = []
    parts: list[str] = []
    for reply in replies:
        if not isinstance(reply, dict):
            return None
        item_id = reply.get("questionItemId")
        title, answer = reply.get("question"), reply.get("answer")
        if not all(map(_text, (item_id, title, answer))):
            return None
        # Earlier Codex versions used the message ID for the single question.
        ids.append(item_id if item_id.startswith("[") else question_id(item_id, 0))
        parts.append("> " + title.replace("\n", "\n> ") + "\n\n" + answer)
    return {"text": "\n\n".join(parts), "codexReplyIds": ids}
