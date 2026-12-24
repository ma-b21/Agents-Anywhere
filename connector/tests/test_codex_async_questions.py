from __future__ import annotations

import json

import pytest
from openai_codex.generated.v2_all import (
    ItemCompletedNotification,
    ItemStartedNotification,
)
from openai_codex.models import Notification
from test_codex_native_items import history

from connector.runtimes.codex.domain.async_questions import CLOSE, OPEN, reply_content
from connector.runtimes.codex.sdk.events import CodexSdkEvent
from connector.runtimes.codex.timeline.accumulator import CodexTimelineAccumulator
from connector.runtimes.codex.timeline.projection import timeline_projection_from_raw

QUESTION = {
    "id": "call_题/1",
    "type": "agentMessage",
    "text": "部署到哪里？\n- 预发\n- 线上\n\n时间？",
    "delivery": "async",
    "questions": [
        {"title": "部署到哪里？", "options": ["预发", "线上"]},
        {"title": "时间？"},
    ],
}
IDS = [
    '["request_user_input_async","call_题/1",0]',
    '["request_user_input_async","call_题/1",1]',
]
REPLIES = [
    {"questionItemId": IDS[0], "question": "部署到哪里？", "answer": "预发"},
    {"questionItemId": IDS[1], "question": "时间？", "answer": "明天\n上午"},
]
WIRE = OPEN + "\n" + json.dumps(REPLIES, ensure_ascii=False) + "\n" + CLOSE


@pytest.mark.parametrize("typed", [True, False])
def test_native_questions_survive_stream_and_replay(typed):
    acc = CodexTimelineAccumulator()
    acc.begin_turn("thread", "turn")
    snapshot = history(typed, QUESTION, "completed")
    expected = snapshot.content
    assert expected["text"] == QUESTION["text"]
    assert expected["codexQuestions"] == [
        {**QUESTION["questions"][0], "id": IDS[0]},
        {"id": IDS[1], "title": "时间？", "options": []},
    ]
    for cls, method in [
        (ItemStartedNotification, "item/started"),
        (ItemCompletedNotification, "item/completed"),
    ]:
        params = {
            "threadId": "thread",
            "turnId": "turn",
            "item": QUESTION,
            (
                "startedAtMs" if cls == ItemStartedNotification else "completedAtMs"
            ): 1234,
        }
        event = CodexSdkEvent.from_value(
            Notification(method=method, payload=cls.model_validate(params))
            if typed
            else {"method": method, "params": params}
        )
        assert event.params["item"]["questions"][0] == QUESTION["questions"][0]
        live = acc.item_from_event("sess", "thread", event)
        assert live.id == snapshot.id
        assert live.content == expected
        assert live.source["runtime"] == "codex"
        if method == "item/started":
            delta = acc.item_from_notification(
                "sess",
                "thread",
                "item/agentMessage/delta",
                {
                    "threadId": "thread",
                    "turnId": "turn",
                    "itemId": QUESTION["id"],
                    "delta": "!",
                },
            )
            assert delta.content["codexQuestions"] == expected["codexQuestions"]


@pytest.mark.parametrize("typed", [True, False])
def test_native_reply_history_and_steering_echo_keep_ids(typed):
    reply = {
        "id": "user-1",
        "type": "userMessage",
        "content": [{"type": "text", "text": WIRE}],
    }
    item = history(typed, reply, "completed")
    assert item.content["codexReplyIds"] == IDS
    assert item.content["text"] == "> 部署到哪里？\n\n预发\n\n> 时间？\n\n明天\n上午"
    steering = timeline_projection_from_raw(
        {**reply, "type": "steeringUserMessage"}
    ).with_pending_message("client", WIRE, ())
    assert steering.pending_message_text() == WIRE
    assert steering.content_mapping()["codexReplyIds"] == IDS
    assert OPEN not in steering.content_mapping()["text"]
    assert (
        "codexReplyIds"
        not in timeline_projection_from_raw(
            {**QUESTION, "text": WIRE}
        ).content_mapping()
    )


def test_legacy_single_question_response():
    result = reply_content(
        OPEN + json.dumps({**REPLIES[0], "questionItemId": QUESTION["id"]}) + CLOSE
    )
    assert result["codexReplyIds"] == [IDS[0]]


@pytest.mark.parametrize(
    "text",
    [
        "- a\n- b",
        WIRE + " more",
        "quoted: " + WIRE,
        WIRE[:-2],
        OPEN + "{}" + CLOSE,
        OPEN + "[]" + CLOSE,
        OPEN + "[" + ("[" * 1024) + CLOSE,
    ],
)
def test_no_reply_inference_from_plain_or_damaged_messages(text):
    assert reply_content(text) is None


@pytest.mark.parametrize(
    "questions",
    [
        None,
        [],
        "options",
        [{}],
        [{"title": "Which?", "options": [1]}],
        [{"title": ""}, {"title": "Where?"}],
    ],
)
def test_no_menu_inference_from_text_or_damaged_questions(questions):
    original = {**QUESTION, "questions": questions}
    projection = timeline_projection_from_raw(original)
    assert projection.content_mapping()["text"] == QUESTION["text"]
    assert "codexQuestions" not in projection.content_mapping()


@pytest.mark.parametrize("typed", [True, False])
def test_native_reply_does_not_fabricate_attachments(typed):
    first = {
        **REPLIES[0],
        "question": "Attached file: docs.txt",
        "answer": "[Attached file: docs.txt (text/plain, 512 bytes) at /private/path]",
    }
    wire = OPEN + json.dumps(first) + CLOSE
    item = history(
        typed,
        {
            "id": "reply",
            "type": "userMessage",
            "content": [{"type": "text", "text": wire}],
        },
        "completed",
    )
    assert item.content["codexReplyIds"] == [IDS[0]]
    assert "attachments" not in item.content
    assert item.content["text"].endswith(first["answer"])
