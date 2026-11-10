from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest
from test_opencode_history_sync import (
    assert_released,
    db,
    message,
    page,
    reconcile,
    setup,
)
from test_opencode_timeline import tool
from test_opencode_timeline_publish import changed
from test_opencode_timeline_receipts import saved

from connector.runtimes.opencode import history_sync as module
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import OpenCodeIncompleteError
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.session_sync import OpenCodeCalibrationChanged
from connector.runtimes.opencode.timeline_index import OpenCodeIndexError
from connector.runtimes.opencode.timeline_wire import PROJECTION_CONTENT_KEY


def items(requests):
    return [
        item
        for request in requests
        for notification in request
        for item in notification["params"]["items"]
    ]


def missing(notifications):
    return (
        notifications[0]["params"]["items"][0]["source"]["itemType"] == "removedMessage"
    )


def test_empty_history_skips_unprepared_candidates_without_item_revisions(tmp_path):
    async def run():
        s = await setup(tmp_path, [page()] * 2)
        before = db(s, "SELECT revision FROM header")[0][0]
        async with s.client:
            result = await reconcile(s)
            assert result.read_complete and not s.sent and not saved(s.index)
            assert result.missing_candidates == result.skipped_missing_messages == 2
            assert (
                result.attempted_missing_messages
                == result.published_missing_messages
                == 0
            )
            assert result.accepted_missing_items == 0
            assert db(s, "SELECT revision FROM header") == [(before + 1,)]
            assert_released(s)

    asyncio.run(run())


def test_missing_repeat_and_return_keep_all_item_ids_and_slots(tmp_path):
    async def run():
        s = await setup(tmp_path, [page(message(), message("msg_two"))] * 2)
        async with s.client:
            assert (await reconcile(s)).read_complete
            original = items(s.sent)
            visible = {
                i["id"]: i["content"][PROJECTION_CONTENT_KEY]["hidden"]
                for i in original
            }
            for _ in range(2):
                s.script = [page()] * 2
                s.sent.clear()
                result = await reconcile(s)
                hidden = items(s.sent)
                assert result.read_complete and result.published_messages == 0
                assert result.published_missing_messages == 2
                assert result.accepted_missing_items == len(original)
                assert {(i["id"], i["orderSeq"]) for i in hidden} == {
                    (i["id"], i["orderSeq"]) for i in original
                }
                assert all(
                    i["content"][PROJECTION_CONTENT_KEY]["hidden"] for i in hidden
                )
                assert min(i["revision"] for i in hidden) > max(
                    i["revision"] for i in original
                )
                original = hidden
            s.script = [page(message(), message("msg_two"))] * 2
            s.sent.clear()
            result = await reconcile(s)
            restored = items(s.sent)
            assert result.read_complete and result.missing_candidates == 0
            assert {(i["id"], i["orderSeq"]) for i in restored} == {
                (i["id"], i["orderSeq"]) for i in original
            }
            assert {
                i["id"]: i["content"][PROJECTION_CONTENT_KEY]["hidden"]
                for i in restored
            } == visible
            assert min(i["revision"] for i in restored) > max(
                i["revision"] for i in original
            )
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "second,error",
    [
        ([page()], OpenCodeIncompleteError),
        ([page(message("msg_two"))], OpenCodeIncompleteError),
        ([page(message(), message())], OpenCodeIndexError),
        ([page(message(), cursor="bad"), {"data": []}], OpenCodeIncompleteError),
        (
            [page(message(), cursor="bad"), httpx.ReadError("private")],
            OpenCodeIncompleteError,
        ),
    ],
)
def test_incomplete_second_pass_never_publishes_whole_message_hides(
    tmp_path, second, error
):
    async def run():
        s = await setup(tmp_path, [page(message(), message("msg_two"))] * 2)
        async with s.client:
            assert (await reconcile(s)).read_complete
            s.script = [page(message()), *second]
            s.sent.clear()
            with pytest.raises(error):
                await reconcile(s)
            assert not any(missing(request) for request in s.sent)
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["present", "missing"])
@pytest.mark.parametrize("kind", ["client", "endpoint", "origin", "limits", "closed"])
def test_original_native_objects_changed_during_host_await_cannot_ack(
    tmp_path, phase, kind
):
    async def run():
        s = await setup(tmp_path, [page(message())] * 2)
        replacement = OpenCodeClient(
            s.client.endpoint, transport=httpx.MockTransport(lambda _: None)
        )
        async with s.client, replacement:
            if phase == "missing":
                assert (await reconcile(s)).read_complete
                s.script = [page()] * 2
                s.sent.clear()
            before = {row["item"]: row["accepted_revision"] for row in saved(s.index)}

            async def mutate(_):
                if kind == "client":
                    s.history._client = replacement
                elif kind == "endpoint":
                    s.client._endpoint = OpenCodeEndpoint(s.client.endpoint.url)
                elif kind == "origin":
                    s.client._endpoint = OpenCodeEndpoint("http://127.0.0.1:43211")
                elif kind == "limits":
                    s.client.limits = replace(s.client.limits)
                else:
                    await s.client.aclose()

            s.state.hook = mutate
            with pytest.raises((OpenCodeCalibrationChanged, SourceIdentityError)):
                await reconcile(s)
            assert len(s.sent) == 1 and missing(s.sent[0]) is (phase == "missing")
            rows = saved(s.index)
            assert all(
                row["accepted_revision"] == before.get(row["item"]) for row in rows
            )
            assert all(row["pending_revision"] is not None for row in rows)
            assert_released(s)

    asyncio.run(run())


def test_partial_missing_receipt_counts_separately_and_does_not_retry(tmp_path):
    async def run():
        native = message()
        native["content"] = [tool(tool_id=f"tool_{i}") for i in range(101)]
        s = await setup(tmp_path, [page(native, message("msg_two"))] * 2)
        async with s.client:
            assert (await reconcile(s)).read_complete
            s.script = [page(message("msg_two"))] * 2
            s.sent.clear()

            async def reject(notifications):
                if missing(notifications):
                    s.state.response = {
                        "accepted": 1,
                        "rejected": [
                            {
                                "index": 1,
                                "method": "timeline.sync",
                                "code": "unavailable",
                            }
                        ],
                    }

            s.state.hook = reject
            result = await reconcile(s)
            assert not result.read_complete and result.representation_complete
            assert result.published_messages == 1 and result.accepted_items == 2
            assert result.missing_candidates == result.attempted_missing_messages == 1
            assert (
                result.published_missing_messages
                == result.skipped_missing_messages
                == 0
            )
            assert result.accepted_missing_items == 100
            assert len(s.sent) == 2 and not s.script
            assert (
                sum(row["pending_revision"] is not None for row in saved(s.index)) == 2
            )
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize("extra", [False, True])
def test_exact_missing_page_cap_requires_terminal_cursor(tmp_path, monkeypatch, extra):
    async def run():
        values = [message(), message("msg_two")]
        if extra:
            values.append(message("msg_three"))
        s = await setup(tmp_path, [page(*values)] * 2)
        async with s.client:
            assert (await reconcile(s)).read_complete
            s.script = [page()] * 2
            s.sent.clear()
            monkeypatch.setattr(module, "MAX_MISSING_PAGES", 2)
            monkeypatch.setattr(module, "MAX_MISSING_PAGE_MESSAGES", 1)
            if extra:
                with pytest.raises(OpenCodeIncompleteError):
                    await reconcile(s)
            else:
                result = await reconcile(s)
                assert result.read_complete and result.published_missing_messages == 2
            assert len(s.sent) == 2
            assert_released(s)

    asyncio.run(run())


def test_missing_candidate_budget_refuses_unvisited_tail(tmp_path, monkeypatch):
    async def run():
        s = await setup(tmp_path, [page(message(), message("msg_two"))] * 2)
        async with s.client:
            assert (await reconcile(s)).read_complete
            s.script = [page()] * 2
            s.sent.clear()
            monkeypatch.setattr(module, "MAX_HISTORY_MESSAGES", 1)
            s.client.limits = replace(s.client.limits, max_items=1)
            s.history._original_limits = s.client.limits
            with pytest.raises(OpenCodeIncompleteError):
                await reconcile(s)
            assert len(s.sent) == 1
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize("prepared", [False, True])
def test_last_missing_candidate_yield_cannot_report_stale_completion(
    tmp_path, monkeypatch, prepared
):
    async def run():
        s = await setup(tmp_path, [page()] * 2)
        async with s.client:
            if prepared:
                s.script = [page(message(), message("msg_two"))] * 2
                assert (await reconcile(s)).read_complete
                s.script = [page()] * 2
                s.sent.clear()
            original = s.history._missing_publisher.publish_missing
            candidates = 0

            async def publish(*args, **kwargs):
                nonlocal candidates
                result = await original(*args, **kwargs)
                candidates += 1
                return result

            sleep = asyncio.sleep

            async def yielding(delay):
                await sleep(delay)
                if candidates == 2:
                    changed(s)

            monkeypatch.setattr(
                s.history._missing_publisher, "publish_missing", publish
            )
            monkeypatch.setattr(module.asyncio, "sleep", yielding)
            with pytest.raises(OpenCodeCalibrationChanged):
                await reconcile(s)
            assert candidates == 2
            assert len(s.sent) == (2 if prepared else 0)
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize("at", ["lock", "host", "yield"])
def test_missing_cancellation_releases_resources_and_requires_fresh_read(
    tmp_path, monkeypatch, at
):
    async def run():
        s = await setup(tmp_path, [page(message())] * 2)
        entered, release = asyncio.Event(), asyncio.Event()
        async with s.client:
            assert (await reconcile(s)).read_complete
            s.script = [page()] * 2
            s.sent.clear()

            async def hold(_=None):
                entered.set()
                await release.wait()

            if at == "lock":
                await s.lock.acquire()
            elif at == "host":
                s.state.hook = hold
            else:
                original = s.history._missing_publisher.publish_missing

                async def publish(*args, **kwargs):
                    result = await original(*args, **kwargs)
                    monkeypatch.setattr(module.asyncio, "sleep", hold)
                    return result

                monkeypatch.setattr(
                    s.history._missing_publisher, "publish_missing", publish
                )
            task = asyncio.create_task(reconcile(s))
            if at == "lock":
                for _ in range(100):
                    if len(s.reads) == 4:
                        break
                    await asyncio.sleep(0)
                assert len(s.reads) == 4
            else:
                await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            if at == "lock":
                assert s.lock.locked()
                s.lock.release()
            assert_released(s)
            monkeypatch.undo()
            s.state.hook = None
            s.script = [page()] * 2
            assert (await reconcile(s)).read_complete
            assert_released(s)

    asyncio.run(run())
