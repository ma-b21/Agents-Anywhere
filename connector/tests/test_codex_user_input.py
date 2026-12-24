from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from copy import deepcopy

import pytest
from test_codex_runtime import FakeHost, _config
from test_codex_sdk_client import _DeferredServerRequestSdkClient

from connector.runtime_protocol import RuntimeConflictError, RuntimeInvalidRequestError
from connector.runtimes.codex.runtime import CodexRuntime
from connector.runtimes.codex.sdk.client import CodexSdkClient

PARAMS = {
    "threadId": "thread",
    "turnId": "turn",
    "itemId": "call",
    "questions": [
        {
            "id": "target",
            "question": "发布到哪里？",
            "header": "目标",
            "isOther": False,
            "isSecret": False,
            "options": [
                {"label": "测试", "description": "推荐"},
                {"label": "生产", "description": ""},
            ],
        },
        {"id": "name", "question": "备注是什么？", "options": None},
        {
            "id": "style",
            "question": "界面？",
            "isOther": True,
            "options": [{"label": "浅色"}],
        },
    ],
}
ANSWERS = {
    "answers": {
        "q_0": {"optionIds": ["o_0"]},
        "q_1": {"customText": "  备注内容  "},
        "q_2": {"customText": "深色"},
    }
}


async def until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0.005)


@asynccontextmanager
async def running():
    sdk = _DeferredServerRequestSdkClient()
    client = CodexSdkClient(sdk)
    host = FakeHost()
    runtime = CodexRuntime(config=_config(), host=host, client=client)
    await runtime.start()
    try:
        yield sdk.sync, client, host, runtime
    finally:
        await runtime.stop()


def ask(sync, params=None, request_id=0):
    sync.incoming.put(
        {
            "jsonrpc": "2.0",
            "method": "item/tool/requestUserInput",
            "params": params or deepcopy(PARAMS),
            "id": request_id,
        }
    )


def test_deferred_native_input_request_roundtrip_and_replay_rejection():
    async def run():
        async with running() as (sync, client, host, runtime):
            ask(sync)
            sync.incoming.put({"id": "ordinary", "result": {"healthy": True}})
            await until(lambda: host.notice_upserts and sync.router.responses)
            assert not sync.written
            notice = host.notice_upserts[-1]
            session = notice.session_id
            assert notice.blocking == {"scope": "session", "targetId": session}
            assert notice.interaction_type == "input_request"
            assert host.state_updates[-1]["status"] == "waiting_approval"
            assert await runtime.get_session_notices(session) == (notice,)
            schema = notice.actions[0]["input"]["uiSchema"]
            assert schema["component"] == "inputRequest" and schema["version"] == 1
            assert schema["questions"][0]["options"][0]["description"] == "推荐"
            assert not schema["questions"][0]["allowCustom"]
            assert schema["questions"][1]["allowCustom"]
            for wrong in ["other", session]:
                with pytest.raises(RuntimeConflictError):
                    await runtime.respond_interaction(
                        wrong,
                        notice.notice_id,
                        "submit",
                        {**ANSWERS, "requestId": "fake"},
                    )
            with pytest.raises(RuntimeInvalidRequestError):
                await runtime.respond_interaction(
                    session,
                    "notice_fake",
                    "approve",
                    {"requestId": notice.context["requestId"]},
                )
            for action, data in [
                ("approve", ANSWERS),
                ("cancel", ANSWERS),
                ("submit", {}),
                (
                    "submit",
                    {"answers": {**ANSWERS["answers"], "q_0": {"optionIds": ["o_8"]}}},
                ),
                (
                    "submit",
                    {
                        "answers": {
                            **ANSWERS["answers"],
                            "q_0": {"customText": "different"},
                        }
                    },
                ),
            ]:
                with pytest.raises(RuntimeInvalidRequestError):
                    await runtime.respond_interaction(
                        session, notice.notice_id, action, data
                    )
            assert not sync.written
            results = await asyncio.gather(
                *(
                    runtime.respond_interaction(
                        session, notice.notice_id, "submit", ANSWERS
                    )
                    for _ in range(2)
                ),
                return_exceptions=True,
            )
            assert sum(isinstance(v, RuntimeConflictError) for v in results) == 1
            assert any(getattr(v, "ok", False) for v in results)
            assert sync.written == [
                {
                    "id": 0,
                    "result": {
                        "answers": {
                            "target": {"answers": ["测试"]},
                            "name": {"answers": ["备注内容"]},
                            "style": {"answers": ["深色"]},
                        }
                    },
                }
            ]
            assert not client._inputs.pending
            assert "备注内容" not in str(results) + str(host.notice_upserts)
            assert not await runtime.get_session_notices(session)
            assert host.state_updates[-1]["status"] == "running"
            with pytest.raises(RuntimeConflictError):
                await runtime.respond_interaction(
                    session, notice.notice_id, "submit", ANSWERS
                )

    asyncio.run(run())


def test_interaction_form_input_never_enters_debug_or_error_logs():
    from test_connector_server_rpc import MemoryWebSocket

    from connector.server import rpc

    value = "SENSITIVE-CODEX-QUESTION-ANSWER-TEST"
    data = {"answers": {"q_0": {"customText": value}}}
    assert value not in str(rpc.sanitize_rpc_log_value({"inputData": data}))
    messages = []

    async def exercise():
        channel = rpc.ConnectorRpcChannel()
        websocket = MemoryWebSocket()
        channel.set_connection(websocket)
        try:

            async def dispatch(method, params):
                assert params["inputData"] == data
                raise OSError(value)

            await channel.handle_message(
                {
                    "id": "test",
                    "method": "interaction.respond",
                    "type": "request",
                    "params": {
                        "noticeId": "notice_codex_input_example",
                        "inputData": data,
                    },
                },
                dispatch,
            )
            assert websocket.sent and value not in str(websocket.sent)
        finally:
            channel.clear_connection()

    sink = rpc.logger.add(messages.append, level="DEBUG", diagnose=True)
    try:
        asyncio.run(exercise())
    finally:
        rpc.logger.remove(sink)
    assert messages and value not in str(messages)


@pytest.mark.parametrize("how", ["cancel", "resolved", "stop", "terminal", "lost"])
def test_pending_input_closes_when_no_longer_owned(how):
    async def run():
        async with running() as (sync, client, host, runtime):
            ask(sync, request_id="rpc")
            await until(lambda: host.notice_upserts)
            notice = host.notice_upserts[-1]
            session = notice.session_id
            if how == "cancel":
                await runtime.respond_interaction(session, notice.notice_id, "cancel")
            if how == "resolved":
                sync.incoming.put(
                    {
                        "method": "serverRequest/resolved",
                        "params": {"threadId": "other", "requestId": "rpc"},
                    }
                )
                await until(lambda: sync.router.notifications)
                assert len(client._inputs.pending) == 1
                sync.incoming.put(
                    {
                        "method": "serverRequest/resolved",
                        "params": {"threadId": "thread", "requestId": "rpc"},
                    }
                )
            if how == "terminal":
                await client._emit(
                    {
                        "method": "turn/interrupted",
                        "params": {"threadId": "thread", "turnId": "turn"},
                    }
                )
            if how == "stop":
                await runtime.stop()
            if how == "lost":
                sync.incoming.put(EOFError())
            await until(lambda: len(host.notice_upserts) > 1)
            assert not client._inputs.pending
            assert not await runtime.get_session_notices(session)
            assert not host.notice_upserts[-1].response_required
            assert sync.written == (
                [{"id": "rpc", "result": {"answers": {}}}]
                if how in {"cancel", "terminal"}
                else []
            )

    asyncio.run(run())


@pytest.mark.parametrize("bad", ["secret", "duplicate", "missing", "invalid"])
def test_bad_or_protected_requests_do_not_open_plain_text_input(bad):
    async def run():
        async with running() as (sync, client, host, _):
            params = deepcopy(PARAMS)
            if bad == "secret":
                params["questions"][0]["isSecret"] = True
            elif bad == "duplicate":
                params["questions"][1]["id"] = "target"
            elif bad == "missing":
                del params["threadId"]
            else:
                params["questions"][0]["options"] = "invalid"
            ask(sync, params)
            await until(lambda: sync.written)
            assert sync.written == [{"id": 0, "result": {"answers": {}}}]
            assert not host.notice_upserts and not client._inputs.pending

    asyncio.run(run())


def test_independent_requests_do_not_unlock_one_another():
    async def run():
        async with running() as (sync, client, host, runtime):
            ask(sync)
            ask(sync)
            ask(sync, {**PARAMS, "itemId": "second"}, request_id=1)
            await until(lambda: len(host.notice_upserts) == 2)
            first, second = host.notice_upserts
            assert first.notice_id != second.notice_id
            for notice, status in [(first, "waiting_approval"), (second, "running")]:
                await runtime.respond_interaction(
                    notice.session_id, notice.notice_id, "cancel"
                )
                assert host.state_updates[-1]["status"] == status
            assert [w["id"] for w in sync.written] == [0, 1]
            assert not client._inputs.pending

    asyncio.run(run())


def test_cancelled_responder_completes_inflight_write_once():
    async def run():
        async with running() as (sync, client, host, runtime):
            entered = threading.Event()
            release = threading.Event()

            def blocked(msg):
                entered.set()
                assert release.wait(3)
                sync.written.append(msg)

            sync._write_message = blocked
            ask(sync)
            await until(lambda: host.notice_upserts)
            notice = host.notice_upserts[-1]
            task = asyncio.create_task(
                runtime.respond_interaction(
                    notice.session_id, notice.notice_id, "submit", ANSWERS
                )
            )
            await until(entered.is_set)
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert len(sync.written) == 1 and not client._inputs.pending
            assert not await runtime.get_session_notices(notice.session_id)
            assert host.notice_upserts[-1].status == "resolved"

    asyncio.run(run())


@pytest.mark.parametrize("terminal", ["turn/completed", "turn/failed"])
@pytest.mark.parametrize("nested", [True, False])
def test_late_turn_does_not_release_new_question(terminal, nested):
    async def run():
        async with running() as (sync, client, host, runtime):
            ask(sync)
            await until(lambda: host.notice_upserts)
            notice = host.notice_upserts[-1]
            old = (
                {"turn": {"id": "old", "status": terminal.split("/")[1]}}
                if nested
                else {"turnId": "old"}
            )
            await client._emit(
                {"method": terminal, "params": {"threadId": "thread", **old}}
            )
            assert not sync.written
            assert (await runtime.get_session_notices(notice.session_id)) == (notice,)
            assert host.state_updates[-1]["status"] == "waiting_approval"
            await runtime.respond_interaction(
                notice.session_id, notice.notice_id, "submit", ANSWERS
            )
            assert len(sync.written) == 1
            ask(sync, {**PARAMS, "turnId": "old"}, request_id=42)
            await until(lambda: len(sync.written) == 2)
            assert sync.written[-1] == {"id": 42, "result": {"answers": {}}}

    asyncio.run(run())


def test_disconnected_host_does_not_prevent_pending_cleanup_or_sdk_stop():
    async def run():
        async with running() as (sync, client, host, runtime):
            ask(sync)
            ask(sync, {**PARAMS, "itemId": "second"}, 1)
            await until(lambda: len(host.notice_upserts) == 2)
            session = host.notice_upserts[-1].session_id

            async def offline(notice):
                raise OSError("offline")

            host.notice_upsert = offline
            await runtime.stop()
            assert not client._inputs.pending
            assert not await runtime.get_session_notices(session)
            assert sync.router.failure is not None

    asyncio.run(run())
