import asyncio
import base64
import hashlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers
from test_opencode_session_control import create_payload, make_service, state_result

from agent_server.api.sessions_fs import create_attachments
from agent_server.core.models import (
    AttachmentRef,
    InlineAttachmentRef,
    MessageCreateRequest,
    SessionSteerRequest,
)
from agent_server.services.session_run import SessionRunInvalidConfigError

BODY = "合成附件".encode()
INLINE = InlineAttachmentRef(
    fileId="local",
    name="文件 名.txt",
    mediaType="text/plain",
    contentBase64=base64.b64encode(BODY).decode(),
)
STORED = {
    "fileId": "file_test",
    "name": INLINE.name,
    "mediaType": "text/plain",
    "sha256": hashlib.sha256(BODY).hexdigest(),
    "size": len(BODY),
}


def test_create_only_attachments_replay_is_a_probe_without_uploads():
    async def run():
        service, store, manager = make_service(honor_allocated_id=True)
        store.save_user_uploaded_file = AsyncMock(return_value=STORED)
        payload = create_payload().model_copy(
            update={"content": "", "attachments": [INLINE]}
        )
        first = await service.create_and_start_session(payload, user_id="owner")
        second = await service.create_and_start_session(payload, user_id="owner")
        assert first["session"].id == second["session"].id
        assert first["attachments"] == [STORED]
        store.create_session.assert_awaited_once()
        store.save_user_uploaded_file.assert_awaited_once()
        once, replay = (call.args[2] for call in manager.request.await_args_list)
        assert once["content"] == replay["content"] == ""
        assert once["attachments"] == [STORED]
        assert replay["attachments"] == [{**STORED, "fileId": "file_replay_0"}]
        assert replay["runtimeOptions"] == {"reconcileOnly": True}
        assert "contentBase64" not in repr(manager.request.await_args_list)
        assert INLINE.contentBase64 not in repr(manager.request.await_args_list)

    asyncio.run(run())


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "../file"},
        {"name": "x\ninjected"},
        {"mediaType": "application/pdf"},
        {"contentBase64": "////"},
        {"contentBase64": "AA=="},
        {"mediaType": "image/png"},
        {"mediaType": "image/jpeg"},
        {"size": 2},
        {"sha256": "f" * 64},
        {"contentBase64": base64.b64encode(b"x" * (1024 * 1024 + 1)).decode()},
    ],
    ids=[
        "path",
        "newline",
        "unsupported",
        "utf8",
        "nul",
        "png",
        "jpeg",
        "size",
        "digest",
        "limit",
    ],
)
def test_bad_inline_files_never_allocate_a_session_or_upload(changes):
    service, store, manager = make_service()
    payload = create_payload().model_copy(
        update={"attachments": [INLINE.model_copy(update=changes)]}
    )
    with pytest.raises(SessionRunInvalidConfigError):
        asyncio.run(service.create_and_start_session(payload, user_id="owner"))
    store.create_session.assert_not_awaited()
    manager.request.assert_not_awaited()


@pytest.mark.parametrize("steer", [True, False])
def test_send_and_steer_use_scoped_metadata_never_inline_content(steer):
    service, store, manager = make_service(
        native_state=state_result("running" if steer else "idle")
    )
    store.read_uploaded_file_metadata = AsyncMock(
        return_value={**STORED, "contentBase64": INLINE.contentBase64}
    )
    perform = service.steer_session if steer else service.send_message
    request = SessionSteerRequest if steer else MessageCreateRequest
    payload = request(
        content="",
        clientMessageId="files",
        attachments=[AttachmentRef(fileId="file_test")],
    )
    asyncio.run(perform("platform_session", payload, user_id="owner"))
    store.read_uploaded_file_metadata.assert_awaited_once_with(
        session_id="platform_session",
        user_id="owner",
        file_id="file_test",
    )
    args = manager.request.await_args_list[-1].args
    assert args[1] == ("session.steer" if steer else "session.send_message")
    assert args[2]["content"] == ""
    assert args[2]["timelineAttachments"] == [STORED]
    assert "contentBase64" not in repr(args[2])
    assert (
        service._require_session_capability.await_args.args[1] == "runtime.attachment"
    )


def test_multiple_stored_files_cannot_bypass_one_message_budget():
    service, store, manager = make_service()
    store.read_uploaded_file_metadata = AsyncMock(
        side_effect=[STORED, {**STORED, "fileId": "file_2", "size": 1024 * 1024}]
    )
    payload = MessageCreateRequest(
        content="",
        clientMessageId="files",
        attachments=[AttachmentRef(fileId="file_test"), AttachmentRef(fileId="file_2")],
    )
    with pytest.raises(SessionRunInvalidConfigError, match="1 MiB"):
        asyncio.run(service.send_message("platform_session", payload, user_id="owner"))
    assert [call.args[1] for call in manager.request.await_args_list] == [
        "session.state"
    ]


@pytest.mark.parametrize(
    ("size", "mime", "status"),
    [
        (1024 * 1024, "text/plain", 413),
        (4, "image/png", 422),
        (12, "application/pdf", 422),
    ],
)
def test_session_upload_preflights_all_files_before_persisting_any(size, mime, status):
    db = SimpleNamespace(
        get_session=AsyncMock(return_value=SimpleNamespace(runtime="opencode"))
    )
    service = SimpleNamespace(save_user_upload=AsyncMock())
    files = [
        UploadFile(
            file=BytesIO(BODY),
            filename="文本.txt",
            headers=Headers({"content-type": "text/plain"}),
        ),
        UploadFile(
            file=BytesIO(b"t" * size),
            filename="b",
            headers=Headers({"content-type": mime}),
        ),
    ]
    with pytest.raises(HTTPException) as error:
        asyncio.run(create_attachments("session", files, "owner", db, service))
    assert error.value.status_code == status
    assert files[1].file.tell() <= 1024 * 1024 - len(BODY) + 1
    service.save_user_upload.assert_not_awaited()
