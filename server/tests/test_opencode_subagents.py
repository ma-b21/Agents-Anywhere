from __future__ import annotations

import asyncio

from agent_server.services.connector_notifications import SessionNotificationHandler
from runtime_fixtures import seed_runtime_inventory
from test_backend_mvp import (
    create_connector_and_session,
    dashboard_ws_ticket,
    make_client,
)
from test_opencode_session_identity import item


def _meta(name, metadata, *, runtime="opencode", directory="/repo"):
    return {
        "method": "session.meta.upsert",
        "params": {
            "sessionId": f"session_{name}",
            "externalSessionId": f"ses_{name}",
            "runtime": runtime,
            "runtimeId": runtime,
            "cwd": directory,
            "title": name,
            "metadata": metadata,
        },
    }


def test_subagents_do_not_fill_pages_counts_or_dashboard_but_keep_their_history(
    tmp_path,
):
    with make_client(tmp_path) as client:
        cid, token, codex, headers = create_connector_and_session(client)
        store = client.app.state.store
        asyncio.run(
            seed_runtime_inventory(
                store,
                cid,
                {
                    "runtimes": [
                        {
                            "runtimeId": "opencode",
                            "displayName": "OpenCode",
                            "status": "running",
                        }
                    ]
                },
            )
        )
        asyncio.run(store.set_device_runtime_config(cid, "opencode", {}))

        def ingest(*notifications):
            response = client.post(
                "/connector/ingest",
                headers={"Authorization": f"Bearer {token}"},
                json={"notifications": list(notifications)},
            )
            assert response.status_code == 200, response.text
            assert response.json()["accepted"] == len(notifications), response.text

        def data(path, **params):
            response = client.get(path, headers=headers, params=params)
            assert response.status_code == 200, response.text
            return response.json()

        # Children may arrive before the parent. A historical import has no
        # classification until the next inventory, even when pinned or archived.
        ingest(
            _meta("child", {"nativeParentId": "ses_root"}),
            _meta("nested", {"nativeParentId": "ses_child"}),
            _meta("old", {}),
            _meta("root", {"nativeParentId": None}),
        )
        project = data("/projects")["projects"][0]
        project_id = project["id"]
        assert project["activeSessionCount"] == 3
        assert {s["id"] for s in data("/sessions/list")["sessions"]} == {
            codex,
            "session_root",
            "session_old",
        }
        asyncio.run(store.set_session_pinned("session_child", True))
        asyncio.run(store.set_session_archived("session_nested", True))
        asyncio.run(store.set_takeover("session_old", True))
        old = _meta("old", {"nativeParentId": "ses_root"})
        message = item("session_old", "previous_child_message", "opencode")
        message["source"]["sessionId"] = "ses_old"
        ingest(
            {
                "method": "timeline.itemUpsert",
                "params": {
                    "runtime": "opencode",
                    "runtimeId": "opencode",
                    "sessionId": "session_old",
                    "externalSessionId": "ses_old",
                    "item": message,
                },
            }
        )
        ingest(old)
        assert [
            row["id"] for row in data("/sessions/session_old/timeline")["items"]
        ] == ["previous_child_message"]
        assert not data("/sessions/session_root/timeline")["items"]
        child = data("/sessions/session_old/meta")["session"]
        assert child["takeover"] and child["sourceAvailability"] == "available"
        assert not child["archived"]
        ingest(old, _meta("old", {}))
        assert (
            data("/sessions/session_old/meta")["session"]["updatedSeq"]
            == child["updatedSeq"]
        )
        expected = {codex, "session_root"}
        assert {s["id"] for s in data("/sessions/list")["sessions"]} == expected
        for path in ("/sessions", f"/projects/{project_id}/sessions"):
            first = data(path, limit=1)
            assert first["hasMore"] and first["nextCursor"]
            last = data(path, limit=1, cursor=first["nextCursor"])
            assert not last["hasMore"] and not last["nextCursor"]
            assert {s["id"] for s in first["sessions"] + last["sessions"]} == expected
            assert data(path, archived=True)["sessions"] == []
        ticket = dashboard_ws_ticket(client, headers)
        with client.websocket_connect(f"/dashboard/ws?ticket={ticket}") as ws:
            snapshot = ws.receive_json()
        assert {s["id"] for s in snapshot["sessions"]} == expected
        p = next(p for p in snapshot["projects"] if p["id"] == project_id)
        assert p["activeSessionCount"] == 2
        assert p["sidebarSessionCounts"] == {"active": 2, "archived": 0}
        assert len(asyncio.run(store.list_sessions_for_connector(cid))) == 5
        assert data("/sessions/session_child/meta")["session"]["pinned"]
        assert data("/sessions/session_nested/meta")["session"]["archived"]
        # A later explicit root observation can promote a child. Missing
        # metadata above did not do so.
        ingest(_meta("old", {"nativeParentId": None}))
        assert {s["id"] for s in data("/sessions/list")["sessions"]} == expected | {
            "session_old"
        }


def test_only_verified_opencode_imports_are_classified_and_bulk_operations_skip_children(
    tmp_path,
):
    with make_client(tmp_path) as client:
        cid, _, original, headers = create_connector_and_session(client)
        store = client.app.state.store
        user_id = client.get("/auth/me", headers=headers).json()["userId"]

        async def run():
            handler = SessionNotificationHandler(store)

            async def send(name, metadata, **kwargs):
                return await handler.apply(
                    connector_id=cid, **_meta(name, metadata, **kwargs)
                )

            expected = {original}
            for runtime in ("codex", "claude", "dsh"):
                await send(runtime, {"nativeParentId": "ses_root"}, runtime=runtime)
                expected.add(f"session_{runtime}")
            for index, invalid in enumerate(
                ["ses_bad id", 42, {}, "bad", "ses_self4", "ses_" + "x" * 256]
            ):
                await send(f"self{index}", {"nativeParentId": invalid})
                expected.add(f"session_self{index}")
            await send("message", {"parentID": "ses_root"})
            expected.add("session_message")
            await store.upsert_connector_session(
                connector_id=cid,
                runtime="opencode",
                session_id="session_platform",
                external_session_id="ses_platform",
                origin="platform",
                cwd="/repo",
            )
            await send("platform", {"nativeParentId": "ses_root"})
            expected.add("session_platform")
            await send("old", {})
            partial = _meta("old", {"nativeParentId": "ses_old"})
            del partial["params"]["externalSessionId"]
            assert not (
                await handler.apply(connector_id=cid, **partial)
            ).dashboard_changed
            active = await store.list_session_inventory(user_id=user_id)
            assert {s.id for s in active} == expected | {"session_old"}
            child_meta = {"nativeParentId": "ses_not_yet_synced"}
            effect = await send("old", child_meta)
            assert effect.session_changed and effect.dashboard_changed
            assert not (await send("old", child_meta)).dashboard_changed
            assert not (await send("old", {"nativeParentId": {}})).dashboard_changed
            await send("only_child", child_meta, directory="/child-only")
            projects = await store.list_projects(user_id=user_id)
            empty = next(p for p in projects if p.workspacePath == "/child-only")
            assert not empty.activeSessionCount and empty.lastActivityAt is None
            assert not (
                await store.archive_project_sessions(
                    empty.id, True, scope="all", user_id=user_id
                )
            )
            assert {
                s.id for s in await store.list_session_inventory(user_id=user_id)
            } == expected
            archived = await store.archive_device_sessions(
                cid, True, scope="all", user_id=user_id
            )
            assert {s.id for s in archived} == expected
            assert not (await store.get_session("session_old")).archived
            assert not (await store.get_session("session_only_child")).archived

        asyncio.run(run())
