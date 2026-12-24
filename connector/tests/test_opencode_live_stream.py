from __future__ import annotations

import asyncio
import copy

from test_opencode_ephemeral import ephemeral
from test_opencode_history_sync import message
from test_opencode_live_subscription import FIXTURE, frame
from test_opencode_read_sync import close, connect, idle, setup, until


def started(index, native="ses_0", message_id="msg_live"):
    event = copy.deepcopy(FIXTURE[index])
    event["data"].update(sessionID=native, assistantMessageID=message_id)
    event["durable"]["aggregateID"] = native
    return event


def marker_items(s):
    return [
        item
        for batch in s.sent
        for notification in batch
        if notification["method"] == "timeline.sync"
        for item in notification["params"]["items"]
        if "livePreview" in item["content"].get("opencodeProjection", {})
    ]


async def live(s, kind="text"):
    s.sync.request("ses_0")
    await idle(s)
    s.messages = [message("msg_live", "")]
    s.messages[0]["content"][0]["type"] = kind
    step = started(2)
    part = started(3)
    part["type"] = f"session.{kind}.started"
    s.streams[-1].queue.put_nowait(frame(step))
    s.streams[-1].queue.put_nowait(frame(part))
    await until(lambda: "ses_0" in s.sync._live.entries)
    await idle(s)


def delta(kind="text", *, text="合成输出", event_id="evt_delta1"):
    value = ephemeral(f"session.{kind}.delta", "ses_0")
    value["id"] = event_id
    value["data"].update(assistantMessageID="msg_live", delta=text)
    return value


def test_real_sse_to_strict_host_preview_then_durable_rest_convergence(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        try:
            await connect(s)
            await idle(s)
            await live(s)
            reads = len(s.reads)
            s.streams[-1].queue.put_nowait(frame(delta()))
            await until(lambda: marker_items(s))
            item = marker_items(s)[-1]
            assert item["content"]["text"] == ""
            assert (
                item["content"]["opencodeProjection"]["livePreview"]["text"]
                == "合成输出"
            )
            assert len(s.reads) == reads  # native deltas never cause REST rescans
            s.messages = [message("msg_live", "最终正文")]
            ended = started(5)
            ended["data"]["text"] = "最终正文"
            # Step and part starts can be coalesced or reconciled separately.
            # Wait for a read following this end event in either case.
            path = "/api/session/ses_0/message"
            before_end = s.counts[path]
            s.streams[-1].queue.put_nowait(frame(ended))
            await until(lambda: s.counts[path] > before_end)
            await idle(s)
            all_items = [
                i
                for batch in s.sent
                for n in batch
                if n["method"] == "timeline.sync"
                for i in n["params"]["items"]
            ]
            final = [i for i in all_items if i["id"] == item["id"]][-1]
            assert final["revision"] > item["revision"]
            assert final["content"]["text"] == "最终正文"
            assert "livePreview" not in final["content"]["opencodeProjection"]
        finally:
            await close(s)
        assert not s.sync._live.entries and not s.sync._live.store.buffered_bytes

    asyncio.run(run())


def test_reasoning_preview_and_captured_version_ack_do_not_drop_new_delta(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        entered = asyncio.Event()

        async def hook(value):
            if value == ("strict", "timeline.sync") and marker_items(s):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            await live(s, "reasoning")
            s.hook = hook
            s.streams[-1].queue.put_nowait(frame(delta("reasoning", text="前")))
            await until(entered.is_set)
            s.streams[-1].queue.put_nowait(
                frame(delta("reasoning", text="后", event_id="evt_delta2"))
            )
            await until(lambda: s.sync._live.store.buffered_chunks == 2)
            s.release.set()
            await until(lambda: len(marker_items(s)) >= 2)
            assert (
                marker_items(s)[-1]["content"]["opencodeProjection"]["livePreview"][
                    "text"
                ]
                == "前后"
            )
        finally:
            await close(s)

    asyncio.run(run())


def test_midstream_delta_without_witnessed_start_is_not_published(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        try:
            await connect(s)
            s.sync.request("ses_0")
            await idle(s)
            s.streams[-1].queue.put_nowait(frame(delta()))
            await until(lambda: s.streams[-1].reads >= 2)
            await asyncio.sleep(0.02)
            assert not marker_items(s) and not s.sync._live.entries
        finally:
            await close(s)

    asyncio.run(run())


def test_ended_during_preview_ack_recovers_instead_of_quarantining_source(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        entered = asyncio.Event()

        async def hook(value):
            if value == ("strict", "timeline.sync") and marker_items(s):
                entered.set()
                await s.release.wait()

        try:
            await connect(s)
            await idle(s)
            await live(s)
            s.hook = hook
            s.streams[-1].queue.put_nowait(frame(delta()))
            await until(entered.is_set)
            s.messages = [message("msg_live", "final")]
            ended = started(5)
            ended["data"]["text"] = "final"
            s.streams[-1].queue.put_nowait(frame(ended))
            await until(
                lambda: (
                    not s.sync._window.is_sealed(
                        s.sync._pool._entries["ses_0"].owner._proof
                    )
                )
            )
            s.release.set()
            await idle(s)
            assert not s.sync._terminal
            s.identity.assert_current(s.source)
            assert any(
                i["content"].get("text") == "final"
                for batch in s.sent
                for n in batch
                if n["method"] == "timeline.sync"
                for i in n["params"]["items"]
            )
        finally:
            await close(s)

    asyncio.run(run())


def test_compensation_rebaseline_uses_new_preview_lifecycle(tmp_path):
    async def run():
        s = await setup(tmp_path, count=1)
        try:
            await connect(s)
            await idle(s)
            await live(s)
            s.streams[-1].queue.put_nowait(frame(delta()))
            await until(lambda: marker_items(s))
            first = marker_items(s)[-1]["content"]["opencodeProjection"]["livePreview"][
                "previewId"
            ]
            s.sync._compensate()
            s.sync._wake.set()
            await until(lambda: len(marker_items(s)) >= 2)
            second = marker_items(s)[-1]["content"]["opencodeProjection"][
                "livePreview"
            ]["previewId"]
            assert first != second
        finally:
            await close(s)

    asyncio.run(run())
