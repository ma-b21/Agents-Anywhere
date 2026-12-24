from __future__ import annotations

import asyncio

import pytest
from openai_codex.generated.v2_all import (
    ItemCompletedNotification,
    ItemStartedNotification,
    Thread,
    ThreadItem,
    Turn,
)
from openai_codex.models import Notification
from test_codex_runtime import FakeCodexClient, FakeHost, _config

from connector.runtime_protocol import RuntimeInvalidRequestError
from connector.runtimes.codex.domain.catalogs import model_catalog_from_codex_items
from connector.runtimes.codex.domain.selections import (
    model_selection_from_thread_state,
    model_settings_from_selection,
)
from connector.runtimes.codex.runtime import CodexRuntime
from connector.runtimes.codex.sdk.client import (
    codex_reasoning_effort,
    codex_turn_start_params,
)
from connector.runtimes.codex.sdk.events import CodexSdkEvent
from connector.runtimes.codex.sdk.runtime_client import CodexStartTurnRequest
from connector.runtimes.codex.timeline.accumulator import CodexTimelineAccumulator
from connector.runtimes.codex.timeline.typed_events import (
    timeline_projection_from_thread_item,
)

MODEL = "gpt-6.3-astra"
EFFORTS = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "ultra",
    "persistent",
    "future",
)
ITEM = {
    "id": MODEL,
    "supportedReasoningEfforts": [{"reasoningEffort": v} for v in EFFORTS],
}


def test_catalog_selection_and_restore_preserve_sdk_effort_without_allowlisting():
    catalog = model_catalog_from_codex_items([ITEM], 1)

    async def get():
        return catalog

    async def run():
        options = catalog.models[0].reasoning_items
        assert [o.id for o in options] == list(EFFORTS)
        assert options[-2].title == "Persistent"
        for option in options:
            chosen = await model_settings_from_selection(option.selection_id, get)
            params = codex_turn_start_params(
                CodexStartTurnRequest(
                    "thread",
                    "offline",
                    model=chosen.model,
                    effort=chosen.effort,
                )
            )
            sent = params.model_dump(mode="json", by_alias=True, exclude_none=True)
            assert sent["model"] == MODEL and sent["effort"] == option.id
            assert (
                await model_selection_from_thread_state(
                    {"latestTurnStartParams": sent}, get
                )
                == option.selection_id
            )
        with pytest.raises(RuntimeInvalidRequestError):
            await model_settings_from_selection("not_advertised", get)
        assert (
            await model_selection_from_thread_state(
                {"model": MODEL, "effort": "not_advertised"}, get
            )
            is None
        )
        assert codex_reasoning_effort(None) is None
        with pytest.raises(ValueError):
            codex_reasoning_effort("")

    asyncio.run(run())


@pytest.mark.parametrize("new", [True, False])
def test_first_and_followup_turn_apply_actual_selection(new):
    async def run():
        client = FakeCodexClient()
        client.results["model/list"] = {"models": [ITEM]}
        runtime = CodexRuntime(config=_config(), host=FakeHost(), client=client)
        try:
            selection = (
                (await runtime.list_model_catalog())
                .models[0]
                .reasoning_items[-2]
                .selection_id
            )
            if new:
                result = await runtime.create_and_start_session(
                    session_id="sess_new",
                    content="start",
                    title="New",
                    cwd="/repo",
                    selections={"model": selection},
                )
            else:
                update = await runtime.update_session_selections(
                    "sess_1", "thread_1", {"model": selection}
                )
                assert update.ok
                result = await runtime.start_turn("sess_1", "thread_1", "followup")
            assert result.ok
            sent = next(
                params for method, params in client.requests if method == "turn/start"
            )
            assert (sent["model"], sent["effort"]) == (MODEL, "persistent")
        finally:
            await runtime.stop()

    asyncio.run(run())


def notification(typed, completed):
    method = "item/completed" if completed else "item/started"
    params = {
        "threadId": "thread",
        "turnId": "turn",
        "item": {"type": "sleep", "id": "native", "durationMs": 1250},
        **({"completedAtMs": 2250} if completed else {"startedAtMs": 1000}),
    }
    if typed:
        cls = ItemCompletedNotification if completed else ItemStartedNotification
        return CodexSdkEvent.from_value(
            Notification(method=method, payload=cls.model_validate(params))
        )
    return CodexSdkEvent.from_value({"method": method, "params": params})


@pytest.mark.parametrize("typed", [True, False])
def test_wait_lifecycle_is_one_live_and_historical_marker(typed):
    accumulator = CodexTimelineAccumulator()
    accumulator.begin_turn("thread", "turn")
    active = accumulator.item_from_event("sess", "thread", notification(typed, False))
    done = accumulator.item_from_event("sess", "thread", notification(typed, True))
    assert active.type == done.type == "marker"
    assert active.role == done.role == "system"
    assert active.source["rawType"] == "sleep" and active.source["itemId"] == "native"
    assert active.id == done.id
    assert (
        active.status == "running" and active.content["label"] == "正在等待（1.25 秒）"
    )
    assert done.status == "done" and done.content["label"] == "等待结束（1.25 秒）"
    assert done.content["startedAtMs"] == 1000 and done.content["completedAtMs"] == 2250
    item = {
        "type": "sleep",
        "id": "native",
        "durationMs": 1250,
        "startedAtMs": 1000,
        "completedAtMs": 2250,
    }
    for status, expected in [
        ("inProgress", "done"),
        ("completed", "done"),
        ("interrupted", "done"),
    ]:
        snapshot = history(typed, item, status)
        assert (snapshot.id, snapshot.content, snapshot.status) == (
            done.id,
            done.content,
            expected,
        )
    item.pop("completedAtMs")
    assert history(typed, item, "inProgress").status == "running"
    assert history(typed, item, "completed").status == "done"
    assert (
        history(typed, item, "interrupted").content["label"] == "等待已中断（1.25 秒）"
    )


def history(typed, item, status):
    acc = CodexTimelineAccumulator()
    turn = {"id": "turn", "status": status, "items": [item]}
    if typed:
        thread = Thread.model_construct(turns=[Turn.model_validate(turn)])
        return acc.items_from_sdk_thread_snapshot("sess", "thread", thread, None)[0]
    return acc.items_from_thread_snapshot("sess", "thread", {"turns": [turn]}, None)[0]


@pytest.mark.parametrize(
    ("item", "label"),
    [
        ({"type": "enteredReviewMode", "review": "details"}, "进入审查模式"),
        ({"type": "exitedReviewMode", "review": "details"}, "退出审查模式"),
        ({"type": "imageView", "path": "private/file"}, "查看图片"),
        ({"type": "hookPrompt", "fragments": []}, "已应用钩子提示"),
        (
            {
                "type": "imageGeneration",
                "result": "private-image",
                "status": "completed",
            },
            "生成图片",
        ),
        ({"type": "sleep", "durationMs": 0}, "等待结束（0 秒）"),
    ],
)
def test_other_native_activity_summaries_are_safe(item, label):
    item = {"id": "native", **item}
    raw = history(False, item, "completed")
    typed = history(True, item, "completed")
    assert raw.content == typed.content
    assert typed.content["label"] == label
    assert typed.source["itemId"] == "native"
    assert "private" not in str(typed.metadata)
    assert "private" not in str(raw.metadata)
    if "review" in item:
        assert typed.content["text"] == "details"


def test_typed_function_call_output_only_projects_text():
    projection = timeline_projection_from_thread_item(
        ThreadItem.model_validate(
            {
                "id": "id",
                "type": "functionCallOutput",
                "name": "demo",
                "output": [
                    {"type": "input_text", "text": "ok"},
                    {"type": "input_image", "image_url": "private"},
                ],
            }
        ),
        "turn",
        "completed",
    )
    assert projection.content_mapping()["output"] == "ok"
    assert "private" not in str(projection.raw_metadata())
    item = {
        "id": "id",
        "type": "functionCallOutput",
        "name": "demo",
        "output": [
            {"type": "input_text", "text": "ok"},
            {"type": "input_image", "image_url": "private"},
        ],
    }
    for typed in (True, False):
        snapshot = history(typed, item, "completed")
        assert snapshot.content["output"] == snapshot.content["result"] == "ok"
        assert "private" not in str(snapshot.content)
        assert "private" not in str(snapshot.metadata)


@pytest.mark.parametrize(
    ("method", "status"),
    [
        ("turn/interrupted", "interrupted"),
        ("turn/cancelled", "cancelled"),
        ("turn/completed", "done"),
        ("turn/failed", "failed"),
    ],
)
def test_wait_ends_with_turn_even_without_item_completion(method, status):
    async def run():
        host = FakeHost()
        runtime = CodexRuntime(config=_config(), host=host, client=FakeCodexClient())
        await runtime._handle_notification(notification(True, False))
        first = host.timeline_item_upserts[-1]
        assert host.state_updates[-1]["status"] == "running"
        await runtime._handle_notification(
            {"method": method, "params": {"threadId": "thread", "turnId": "turn"}}
        )
        last = host.timeline_item_upserts[-1]
        assert last.id == first.id and last.status == status
        assert last.content["durationMs"] == 1250
        assert not last.content["label"].startswith("正在")
        assert host.state_updates[-1]["status"] == (
            "error" if status == "failed" else "idle"
        )

    asyncio.run(run())
