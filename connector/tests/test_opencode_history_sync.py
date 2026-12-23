from __future__ import annotations

import asyncio
import copy
import gc
import json
import sqlite3
import weakref
from contextlib import closing
from dataclasses import replace

import httpx
import pytest
from test_opencode_identity import TARGET, SourceTarget, challenge, never_fetch
from test_opencode_timeline import tool
from test_opencode_timeline_publish import changed
from test_opencode_timeline_publish import setup as publish_setup
from test_opencode_timeline_receipts import saved

from connector.runtimes.opencode import history_sync as module
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.errors import (
    OpenCodeIncompleteError,
    OpenCodeProtocolError,
)
from connector.runtimes.opencode.history_sync import HistoryReconciler
from connector.runtimes.opencode.identity import SourceIdentityError
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    OpenCodeProjectionUnavailable,
)
from connector.runtimes.opencode.timeline_index import OpenCodeIndexError
from connector.runtimes.opencode.timeline_wire import PROJECTION_CONTENT_KEY


def message(native_id="msg_one", text="hello"):
    return {
        "id": native_id,
        "type": "assistant",
        "time": {"created": 1},
        "content": [{"type": "text", "text": text}],
    }


def page(*messages, cursor=None):
    return {"data": list(messages), "cursor": {"next": cursor}}


async def setup(tmp_path, script, *, limits=None):
    s = await publish_setup(tmp_path)
    s.script = list(script)
    s.reads = []
    s.read_hook = None
    s.history_lock = asyncio.Lock()

    async def handle(request):
        assert request.method == "GET"
        assert request.url.path == "/api/session/ses_one/message"
        query = dict(request.url.params)
        assert query["limit"] == "100"
        assert ("order" in query) == ("cursor" not in query)
        assert query.get("order", "asc") == "asc"
        assert not await request.aread()
        s.reads.append(query)
        value = s.script.pop(0)
        if s.read_hook:
            await s.read_hook()
        if isinstance(value, Exception):
            raise value
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, json=value)

    s.client = OpenCodeClient(
        OpenCodeEndpoint(TARGET.connection_generation[2]),
        transport=httpx.MockTransport(handle),
        limits=limits,
    )
    s.history = make_history(s)
    return s


def make_history(s, **overrides):
    return HistoryReconciler(
        **{
            "client": s.client,
            "index": s.index,
            "host": s.host,
            "source": s.args["source"],
            "window": s.window,
            "runtime_id": s.args["runtime_id"],
            "history_lock": s.history_lock,
            "publication_lock": s.lock,
            **overrides,
        }
    )


async def reconcile(s):
    return await s.history.reconcile("ses_one", ticket=s.ticket)


def db(s, sql):
    with closing(sqlite3.connect(s.index.path)) as conn:
        return conn.execute(sql).fetchall()


def assert_released(s):
    assert not s.lock.locked() and not s.history_lock.locked()
    assert s.history._publisher._journal._active is None
    assert s.history._missing_publisher._journal._active is None
    assert not s.client._responses
    assert s.window.dirty_sessions == ("ses_one",) and s.window.runtime_dirty


@pytest.mark.parametrize(
    "change", ["same", "body", "reconnect", "receipt", "live", "removed", "pending"]
)
def test_only_identical_current_connection_receipts_are_reused(tmp_path, change):
    from types import SimpleNamespace

    async def run():
        body = page(message())
        s = await setup(tmp_path, [body] * 2)
        live = SimpleNamespace(entries={})
        recent = s.history.recent = module.RecentHistory(live)
        async with s.client:
            initial = await reconcile(s)
            assert initial.published_messages == 1 and len(recent.entries) == 1
            if change == "body":
                body = page(message(text="replacement"))
            elif change == "live":
                live.entries["ses_one"] = SimpleNamespace(
                    handle=SimpleNamespace(message_id="msg_one")
                )
            elif change == "reconnect":
                s.window.close()
                s.window.open()
                s.ticket = s.window.begin_session("ses_one")
            elif change == "receipt":
                with closing(sqlite3.connect(s.index.path)) as conn, conn:
                    conn.execute("DELETE FROM receipts")
            elif change == "removed":
                s.script = [page()] * 2
                assert (await reconcile(s)).published_missing_messages == 1
                assert not recent.entries
            elif change == "pending":
                s.state.response = {
                    "accepted": 0,
                    "rejected": [
                        {"method": "timeline.sync", "index": 0, "code": "unavailable"}
                    ],
                }
                s.script = [page(message(text="rejected"))] * 2
                assert not (await reconcile(s)).read_complete
                assert not recent.entries
                s.state.response = None
            before = len(s.sent)
            s.script = [body] * 2
            result = await reconcile(s)
            assert not s.script and result.observed_messages == 1
            assert result.reused_messages == int(change == "same")
            assert (
                result.published_messages
                == len(s.sent) - before
                == int(change != "same")
            )
            assert result.read_complete
            assert_released(s)

    asyncio.run(run())


def test_partial_history_cannot_hide_missing_rows(tmp_path):
    async def run():
        s = await setup(tmp_path, [page(message(), message("msg_two"))] * 2)
        async with s.client:
            assert (await reconcile(s)).published_messages == 2
            partial = message()
            partial["content"] = [{"type": "future-native-part"}]
            s.script = [page(partial)] * 2
            gap = await reconcile(s)
            assert gap.read_complete and not gap.representation_complete
            assert gap.attempted_missing_messages == 0
            s.script = [page(message())] * 2
            assert (await reconcile(s)).published_missing_messages == 1

    asyncio.run(run())


def test_two_pass_pagination_real_client_host_journal_and_retry(tmp_path):
    async def run():
        first = [
            page(message(), cursor="a"),
            page(cursor="b"),
            page(message("msg_two")),
        ]
        s = await setup(tmp_path, first * 2)
        async with s.client:
            result = await reconcile(s)
            assert result.read_complete and result.representation_complete
            assert result.layout_messages == result.observed_messages == 2
            assert result.attempted_messages == result.published_messages == 2
            assert result.accepted_items == 4
            assert [query.get("cursor") for query in s.reads] == [None, "a", "b"] * 2
            assert len(s.sent) == 2 and not s.script
            assert all(row["pending_revision"] is None for row in saved(s.index))
            assert_released(s)
            original = s.sent[0][0]["params"]["items"][1]
            s.script = first * 2
            again = await reconcile(s)
            current = s.sent[2][0]["params"]["items"][1]
            assert again.read_complete and current["id"] == original["id"]
            assert current["revision"] > original["revision"]
            assert s.window.is_current(s.ticket)

    asyncio.run(run())


@pytest.mark.parametrize("cursor", [{}, {"next": None}, {"previous": None}])
def test_empty_history_requires_valid_terminal_and_never_hides_old_messages(
    tmp_path, cursor
):
    async def run():
        s = await setup(tmp_path, [{"data": [], "cursor": cursor}] * 2)
        async with s.client:
            result = await reconcile(s)
            assert result.read_complete and result.representation_complete
            assert result.layout_messages == result.observed_messages == 0
            assert result.attempted_messages == result.published_messages == 0
            assert result.accepted_items == 0 and not s.sent
            assert db(s, "SELECT COUNT(*) FROM messages") == [(2,)]
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "script,error",
    [
        (
            [page(message(), cursor="x"), page(message("msg_two"), cursor="x")],
            OpenCodeIncompleteError,
        ),
        ([page(message(), cursor="x"), page(message())], OpenCodeIndexError),
        (
            [page(message(), cursor="x"), httpx.ReadError("private-error")],
            OpenCodeIncompleteError,
        ),
        (
            [page(message(), cursor="x"), httpx.Response(500, text="private-body")],
            OpenCodeIncompleteError,
        ),
        ([{"data": []}], OpenCodeIncompleteError),
        ([page(*[message(f"msg_{i}") for i in range(101)])], OpenCodeIncompleteError),
        ([page({"id": "bad"})], OpenCodeIndexError),
        ([page({"id": "msg_"})], OpenCodeIndexError),
        ([page(None)], OpenCodeProtocolError),
    ],
)
def test_first_pass_failure_never_commits_complete_layout_or_publishes(
    tmp_path, script, error
):
    async def run():
        s = await setup(tmp_path, script)
        before = db(s, "SELECT native,slot FROM messages ORDER BY slot")
        async with s.client:
            with pytest.raises(error) as caught:
                await reconcile(s)
            assert "private" not in str(caught.value)
            assert db(s, "SELECT native,slot FROM messages ORDER BY slot") == before
            assert not s.sent and not saved(s.index)
            assert db(s, "SELECT scan IS NOT NULL FROM header") == [(1,)]
            assert_released(s)
            s.script = [page(message(), message("msg_two"))] * 2
            assert (await reconcile(s)).read_complete

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["pages", "messages"])
def test_own_total_budget_enforced_even_if_client_iterator_is_more_permissive(
    tmp_path, monkeypatch, kind
):
    async def run():
        limits = OpenCodeClientLimits(max_pages=2, max_items=2)
        s = await setup(tmp_path, [], limits=limits)
        if kind == "pages":
            monkeypatch.setattr(module, "MAX_HISTORY_PAGES", 2)
            values = [page(cursor="x"), page(cursor="y"), page()]
        else:
            monkeypatch.setattr(module, "MAX_HISTORY_MESSAGES", 2)
            values = [page(message(), message("msg_two"), message("msg_three"))]

        async def permissive(*_args, **_kwargs):
            for value in values:
                yield value

        monkeypatch.setattr(s.client, "iter_message_pages", permissive)
        async with s.client:
            with pytest.raises(OpenCodeIncompleteError):
                await reconcile(s)
            assert not s.sent
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize("field", ["max_json_bytes", "max_pages", "max_items"])
def test_widened_client_configuration_rejected_at_construction_and_each_read(
    tmp_path, field
):
    async def run():
        s = await setup(tmp_path, [page(message())] * 2)
        async with s.client:
            normal = s.client.limits
            s.client.limits = replace(normal, **{field: getattr(normal, field) + 1})
            with pytest.raises(ValueError, match="budget"):
                make_history(s)
            with pytest.raises(ValueError, match="budget"):
                await reconcile(s)
            assert not s.reads and not s.sent
            s.client.limits = normal

            async def widen():
                s.client.limits = replace(normal, **{field: getattr(normal, field) + 1})

            s.read_hook = widen
            with pytest.raises(ValueError, match="budget"):
                await reconcile(s)
            assert not s.sent
            assert_released(s)

    asyncio.run(run())


def test_real_response_byte_limit_and_stream_close(tmp_path):
    async def run():
        s = await setup(
            tmp_path,
            [page(message(text="x" * 3000))],
            limits=OpenCodeClientLimits(max_json_bytes=1024),
        )
        async with s.client:
            with pytest.raises(OpenCodeIncompleteError):
                await reconcile(s)
            assert not s.sent
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "second,error,published",
    [
        ([page(message())], OpenCodeIncompleteError, 1),
        ([page(message("msg_two"), message())], OpenCodeIndexError, 1),
        ([page(message(), message())], OpenCodeIndexError, 1),
        ([page(message(), message("msg_unknown"))], OpenCodeIndexError, 1),
        (
            [page(message(), cursor="x"), httpx.ReadError("secret")],
            OpenCodeIncompleteError,
            1,
        ),
        ([page(message(), cursor="x"), {"data": []}], OpenCodeIncompleteError, 1),
    ],
)
def test_second_pass_failure_keeps_accepted_prefix_but_never_clears_dirty(
    tmp_path, second, error, published
):
    async def run():
        s = await setup(tmp_path, [page(message(), message("msg_two")), *second])
        async with s.client:
            with pytest.raises(error):
                await reconcile(s)
            assert len(s.sent) == published
            assert all(row["pending_revision"] is None for row in saved(s.index))
            assert db(s, "SELECT scan FROM header") == [(None,)]
            assert_released(s)

    asyncio.run(run())


def test_same_ordered_ids_can_change_body_between_passes_without_snapshot_claim(
    tmp_path,
):
    async def run():
        s = await setup(
            tmp_path, [page(message(text="old")), page(message(text="new"))]
        )
        async with s.client:
            assert (await reconcile(s)).read_complete
            assert s.sent[0][0]["params"]["items"][1]["content"]["text"] == "new"
            assert_released(s)

    asyncio.run(run())


def test_equal_counts_but_different_known_ids_do_not_pass_fingerprint(tmp_path):
    async def run():
        s = await setup(tmp_path, [page(message()), page(message("msg_two"))])
        async with s.client:
            with pytest.raises(OpenCodeIncompleteError):
                await reconcile(s)
            assert len(s.sent) == 1
            assert all(row["pending_revision"] is None for row in saved(s.index))
            assert_released(s)

    asyncio.run(run())


def test_page_partition_can_change_without_changing_ordered_id_fingerprint(tmp_path):
    async def run():
        s = await setup(
            tmp_path,
            [
                page(message(), cursor="x"),
                page(message("msg_two")),
                page(message(), message("msg_two")),
            ],
        )
        async with s.client:
            result = await reconcile(s)
            assert result.read_complete and result.published_messages == 2
            assert len(s.reads) == 3
            assert_released(s)

    asyncio.run(run())


def test_exact_page_size_is_valid_but_oversized_second_pass_is_not(tmp_path):
    async def run():
        messages = [message("msg_one"), message("msg_two")]
        messages += [message(f"msg_{i}") for i in range(98)]
        s = await setup(tmp_path, [page(*messages)] * 2)
        async with s.client:
            result = await reconcile(s)
            assert result.read_complete and result.published_messages == 100
            s.sent.clear()
            s.script = [page(*messages), page(*messages, message("msg_extra"))]
            with pytest.raises(OpenCodeIncompleteError):
                await reconcile(s)
            assert not s.sent
            assert_released(s)

    asyncio.run(run())


def test_partial_mixed_receipts_report_accepted_items_not_whole_message(tmp_path):
    async def run():
        native = message()
        native["content"] = [tool(tool_id=f"tool_{i}") for i in range(101)]
        s = await setup(tmp_path, [page(native)] * 2)
        s.state.response = {
            "accepted": 1,
            "rejected": [
                {"index": 1, "method": "timeline.sync", "code": "unavailable"}
            ],
        }
        async with s.client:
            result = await reconcile(s)
            assert not result.read_complete and result.accepted_items == 100
            assert result.observed_messages == result.attempted_messages == 1
            assert result.published_messages == 0 and result.representation_complete
            assert (
                sum(row["pending_revision"] is not None for row in saved(s.index)) == 2
            )
            assert_released(s)

    asyncio.run(run())


def test_history_retry_hides_removed_part_and_entire_absent_message(tmp_path):
    async def run():
        native = message()
        native["content"].append(tool(tool_id="tool_old"))
        s = await setup(tmp_path, [page(native, message("msg_two"))] * 2)
        async with s.client:
            assert (await reconcile(s)).read_complete
            old_item = s.sent[0][0]["params"]["items"][-1]
            old_message = s.sent[1][0]["params"]["items"]
            s.script = [page(message())] * 2
            result = await reconcile(s)
            assert result.read_complete
            assert result.published_messages == 1 and result.accepted_items == 3
            assert result.missing_candidates == result.attempted_missing_messages == 1
            assert result.published_missing_messages == 1
            assert result.accepted_missing_items == 2
            assert result.skipped_missing_messages == 0
            hidden = s.sent[-2][0]["params"]["items"][-1]
            assert hidden["id"] == old_item["id"]
            assert hidden["content"][PROJECTION_CONTENT_KEY]["hidden"] is True
            assert hidden["revision"] > old_item["revision"]
            missing = s.sent[-1][0]["params"]["items"]
            assert [(i["id"], i["orderSeq"]) for i in missing] == [
                (i["id"], i["orderSeq"]) for i in old_message
            ]
            assert all(i["content"][PROJECTION_CONTENT_KEY]["hidden"] for i in missing)
            assert all(i["source"]["itemType"] == "removedMessage" for i in missing)
            assert all("itemId" not in i["source"] for i in missing)
            assert db(s, "SELECT COUNT(*) FROM messages") == [(2,)]
            assert s.sent[-1][0]["params"]["complete"] is False
            assert_released(s)

    asyncio.run(run())


def test_malformed_second_pass_body_keeps_only_prior_success(tmp_path):
    async def run():
        bad = message("msg_two")
        bad["time"] = {"created": "invalid"}
        s = await setup(tmp_path, [page(message(), bad)] * 2)
        async with s.client:
            with pytest.raises(OpenCodeProtocolError):
                await reconcile(s)
            assert len(s.sent) == 1
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize("lock_name", ["history_lock", "lock"])
def test_event_during_lock_wait_does_not_legitimize_old_read(tmp_path, lock_name):
    async def run():
        s = await setup(tmp_path, [page(message())] * 2)
        lock = getattr(s, lock_name)
        await lock.acquire()
        async with s.client:
            task = asyncio.create_task(reconcile(s))
            for _ in range(100):
                await asyncio.sleep(0)
                if lock_name == "history_lock" or len(s.reads) == 2:
                    break
            changed(s)
            lock.release()
            with pytest.raises(OpenCodeCalibrationChanged):
                await task
            assert not s.sent and not saved(s.index)
            if lock_name == "history_lock":
                assert not s.reads and db(s, "SELECT scan FROM header") == [(None,)]
            assert_released(s)

    asyncio.run(run())


def test_event_at_final_yield_rejects_stable_success_after_receipt_commit(
    tmp_path, monkeypatch
):
    async def run():
        s = await setup(tmp_path, [page(message())] * 2)
        sleep = asyncio.sleep

        async def yielding(delay):
            await sleep(delay)
            if s.sent:
                changed(s)

        monkeypatch.setattr(module.asyncio, "sleep", yielding)
        async with s.client:
            with pytest.raises(OpenCodeCalibrationChanged):
                await reconcile(s)
            assert all(row["pending_revision"] is None for row in saved(s.index))
            assert_released(s)

    asyncio.run(run())


def test_partial_receipt_stops_before_loading_later_page_and_reports_prefix(tmp_path):
    async def run():
        s = await setup(
            tmp_path,
            [
                page(message(), message("msg_two")),
                page(message(), cursor="later"),
                page(message("msg_two")),
            ],
        )
        s.state.response = {
            "accepted": 0,
            "rejected": [
                {"index": 0, "method": "timeline.sync", "code": "unavailable"}
            ],
        }
        async with s.client:
            result = await reconcile(s)
            assert not result.read_complete and result.representation_complete
            assert result.layout_messages == 2
            assert result.observed_messages == result.attempted_messages == 1
            assert result.published_messages == result.accepted_items == 0
            assert len(s.script) == 1 and len(s.reads) == 2
            assert all(row["pending_revision"] is not None for row in saved(s.index))
            assert_released(s)

    asyncio.run(run())


def test_partial_representation_is_separate_from_complete_receipts(tmp_path):
    async def run():
        native = message()
        native["content"] = [{"type": "future-unknown", "data": "opaque"}]
        s = await setup(tmp_path, [page(native)] * 2)
        async with s.client:
            result = await reconcile(s)
            assert result.read_complete and not result.representation_complete
            assert result.published_messages == 1
            assert result.accepted_items >= 1
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize("at", ["first_read", "second_read", "host", "post_ack"])
def test_original_ticket_invalidated_at_async_boundaries(tmp_path, monkeypatch, at):
    async def run():
        s = await setup(tmp_path, [page(message())] * 2)

        async def read_hook():
            if len(s.reads) == (1 if at == "first_read" else 2):
                changed(s)

        async def host_hook(_notifications):
            changed(s)

        if at in {"first_read", "second_read"}:
            s.read_hook = read_hook
        elif at == "host":
            s.state.hook = host_hook
        else:
            original = s.history._publisher._journal.acknowledge

            def acknowledge(*args):
                result = original(*args)
                changed(s)
                return result

            monkeypatch.setattr(
                s.history._publisher._journal, "acknowledge", acknowledge
            )
        async with s.client:
            with pytest.raises(OpenCodeCalibrationChanged):
                await reconcile(s)
            assert_released(s)
            assert len(s.sent) == (1 if at in {"host", "post_ack"} else 0)

    asyncio.run(run())


@pytest.mark.parametrize(
    "kind", ["disconnect", "fence", "same_generation", "new_source", "endpoint"]
)
def test_source_and_connection_changes_after_native_read_reject_old_facts(
    tmp_path, kind
):
    async def run():
        s = await setup(tmp_path, [page(message())] * 2)

        async def mutate():
            if kind == "disconnect":
                s.window.close()
            elif kind == "endpoint":
                s.client._endpoint = OpenCodeEndpoint("http://127.0.0.1:43211")
            elif kind == "fence":
                s.args["identity"].fence()
            elif kind == "same_generation":
                s.args["identity"].fence()
                source = await s.args["identity"].calibrate(TARGET, never_fetch)
                assert source.generation == s.args["source"].generation
                assert source.calibration_id != s.args["source"].calibration_id
            else:
                target = SourceTarget(
                    TARGET.logical_source,
                    ("new", 999, TARGET.connection_generation[2], "2.2.5"),
                )
                pending = await challenge(s.args["identity"], target)
                await s.args["identity"].calibrate(
                    target,
                    never_fetch,
                    confirmation=pending.challenge_token,
                    decision="new",
                )

        s.read_hook = mutate
        async with s.client:
            with pytest.raises((OpenCodeCalibrationChanged, SourceIdentityError)):
                await reconcile(s)
            assert not s.sent
            assert not s.lock.locked() and not s.history_lock.locked()
            assert not s.client._responses

    asyncio.run(run())


def test_scoped_host_error_is_sanitized_and_not_retried(tmp_path):
    async def run():
        s = await setup(tmp_path, [page(message())] * 2)

        async def fail(_notifications):
            raise RuntimeError("private-host-message")

        s.state.hook = fail
        async with s.client:
            with pytest.raises(OpenCodeProjectionUnavailable) as caught:
                await reconcile(s)
            assert "private" not in str(caught.value)
            assert len(s.sent) == 1 and len(s.reads) == 2
            assert_released(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "at", ["history_lock", "first_read", "publication_lock", "host"]
)
def test_cancellation_releases_only_owned_resources_and_retry_is_possible(tmp_path, at):
    async def run():
        s = await setup(tmp_path, [page(message())] * 2)
        entered = asyncio.Event()
        blocked = asyncio.Event()

        async def read_hook():
            entered.set()
            await blocked.wait()

        async def host_hook(_notifications):
            await read_hook()

        if at == "history_lock":
            await s.history_lock.acquire()
        elif at == "publication_lock":
            await s.lock.acquire()
        elif at == "first_read":
            s.read_hook = read_hook
        else:
            s.state.hook = host_hook
        async with s.client:
            task = asyncio.create_task(reconcile(s))
            if at in {"first_read", "host"}:
                await asyncio.wait_for(entered.wait(), 5)
            else:
                for _ in range(100):
                    if at == "history_lock" or len(s.reads) == 2:
                        break
                    await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            if at == "history_lock":
                assert s.history_lock.locked() and not s.reads
                s.history_lock.release()
            elif at == "publication_lock":
                assert s.lock.locked() and not s.sent
                s.lock.release()
            assert_released(s)
            s.read_hook = s.state.hook = None
            s.script = [page(message())] * 2
            assert (await reconcile(s)).read_complete

    asyncio.run(run())


def test_shared_index_history_lock_prevents_second_scanner_overwriting_staging(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path, [page(message())] * 4)
        second = make_history(s)
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold():
            if len(s.reads) == 1:
                entered.set()
                await release.wait()

        s.read_hook = hold
        async with s.client:
            first_task = asyncio.create_task(reconcile(s))
            await asyncio.wait_for(entered.wait(), 5)
            scan = db(s, "SELECT scan FROM header")
            second_task = asyncio.create_task(
                second.reconcile("ses_one", ticket=s.ticket)
            )
            await asyncio.sleep(0)
            assert len(s.reads) == 1 and db(s, "SELECT scan FROM header") == scan
            release.set()
            results = await asyncio.wait_for(asyncio.gather(first_task, second_task), 5)
            assert all(result.read_complete for result in results)
            assert len(s.sent) == 2 and len(s.reads) == 4
            assert_released(s)

    asyncio.run(run())


def test_same_lock_and_wrong_ticket_rejected_without_native_io(tmp_path):
    async def run():
        s = await setup(tmp_path, [])
        async with s.client:
            with pytest.raises(ValueError, match="distinct"):
                make_history(s, history_lock=s.lock)
            with pytest.raises(OpenCodeCalibrationChanged):
                await s.history.reconcile(
                    "ses_one", ticket=s.window.begin_session("ses_other")
                )
            assert not s.reads and not s.sent
            assert not s.history_lock.locked()

    asyncio.run(run())


def test_history_endpoint_check_is_read_only_normalized_and_rejects_old_source(
    tmp_path,
):
    async def run():
        s = await setup(tmp_path, [])
        identity, source = s.args["identity"], s.args["source"]
        async with s.client:
            before = copy.deepcopy(s.kv.values)
            identity.assert_endpoint(source, "http://localhost:43210/")
            for url in [
                "http://127.0.0.1:43211",
                "http://localhost:43210/private?secret",
            ]:
                with pytest.raises(SourceIdentityError) as caught:
                    identity.assert_endpoint(source, url)
                assert "secret" not in str(caught.value)
            identity.assert_current(source)
            assert s.kv.values == before
            target = SourceTarget(
                TARGET.logical_source, ("next", 124, "http://localhost:80/", "2.2.5")
            )
            pending = await challenge(identity, target)
            new = await identity.calibrate(
                target,
                never_fetch,
                confirmation=pending.challenge_token,
                decision="new",
            )
            identity.assert_endpoint(new, "http://127.0.0.1")
            with pytest.raises(SourceIdentityError):
                identity.assert_endpoint(source, "http://127.0.0.1")

    asyncio.run(run())


def test_many_pages_do_not_accumulate_native_bodies_or_persist_them(
    tmp_path, monkeypatch
):
    class TrackedMessage(dict):
        pass

    async def run():
        count = 35
        s = await setup(tmp_path, [])
        refs, peak = [], [0]
        original_read = s.client.read_json

        # Native JSON decoder results are annotated only to observe lifetime;
        # all actual HTTP requests, envelopes and bounds still use the client.
        async def tracked_read(path, params=None):
            result = await original_read(path, params)
            result["data"] = [TrackedMessage(row) for row in result["data"]]
            refs.extend(weakref.ref(row) for row in result["data"])
            gc.collect()
            peak[0] = max(peak[0], sum(ref() is not None for ref in refs))
            return result

        monkeypatch.setattr(s.client, "read_json", tracked_read)
        values = [
            page(
                message(
                    "msg_one" if i == 0 else "msg_two" if i == 1 else f"msg_{i}",
                    text="do-not-persist-body",
                ),
                cursor=str(i + 1) if i + 1 < count else None,
            )
            for i in range(count)
        ]
        s.script = values * 2
        async with s.client:
            result = await reconcile(s)
            assert result.read_complete and result.published_messages == count
            gc.collect()
            assert sum(ref() is not None for ref in refs) == 0
            assert peak[0] <= 3
            assert b"do-not-persist-body" not in s.index.path.read_bytes()
            assert "do-not-persist-body" not in json.dumps(s.kv.values)
            assert_released(s)

    asyncio.run(run())
