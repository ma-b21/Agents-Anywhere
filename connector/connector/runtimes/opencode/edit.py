"""Edit only a confirmed AA queue admission, without touching workspace files."""

from __future__ import annotations

from connector.runtime_protocol.errors import RuntimeConflictError
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.session_sync import _data
from connector.runtimes.opencode.timeline import message_item_id


async def boundary(control, aa, native, target):
    # Called inside OpenCodeControl.serial, after checking the active owner.
    detail = _data(await control.client.session_detail(native), dict)
    control.check()
    if detail.get("id") != native or detail.get("revert") is not None:
        raise RuntimeConflictError("Resolve the existing OpenCode revert first")
    inbox = _data(await control.client.inbox(native), list)
    control.check()
    if inbox:
        raise RuntimeConflictError("OpenCode has pending input")
    head = await control._head(native)
    if not head or message_item_id(aa, head, "message", 0) != target:
        raise RuntimeConflictError("The latest OpenCode message has changed")
    op = control.store.operation(control.source.generation, native, head)
    if not op or op["kind"] != "queue" or op["status"] not in {"observed", "accepted"}:
        raise RuntimeConflictError("Only an ordinary OpenCode prompt can be edited")
    return head


async def stage(control, native, head):
    # The default is file restoration. Always opt out. A successful native
    # prompt commits this staged boundary *after* validating the new input.
    control.check()
    value = _data(
        await control.client.write_json(
            control.client._session_path(native, "/revert/stage"),
            {"messageID": head, "files": False},
        ),
        dict,
    )
    control.check()
    if value.get("messageID") != head or value.get("files", []) != []:
        raise OpenCodeProtocolError()
    # The native client is a separate writer. Do not let a prompt commit a
    # new input or a different staged boundary that appeared during staging.
    if await control._head(native) != head or _data(
        await control.client.inbox(native), list
    ):
        raise RuntimeConflictError(
            "OpenCode changed while editing. Check the staged revert."
        )
    current = _data(await control.client.session_detail(native), dict)
    control.check()
    if current.get("id") != native or current.get("revert") != value:
        raise RuntimeConflictError("The OpenCode revert changed while editing")
    return value


async def clear_rejected(control, native, staged):
    """Undo only our still-pending, conversation-only stage after a known rejection."""
    try:
        control.check()
        current = _data(await control.client.session_detail(native), dict)
        control.check()
        if current.get("id") != native or current.get("revert") != staged:
            return
        if await control._head(native) != staged.get("messageID"):
            return
        await control.client.clear_revert(native)
    except (OpenCodeHTTPError, OpenCodeProtocolError, OpenCodeTransportError):
        # Never replay a prompt or clear an unknown boundary. Re-read on the
        # next action and refer a remaining staged revert to the native app.
        return
