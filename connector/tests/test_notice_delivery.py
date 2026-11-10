from __future__ import annotations

import asyncio
import copy
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol.instance_binding import RuntimeInstanceHost
from connector.runtime_protocol.instance_models import (
    RuntimeInstanceSpec,
    RuntimeSourceKey,
)
from connector.runtime_protocol.notice_delivery import (
    NoticeDeliveryProtocolError,
    canonical_json,
    delivery_request,
    request_digest,
    validate_delivery_response,
)
from connector.runtime_protocol.notice_outbox import (
    NoticeOutboxIdentityConflict,
    NoticeOutboxResyncRequired,
    ReliableNoticeOutbox,
)
from connector.server.auth import ConnectorAuthenticationError
from connector.server.errors import ConnectorNetworkError
from connector.server.notice_delivery import ConnectorNoticeDeliveryClient
from connector.server.runtime_host import ConnectorRuntimeHost

SCOPE = {
    "runtime": "opencode",
    "runtimeId": "opencode",
    "sessionId": "session",
    "sourceNamespace": "source",
}
LEASE = "a" * 64


def notice(notice_id="n", *, title="Choose", status="open"):
    terminal = status in {"resolved", "closed", "expired", "cancelled", "failed"}
    return {
        "noticeId": notice_id,
        "sessionId": "session",
        "source": {"runtime": "opencode", "runtimeId": "opencode"},
        "type": "interaction",
        "title": title,
        "status": status,
        "revision": 1,
        "responseRequired": not terminal,
        "actions": [] if terminal else [{"actionId": "yes", "label": "Yes"}],
        "blocking": None,
    }


def item(operation="upsert", *, delivery_id="delivery", **changes):
    result = {**SCOPE, "deliveryId": delivery_id, "operation": operation}
    if operation != "admit":
        result["leaseId"] = LEASE
    if operation == "upsert":
        result["notice"] = notice()
    return {**result, **changes}


def receipt(items, *, outcomes=None):
    results = []
    for index, entry in enumerate(items):
        outcome = (
            outcomes[index]
            if outcomes
            else ("published" if entry["operation"] == "upsert" else "admitted")
        )
        result = {
            "index": index,
            "deliveryId": entry["deliveryId"],
            "requestDigest": request_digest(entry),
            "outcome": outcome,
        }
        if outcome == "admitted":
            result["leaseId"] = LEASE
        elif outcome != "rejected":
            result["leaseId"] = entry["leaseId"]
        if outcome == "rejected":
            result["code"] = "reconcile_required"
        results.append(result)
    return {"deliveryVersion": 1, "results": results}


@pytest.mark.parametrize("operation", ["admit", "reset", "upsert"])
def test_canonical_wire_and_receipt(operation):
    entry = item(operation)
    assert delivery_request([entry])["deliveryVersion"] == 1
    assert validate_delivery_response(receipt([entry]), [entry])
    assert request_digest(entry) == request_digest(dict(reversed(list(entry.items()))))
    assert canonical_json({"中文": "路径"}) == '{"中文":"路径"}'.encode()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update(deliveryVersion=True),
        lambda p: p.update(extra=True),
        lambda p: p.update(results=[]),
        lambda p: p["results"][0].update(index=True),
        lambda p: p["results"][0].update(index=1),
        lambda p: p["results"][0].update(deliveryId="other"),
        lambda p: p["results"][0].update(requestDigest="b" * 64),
        lambda p: p["results"][0].update(outcome="accepted"),
        lambda p: p["results"][0].update(outcome=[]),
        lambda p: p["results"][0].update(outcome="admitted", leaseId=LEASE),
        lambda p: p["results"][0].update(outcome="rejected"),
        lambda p: p["results"][0].update(extra=True),
        lambda p: p["results"][0].update(leaseId=None),
        lambda p: p["results"][0].pop("leaseId"),
        lambda p: p["results"][0].update(leaseId="b" * 64),
        lambda p: p["results"][0].update(code=None),
    ],
)
def test_rejects_ambiguous_ack_before_any_checkpoint(mutate):
    entries = [item(), item(delivery_id="second")]
    ack = receipt(entries)
    mutate(ack)
    with pytest.raises(NoticeDeliveryProtocolError):
        validate_delivery_response(ack, entries)


@pytest.mark.parametrize(
    "changes",
    [
        {"runtime": "codex"},
        {"runtimeId": ""},
        {"sourceNamespace": "x" * 257},
        {"deliveryId": "bad id"},
        {"operation": []},
        {"leaseId": None},
        {"extra": True},
        {"notice": {**notice(), "revision": True}},
        {"notice": {**notice(), "revision": 2**53}},
        {"notice": {**notice(), "noticeId": "x" * 257}},
        {"notice": {**notice(), "sessionId": "other"}},
        {"notice": {**notice(), "status": []}},
        {"notice": {**notice(status="resolved"), "responseRequired": True}},
        {"notice": {**notice(), "title": "x" * (128 * 1024)}},
    ],
)
def test_strict_request_limits(changes):
    with pytest.raises(NoticeDeliveryProtocolError):
        delivery_request([item(**changes)])


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), {1: "key"}, {"x": "\ud800"}]
)
def test_rejects_noncanonical_json(value):
    with pytest.raises(NoticeDeliveryProtocolError):
        canonical_json(value)


def test_batch_limits_and_no_null_control_fields():
    with pytest.raises(NoticeDeliveryProtocolError):
        delivery_request([])
    with pytest.raises(NoticeDeliveryProtocolError):
        delivery_request([item(delivery_id=str(index)) for index in range(65)])
    with pytest.raises(NoticeDeliveryProtocolError):
        delivery_request([item(), item()])
    with pytest.raises(NoticeDeliveryProtocolError):
        delivery_request([item("admit", leaseId=None)])


def test_http_refreshes_once_and_preserves_exact_batch():
    async def run():
        calls, tokens = [], []

        async def token(force):
            tokens.append(force)
            return "fresh" if force else "old"

        async def transport(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(401)
            entries = json.loads(request.content)["items"]
            return httpx.Response(
                200, json=receipt(entries, outcomes=["duplicate", "rejected"])
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
            client = ConnectorNoticeDeliveryClient(
                "https://server.test", token, lambda: http, lambda _: http
            )
            result = await client.deliver([item(), item(delivery_id="second")])
        assert tokens == [False, True]
        assert calls[0].content == calls[1].content
        assert calls[1].headers["authorization"] == "Bearer fresh"
        assert calls[1].url.path.endswith("/connector/notice-delivery")
        assert [row["outcome"] for row in result] == ["duplicate", "rejected"]

    asyncio.run(run())


@pytest.mark.parametrize("status", [401, 408, 429, 500, 503])
def test_http_errors_remain_explicit_without_fallback(status):
    async def run():
        calls = []

        async def token(force):
            return "token"

        async def transport(request):
            calls.append(request)
            return httpx.Response(status)

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
            client = ConnectorNoticeDeliveryClient(
                "https://server.test", token, lambda: http, lambda _: http
            )
            with pytest.raises(
                ConnectorAuthenticationError if status == 401 else ConnectorNetworkError
            ):
                await client.deliver([item()])
        assert len(calls) == (2 if status == 401 else 1)

    asyncio.run(run())


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"accepted": 1, "rejected": []},
        {"deliveryVersion": 1, "results": []},
    ],
)
def test_old_or_malformed_server_cannot_ack_delivery(body):
    async def run():
        async def token(force):
            return "token"

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
        ) as http:
            client = ConnectorNoticeDeliveryClient(
                "https://server.test", token, lambda: http, lambda _: http
            )
            with pytest.raises(NoticeDeliveryProtocolError):
                await client.deliver([item()])

    asyncio.run(run())


def test_http_request_error_and_owned_client_cleanup():
    async def run():
        async def token(force):
            return "token"

        async def transport(request):
            raise httpx.ConnectError("offline", request=request)

        http = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        client = ConnectorNoticeDeliveryClient(
            "https://server.test", token, lambda: None, lambda _: http
        )
        with pytest.raises(ConnectorNetworkError):
            await client.deliver([item()])
        assert http.is_closed

    asyncio.run(run())


def make_outbox(tmp_path, deliver, **kwargs):
    return ReliableNoticeOutbox(
        JsonKeyValueStore(tmp_path / "kv.json"),
        "notices",
        session_id="session",
        runtime_id="opencode",
        source_namespace="source",
        deliver=deliver,
        **kwargs,
    )


async def pending(*notices):
    return list(notices)


def test_outbox_persist_before_send_and_restart_forces_native_baseline(tmp_path):
    async def run():
        sent = []

        async def deliver(entries):
            sent.append(copy.deepcopy(entries))
            assert JsonKeyValueStore(tmp_path / "kv.json").get("notices") is not None
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)
        outbox.put(notice())
        with pytest.raises(NoticeOutboxResyncRequired):
            await outbox.drain()
        await outbox.reconcile(lambda: pending(notice()))
        assert (await outbox.drain()).checkpointed == 1
        assert not outbox.snapshot()["entries"]["n"]["dirty"]
        restarted = make_outbox(tmp_path, deliver)
        assert restarted.needs_resync
        with pytest.raises(NoticeOutboxResyncRequired):
            await restarted.drain()
        await restarted.reconcile(lambda: pending(notice()))
        assert (await restarted.drain()).checkpointed == 1
        assert [rows[0]["operation"] for rows in sent] == [
            "admit",
            "reset",
            "upsert",
            "admit",
            "reset",
            "upsert",
        ]

    asyncio.run(run())


def test_outbox_ack_loss_retains_exact_intent_and_duplicate_can_checkpoint(tmp_path):
    async def run():
        attempts = []

        async def deliver(entries):
            if entries[0]["operation"] == "upsert":
                attempts.append(copy.deepcopy(entries))
                if len(attempts) == 1:
                    raise ConnectorNetworkError("ACK lost")
                return receipt(entries, outcomes=["duplicate"])["results"]
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice()))
        with pytest.raises(ConnectorNetworkError):
            await outbox.drain()
        assert outbox.snapshot()["entries"]["n"]["dirty"]
        assert (await outbox.drain()).checkpointed == 1
        assert attempts[0] == attempts[1]

    asyncio.run(run())


def test_outbox_old_ack_cannot_clear_concurrent_newer_revision(tmp_path):
    async def run():
        outbox = None

        async def deliver(entries):
            if entries[0]["operation"] == "upsert":
                outbox.put(notice(title="new title"))
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice()))
        assert (await outbox.drain()).checkpointed == 0
        entry = outbox.snapshot()["entries"]["n"]
        assert (
            entry["dirty"]
            and entry["revision"] == 2
            and entry["notice"]["title"] == "new title"
        )

    asyncio.run(run())


def test_partial_receipts_clear_only_successful_items_and_require_reconcile(tmp_path):
    async def run():
        async def deliver(entries):
            outcomes = (
                ["published", "rejected"]
                if entries[0]["operation"] == "upsert"
                else None
            )
            return receipt(entries, outcomes=outcomes)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice("a"), notice("b")))
        report = await outbox.drain()
        assert report.checkpointed == 1 and report.needs_resync
        entries = outbox.snapshot()["entries"]
        assert not entries["a"]["dirty"] and entries["b"]["dirty"]
        with pytest.raises(NoticeOutboxResyncRequired):
            await outbox.drain()

    asyncio.run(run())


def test_malformed_final_receipt_does_not_checkpoint_first_success(tmp_path):
    async def run():
        async def deliver(entries):
            ack = receipt(entries)["results"]
            if entries[0]["operation"] == "upsert":
                ack[-1]["requestDigest"] = "b" * 64
            return ack

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice("a"), notice("b")))
        before = outbox.snapshot()
        with pytest.raises(NoticeDeliveryProtocolError):
            await outbox.drain()
        assert outbox.snapshot() == before

    asyncio.run(run())


def test_native_reconcile_failure_and_disconnect_never_enable_delivery(tmp_path):
    async def run():
        async def deliver(entries):
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)

        async def failed():
            raise RuntimeError("native offline")

        with pytest.raises(RuntimeError, match="native offline"):
            await outbox.reconcile(failed)
        assert outbox.needs_resync

        async def disconnected():
            outbox.require_reconcile()
            return [notice()]

        with pytest.raises(NoticeOutboxResyncRequired):
            await outbox.reconcile(disconnected)
        assert outbox.needs_resync

    asyncio.run(run())


def test_reconcile_settles_disappeared_pending_and_preserves_concurrent_observation(
    tmp_path,
):
    async def run():
        async def deliver(entries):
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice("missing"), notice("race")))

        async def changed():
            outbox.put(notice("race", title="newer"))
            return [notice("race", title="stale")]

        await outbox.reconcile(changed)
        entries = outbox.snapshot()["entries"]
        assert entries["missing"]["notice"]["status"] == "resolved"
        assert entries["missing"]["notice"]["actions"] == []
        assert entries["race"]["notice"]["title"] == "newer"
        assert all(entry["dirty"] for entry in entries.values())

    asyncio.run(run())


def test_capacity_is_explicit_and_compaction_never_evicts_open(tmp_path):
    async def run():
        async def deliver(entries):
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver, max_notices=2)
        await outbox.reconcile(lambda: pending(notice("open")))
        outbox.put(notice("terminal", status="resolved"))
        with pytest.raises(NoticeOutboxResyncRequired):
            outbox.put(notice("overflow"))
        assert outbox.needs_resync and len(outbox.snapshot()["entries"]) == 2
        assert outbox.compact_settled() == 1
        assert list(outbox.snapshot()["entries"]) == ["open"]
        with pytest.raises(NoticeOutboxResyncRequired):
            await outbox.drain()
        await outbox.reconcile(lambda: pending(notice("open"), notice("overflow")))
        assert not outbox.needs_resync

    asyncio.run(run())


def test_outbox_disk_checkpoint_failure_keeps_dirty_intent(tmp_path, monkeypatch):
    async def run():
        async def deliver(entries):
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice()))
        before = outbox.snapshot()

        def disk_full(*args):
            raise OSError("disk full")

        monkeypatch.setattr(outbox._store, "set", disk_full)
        with pytest.raises(OSError, match="disk full"):
            await outbox.drain()
        assert outbox.snapshot() == before

    asyncio.run(run())


def test_instance_host_binds_identity_strips_turn_ids_and_preserves_legacy_channel():
    async def run():
        delivered, legacy = [], []

        async def send(entries):
            delivered.extend(entries)
            return receipt(entries)["results"]

        async def notify(method, params):
            legacy.append((method, params))

        async def attachment(*args):
            raise AssertionError("not called")

        base = ConnectorRuntimeHost(
            "connector", notify, attachment, notice_delivery=send
        )
        bound = RuntimeInstanceHost(
            base,
            RuntimeInstanceSpec("rti_" + "a" * 32, "opencode", "OpenCode"),
            RuntimeSourceKey("opencode", "native-source"),
        )
        entry = item(
            notice={
                **notice(),
                "source": {"runtime": "codex", "turnId": "secret"},
                "context": {"turn_id": "secret", "safe": True},
            }
        )
        await bound.publish_notice_delivery(
            "opencode", [entry], runtime_id="forged", source_namespace="forged"
        )
        actual = delivered[0]
        assert actual["runtimeId"] == "rti_" + "a" * 32
        assert actual["sourceNamespace"] == bound.session_namespace
        assert actual["notice"]["source"] == {
            "runtime": "opencode",
            "runtimeId": "rti_" + "a" * 32,
        }
        assert actual["notice"]["context"] == {"safe": True}
        assert not legacy
        codex = RuntimeInstanceHost(
            base, RuntimeInstanceSpec("codex", "codex", "Codex")
        )
        with pytest.raises(ValueError):
            await codex.publish_notice_delivery("codex", [item()])
        with pytest.raises(ValueError):
            await bound.publish_notice_delivery("codex", [item()])

    asyncio.run(run())


def test_outbox_batches_are_bounded_without_losing_later_intent(tmp_path):
    async def run():
        sent = []

        async def deliver(entries):
            if entries[0]["operation"] == "upsert":
                sent.append(entries)
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(
            lambda: pending(*(notice(str(index)) for index in range(65)))
        )
        assert (await outbox.drain()).checkpointed == 64
        assert (await outbox.drain()).checkpointed == 1
        assert (await outbox.drain()).checkpointed == 0
        assert [len(batch) for batch in sent] == [64, 1]

    asyncio.run(run())


def test_outbox_byte_limit_never_silently_drops_an_open_notice(tmp_path):
    async def run():
        async def deliver(entries):
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver, max_bytes=2048)
        outbox.put(notice("keep"))
        with pytest.raises(NoticeOutboxResyncRequired):
            outbox.put(notice("oversize", title="x" * 2000))
        assert list(outbox.snapshot()["entries"]) == ["keep"]
        assert outbox.needs_resync

    asyncio.run(run())


def test_oversized_native_baseline_remains_fenced_and_recoverable(tmp_path):
    async def run():
        async def deliver(entries):
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver, max_notices=1)
        outbox.put(notice("keep"))
        with pytest.raises(NoticeOutboxResyncRequired):
            await outbox.reconcile(lambda: pending(notice("keep"), notice("too-many")))
        assert list(outbox.snapshot()["entries"]) == ["keep"]
        assert outbox.needs_resync
        with pytest.raises(NoticeOutboxResyncRequired):
            await outbox.drain()

    asyncio.run(run())


def test_settled_identity_cannot_reopen_even_after_new_lease_reconcile(tmp_path):
    async def run():
        async def deliver(entries):
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice()))
        assert outbox.put(notice(status="resolved")) == 2
        with pytest.raises(NoticeOutboxIdentityConflict):
            outbox.put(notice())
        with pytest.raises(NoticeOutboxIdentityConflict):
            await outbox.reconcile(lambda: pending(notice()))
        assert outbox.needs_resync
        assert outbox.snapshot()["entries"]["n"]["revision"] == 2
        assert outbox.compact_settled() == 1
        assert outbox.snapshot()["facts"]["n"]["revision"] == 2
        restarted = make_outbox(tmp_path, deliver)
        with pytest.raises(NoticeOutboxIdentityConflict):
            await restarted.reconcile(lambda: pending(notice()))
        assert restarted.snapshot()["facts"]["n"]["revision"] == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "field,value",
    [("scope", {}), ("version", True), ("leaseId", "bad"), ("entries", [])],
)
def test_corrupt_or_wrong_scope_outbox_is_not_silently_reset(tmp_path, field, value):
    async def deliver(entries):
        return receipt(entries)["results"]

    outbox = make_outbox(tmp_path, deliver)
    outbox.put(notice())
    state = outbox.snapshot()
    state[field] = value
    JsonKeyValueStore(tmp_path / "kv.json").set("notices", state)
    with pytest.raises(NoticeDeliveryProtocolError):
        make_outbox(tmp_path, deliver)


def test_runtime_host_rejects_callback_partial_receipt_and_default_host_not_supported():
    async def run():
        async def noop(*args):
            return None

        async def invalid(entries):
            return []

        host = ConnectorRuntimeHost("connector", noop, noop, notice_delivery=invalid)
        with pytest.raises(NoticeDeliveryProtocolError):
            await host.publish_notice_delivery("opencode", [item("admit")])
        absent = ConnectorRuntimeHost("connector", noop, noop)
        with pytest.raises(RuntimeError, match="unavailable"):
            await absent.publish_notice_delivery("opencode", [item("admit")])
        with pytest.raises(ValueError, match="OpenCode-only"):
            await host.publish_notice_delivery("codex", [item("admit")])

    asyncio.run(run())


def server_contract_receipt(entries):
    """Cross-check frozen wire against the real standalone server contract.

    The product packages remain independent: only this monorepo test launches
    an isolated interpreter to load the server's dependency-light model file.
    """
    source = (
        Path(__file__).resolve().parents[2]
        / "server"
        / "agent_server"
        / "core"
        / "notice_delivery.py"
    )
    if not source.is_file():
        pytest.skip("Server contract source is available only in the monorepo")
    script = """
import importlib.util, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parents[2]))
from agent_server.core.models import NoticeIn
spec = importlib.util.spec_from_file_location('aa_server_notice_contract', sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
request = module.NoticeDeliveryRequest.model_validate(json.loads(sys.stdin.buffer.read()))
rows = []
for index, item in enumerate(request.items):
    wire = item.wire()
    if item.notice is not None:
        NoticeIn.model_validate(item.notice)
    rows.append(module.NoticeDeliveryResult(
        index=index, deliveryId=item.deliveryId, requestDigest=module.delivery_digest(wire),
        outcome='published' if item.operation == 'upsert' else 'admitted',
        leaseId=item.leaseId if item.operation == 'upsert' else 'a' * 64,
    ))
response = module.NoticeDeliveryResponse(results=rows)
sys.stdout.buffer.write(module.canonical_json(response.model_dump(mode='json', exclude_none=True)).encode('utf-8'))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(source)],
        input=canonical_json(delivery_request(entries)),
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    return json.loads(completed.stdout)


def test_server_contract_digest_matches_unicode_null_nested_json_and_control_wire():
    value = notice(title="选择中文路径 D:/目录/文件.md")
    value["context"] = {
        "optional": None,
        "value": 0,
        "boolean": False,
        "list": [],
        "fraction": 1.25,
    }
    entries = [
        item("admit", delivery_id="admit"),
        item("reset", delivery_id="reset"),
        item(notice=value),
    ]
    ack = server_contract_receipt(entries)
    assert validate_delivery_response(ack, entries) == ack["results"]


def test_outbox_to_instance_host_http_and_real_server_contract_share_bound_digest(
    tmp_path,
):
    async def run():
        received = []

        async def token(force):
            return "token"

        async def transport(request):
            payload = json.loads(request.content)
            received.extend(payload["items"])
            return httpx.Response(200, json=server_contract_receipt(payload["items"]))

        async def noop(*args):
            return None

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as http:
            delivery = ConnectorNoticeDeliveryClient(
                "https://server.test", token, lambda: http, lambda _: http
            )
            base = ConnectorRuntimeHost(
                "connector", noop, noop, notice_delivery=delivery.deliver
            )
            host = RuntimeInstanceHost(
                base,
                RuntimeInstanceSpec("rti_opencode", "opencode", "OpenCode"),
                RuntimeSourceKey("opencode", "注册身份"),
            )
            outbox = ReliableNoticeOutbox(
                JsonKeyValueStore(tmp_path / "kv.json"),
                "bound-notices",
                session_id="session",
                runtime_id="rti_opencode",
                source_namespace=host.session_namespace,
                deliver=lambda rows: host.publish_notice_delivery("opencode", rows),
            )
            native_notice = {
                **notice(),
                "source": {"runtime": "opencode", "turnId": "native-private"},
                "context": {"turn_id": "private", "value": "中文"},
            }
            await outbox.reconcile(lambda: pending(native_notice))
            assert (await outbox.drain()).checkpointed == 1
        sent = received[-1]
        assert sent["runtimeId"] == "rti_opencode"
        assert sent["sourceNamespace"] == host.session_namespace
        assert sent["notice"]["source"]["runtimeId"] == "rti_opencode"
        assert "turnId" not in sent["notice"]["source"]
        assert "turn_id" not in sent["notice"]["context"]
        assert not outbox.snapshot()["entries"]["n"]["dirty"]

    asyncio.run(run())


@pytest.mark.parametrize(
    "operation", ["require_reconcile", "put", "compact_settled", "drain"]
)
def test_any_disk_failure_immediately_fences_old_lease_delivery(
    tmp_path, monkeypatch, operation
):
    async def run():
        sent = []

        async def deliver(entries):
            sent.extend(entries)
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice()))

        def disk_full(*args):
            raise OSError("disk full")

        monkeypatch.setattr(outbox._store, "set", disk_full)
        with pytest.raises(OSError, match="disk full"):
            if operation == "put":
                outbox.put(notice(status="resolved"))
            elif operation == "drain":
                await outbox.drain()
            else:
                getattr(outbox, operation)()
        assert outbox.needs_resync
        before = len(sent)
        with pytest.raises(NoticeOutboxResyncRequired):
            await outbox.drain()
        assert len(sent) == before

    asyncio.run(run())


def test_superseded_ack_never_checkpoints_stale_open_as_published(tmp_path):
    async def run():
        async def deliver(entries):
            outcomes = ["superseded"] if entries[0]["operation"] == "upsert" else None
            return receipt(entries, outcomes=outcomes)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice()))
        report = await outbox.drain()
        assert report.checkpointed == 0 and report.needs_resync
        assert report.superseded[0]["outcome"] == "superseded"
        assert outbox.snapshot()["entries"]["n"]["dirty"]
        with pytest.raises(NoticeOutboxResyncRequired):
            await outbox.drain()

    asyncio.run(run())


def test_compact_facts_are_bounded_and_never_discard_existing_settled_identity(
    tmp_path,
):
    async def run():
        async def deliver(entries):
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver, max_facts=1)
        outbox.put(notice("first", status="resolved"))
        assert outbox.compact_settled() == 1
        outbox.put(notice("second", status="resolved"))
        with pytest.raises(NoticeOutboxResyncRequired):
            outbox.compact_settled()
        state = outbox.snapshot()
        assert state["facts"]["first"]["settled"] is True
        assert state["entries"]["second"]["notice"]["status"] == "resolved"
        assert outbox.needs_resync
        with pytest.raises(NoticeOutboxIdentityConflict):
            outbox.put(notice("first"))

    asyncio.run(run())


def test_revision_watermark_survives_reconnect_compaction_and_restart(tmp_path):
    async def run():
        async def deliver(entries):
            return receipt(entries)["results"]

        outbox = make_outbox(tmp_path, deliver)
        await outbox.reconcile(lambda: pending(notice()))
        assert outbox.put(notice(title="updated")) == 2
        await outbox.reconcile(lambda: pending(notice(title="updated")))
        assert outbox.snapshot()["entries"]["n"]["revision"] == 2
        assert outbox.put(notice(title="updated", status="resolved")) == 3
        outbox.compact_settled()
        restarted = make_outbox(tmp_path, deliver)
        assert restarted.put(notice(title="updated", status="resolved")) == 3
        assert restarted.put(notice(title="new settled text", status="resolved")) == 4
        assert restarted.snapshot()["entries"]["n"]["revision"] == 4

    asyncio.run(run())
