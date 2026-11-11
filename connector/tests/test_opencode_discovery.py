from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from connector.runtime_protocol.errors import RuntimeInvalidRequestError
from connector.runtimes.opencode.discovery import (
    REGISTRATION_MAX_BYTES,
    OpenCodeDiscoveryError,
    classify_service_info,
    probe_service,
    read_registration,
    registration_path,
)
from connector.runtimes.opencode.endpoint import (
    OpenCodeEndpoint,
    endpoint_from_environment,
    normalize_endpoint,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://localhost:43210/", "http://127.0.0.1:43210"),
        ("HTTP://LOCALHOST:80", "http://127.0.0.1"),
        ("https://127.0.0.1:443/", "https://127.0.0.1"),
        ("http://127.2.3.4:9000", "http://127.2.3.4:9000"),
        ("https://[::1]:12345/", "https://[::1]:12345"),
    ],
)
def test_endpoint_normalizes_literal_loopback_without_dns(raw, expected):
    assert normalize_endpoint(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        123,
        "",
        "http://0.0.0.0:4096",
        "http://[::]:4096",
        "http://192.168.1.2:4096",
        "http://example.com",
        "http://localhost.example",
        "http://127.0.0.1.example",
        "http://localhost.",
        "http://2130706433",
        "http://0177.0.0.1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:",
        "http://[::ffff:127.0.0.1]",
        "http://[::1%25eth0]",
        "http://user:synthetic-secret@127.0.0.1",
        "http://127.0.0.1@evil.invalid",
        "http://127.0.0.1/api",
        "http://127.0.0.1?",
        "http://127.0.0.1#",
        "http://127.0.0.1/%2e%2e",
        "http://127.0.0.1\\@evil.invalid",
        " http://127.0.0.1",
        "http://127.0.0.1\r\n",
        "file:///tmp/service",
        "//127.0.0.1",
        "http://[::1",
        "http://[::1]invalid-suffix",
        "http://[::1]127.0.0.1",
        "http://127.0.0.1:" + "9" * 100,
    ],
)
def test_endpoint_rejects_remote_ambiguous_or_credential_urls_without_echo(raw):
    with pytest.raises(RuntimeInvalidRequestError) as caught:
        normalize_endpoint(raw)
    assert "synthetic-secret" not in str(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


def test_credentials_only_resolve_locally_from_an_explicit_reference():
    endpoint = endpoint_from_environment(
        "http://localhost:43210",
        password_env="AA_OPENCODE_PASSWORD",
        environment={"AA_OPENCODE_PASSWORD": "synthetic-private-password"},
    )
    assert endpoint.username == "opencode"
    assert endpoint.password == "synthetic-private-password"
    assert "synthetic-private-password" not in repr(endpoint)
    assert (
        endpoint_from_environment("http://127.0.0.1", environment={}).password is None
    )
    assert (
        endpoint_from_environment(
            "https://[::1]",
            username="custom",
            password_env="TOKEN",
            environment={"TOKEN": ""},
        ).password
        == ""
    )
    with pytest.raises(RuntimeInvalidRequestError, match="not set"):
        endpoint_from_environment(
            "http://127.0.0.1", password_env="MISSING", environment={}
        )


@pytest.mark.parametrize("reference", ["", "bad-key", "A/B", "A\x00B", "a" * 129, 42])
def test_invalid_secret_reference_never_looks_up_another_environment_key(reference):
    with pytest.raises(RuntimeInvalidRequestError):
        endpoint_from_environment(
            "http://127.0.0.1", password_env=reference, environment={}
        )


@pytest.mark.parametrize(
    ("username", "password"),
    [
        ("only-user", None),
        (None, "only-password"),
        ("", "secret"),
        ("colon:user", "secret"),
        ("a\nb", "secret"),
        ("user", "a\x00b"),
        (42, "secret"),
        ("user", 42),
        ("user", "s" * 4097),
        ("user", "synthetic-secret\ud800"),
        ("synthetic-secret\ud800", "secret"),
    ],
)
def test_basic_auth_is_validated_without_echoing_credentials(username, password):
    with pytest.raises(RuntimeInvalidRequestError) as caught:
        OpenCodeEndpoint("http://127.0.0.1", username=username, password=password)
    assert "secret" not in str(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


def test_default_discovery_matches_official_xdg_and_home_paths(tmp_path):
    assert (
        registration_path(environment={}, user_home=tmp_path)
        == (tmp_path / ".local/state/opencode/service.json").resolve()
    )
    assert (
        registration_path(environment={"XDG_STATE_HOME": str(tmp_path)})
        == (tmp_path / "opencode/service.json").resolve()
    )
    # Empty XDG_STATE_HOME is treated as unset, never as a project-relative path.
    assert (
        registration_path(environment={"XDG_STATE_HOME": ""}, user_home=tmp_path)
        == (tmp_path / ".local/state/opencode/service.json").resolve()
    )
    assert (
        registration_path(file=tmp_path / "explicit.json", environment={})
        == (tmp_path / "explicit.json").resolve()
    )
    for value in ("relative/service.json", "bad\x00file"):
        with pytest.raises(OpenCodeDiscoveryError):
            registration_path(file=value)
    with pytest.raises(OpenCodeDiscoveryError):
        registration_path(environment={"XDG_STATE_HOME": "relative"})


def _registration(tmp_path, **changes):
    document = {
        "id": "synthetic-startup-id",
        "version": "2.2.5",
        "pid": 4242,
        "url": "http://localhost:43210",
        "password": "synthetic-private-password",
        **changes,
    }
    path = tmp_path / "service.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_reads_exact_file_without_modifying_or_exposing_registration(tmp_path):
    path = _registration(tmp_path)
    before = path.read_bytes()
    result = read_registration(path)
    assert path.read_bytes() == before
    assert result.path == path.resolve()
    assert result.endpoint.url == "http://127.0.0.1:43210"
    assert result.endpoint.username == "opencode"
    assert result.endpoint.password == "synthetic-private-password"
    assert "synthetic-private-password" not in repr(result)
    assert result.connection_generation == (
        "synthetic-startup-id",
        4242,
        "http://127.0.0.1:43210",
        "2.2.5",
    )
    assert (
        result.source_key
        == read_registration(_registration(tmp_path, pid=4243)).source_key
    )
    assert result.connection_generation != read_registration(path).connection_generation


def test_optional_registration_auth_and_version_match_official_contract(tmp_path):
    path = tmp_path / "service.json"
    path.write_text('{"url":"http://127.0.0.1:43210","pid":0}', encoding="utf-8")
    result = read_registration(path)
    assert result.endpoint.password is None
    assert result.instance_id is None
    assert result.version is None
    assert classify_service_info(
        {"pid": 0, "version": "2.2.5"}, registration=result
    ).compatible


@pytest.mark.parametrize(
    "changes",
    [
        {"url": "http://remote.invalid"},
        {"url": None},
        {"pid": True},
        {"pid": -1},
        {"pid": 1.5},
        {"pid": 2**53},
        {"password": None},
        {"password": 42},
        {"id": ""},
        {"id": 3},
        {"version": None},
        {"version": "v" * 129},
        {"password": "synthetic-private-password\ud800"},
        {"id": "synthetic-id\ud800"},
    ],
)
def test_invalid_registration_is_not_returned_and_error_contains_no_raw_json(
    tmp_path, changes
):
    path = _registration(tmp_path, **changes)
    before = path.read_bytes()
    with pytest.raises(OpenCodeDiscoveryError) as caught:
        read_registration(path)
    assert caught.value.code == "opencode_invalid_registration"
    assert "synthetic-private-password" not in str(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "raw",
    [
        b"not-json",
        b"[]",
        b"null",
        b"\xff",
        b'{"pid":NaN}',
        b'{"pid":1,"pid":2}',
        b"[" * 2000 + b"]" * 2000,
    ],
)
def test_corrupt_duplicate_nonfinite_and_deep_registration_are_bounded(tmp_path, raw):
    path = tmp_path / "service.json"
    path.write_bytes(raw)
    with pytest.raises(
        OpenCodeDiscoveryError, match="opencode_invalid_registration"
    ) as caught:
        read_registration(path)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


def test_missing_directory_oversize_and_unreadable_files_have_distinct_safe_errors(
    tmp_path, monkeypatch
):
    path = tmp_path / "service.json"
    with pytest.raises(OpenCodeDiscoveryError, match="opencode_service_not_running"):
        read_registration(path)
    with pytest.raises(OpenCodeDiscoveryError, match="opencode_invalid_registration"):
        read_registration(tmp_path)
    path.write_bytes(b" " * (REGISTRATION_MAX_BYTES + 1))
    with pytest.raises(OpenCodeDiscoveryError, match="opencode_invalid_registration"):
        read_registration(path)

    def denied(*args, **kwargs):
        raise PermissionError("synthetic-private-password")

    monkeypatch.setattr(Path, "stat", denied)
    with pytest.raises(
        OpenCodeDiscoveryError, match="opencode_registration_unreadable"
    ) as caught:
        read_registration(path)
    assert "synthetic-private-password" not in str(caught.value)


@pytest.mark.parametrize(
    "version,compatible",
    [
        ("2.2.5", True),
        ("2.2.6", True),
        ("2.3.0", True),
        ("2.99.123", True),
        ("v2.2.5", True),
        ("v2.2.6+desktop.1", True),
        ("2.2.5+build", True),
        ("2.2.4", False),
        ("2.1.99", False),
        ("1.99.99", False),
        ("3.0.0", False),
        (" 2.2.5", False),
        ("2.2.5 ", False),
        ("2.2.5-rc.1", False),
        ("2.02.6", False),
        ("2.2", False),
        ("2.2.6+", False),
        ("2.2.6+build..1", False),
    ],
)
def test_newer_stable_2x_versions_are_admitted_without_an_exact_patch_pin(
    version, compatible
):
    result = classify_service_info(
        {"version": version, "pid": 4242, "urls": ["http://remote.invalid"]}
    )
    assert result.compatible is compatible
    assert result.version == version
    assert result.reason == (
        None if result.compatible else "opencode_unsupported_version"
    )
    assert not hasattr(result, "urls")


@pytest.mark.parametrize(
    "info",
    [
        None,
        [],
        {},
        {"version": None, "pid": 1},
        {"version": "", "pid": 1},
        {"version": "2.2.5", "pid": True},
        {"version": "2.2.5", "pid": -1},
    ],
)
def test_invalid_health_does_not_prove_service_identity(info):
    with pytest.raises(OpenCodeDiscoveryError, match="opencode_invalid_service_info"):
        classify_service_info(info)


def test_health_checks_pid_and_declared_version_without_treating_registration_id_as_db_identity(
    tmp_path,
):
    registration = read_registration(_registration(tmp_path))
    assert classify_service_info(
        {"version": "2.2.5", "pid": 4242}, registration=registration
    ).compatible
    for info in ({"version": "2.2.5", "pid": 4243}, {"version": "2.2.6", "pid": 4242}):
        with pytest.raises(OpenCodeDiscoveryError, match="opencode_stale_registration"):
            classify_service_info(info, registration=registration)


def test_registration_accepts_compatible_upgrade_when_health_matches(tmp_path):
    registration = read_registration(_registration(tmp_path, version="2.2.6"))
    result = classify_service_info(
        {"version": "2.2.6", "pid": 4242}, registration=registration
    )
    assert result.compatible and result.version == "2.2.6"


def test_health_probe_uses_real_read_client_and_does_not_follow_advertised_urls(
    tmp_path,
):
    from connector.runtimes.opencode.client import OpenCodeClient

    registration = read_registration(_registration(tmp_path))
    requests = []

    def respond(request):
        requests.append(request)
        assert request.method == "GET"
        assert str(request.url) == "http://127.0.0.1:43210/api/info"
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(
            200,
            json={
                "pid": 4242,
                "version": "2.2.5",
                "urls": ["http://remote.invalid"],
                "paths": {"tmp": "/private/local/path"},
            },
        )

    async def exercise():
        async with OpenCodeClient(
            registration.endpoint, transport=httpx.MockTransport(respond)
        ) as client:
            result = await probe_service(client, registration=registration)
        assert result.compatible
        assert len(requests) == 1
        assert not hasattr(result, "paths")

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "raw",
    [
        r"\\synthetic-host\private-share\service.json",
        "//synthetic-host/private-share/service.json",
        r"\\?\C:\private\service.json",
        r"\\.\pipe\synthetic-service",
        r"\\?\UNC\synthetic-host\share\service.json",
    ],
)
def test_network_and_device_registration_paths_are_rejected_before_filesystem_access(
    raw, monkeypatch
):
    def forbidden(*args, **kwargs):
        pytest.fail("Untrusted registration path must be rejected lexically")

    monkeypatch.setattr(Path, "resolve", forbidden)
    monkeypatch.setattr(Path, "stat", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    for options in ({"file": raw}, {"environment": {"XDG_STATE_HOME": raw}}):
        with pytest.raises(
            OpenCodeDiscoveryError, match="opencode_invalid_registration_path"
        ) as caught:
            registration_path(**options)
        assert caught.value.__context__ is None


def test_sensitive_parse_errors_are_not_retained_in_discovery_exception_chains(
    tmp_path,
):
    for raw in (
        b'{"password":"synthetic-private-password", invalid}',
        b'{"password":"synthetic-private-password", "bad":"\xff"}',
    ):
        path = tmp_path / "service.json"
        path.write_bytes(raw)
        with pytest.raises(OpenCodeDiscoveryError) as caught:
            read_registration(path)
        assert caught.value.__context__ is None
        assert caught.value.__cause__ is None
        assert "synthetic-private-password" not in str(caught.value)


def test_registration_handle_replaced_with_nonregular_file_is_not_read(
    tmp_path, monkeypatch
):
    from connector.runtimes.opencode import discovery

    path = tmp_path / "service.json"
    path.write_text("{}", encoding="utf-8")
    stream = MagicMock()
    stream.__enter__.return_value = stream
    stream.fileno.return_value = 42
    monkeypatch.setattr(discovery.os, "open", lambda *args: 42)
    monkeypatch.setattr(discovery.os, "fdopen", lambda *args: stream)
    monkeypatch.setattr(
        discovery.os, "fstat", lambda *args: SimpleNamespace(st_mode=stat.S_IFIFO)
    )
    with pytest.raises(
        OpenCodeDiscoveryError, match="opencode_invalid_registration"
    ) as caught:
        read_registration(path)
    stream.read.assert_not_called()
    stream.__exit__.assert_called_once()
    assert caught.value.__context__ is None


def test_mismatched_connection_never_sends_registration_credentials_to_another_origin(
    tmp_path,
):
    from connector.runtimes.opencode.client import OpenCodeClient

    registration = read_registration(_registration(tmp_path))

    def unexpected(request):
        pytest.fail("Connection mismatch must be rejected before HTTP")

    async def exercise():
        async with OpenCodeClient(
            OpenCodeEndpoint("http://127.0.0.1:43211"),
            transport=httpx.MockTransport(unexpected),
        ) as client:
            with pytest.raises(
                OpenCodeDiscoveryError,
                match="opencode_registration_connection_mismatch",
            ):
                await probe_service(client, registration=registration)

    asyncio.run(exercise())
