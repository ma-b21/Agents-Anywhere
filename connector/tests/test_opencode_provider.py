from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock

import httpx
import pytest
from test_opencode_client import fixture

from connector.core.json_kv import JsonKeyValueStore
from connector.runtime_protocol import (
    RuntimeConflictError,
    RuntimeHostClient,
    RuntimeInstanceSpec,
    RuntimeInvalidRequestError,
    RuntimeSupervisor,
    RuntimeUnavailableError,
)
from connector.runtimes.opencode.client import OpenCodeClient
from connector.runtimes.opencode.discovery import OpenCodeDiscoveryError
from connector.runtimes.opencode.errors import OpenCodeTransportError
from connector.runtimes.opencode.identity import SourceIdentityError, SourceProbeError
from connector.runtimes.opencode.provider import OpenCodeProvider

ENDPOINT = {"connectionMode": "endpoint", "endpoint": "http://localhost:4096/"}


class Host(RuntimeHostClient):
    def __init__(self, path):
        self.kv = JsonKeyValueStore(path)
        self.publish_runtime_notifications = AsyncMock()
        self.publish_notice_delivery = AsyncMock()

    @property
    def connector_id(self):
        return "conn_test"

    @property
    def runtime_kv(self):
        return self.kv


def test_discovery_and_validation_are_static_and_never_resolve_secrets(tmp_path):
    async def run():
        def forbidden(_endpoint):
            pytest.fail("Validation must not connect")

        provider = OpenCodeProvider(client_factory=forbidden, environment={})
        descriptor = await provider.discover()
        assert descriptor.available and not descriptor.recommended
        assert descriptor.instance_policy == "single" and descriptor.max_instances == 1
        assert descriptor.metadata["synchronizationReady"]
        assert descriptor.metadata["readOnly"] is False
        assert descriptor.metadata["supportedVersion"] == ">=2.2.5 <3.0.0"
        assert descriptor.metadata["protocolBaseline"] == "2.2.5"
        config = await provider.validate_config(
            {**ENDPOINT, "passwordEnv": "MISSING_SECRET"}
        )
        assert config.values["username"] == "opencode"
        assert config.values["endpoint"] == "http://127.0.0.1:4096"
        assert config.values["sourceId"] == "default"
        assert config.values["sourceDecision"] == "none"
        assert "password" not in config.values
        assert config.metadata["synchronizationReady"]
        assert config.metadata["readOnly"] is False
        discovery = await provider.validate_config(
            {"registrationFile": str(tmp_path / "not-running.json")}
        )
        assert discovery.values["connectionMode"] == "discovery"
        assert discovery.values["registrationFile"] == str(
            (tmp_path / "not-running.json").resolve()
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    ("flag", "read_only"),
    [(None, False), ("1", False), ("0", True), ("", True), ("bad", True)],
)
def test_write_policy_matches_discovery_and_config(monkeypatch, flag, read_only):
    key = "AGENT_CONNECTOR_OPENCODE_ENABLE_WRITES"
    if flag is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, flag)

    async def run():
        provider = OpenCodeProvider()
        assert (await provider.discover()).metadata["readOnly"] is read_only
        assert (await provider.validate_config(ENDPOINT)).metadata[
            "readOnly"
        ] is read_only
        # An isolated environment must never inherit the operator's setting.
        isolated = OpenCodeProvider(environment={})
        assert (await isolated.discover()).metadata["readOnly"] is False

    asyncio.run(run())


@pytest.mark.parametrize(
    "values",
    [
        {"password": "synthetic-private-password"},
        {"endpoint": "http://127.0.0.1:4096"},
        {"connectionMode": "endpoint"},
        {**ENDPOINT, "registrationFile": "D:/fake.json"},
        {**ENDPOINT, "endpoint": "http://remote.invalid"},
        {**ENDPOINT, "username": "test"},
        {**ENDPOINT, "username": "a:b", "passwordEnv": "SECRET"},
        {**ENDPOINT, "passwordEnv": "bad-name"},
        {**ENDPOINT, "sourceId": "invalid/id"},
        {**ENDPOINT, "sourceDecision": "new"},
        {**ENDPOINT, "sourceConfirmation": "a" * 64},
        {**ENDPOINT, "sourceDecision": "new", "sourceConfirmation": "x" * 64},
        {**ENDPOINT, "sourceDecision": "new", "sourceConfirmation": "a" * 63},
        {"registrationFile": "relative.json"},
        {"sourceId": "manual-in-discovery"},
        {"passwordEnv": "SECRET"},
        {"username": "test"},
    ],
)
def test_invalid_public_configuration_does_not_echo_input(values):
    async def run():
        with pytest.raises(
            (RuntimeInvalidRequestError, OpenCodeDiscoveryError)
        ) as caught:
            await OpenCodeProvider(environment={}).validate_config(values)
        assert "synthetic-private-password" not in str(caught.value)

    asyncio.run(run())


def test_resource_identity_is_logical_not_pid_port_or_credentials(tmp_path):
    async def run():
        provider = OpenCodeProvider(environment={})
        first = await provider.validate_config(ENDPOINT)
        other_port = await provider.validate_config(
            {**ENDPOINT, "endpoint": "http://127.0.0.1:5000", "passwordEnv": "ROTATED"}
        )
        assert provider.session_source_key(first) == provider.session_source_key(
            other_port
        )
        aliases = await provider.validate_config(
            {**ENDPOINT, "endpoint": "http://127.0.0.1:4096", "sourceId": "alias"}
        )
        assert (
            provider.resource_claims(first)[1] == provider.resource_claims(aliases)[1]
        )
        path = str(tmp_path / "service.json")
        a = await provider.validate_config({"registrationFile": path})
        b = await provider.validate_config(
            {"registrationFile": str(tmp_path / "a" / ".." / "service.json")}
        )
        assert provider.resource_claims(a) == provider.resource_claims(b)

    asyncio.run(run())


def test_provider_rejects_unbound_config_and_single_policy_blocks_aliases(tmp_path):
    async def run():
        provider = OpenCodeProvider(environment={})
        host = Host(tmp_path / "kv.json")
        config = await provider.validate_config(ENDPOINT)
        with pytest.raises(RuntimeInvalidRequestError, match="instance-bound"):
            await provider.create_runtime(config, host)
        supervisor = RuntimeSupervisor((provider,), host)
        await supervisor.ensure_instance(
            RuntimeInstanceSpec("rti_first", "opencode", "First")
        )
        # Also blocks discovery/manual aliases before endpoint resolution.
        with pytest.raises(RuntimeConflictError, match="at most 1"):
            await supervisor.ensure_instance(
                RuntimeInstanceSpec("rti_alias", "opencode", "Alias")
            )

    asyncio.run(run())


async def make_runtime(
    tmp_path, handler, values=None, *, environment=None, host=None, clients=None
):
    clients = clients if clients is not None else []

    def factory(endpoint):
        client = OpenCodeClient(endpoint, transport=httpx.MockTransport(handler))
        clients.append(client)
        return client

    provider = OpenCodeProvider(client_factory=factory, environment=environment or {})
    config = await provider.validate_config(values or ENDPOINT)
    host = host or Host(tmp_path / "kv.json")
    runtime = await provider.create_runtime(
        replace(config, runtime_id="rti_opencode"), host
    )
    return runtime, host, clients


def info_handler(request):
    assert request.method == "GET"
    assert request.url.path == "/api/info"
    return httpx.Response(200, json={"version": "2.2.5", "pid": 123})


async def confirm_runtime(tmp_path, handler=info_handler, **kwargs):
    runtime, host, clients = await make_runtime(tmp_path, handler, **kwargs)
    with pytest.raises(SourceIdentityError) as caught:
        await runtime.start()
    assert caught.value.allowed_decisions == ("new",)
    assert clients[-1]._closed
    values = {
        **dict((await runtime.get_config()).values),
        "sourceDecision": "new",
        "sourceConfirmation": caught.value.challenge_token,
    }
    return await make_runtime(
        tmp_path,
        handler,
        values,
        host=host,
        clients=clients,
        environment=kwargs.get("environment"),
    )


def test_attach_confirmation_start_stop_is_idempotent_and_publishes_nothing(tmp_path):
    async def run():
        runtime, host, clients = await confirm_runtime(tmp_path)
        await asyncio.gather(runtime.start(), runtime.start())
        assert len(clients) == 2
        verified = runtime._verified
        assert verified is not None
        assert runtime.identity.runtime_id == "rti_opencode"
        capabilities = await runtime.get_runtime_capabilities()
        assert capabilities.capabilities == ()
        assert not capabilities.metadata["synchronizationReady"]
        await runtime.stop()
        await runtime.stop()
        assert clients[-1]._closed and runtime._client is None
        with pytest.raises(SourceIdentityError):
            runtime._identity_store.assert_current(verified)
        host.publish_runtime_notifications.assert_not_awaited()
        host.publish_notice_delivery.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("version", ["2.2.5", "2.2.6", "2.3.0", "v2.2.6+desktop.1"])
def test_compatible_attach_reports_actual_version_and_clears_it_on_stop(
    tmp_path, version
):
    async def run():
        def handler(request):
            assert request.url.path == "/api/info"
            return httpx.Response(200, json={"version": version, "pid": 123})

        runtime, _, _ = await confirm_runtime(tmp_path, handler)
        assert runtime.identity.runtime_version is None
        await runtime.start()
        assert runtime.identity.runtime_version == version
        await runtime.stop()
        assert runtime.identity.runtime_version is None

    asyncio.run(run())


def test_compatible_upgrade_reattach_preserves_anchored_session_identity(tmp_path):
    async def run():
        info = fixture("session.failed")["response"]["json"]["data"]
        version, pid = "2.2.5", 123

        def handler(request):
            assert request.method == "GET"
            if request.url.path == "/api/info":
                return httpx.Response(200, json={"version": version, "pid": pid})
            assert request.url.path == f"/api/session/{info['id']}"
            return httpx.Response(200, json={"data": info})

        runtime, host, clients = await confirm_runtime(tmp_path, handler)
        await runtime.start()
        source = runtime._verified
        session_id = runtime._identity_store.session_id(source, info["id"])
        await runtime._identity_store.record_anchor_after_ack(
            source, info["id"], info["time"]["created"]
        )
        await runtime._identity_store.record_inventory_acked(source)
        await runtime.stop()

        version, pid = "2.2.6", 456
        resumed, _, _ = await make_runtime(
            tmp_path, handler, host=host, clients=clients
        )
        await resumed.start()
        assert resumed.identity.runtime_version == "2.2.6"
        assert resumed._verified.generation == source.generation
        assert (
            resumed._identity_store.session_id(resumed._verified, info["id"])
            == session_id
        )
        host.publish_runtime_notifications.assert_not_awaited()
        await resumed.stop()

    asyncio.run(run())


@pytest.mark.parametrize("version", ["2.2.4", "1.99.99", "3.0.0", "2.2.6-rc.1"])
def test_unsupported_version_closes_only_its_client_before_source_confirmation(
    tmp_path, version
):
    async def run():
        def handler(request):
            return httpx.Response(200, json={"version": version, "pid": 123})

        runtime, host, clients = await make_runtime(tmp_path, handler)
        with pytest.raises(OpenCodeDiscoveryError, match="unsupported_version"):
            await runtime.start()
        assert runtime.identity.runtime_version is None
        assert clients[-1]._closed and runtime._client is None
        assert not host.kv.path.exists()
        host.publish_runtime_notifications.assert_not_awaited()

    asyncio.run(run())


def test_discovery_registration_is_read_only_and_missing_service_never_spawns(tmp_path):
    async def run():
        registration = tmp_path / "service.json"
        values = {"registrationFile": str(registration), "startupMode": "attach"}
        runtime, host, clients = await make_runtime(tmp_path, info_handler, values)
        with pytest.raises(OpenCodeDiscoveryError, match="not_running"):
            await runtime.start()
        assert clients == []
        document = {
            "url": "http://localhost:4096",
            "pid": 123,
            "version": "2.2.5",
            "id": "random-start-id",
            "password": "synthetic-private-password",
        }
        registration.write_text(json.dumps(document), encoding="utf-8")
        original = registration.read_bytes()
        with pytest.raises(SourceIdentityError):
            await runtime.start()
        assert clients[-1].endpoint.password == document["password"]
        assert registration.read_bytes() == original
        assert document["password"] not in host.kv.path.read_text(encoding="utf-8")

    asyncio.run(run())


def test_secret_resolution_only_at_start_and_password_rotation_preserves_source(
    tmp_path,
):
    async def run():
        environment = {"SECRET": "synthetic-first-password"}
        values = {**ENDPOINT, "passwordEnv": "SECRET"}
        runtime, host, clients = await confirm_runtime(
            tmp_path, values=values, environment=environment
        )
        await runtime.start()
        generation = runtime._verified.generation
        assert clients[-1].endpoint.password == environment["SECRET"]
        await runtime.stop()
        environment["SECRET"] = "synthetic-second-password"
        await runtime.start()
        assert runtime._verified.generation == generation
        assert clients[-1].endpoint.password == environment["SECRET"]
        stored = host.kv.path.read_text(encoding="utf-8")
        assert (
            "synthetic-first-password" not in stored
            and "synthetic-second-password" not in stored
        )
        await runtime.stop()

    asyncio.run(run())


@pytest.mark.parametrize("status", [200, 401, 404, 500])
def test_restart_anchor_probe_distinguishes_not_found_from_failed_and_unwraps_info(
    tmp_path, status
):
    async def run():
        native = fixture("session.failed")["response"]["json"]
        info = native["data"]

        def handler(request):
            if request.url.path == "/api/info":
                return info_handler(request)
            assert request.url.path == f"/api/session/{info['id']}"
            return httpx.Response(status, json=native)

        runtime, host, clients = await confirm_runtime(tmp_path, handler)
        await runtime.start()
        verified = runtime._verified
        await runtime._identity_store.record_anchor_after_ack(
            verified, info["id"], info["time"]["created"]
        )
        await runtime._identity_store.record_inventory_acked(verified)
        await runtime.stop()
        # Cold attach uses the pinned HTTP envelope and the persisted inner anchor.
        resumed, _, _ = await make_runtime(
            tmp_path, handler, host=host, clients=clients
        )
        if status == 200:
            await resumed.start()
            assert resumed._verified.generation == verified.generation
            await resumed.stop()
        elif status == 404:
            with pytest.raises(SourceIdentityError) as caught:
                await resumed.start()
            assert caught.value.allowed_decisions == ("continue", "new")
        else:
            with pytest.raises(SourceProbeError):
                await resumed.start()
        host.publish_runtime_notifications.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    "response",
    [
        {},
        [],
        {"data": None},
        {"data": []},
        {"id": "ses_anchor", "time": {"created": 10}},
        {"data": {"id": "ses_anchor", "time": {"created": 10}}, "extra": True},
    ],
)
def test_invalid_http_anchor_envelope_never_extends_verified_source(tmp_path, response):
    async def run():
        def handler(request):
            if request.url.path == "/api/info":
                return info_handler(request)
            return httpx.Response(200, json=response)

        runtime, host, clients = await confirm_runtime(tmp_path, handler)
        await runtime.start()
        verified = runtime._verified
        await runtime._identity_store.record_anchor_after_ack(
            verified, "ses_anchor", 10
        )
        await runtime._identity_store.record_inventory_acked(verified)
        await runtime.stop()
        resumed, _, _ = await make_runtime(
            tmp_path, handler, host=host, clients=clients
        )
        with pytest.raises(SourceProbeError):
            await resumed.start()
        assert resumed._verified is None and resumed._client is None
        host.publish_runtime_notifications.assert_not_awaited()

    asyncio.run(run())


def test_start_cancellation_closes_client_and_allows_retry(tmp_path):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            entered.set()
            await release.wait()
            return info_handler(request)

        runtime, host, clients = await make_runtime(tmp_path, handler)
        task = asyncio.create_task(runtime.start())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert clients[-1]._closed and runtime._client is None
        assert not host.kv.path.exists()
        release.set()
        with pytest.raises(SourceIdentityError):
            await runtime.start()
        assert len(clients) == 2 and clients[-1]._closed

    asyncio.run(run())


@pytest.mark.parametrize("key", ["sourceId", "passwordEnv", "username"])
def test_public_config_rejects_trailing_controls_and_invalid_utf8(key):
    async def run():
        for value in ("value\n", "value\x00", "value\ud800"):
            with pytest.raises(RuntimeInvalidRequestError):
                await OpenCodeProvider().validate_config(
                    {**ENDPOINT, "passwordEnv": "SECRET", key: value}
                )

    asyncio.run(run())


def test_stop_fences_inflight_start_before_it_can_calibrate(tmp_path):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(request):
            entered.set()
            await release.wait()
            return info_handler(request)

        runtime, host, clients = await make_runtime(tmp_path, handler)
        start = asyncio.create_task(runtime.start())
        await entered.wait()
        stop = asyncio.create_task(runtime.stop())
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(RuntimeUnavailableError, match="attach was stopped"):
            await start
        await stop
        assert clients[-1]._closed and runtime._verified is None
        assert not host.kv.path.exists()

    asyncio.run(run())


@pytest.mark.parametrize("during_start", [False, True])
def test_cleanup_remains_owned_when_its_caller_is_cancelled(tmp_path, during_start):
    async def run():
        if during_start:
            runtime, _, clients = await make_runtime(tmp_path, info_handler)
        else:
            runtime, _, clients = await confirm_runtime(tmp_path)
        entered, release = asyncio.Event(), asyncio.Event()
        factory = runtime._client_factory
        closed = []

        def with_blocked_close(endpoint):
            client = factory(endpoint)
            original_close = client.aclose

            async def close():
                entered.set()
                await release.wait()
                await original_close()
                closed.append(True)

            client.aclose = close
            return client

        runtime._client_factory = with_blocked_close
        if during_start:
            task = asyncio.create_task(runtime.start())
        else:
            await runtime.start()
            task = asyncio.create_task(runtime.stop())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runtime._client is clients[-1]
        assert runtime._close_task is not None and not runtime._close_task.cancelled()
        retry = asyncio.create_task(runtime.stop())
        await asyncio.sleep(0)
        assert not retry.done()
        release.set()
        await retry
        assert closed == [True] and clients[-1]._closed
        assert runtime._client is None and runtime._close_task is None

    asyncio.run(run())


def test_cleanup_failure_does_not_hide_source_challenge_and_stop_clears_client(
    tmp_path,
):
    async def run():
        runtime, _, clients = await make_runtime(tmp_path, info_handler)
        factory = runtime._client_factory

        def failing_close(endpoint):
            client = factory(endpoint)
            client.aclose = AsyncMock(side_effect=OpenCodeTransportError())
            return client

        runtime._client_factory = failing_close
        with pytest.raises(SourceIdentityError) as caught:
            await runtime.start()
        assert caught.value.challenge_token
        assert runtime._client is None
        clients[-1].aclose.assert_awaited_once()
        # Use an independently attached runtime to check stop cleanup failures.
        attached, _, _ = await confirm_runtime(tmp_path / "second")
        await attached.start()
        attached._client.aclose = AsyncMock(side_effect=OpenCodeTransportError())
        verified = attached._verified
        with pytest.raises(OpenCodeTransportError):
            await attached.stop()
        assert attached._client is None and attached._verified is None
        with pytest.raises(SourceIdentityError):
            attached._identity_store.assert_current(verified)

    asyncio.run(run())
