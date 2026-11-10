from __future__ import annotations

import asyncio
import copy
import inspect
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from test_opencode_session_sync import NATIVE_ID, PATHS
from test_opencode_session_sync import setup as session_setup

from connector.runtime_protocol import RuntimeInstanceSpec
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.instance_models import RuntimeSourceKey
from connector.runtimes.opencode.checkpoints import CHECKPOINT_KEY
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.identity import (
    SOURCE_IDENTITY_KEY,
    SourceIdentityError,
)
from connector.runtimes.opencode.session_sync import (
    OpenCodeCalibrationChanged,
    SessionReconciler,
)


class ScopedHost(RuntimeInstanceHost):
    @property
    def connector_id(self):
        return getattr(self.base, "connector_override", self.base.connector_id)

    @property
    def session_namespace(self):
        return getattr(self.base, "namespace_override", super().session_namespace)


async def setup(*, read_hook=None):
    kv, identity, source, base, window, client, _, requests = await session_setup(
        read_hook=read_hook
    )
    host = ScopedHost(base, RuntimeInstanceSpec("rti_fixture", "opencode", "Open"))
    lock = asyncio.Lock()
    sync = SessionReconciler(
        client=client,
        host=host,
        identity=identity,
        source=source,
        window=window,
        runtime_id="rti_fixture",
        publication_lock=lock,
    )
    return SimpleNamespace(
        kv=kv,
        identity=identity,
        source=source,
        base=base,
        host=host,
        window=window,
        client=client,
        sync=sync,
        lock=lock,
        requests=requests,
        ticket=window.begin_session(NATIVE_ID),
    )


async def reconcile(s, **kwargs):
    return await s.sync.reconcile(NATIVE_ID, **{"ticket": s.ticket, **kwargs})


def changed(s):
    s.window.append({"type": "test.changed", "data": {}}, session_id=NATIVE_ID)


def pending(s):
    row = s.kv.values[CHECKPOINT_KEY]["entries"][0]
    assert row["acked"] == {}
    assert set(row["pending"]) == {"meta", "source", "state"}


def released(s):
    assert not s.sync._lock.locked() and not s.lock.locked()
    assert not s.client._responses
    assert s.window.runtime_dirty


def test_provided_original_ticket_is_not_replaced_and_guards_all_reads(monkeypatch):
    async def run():
        s = await setup()
        checks = 0

        def guard():
            nonlocal checks
            checks += 1

        def forbidden(_):
            raise AssertionError("must not replace the original ticket")

        monkeypatch.setattr(s.window, "begin_session", forbidden)
        async with s.client:
            result = await reconcile(s, guard=guard)
            assert result.ticket is s.ticket and result.projections_acknowledged
            assert s.window.is_current(s.ticket)
            assert s.sync._publication_lock is s.lock and checks >= 10
            assert s.requests == list(PATHS)
            released(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["copy", "other_session", "inventory", "stale"])
def test_invalid_original_ticket_has_no_reads_or_replacement(kind):
    async def run():
        s = await setup()
        ticket = replace(s.ticket)
        if kind == "other_session":
            ticket = s.window.begin_session("ses_other")
        elif kind == "inventory":
            ticket = s.window.begin_inventory()
        elif kind == "stale":
            ticket = s.ticket
            s.ticket = s.window.begin_session(NATIVE_ID)
        async with s.client:
            with pytest.raises(OpenCodeCalibrationChanged):
                await reconcile(s, ticket=ticket)
            assert not s.requests and CHECKPOINT_KEY not in s.kv.values
            assert s.window.is_current(s.ticket)
            released(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["noncallable", "return", "async", "without_ticket"])
def test_invalid_guard_cannot_revoke_ticket_or_start_native_get(kind):
    async def run():
        s = await setup()
        returned = []

        async def asynchronous():
            raise AssertionError("must not execute asynchronous guard")

        def async_guard():
            value = asynchronous()
            returned.append(value)
            return value

        guard = {
            "noncallable": False,
            "return": lambda: True,
            "async": async_guard,
            "without_ticket": lambda: None,
        }[kind]
        async with s.client:
            with pytest.raises(TypeError if kind == "noncallable" else ValueError):
                await reconcile(
                    s,
                    guard=guard,
                    **({"ticket": None} if kind == "without_ticket" else {}),
                )
            assert not s.requests and s.window.is_current(s.ticket)
            assert CHECKPOINT_KEY not in s.kv.values
            assert all(
                inspect.getcoroutinestate(value) == inspect.CORO_CLOSED
                for value in returned
            )
            released(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["ticket", "endpoint", "host"])
def test_synchronous_guard_invalidating_its_own_fence_cannot_commit_ack(kind):
    async def run():
        s = await setup()

        def guard():
            if not s.base.sent:
                return
            if kind == "ticket":
                changed(s)
            elif kind == "endpoint":
                s.client._endpoint = OpenCodeEndpoint(s.client.endpoint.url)
            else:
                s.base.namespace_override = "changed"

        async with s.client:
            with pytest.raises(OpenCodeCalibrationChanged):
                await reconcile(s, guard=guard)
            pending(s)
            assert not s.kv.values[SOURCE_IDENTITY_KEY]["anchors"]
            released(s)

    asyncio.run(run())


@pytest.mark.parametrize("lock_name", ["_lock", "_publication_lock"])
@pytest.mark.parametrize("action", ["change", "cancel"])
def test_original_ticket_waiting_lock_is_not_rebased_and_keeps_external_lock(
    lock_name, action
):
    async def run():
        s = await setup()
        lock = getattr(s.sync, lock_name)
        await lock.acquire()
        async with s.client:
            entered = asyncio.Event()
            task = asyncio.create_task(reconcile(s, guard=entered.set))
            await asyncio.wait_for(entered.wait(), 5)
            for _ in range(100):
                if lock_name == "_lock" or len(s.requests) == 5:
                    break
                await asyncio.sleep(0)
            assert len(s.requests) == (0 if lock_name == "_lock" else 5)
            if action == "change":
                changed(s)
                lock.release()
                with pytest.raises(OpenCodeCalibrationChanged):
                    await task
            else:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert lock.locked()
                lock.release()
            assert not s.base.sent and CHECKPOINT_KEY not in s.kv.values
            released(s)

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["read", "host"])
@pytest.mark.parametrize("kind", ["client", "endpoint", "origin", "limits", "closed"])
def test_original_native_objects_changed_at_await_prevent_followup_or_ack(phase, kind):
    async def run():
        async def read_hook(*_):
            await mutate()

        s = await setup(read_hook=read_hook if phase == "read" else None)
        replacement = OpenCodeClient(
            s.client.endpoint, transport=httpx.MockTransport(lambda _: None)
        )

        async def mutate():
            if kind == "client":
                s.sync._client = replacement
            elif kind == "endpoint":
                s.client._endpoint = OpenCodeEndpoint(s.client.endpoint.url)
            elif kind == "origin":
                s.client._endpoint = OpenCodeEndpoint("http://127.0.0.1:43211")
            elif kind == "limits":
                s.client.limits = replace(s.client.limits)
            else:
                await s.client.aclose()

        if phase == "host":
            s.base.hook = mutate
        async with s.client, replacement:
            with pytest.raises((OpenCodeCalibrationChanged, SourceIdentityError)):
                await reconcile(s)
            if phase == "read":
                assert len(s.requests) == 1 and not s.base.sent
                assert CHECKPOINT_KEY not in s.kv.values
            else:
                assert len(s.base.sent) == 1
                pending(s)
            assert not s.kv.values[SOURCE_IDENTITY_KEY]["anchors"]
            released(s)

    asyncio.run(run())


@pytest.mark.parametrize(
    "field", ["connector", "type", "id", "source", "namespace", "object"]
)
def test_original_scoped_host_and_all_five_fields_are_checked_before_ack(field):
    async def run():
        s = await setup()

        async def mutate():
            if field in {"type", "id"}:
                instance = RuntimeInstanceSpec(
                    "rti_other" if field == "id" else "rti_fixture",
                    "codex" if field == "type" else "opencode",
                    "Other",
                )
                object.__setattr__(s.host, "instance", instance)
            elif field == "source":
                object.__setattr__(
                    s.host, "source_key", RuntimeSourceKey("source", "changed")
                )
            elif field == "connector":
                s.base.connector_override = "other-connector"
            elif field == "namespace":
                s.base.namespace_override = "other-namespace"
            else:
                s.sync._host = replace(s.host)

        s.base.hook = mutate
        async with s.client:
            with pytest.raises((OpenCodeCalibrationChanged, ValueError)):
                await reconcile(s)
            pending(s)
            assert not s.kv.values[SOURCE_IDENTITY_KEY]["anchors"]
            released(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["ticket", "endpoint", "limits", "cancel"])
def test_anchor_wait_is_not_claimed_atomic_with_projection_checkpoint(kind):
    async def run():
        s = await setup()
        entered = asyncio.Event()

        async def block_anchor():
            await s.identity._lock.acquire()
            entered.set()

        s.base.hook = block_anchor
        async with s.client:
            task = asyncio.create_task(reconcile(s))
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.sleep(0)
            if kind == "cancel":
                task.cancel()
            elif kind == "ticket":
                changed(s)
            elif kind == "endpoint":
                s.client._endpoint = OpenCodeEndpoint(s.client.endpoint.url)
            else:
                s.client.limits = replace(s.client.limits)
            if kind == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert not s.kv.values[SOURCE_IDENTITY_KEY]["anchors"]
                s.identity._lock.release()
            else:
                s.identity._lock.release()
                with pytest.raises(OpenCodeCalibrationChanged):
                    await task
                # This stores previously strict-accepted immutable creation facts,
                # not current-ticket/session-clean evidence.
                assert s.kv.values[SOURCE_IDENTITY_KEY]["anchors"][0]["id"] == NATIVE_ID
            pending(s)
            released(s)

    asyncio.run(run())


def test_shared_publication_lock_allows_reads_but_serializes_strict_host_sends():
    async def run():
        first, second = await setup(), await setup()
        second.sync = SessionReconciler(
            client=second.client,
            host=second.host,
            identity=second.identity,
            source=second.source,
            window=second.window,
            runtime_id="rti_fixture",
            publication_lock=first.lock,
        )
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold():
            assert first.lock.locked()
            entered.set()
            await release.wait()

        first.base.hook = hold
        async with first.client, second.client:
            one = asyncio.create_task(reconcile(first))
            await asyncio.wait_for(entered.wait(), 5)
            two = asyncio.create_task(reconcile(second))
            for _ in range(100):
                if len(second.requests) == 5:
                    break
                await asyncio.sleep(0)
            assert len(second.requests) == 5 and not second.base.sent
            assert CHECKPOINT_KEY not in second.kv.values
            release.set()
            results = await asyncio.wait_for(asyncio.gather(one, two), 5)
            assert all(result.projections_acknowledged for result in results)
            released(first)
            released(second)

    asyncio.run(run())


def test_later_stale_response_preserves_prior_accepted_checkpoint_facts():
    async def run():
        s = await setup()
        async with s.client:
            assert (await reconcile(s)).projections_acknowledged
            old = copy.deepcopy(s.kv.values[CHECKPOINT_KEY]["entries"][0]["acked"])

            async def mutate():
                s.client._endpoint = OpenCodeEndpoint(s.client.endpoint.url)

            s.base.hook = mutate
            with pytest.raises(OpenCodeCalibrationChanged):
                await reconcile(s)
            row = s.kv.values[CHECKPOINT_KEY]["entries"][0]
            assert row["acked"] == old
            assert set(row["pending"]) == {"meta", "source", "state"}
            released(s)

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["budget", "closed"])
def test_invalid_standalone_client_is_rejected_without_revoking_other_ticket(kind):
    async def run():
        s = await setup()
        async with s.client:
            if kind == "closed":
                await s.client.aclose()
            else:
                s.client.limits = replace(
                    s.client.limits, max_json_bytes=8 * 1024 * 1024 + 1
                )
            with pytest.raises(
                OpenCodeCalibrationChanged if kind == "closed" else ValueError
            ):
                await s.sync.reconcile(NATIVE_ID)
            assert s.window.is_current(s.ticket) and not s.requests
            assert CHECKPOINT_KEY not in s.kv.values
            released(s)

    asyncio.run(run())
