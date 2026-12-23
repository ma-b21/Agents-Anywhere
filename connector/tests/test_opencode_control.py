from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import RuntimeConflictError, RuntimeInvalidRequestError
from connector.runtimes.opencode.client import OpenCodeClient, OpenCodeClientLimits
from connector.runtimes.opencode.control import OpenCodeControl
from connector.runtimes.opencode.control_store import (
    KEY,
    ControlStorageError,
    ControlStore,
)
from connector.runtimes.opencode.endpoint import OpenCodeEndpoint
from connector.runtimes.opencode.identity import (
    SourceIdentityError,
    SourceIdentityStore,
    SourceTarget,
)
from connector.runtimes.opencode.timeline import project_native_message


class Native:
    def __init__(self):
        self.sessions, self.inboxes, self.messages = {}, {}, {}
        self.writes = []
        self.mode = "ok"
        self.running = False
        self.interrupted = True
        self.callback = None
        self.selection_mode = "ok"
        self.interrupt_callback = None

    async def handle(self, request):
        path = request.url.path
        if request.method == "POST":
            body = json.loads(request.content)
            self.writes.append((path, body, dict(request.url.params)))
            if path == "/api/session":
                native = body["id"]
                self.sessions[native] = {
                    "id": native,
                    "time": {"created": 1, "updated": 2},
                    "location": body["location"],
                    **{
                        k: v
                        for k, v in body.items()
                        if k in ("title", "agent", "model")
                    },
                }
                if self.mode == "create-timeout":
                    raise httpx.ReadTimeout("synthetic-private-error")
                return httpx.Response(200, json={"data": self.sessions[native]})
            native = path.split("/")[3]
            if path.endswith("/prompt"):
                if self.callback:
                    await self.callback()
                if self.mode == "reject":
                    return httpx.Response(400, json={"private": "never echo"})
                item = {
                    "id": body["id"],
                    "sessionID": native,
                    "type": "user",
                    "time": {"created": 3},
                    "payload": {"text": body["text"]},
                    "delivery": body["delivery"],
                }
                if self.mode != "timeout-absent":
                    self.inboxes.setdefault(native, []).append(item)
                if self.mode.startswith("timeout"):
                    raise httpx.ReadTimeout("synthetic-private-error")
                if self.mode == "malformed":
                    return httpx.Response(200, json={"data": {"id": body["id"]}})
                return httpx.Response(200, json={"data": item})
            if path.endswith("/interrupt"):
                if self.interrupt_callback:
                    await self.interrupt_callback()
                return httpx.Response(200, json={"interrupted": self.interrupted})
            key = path.split("/")[-1]
            if self.selection_mode != "ignored":
                self.sessions[native][key] = body[key]
            if self.selection_mode == "timeout":
                raise httpx.ReadTimeout("selection-private")
            return httpx.Response(204)
        if path == "/api/session/active":
            return httpx.Response(
                200,
                json={
                    "data": {k: {"type": "running"} for k in self.sessions}
                    if self.running
                    else {}
                },
            )
        native = path.split("/")[3]
        if path.endswith("/message"):
            values = list(reversed(list(self.messages.values())))
            if request.url.params.get("type") == "user":
                values = [v for v in values if v["type"] == "user"]
            return httpx.Response(
                200,
                json={
                    "data": values[: int(request.url.params.get("limit", "100"))],
                    "cursor": {"next": None},
                },
            )
        if "/message/" in path:
            msg = path.split("/")[-1]
            data = self.messages.get(msg)
        elif path.endswith("/inbox"):
            data = self.inboxes.get(native, [])
        elif path.endswith(("/permission", "/form")):
            data = []
        else:
            data = self.sessions.get(native)
        return httpx.Response(404 if data is None else 200, json={"data": data})


async def rig(tmp_path, native=None):
    native = native or Native()
    identity = SourceIdentityStore(
        JsonKeyValueStore(tmp_path / "kv.json"), owner="test/rti"
    )
    target = SourceTarget("test", (None, 1, "http://127.0.0.1:4096", "2.2.6"))

    async def anchor(key):
        return native.sessions.get(key)

    try:
        source = await identity.calibrate(target, anchor)
    except SourceIdentityError as exc:
        source = await identity.calibrate(
            target, anchor, decision="new", confirmation=exc.challenge_token
        )
    client = OpenCodeClient(
        OpenCodeEndpoint("http://127.0.0.1:4096"),
        transport=httpx.MockTransport(native.handle),
    )
    requests = []
    control = OpenCodeControl(
        client=client,
        identity=identity,
        source=source,
        runtime_id="rti",
        guard=lambda: identity.assert_current(source),
        request=requests.append,
    )
    return control, native, requests


async def create(control, tmp_path, **kwargs):
    return await control.create(
        "aa", "hello", cwd=str(tmp_path), client_message_id="client1", **kwargs
    )


def test_create_binding_message_identity_and_no_text_in_journal(tmp_path):
    async def run():
        c, n, requests = await rig(tmp_path)
        result = await create(c, tmp_path)
        assert result.ok and result.result["created"] and result.result["accepted"]
        native = result.result["externalSessionId"]
        msg = result.result["nativeMessageId"]
        assert c.identity.session_id(c.source, native) == "aa"
        assert c.store.native_for(c.source.generation, "aa") == native
        assert n.writes[1][1] == {
            "id": msg,
            "text": "hello",
            "delivery": "queue",
            "resume": True,
        }
        projected = project_native_message(
            {"id": msg, "type": "user", "text": "hello", "time": {"created": 3}},
            native_session_id=native,
            identity=c.identity,
            source=c.source,
            runtime_id="rti",
            first_order_seq=0,
            revision=1,
        )
        assert projected.items[0].session_id == "aa"
        assert projected.items[0].source["clientMessageId"] == "client1"
        assert "hello" not in (tmp_path / "kv.json").read_text(encoding="utf-8")
        assert requests == [native, native]
        await c.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["timeout-admitted", "timeout-absent", "malformed"])
def test_uncertain_admission_only_queries_on_retry_even_after_restart(tmp_path, mode):
    async def run():
        c, n, _ = await rig(tmp_path)
        n.mode = mode
        result = await create(c, tmp_path)
        assert not result.ok and result.result["created"]
        native = result.result["externalSessionId"]
        assert result.result["deliveryStatus"] == "unknown"
        await c.client.aclose()
        c2, _, _ = await rig(tmp_path, n)
        n.mode = "ok"
        retry = await c2.send("aa", native, "hello", client_message_id="client1")
        assert len(n.writes) == 2
        assert retry.ok == (mode != "timeout-absent")
        await c2.client.aclose()

    asyncio.run(run())


def test_recovery_after_inbox_delivered_uses_exact_user_message_id(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        n.mode = "timeout-admitted"
        result = await create(c, tmp_path)
        msg = result.result["inboxId"]
        n.inboxes.clear()
        n.messages[msg] = {"id": msg, "type": "user", "text": "hello"}
        retry = await c.send(
            "aa",
            result.result["externalSessionId"],
            "hello",
            client_message_id="client1",
        )
        assert retry.ok and len(n.writes) == 2
        await c.client.aclose()

    asyncio.run(run())


def test_create_timeout_does_not_duplicate_native_or_lose_platform_binding(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        n.mode = "create-timeout"
        first = await create(c, tmp_path)
        assert not first.ok and not first.result["created"]
        native = first.result["externalSessionId"]
        assert c.identity.session_id(c.source, native) == "aa"
        n.mode = "ok"
        second = await create(c, tmp_path)
        assert second.ok and second.result["created"]
        assert [p for p, _, _ in n.writes].count("/api/session") == 1
        with pytest.raises(RuntimeConflictError):
            await c.create(
                "aa-other", "hello", cwd=str(tmp_path), client_message_id="client1"
            )
        await c.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["ok", "reject", "timeout-absent"])
def test_reused_client_id_changed_input_is_rejected_without_any_write(tmp_path, mode):
    async def run():
        c, n, _ = await rig(tmp_path)
        n.mode = mode
        result = await create(c, tmp_path)
        with pytest.raises(RuntimeConflictError):
            await c.send(
                "aa",
                result.result["externalSessionId"],
                "changed",
                client_message_id="client1",
            )
        assert len(n.writes) == 2
        await c.client.aclose()

    asyncio.run(run())


def test_first_prompt_rejected_preserves_session_and_new_message_can_retry(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        n.mode = "reject"
        result = await create(c, tmp_path)
        assert not result.ok and result.result["created"]
        n.mode = "ok"
        retry = await c.send("aa", None, "hello", client_message_id="client2")
        assert retry.ok
        assert n.writes[1][1]["id"] != n.writes[2][1]["id"]
        await c.client.aclose()

    asyncio.run(run())


def test_imported_session_requires_explicit_takeover_release_never_interrupts(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        native = "ses_import"
        n.sessions[native] = {
            "id": native,
            "time": {"created": 1, "updated": 2},
            "location": {"directory": str(tmp_path)},
        }
        aa = c.identity.session_id(c.source, native)
        with pytest.raises(RuntimeConflictError):
            await c.send(aa, native, "hello", client_message_id="i1")
        result = await c.takeover(aa, native, True)
        assert result.result["releaseStatus"] == "retained"
        await c.takeover(aa, native, False)
        with pytest.raises(RuntimeConflictError):
            await c.interrupt(aa)
        assert n.writes == []
        await c.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("interrupted", [True, False])
def test_interrupt_false_and_true_are_not_idle_facts(tmp_path, interrupted):
    async def run():
        c, n, requests = await rig(tmp_path)
        await create(c, tmp_path)
        n.interrupted = interrupted
        result = await c.interrupt("aa")
        assert result.result["interrupted"] is interrupted
        assert result.result["status"] == "stopping"
        assert n.writes[-1][2] == {"resume": "false"}
        assert requests
        await c.client.aclose()

    asyncio.run(run())


def test_steer_requires_process_owned_execution_and_never_queues_implicitly(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        result = await create(c, tmp_path)
        native = result.result["externalSessionId"]
        n.inboxes.clear()
        n.sessions[native]["time"]["busy"] = 10
        with pytest.raises(RuntimeConflictError):
            await c.send(
                "aa", native, "steer", client_message_id="s1", delivery="steer"
            )
        n.running = True
        # Only now simulate the first AA inbox input being delivered/executed.
        msg = result.result["inboxId"]
        n.messages[msg] = {"id": msg, "type": "user", "text": "hello"}
        await c.takeover("aa", native, True)
        result = await c.send(
            "aa", native, "steer", client_message_id="s1", delivery="steer"
        )
        assert result.ok and n.writes[-1][1]["delivery"] == "steer"
        with pytest.raises(RuntimeConflictError):
            await c.send("aa", native, "queue", client_message_id="q1")
        await c.client.aclose()

    asyncio.run(run())


def test_cancel_after_post_is_journaled_and_never_automatically_replayed(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)

        async def cancel():
            raise asyncio.CancelledError()

        n.callback = cancel
        with pytest.raises(asyncio.CancelledError):
            await create(c, tmp_path)
        n.callback = None
        retry = await c.send("aa", None, "hello", client_message_id="client1")
        assert not retry.ok and retry.result["deliveryStatus"] == "unknown"
        assert len(n.writes) == 2
        assert c._locks == {}
        await c.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,value",
    [
        ("attachments", (object(),)),
        ("client_message_id", None),
        ("content", ""),
        ("runtime_options", {"unsafe": True}),
    ],
)
def test_invalid_inputs_fail_before_any_native_write(tmp_path, field, value):
    async def run():
        c, n, _ = await rig(tmp_path)
        kwargs = {
            "content": "hello",
            "client_message_id": "c1",
            "cwd": str(tmp_path),
            field: value,
        }
        with pytest.raises(RuntimeInvalidRequestError):
            await c.create("aa", **kwargs)
        assert not n.writes
        await c.client.aclose()

    asyncio.run(run())


def test_source_fence_and_changed_native_created_stamp_block_writes(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        result = await create(c, tmp_path)
        n.sessions[result.result["externalSessionId"]]["time"]["created"] = 99
        with pytest.raises(RuntimeConflictError):
            await c.interrupt("aa")
        c.identity.fence()
        with pytest.raises(SourceIdentityError):
            await c.interrupt("aa")
        assert len(n.writes) == 2
        await c.client.aclose()

    asyncio.run(run())


def test_reconcile_create_is_get_only_even_after_revocation_or_missing_journal(
    tmp_path,
):
    async def run():
        c, n, _ = await rig(tmp_path)
        options = {"reconcileOnly": True}
        assert not (await create(c, tmp_path, runtime_options=options)).ok
        assert not n.writes
        n.mode = "timeout-admitted"
        first = await create(c, tmp_path)
        native = first.result["externalSessionId"]
        await c.takeover("aa", native, False)
        result = await create(c, tmp_path, runtime_options=options)
        assert result.ok
        assert not c.store.binding(c.source.generation, native)["takeover"]
        with pytest.raises(RuntimeConflictError):
            await create(c, tmp_path, title="conflict", runtime_options=options)
        assert len(n.writes) == 2
        await c.client.aclose()

    asyncio.run(run())


def test_uncertain_creation_checks_location_and_reserves_first_message_id(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        n.mode = "create-timeout"
        native = (await create(c, tmp_path)).result["externalSessionId"]
        n.mode = "ok"
        await c.takeover("aa", native, True)
        with pytest.raises(RuntimeConflictError):
            await c.send("aa", native, "changed", client_message_id="client1")
        n.sessions[native]["location"]["directory"] = str(tmp_path / "different")
        with pytest.raises(RuntimeConflictError):
            await create(c, tmp_path, runtime_options={"reconcileOnly": True})
        assert len(n.writes) == 1
        await c.client.aclose()

    asyncio.run(run())


def test_control_storage_corruption_and_write_failure_are_closed(tmp_path, monkeypatch):
    kv = JsonKeyValueStore(tmp_path / "bad.json")
    kv.set(KEY, {"garbage": "private"})
    with pytest.raises(ControlStorageError, match="requires repair"):
        ControlStore(kv, "test")
    kv.delete(KEY)
    store = ControlStore(kv, "test")

    def fail(*args):
        raise OSError("private-path")

    monkeypatch.setattr(kv, "set", fail)
    with pytest.raises(ControlStorageError):
        store.bind("generation", "ses_test", "aa")
    with pytest.raises(ControlStorageError):
        store.native_for("generation", "aa")


def test_transport_writes_are_bounded_and_do_not_follow_redirects(tmp_path):
    async def run():
        n = Native()
        c = OpenCodeClient(
            OpenCodeEndpoint("http://127.0.0.1:4096"),
            transport=httpx.MockTransport(n.handle),
            limits=OpenCodeClientLimits(max_json_bytes=10),
        )
        with pytest.raises(RuntimeInvalidRequestError):
            await c.write_json("/api/session", {"large": "x" * 100})
        assert n.writes == []
        await c.aclose()

    asyncio.run(run())


def test_create_never_reclaims_a_released_or_imported_binding(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        await create(c, tmp_path)
        native = c.store.native_for(c.source.generation, "aa")
        await c.takeover("aa", native, False)
        with pytest.raises(RuntimeConflictError):
            await create(c, tmp_path)
        with pytest.raises(RuntimeConflictError):
            await c.create(
                "aa", "hello", cwd=str(tmp_path), client_message_id="new-client"
            )
        n.sessions["ses_import"] = {
            "id": "ses_import",
            "time": {"created": 1, "updated": 2},
            "location": {"directory": str(tmp_path)},
        }
        aa = c.identity.session_id(c.source, "ses_import")
        await c.takeover(aa, "ses_import", True)
        with pytest.raises(RuntimeConflictError):
            await c.create(
                aa, "hello", cwd=str(tmp_path), client_message_id="import-client"
            )
        assert len(n.writes) == 2
        await c.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("selection_mode", ["ignored", "timeout"])
def test_selection_unknown_or_unapplied_never_sends_or_replays(
    tmp_path, selection_mode
):
    async def run():
        c, n, _ = await rig(tmp_path)
        await create(c, tmp_path)
        n.inboxes.clear()
        n.selection_mode = selection_mode
        kwargs = {
            "selections": {"model": 'opencode-model:["local","model",null]'},
            "client_message_id": "selected",
        }
        result = await c.send("aa", None, "new", **kwargs)
        assert not result.ok and result.result["phase"] == "selection"
        with pytest.raises(RuntimeConflictError):
            await c.send("aa", None, "new", client_message_id="selected")
        with pytest.raises(RuntimeConflictError):
            await c.send("aa", None, "changed text", **kwargs)
        native = c.store.native_for(c.source.generation, "aa")
        n.sessions[native]["model"] = {"providerID": "external", "id": "new-choice"}
        n.selection_mode = "ok"
        result = await c.send("aa", None, "new", **kwargs)
        assert not result.ok
        assert len(n.writes) == 3  # create, original prompt, one model POST
        assert n.sessions[native]["model"]["providerID"] == "external"
        await c.client.aclose()

    asyncio.run(run())


def test_first_prompt_and_send_retry_share_the_same_selection_fingerprint(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        selection = {"agent": "plan", "model": 'opencode-model:["local","model",null]'}
        result = await create(c, tmp_path, selections=selection)
        retry = await c.send(
            "aa", None, "hello", selections=selection, client_message_id="client1"
        )
        assert result.ok and retry.ok and len(n.writes) == 2
        retry = await c.send("aa", None, "hello", client_message_id="client1")
        assert retry.ok and len(n.writes) == 2
        await c.client.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("transition", ["reminder", "delivery", "queue"])
def test_queue_before_user_history_does_not_grant_or_freeze_control(
    tmp_path, transition
):
    async def run():
        c, n, _ = await rig(tmp_path)
        async with c.client:
            first = await create(c, tmp_path)
            native, msg = first.result["externalSessionId"], first.result["inboxId"]
            n.running = True
            n.sessions[native]["time"]["busy"] = 10
            if transition == "reminder":
                n.inboxes[native].insert(
                    0,
                    {
                        "id": "msg_switch",
                        "type": "synthetic",
                        "delivery": "steer",
                        "sessionID": native,
                    },
                )

            def delivered():
                n.inboxes.clear()
                n.messages[msg] = {"id": msg, "type": "user", "text": "hello"}

            if transition == "delivery":
                original = c.client.inbox
                calls = 0

                async def inbox(key):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        delivered()
                    return await original(key)

                c.client.inbox = inbox
            with pytest.raises(RuntimeConflictError, match="still delivering"):
                await c.interrupt("aa")
            assert not c.store.binding(c.source.generation, native)["frozen"]
            assert len(n.writes) == 2
            delivered()
            assert (await c.interrupt("aa")).ok

    asyncio.run(run())


def test_external_activity_freezes_controls_until_explicit_reconfirmation(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        await create(c, tmp_path)
        native = c.store.native_for(c.source.generation, "aa")
        n.inboxes.clear()
        n.running = True
        n.sessions[native]["time"]["busy"] = 10
        n.messages["msg_external"] = {
            "id": "msg_external",
            "type": "user",
            "text": "native TUI",
        }
        with pytest.raises(RuntimeConflictError):
            await c.interrupt("aa")
        with pytest.raises(RuntimeConflictError):
            await c.send("aa", None, "steer", client_message_id="s1", delivery="steer")
        assert len(n.writes) == 2
        await c.takeover("aa", native, True)
        result = await c.interrupt("aa")
        assert result.ok and len(n.writes) == 3
        await c.client.aclose()

    asyncio.run(run())


def test_interrupt_cancel_and_source_fence_preserves_cancellation(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        await create(c, tmp_path)

        async def cancel():
            c.identity.fence()
            raise asyncio.CancelledError()

        n.interrupt_callback = cancel

        def bad_request(native):
            c.check()

        c.request = bad_request
        with pytest.raises(asyncio.CancelledError):
            await c.interrupt("aa")
        assert not c._locks
        await c.client.aclose()

    asyncio.run(run())


def test_acknowledged_aa_message_can_establish_the_first_execution_baseline(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        created = await create(c, tmp_path)
        native, msg = created.result["externalSessionId"], created.result["inboxId"]
        n.messages[msg] = {"id": msg, "type": "user", "text": "hello"}
        n.inboxes.clear()
        n.running = True
        n.sessions[native]["time"]["busy"] = 10
        assert (
            await c.send(
                "aa", native, "steer", client_message_id="s1", delivery="steer"
            )
        ).ok
        assert not c.store.binding(c.source.generation, native)["frozen"]
        await c.client.aclose()

    asyncio.run(run())


def test_parallel_duplicate_send_has_one_post_and_does_not_leak_locks(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        await create(c, tmp_path)
        n.inboxes.clear()
        results = await asyncio.gather(
            *(
                c.send("aa", None, "same", client_message_id="parallel")
                for _ in range(8)
            )
        )
        assert all(r.ok for r in results)
        assert len(n.writes) == 3 and not c._locks
        await c.client.aclose()

    asyncio.run(run())


def test_journal_capacity_fails_before_any_new_post(tmp_path, monkeypatch):
    import connector.runtimes.opencode.control_store as module

    async def run():
        c, n, _ = await rig(tmp_path)
        await create(c, tmp_path)
        n.inboxes.clear()
        monkeypatch.setattr(module, "_MAX_DB_BYTES", 1)
        with pytest.raises(ControlStorageError):
            await c.send("aa", None, "full", client_message_id="full")
        assert len(n.writes) == 2
        await c.client.aclose()

    asyncio.run(run())


def test_matching_agent_is_journaled_before_unknown_model_write(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        await create(c, tmp_path, selections={"agent": "plan"})
        native = c.store.native_for(c.source.generation, "aa")
        n.inboxes.clear()
        n.selection_mode = "timeout"
        kwargs = {
            "selections": {
                "agent": "plan",
                "model": 'opencode-model:["local","model",null]',
            },
            "client_message_id": "choices",
        }
        first = await c.send("aa", None, "new", **kwargs)
        assert not first.ok
        n.sessions[native]["agent"] = "external-agent"
        n.selection_mode = "ok"
        retry = await c.send("aa", None, "new", **kwargs)
        assert not retry.ok and len(n.writes) == 3
        assert n.sessions[native]["agent"] == "external-agent"
        await c.client.aclose()

    asyncio.run(run())


def test_observed_old_aa_message_is_not_new_execution_permission_after_revert(tmp_path):
    async def run():
        c, n, _ = await rig(tmp_path)
        created = await create(c, tmp_path)
        native, old_msg = created.result["externalSessionId"], created.result["inboxId"]
        n.messages[old_msg] = {"id": old_msg, "type": "user", "text": "hello"}
        n.inboxes.clear()
        # First input's execution is observed and completes.
        n.sessions[native]["time"].update(busy=10, idle=11)
        second = await c.send("aa", None, "second", client_message_id="second")
        second_msg = second.result["inboxId"]
        n.messages[second_msg] = {"id": second_msg, "type": "user", "text": "second"}
        n.inboxes.clear()
        n.sessions[native]["time"].update(busy=20, idle=21)
        third = await c.send("aa", None, "third", client_message_id="third")
        assert third.ok
        # Native reverted to an older already-observed AA message, then starts
        # executing independently: old admitted content is not a new AA intent.
        del n.messages[second_msg]
        n.sessions[native]["time"]["busy"] = 30
        n.running = True
        with pytest.raises(RuntimeConflictError):
            await c.interrupt("aa")
        assert len(n.writes) == 4
        await c.client.aclose()

    asyncio.run(run())
