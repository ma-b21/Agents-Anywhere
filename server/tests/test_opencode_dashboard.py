from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from conftest import ApiV2TestClient, make_test_client
from runtime_fixtures import describe_inventory, seed_runtime_inventory
from sqlalchemy import insert, select, update

from agent_server.core.models import TimelineItemIn
from agent_server.infra.db import dashboard_daily_metrics, sessions
from agent_server.services.admin_dashboard import DASHBOARD_SNAPSHOT_VERSION


def _client_and_connector(tmp_path):
    client = make_test_client(tmp_path / "dashboard.sqlite3")
    config = client.get("/auth/config").json()
    assert config["needsBootstrap"]
    response = client.post(
        "/auth/register",
        json={
            "email": "dashboard@example.com",
            "displayName": "Dashboard",
            "password": "secret",
            "setupToken": client.app.state.setup_token.peek(),
        },
    )
    assert response.status_code == 200, response.text
    headers = {"Authorization": f"Bearer {response.json()['accessToken']}"}
    return client, headers, _connector(client, headers, "first-device")


def _connector(client: ApiV2TestClient, headers: dict[str, str], name: str) -> str:
    response = client.post("/connectors", headers=headers, json={"name": name})
    assert response.status_code == 200, response.text
    return response.json()["connector"]["id"]


async def _runtimes(store: Any, connector_id: str, configured: dict[str, bool]) -> None:
    inventory = {"runtimes": [
        {
            "runtimeId": key,
            "runtimeType": key,
            "displayName": key,
            "schema": {"type": "object", "properties": {}, "additionalProperties": False},
        }
        for key in configured
    ]}
    await seed_runtime_inventory(store, connector_id, inventory)
    # Exercise real named-instance creation without involving an actual runtime.
    descriptors = [
        item.model_copy(update={"instancePolicy": "multiple", "maxInstances": None})
        for item in describe_inventory(inventory).runtimeTypes
    ]
    await store.replace_connector_runtime_types(connector_id, descriptors)
    for key, enabled in configured.items():
        if enabled:
            await store.set_device_runtime_config(connector_id, key, {})


def _day(*, days_ago: int = 0) -> str:
    return (
        datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=days_ago)
    ).isoformat()


def _overview(client: ApiV2TestClient, headers: dict[str, str], day: str) -> dict:
    response = client.get(
        "/admin/dashboard/overview", headers=headers, params={"from": day, "to": day},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _values(body: dict, key: str) -> dict[str, float]:
    return {item["key"]: item["value"] for item in body[key]}


def _message(session_id: str, name: str, *, platform: bool) -> TimelineItemIn:
    return TimelineItemIn(
        id=f"message_{name}", sessionId=session_id, type="message", status="done",
        role="user", content={"text": "synthetic dashboard activity", "format": "markdown"},
        source={
            "runtime": "opencode",
            **({"clientMessageId": name} if platform else {}),
        },
        orderSeq=1, revision=1, contentHash=f"sha256:{name}",
    )


def test_installed_providers_are_scoped_deduplicated_and_configured(tmp_path):
    client, headers, first = _client_and_connector(tmp_path)
    second = _connector(client, headers, "second-device")
    store = client.app.state.store

    async def seed():
        await _runtimes(store, first, {
            "codex": True, "opencode": True, "future-agent": True, "unused-agent": False,
        })
        for key in ("opencode", "future-agent"):
            await store.create_device_runtime(
                first, runtime_type=key, name=f"second {key}", config={}, active=False,
            )
        await _runtimes(store, second, {"opencode": True, "unused-agent": False})

    asyncio.run(seed())
    body = _overview(client, headers, _day())
    assert body["summary"]["totalDevices"] == 2
    assert _values(body, "agentBreakdown") == {
        "codex": 1, "claude": 0, "dsh": 0, "future-agent": 1, "opencode": 2,
    }
    items = {item["key"]: item for item in body["agentBreakdown"]}
    assert items["opencode"]["label"] == "OpenCode"
    assert items["future-agent"]["label"] == "future-agent"
    assert items["opencode"]["percent"] == 50
    assert items["future-agent"]["percent"] == 25
    assert list(items) == ["codex", "claude", "dsh", "future-agent", "opencode"]
    assert "unused-agent" not in items


def test_active_sessions_include_new_types_without_counting_native_history(tmp_path):
    client, headers, connector_id = _client_and_connector(tmp_path)
    store = client.app.state.store

    async def seed():
        await _runtimes(store, connector_id, {"opencode": True, "future-agent": False})
        cases = [
            ("platform_current", "opencode", "platform", False),
            ("platform_old", "opencode", "platform", True),
            ("import_aa", "opencode", "connector_import", True),
            ("import_native", "opencode", "connector_import", True),
            ("future_current", "future-agent", "platform", False),
        ]
        for session_id, runtime, origin, old in cases:
            await store.upsert_connector_session(
                connector_id=connector_id, session_id=session_id, runtime=runtime,
                external_session_id=f"native_{session_id}", cwd="/synthetic",
                status="idle", origin=origin,
            )
            if old:
                async with store.engine.begin() as connection:
                    await connection.execute(
                        update(sessions).where(sessions.c.id == session_id)
                        .values(created_at="2020-01-01T00:00:00Z")
                    )
        # The same session appears in both creation and message queries, but is one active session.
        await store.upsert_timeline_item(
            session_id="platform_current", item=_message("platform_current", "current", platform=True),
        )
        await store.upsert_timeline_item(
            session_id="import_aa", item=_message("import_aa", "imported_aa", platform=True),
        )
        await store.upsert_timeline_item(
            session_id="import_native", item=_message("import_native", "native_history", platform=False),
        )

    asyncio.run(seed())
    body = _overview(client, headers, _day())
    assert _values(body, "sessionAgentBreakdown") == {
        "codex": 0, "claude": 0, "dsh": 0, "future-agent": 1, "opencode": 2,
    }
    assert _values(body, "agentBreakdown") == {
        "codex": 0, "claude": 0, "dsh": 0, "future-agent": 0, "opencode": 1,
    }
    assert body["summary"]["activeSessions"] == 3
    assert body["summary"]["totalMessages"] == 2


def test_old_snapshot_is_recomputed_and_stale_provider_dimensions_are_removed(tmp_path):
    client, headers, connector_id = _client_and_connector(tmp_path)
    store = client.app.state.store
    asyncio.run(_runtimes(store, connector_id, {"opencode": True}))
    day = _day(days_ago=1)
    assert _values(_overview(client, headers, day), "agentBreakdown")["opencode"] == 1

    async def old_snapshot():
        async with store.engine.begin() as connection:
            await connection.execute(
                update(dashboard_daily_metrics)
                .where(dashboard_daily_metrics.c.date == day,
                       dashboard_daily_metrics.c.metric_key == "snapshot.version")
                .values(value=5)
            )
            await connection.execute(
                update(dashboard_daily_metrics)
                .where(dashboard_daily_metrics.c.date == day,
                       dashboard_daily_metrics.c.metric_key == "agents.installed",
                       dashboard_daily_metrics.c.dimension_value == "opencode")
                .values(value=99)
            )
            await connection.execute(insert(dashboard_daily_metrics).values(
                date=day, metric_key="agents.installed", dimension_key="agent",
                dimension_value="obsolete-agent", value=50,
                computed_at="2026-11-10T00:00:00Z",
            ))

    asyncio.run(old_snapshot())
    body = _overview(client, headers, day)
    assert _values(body, "agentBreakdown") == {
        "codex": 0, "claude": 0, "dsh": 0, "opencode": 1,
    }

    async def snapshot_version():
        async with store.engine.connect() as connection:
            return (await connection.execute(
                select(dashboard_daily_metrics.c.value).where(
                    dashboard_daily_metrics.c.date == day,
                    dashboard_daily_metrics.c.metric_key == "snapshot.version",
                )
            )).scalar_one()

    assert DASHBOARD_SNAPSHOT_VERSION > 5
    assert asyncio.run(snapshot_version()) == DASHBOARD_SNAPSHOT_VERSION


def test_no_new_provider_preserves_legacy_zero_rows(tmp_path):
    client, headers, _connector_id = _client_and_connector(tmp_path)
    body = _overview(client, headers, _day())
    for key in ("agentBreakdown", "sessionAgentBreakdown"):
        assert _values(body, key) == {"codex": 0, "claude": 0, "dsh": 0}
