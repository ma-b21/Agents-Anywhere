from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from test_opencode_control import create, rig

from connector.runtime_protocol import RuntimeConflictError, RuntimeInvalidRequestError
from connector.runtime_protocol.typed_forms import TypedFormValidationError
from connector.runtimes.opencode.errors import OpenCodeHTTPError, OpenCodeTransportError
from connector.runtimes.opencode.interactions import _answers, public_request, respond


def form(*extras):
    return {
        "id": "frm_local",
        "sessionID": "ses_local",
        "metadata": {"token": "private"},
        "title": "Test",
        "fields": [
            {
                "key": "token",
                "type": "string",
                "hidden": True,
                "required": True,
                "default": "private-default",
            },
            {"key": "n", "type": "integer", "required": True, "minimum": 0},
            {"key": "rate", "type": "number", "minimum": 0},
            {"key": "ok", "type": "boolean", "required": True},
            {
                "key": "mode",
                "type": "string",
                "options": [{"value": "one", "label": "One"}],
                "required": True,
                "when": [{"key": "ok", "op": "eq", "value": True}],
            },
            {
                "key": "many",
                "type": "multiselect",
                "options": [{"value": "two", "label": "Two"}],
                "minItems": 1,
            },
            *extras,
        ],
    }


def permission():
    return {
        "id": "per_local",
        "sessionID": "ses_local",
        "action": "read",
        "resources": ["file.txt"],
        "metadata": {"token": "private"},
        "save": ["*"],
    }


def test_form_strips_hidden_and_validates_typed_answers():
    row = form()
    notice = public_request("form", row, "aa")
    assert "token" not in repr(notice) and "private" not in repr(notice)
    values = {"ok": False, "n": 0, "rate": 0.5, "many": ["two"]}
    assert _answers(row, {"answers": values}) == {**values, "token": "private-default"}
    for invalid in [
        {"token": "override"},
        {"ok": True},
        {"mode": "one"},
        {"many": ["One"]},
        {"rate": "0.5"},
        {"n": False},
        {"other": 0},
    ]:
        with pytest.raises(TypedFormValidationError):
            _answers(row, {"answers": {**values, **invalid}})
    assert (
        _answers(row, {"answers": {**values, "ok": True, "mode": "one"}})["mode"]
        == "one"
    )


@pytest.mark.parametrize(
    "extra",
    [
        {
            "type": "external",
            "key": "external",
            "url": "https://not-a-provider.invalid",
        },
        {"type": "future", "key": "test"},
        {"type": "string", "key": "x", "hidden": True, "required": True},
        {
            "type": "integer",
            "key": "configured",
            "when": [{"key": "token", "op": "eq", "value": "private-default"}],
        },
        {"type": "string", "key": "unsafe", "pattern": "(.+)+"},
    ],
)
def test_unsupported_forms_fall_back_without_disclosing_definitions(extra):
    assert public_request("form", form(extra), "aa") is None


async def setup(tmp_path, kind):
    c, n, _ = await rig(tmp_path)
    first = await create(c, tmp_path)
    native = first.result["externalSessionId"]
    n.inboxes.clear()
    row = form() if kind == "form" else permission()
    row["sessionID"] = native
    notices = [row]
    if kind == "form":
        c.client.pending_forms = AsyncMock(return_value={"data": notices})
    else:
        c.client.pending_permissions = AsyncMock(return_value={"data": notices})
    c.client.write_json = AsyncMock(return_value=None)
    return c, notices, public_request(kind, row, "aa")["noticeId"]


@pytest.mark.parametrize("action", ["once", "reject"])
def test_permission_preserves_scope_and_never_grants_persistent_rules(tmp_path, action):
    async def run():
        c, notices, notice = await setup(tmp_path, "permission")
        async with c.client:
            for invalid in ("always", "submit", "allow"):
                with pytest.raises(RuntimeInvalidRequestError):
                    await respond(c, "aa", notice, invalid)
            with pytest.raises(RuntimeInvalidRequestError):
                await respond(c, "aa", notice, action, {"decision": "always"})
            notices[0]["resources"] = ["other.txt"]
            with pytest.raises(RuntimeConflictError):
                await respond(c, "aa", notice, action)
            notices[0]["resources"] = ["file.txt"]
            assert (await respond(c, "aa", notice, action)).ok
            with pytest.raises(RuntimeConflictError):
                await respond(c, "aa", notice, action)
            c.client.write_json.assert_awaited_once()
            path, body = c.client.write_json.await_args.args
            assert path.endswith("/permission/per_local/reply") and body == {
                "decision": action
            }
            notices.clear()
            with pytest.raises(RuntimeConflictError):
                await respond(c, "aa", notice, action)

    asyncio.run(run())


def test_timeout_cannot_be_replayed_under_a_changed_permission_card(tmp_path):
    async def run():
        c, notices, _ = await setup(tmp_path, "permission")
        async with c.client:
            row = notices[0]
            row["resources"] = ["a", "b"]
            original = public_request("permission", row, "aa")
            row["resources"] = ["a\nb"]
            changed = public_request("permission", row, "aa")
            assert (
                original["noticeId"] != changed["noticeId"]
                and original["message"] != changed["message"]
            )
            with pytest.raises(RuntimeConflictError):
                await respond(c, "aa", original["noticeId"], "once")
            c.client.write_json.side_effect = OpenCodeTransportError("timeout")
            with pytest.raises(RuntimeConflictError):
                await respond(c, "aa", changed["noticeId"], "once")
            row["resources"] = ["a", "b"]
            with pytest.raises(RuntimeConflictError):
                await respond(c, "aa", original["noticeId"], "reject")
            c.client.write_json.assert_awaited_once()

    asyncio.run(run())


def test_declined_assistant_must_be_current_and_match_session(tmp_path):
    from types import SimpleNamespace

    from connector.runtimes.opencode.control_store import digest
    from connector.runtimes.opencode.session_sync import _verified_decline

    async def run():
        c, notices, _ = await setup(tmp_path, "permission")
        async with c.client:
            native = notices[0]["sessionID"]
            key = "decline-" + digest(10)
            c.store.prepare(
                c.source.generation, native, key, digest("msg_x"), "interaction"
            )
            c.store.finish(c.source.generation, native, key, "accepted")
            detail = SimpleNamespace(
                native_id=native,
                stamp=SimpleNamespace(busy_outstanding=True, busy=10, updated=12),
            )
            item = {
                "id": "msg_x",
                "type": "assistant",
                "finish": "error",
                "time": {"created": 11, "completed": 12},
                "error": {"type": "aborted"},
            }
            c.client.read_json = AsyncMock(return_value={"data": [item]})

            async def verify(active=False):
                return await _verified_decline(
                    c.client, c.identity, c.source, detail, active, 0, False
                )

            assert await verify() and not await verify(True)
            item["sessionID"] = "ses_another"
            assert not await verify()
            item["sessionID"] = native
            item["id"] = "msg_y"
            assert not await verify()

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure",
    [OpenCodeTransportError("timeout"), OpenCodeHTTPError(404), OpenCodeHTTPError(500)],
)
def test_unknown_and_late_replies_never_replay(tmp_path, failure):
    async def run():
        c, _, notice = await setup(tmp_path, "form")
        async with c.client:
            c.client.write_json.side_effect = failure
            for _ in range(2):
                with pytest.raises(RuntimeConflictError):
                    await respond(
                        c, "aa", notice, "submit", {"answers": {"ok": False, "n": 0}}
                    )
            c.client.write_json.assert_awaited_once()
            assert "private-default" not in str(c.client.write_json.await_args.args[0])
            assert (
                c.client.write_json.await_args.args[1]["answer"]["token"]
                == "private-default"
            )

    asyncio.run(run())


def test_explicit_rejected_input_can_be_corrected_and_release_blocks(tmp_path):
    async def run():
        c, notices, notice = await setup(tmp_path, "form")
        async with c.client:
            native = notices[0]["sessionID"]
            c.client.write_json.side_effect = [OpenCodeHTTPError(400), None]
            with pytest.raises(RuntimeConflictError):
                await respond(
                    c, "aa", notice, "submit", {"answers": {"ok": False, "n": 0}}
                )
            assert (
                await respond(
                    c, "aa", notice, "submit", {"answers": {"ok": False, "n": 1}}
                )
            ).ok
            await c.takeover("aa", native, False)
            with pytest.raises(RuntimeConflictError, match="takeover"):
                await respond(c, "aa", notice, "submit", {})
            assert c.client.write_json.await_count == 2

    asyncio.run(run())
