"""Session-only native commands. A callback ACK is not a completed turn."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass

from connector.runtime_protocol import RuntimeCommand, RuntimeCommandResult
from connector.runtime_protocol.errors import (
    RuntimeConflictError,
    RuntimeInvalidRequestError,
)
from connector.runtimes.opencode.control_store import digest
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.session_sync import _data
from connector.runtimes.opencode.sessions import _text, _timestamp

_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_NATIVE_ONLY = frozenset(
    [
        "compact",
        "init",
        "review",
        "goal",
        "share",
        "unshare",
        "fork",
        "undo",
        "redo",
        "revert",
        "delete",
        "export",
        "import",
        "rename",
        "clear",
        "reset",
        "abort",
        "quit",
        "exit",
        "new",
        "sessions",
        "sync",
        "login",
        "logout",
        "auth",
        "connect",
        "disconnect",
        "permission",
        "permissions",
        "mcp",
        "models",
        "agent",
        "agents",
        "skills",
        "plugins",
        "shell",
        "terminal",
        "run",
        "exec",
        "publish",
        "install",
        "update",
        "upgrade",
    ]
)
_ERRORS = (OpenCodeTransportError, OpenCodeHTTPError, OpenCodeProtocolError)
_REASON = "Use the native OpenCode client for this command."


@dataclass(frozen=True, slots=True)
class _Entry:
    command: RuntimeCommand
    template: str | None = None


def _plain(text):
    # Only plain prompt templates. File mentions, shell interpolation, named
    # placeholders and agent / model overrides remain in the native client.
    return (
        isinstance(text, str)
        and len(text) <= 4096
        and not re.search(
            r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u2028\u2029@$\x60]|!\s*\{|\{(?:env|file):",
            text,
        )
    )


def _templates(documents):
    # /api/config is the local service's layered configuration. Retain only
    # unambiguous literal templates for this request. Never cache or forward
    # config documents, provider settings, credentials, or the template text.
    if not isinstance(documents, list) or len(documents) > 256:
        return {}
    templates = {}
    for doc in documents:
        if not isinstance(doc, dict) or doc.get("type") not in (
            "directory",
            "document",
        ):
            return {}
        if doc["type"] == "directory":
            continue
        info = doc.get("info")
        if not isinstance(info, dict):
            return {}
        declared = info.get("commands", {})
        if not isinstance(declared, dict) or len(declared) + len(templates) > 1024:
            return {}
        for name, fields in declared.items():
            if name in templates:
                templates[name] = None
                continue
            templates[name] = None
            if not isinstance(fields, dict) or fields.keys() - {
                "template",
                "description",
            }:
                continue
            template = fields.get("template")
            if (
                isinstance(template, str)
                and 0 < len(template) <= 4096
                and template.strip()
                and template.count("$ARGUMENTS") <= 1
                and _plain(template.replace("$ARGUMENTS", ""))
            ):
                templates[name] = (template, fields.get("description"))
    return templates


async def _catalog(control, cwd):
    compact = _Entry(
        RuntimeCommand(
            "compact",
            "Compact conversation",
            "Summarize the current OpenCode session.",
            category="opencode",
        )
    )
    params = {"location[directory]": cwd}
    control.check()
    try:
        response = await control.client.read_json("/api/command", params=params)
        control.check()
    except _ERRORS:
        control.check()
        return {"compact": compact}
    if not isinstance(response, dict) or not isinstance(response.get("location"), dict):
        raise OpenCodeProtocolError()
    actual = _text(response["location"].get("directory"), limit=32768)
    if os.path.normcase(os.path.normpath(actual)) != os.path.normcase(
        os.path.normpath(cwd)
    ):
        raise OpenCodeProtocolError()
    rows = response.get("data")
    if not isinstance(rows, list) or len(rows) > 1024:
        raise OpenCodeProtocolError()
    counts = {}
    for row in rows:
        if not isinstance(row, dict):
            raise OpenCodeProtocolError()
        name = _text(row.get("name"), limit=512)
        if _NAME.fullmatch(name):
            counts[name] = counts.get(name, 0) + 1
    templates = {}
    if counts.keys() - _NATIVE_ONLY:
        try:
            templates = _templates(
                await control.client.read_json("/api/config", params=params)
            )
        except _ERRORS:
            # Older service versions may not expose a verifiable template.
            pass
        control.check()
    result = {"compact": compact}
    for row in rows:
        name = row["name"]
        if name in result or name not in counts:
            continue
        entry = templates.get(name)
        enabled = (
            name not in _NATIVE_ONLY
            and counts[name] == 1
            and entry is not None
            and row.get("description") == entry[1]
        )
        template = entry[0] if enabled else None
        result[name] = _Entry(
            RuntimeCommand(
                id=name,
                title=name,
                category="opencode",
                enabled=enabled,
                description="OpenCode project command" if enabled else None,
                accepts_args=bool(template and "$ARGUMENTS" in template),
                disabled_reason=None if enabled else _REASON,
            ),
            template,
        )
    return result


async def list_commands(control, aa, native, query, limit):
    if (
        type(limit) is not int
        or not 1 <= limit <= 200
        or (query is not None and (not isinstance(query, str) or len(query) > 256))
    ):
        raise RuntimeInvalidRequestError("Invalid OpenCode command query")
    async with control.serial(aa):
        native = control.resolve(aa, native)
        detail = await control.detail(native)
        binding = control.store.binding(control.source.generation, native)
        if (
            not binding
            or binding["frozen"]
            or not binding["confirmed"]
            or detail.archived_at is not None
        ):
            raise RuntimeConflictError(
                "Confirm OpenCode takeover before using commands"
            )
        entries = await _catalog(control, detail.cwd)
        if (await control.detail(native)).cwd != detail.cwd:
            raise RuntimeConflictError("OpenCode project changed; reload commands")
        commands = [
            e.command
            for name, e in entries.items()
            if not query or query.lower() in name
        ]
        return tuple(sorted(commands, key=lambda command: not command.enabled)[:limit])


def _arguments(command, raw, args, client_id):
    if (
        not isinstance(command, str)
        or not _NAME.fullmatch(command)
        or not isinstance(client_id, str)
        or not _ID.fullmatch(client_id)
        or not isinstance(args, (list, tuple))
        or len(args) > 32
        or any(
            not _plain(a) or not a or len(a.split()) != 1 or a.strip() != a
            for a in args
        )
    ):
        raise RuntimeInvalidRequestError("Invalid OpenCode command or arguments")
    text = " ".join(args)
    if raw is not None:
        if (
            not isinstance(raw, str)
            or len(raw) > 4096
            or raw.strip().split() != ["/" + command, *args]
            or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", raw)
        ):
            raise RuntimeInvalidRequestError(
                "OpenCode requires an exact single-line command"
            )
        text = raw.strip()[len(command) + 1 :].lstrip()
    if not _plain(text) or (command == "compact" and text):
        raise RuntimeInvalidRequestError("Unsupported OpenCode command arguments")
    return text


def _outcome(command, status):
    if status in ("accepted", "observed"):
        return RuntimeCommandResult(command, result={"deliveryStatus": "accepted"})
    if status == "rejected":
        return RuntimeCommandResult(
            command,
            ok=False,
            code="opencode_command_rejected",
            message="OpenCode rejected this command.",
            result={"deliveryStatus": "rejected"},
        )
    return RuntimeCommandResult(
        command,
        ok=False,
        code="opencode_command_unknown",
        message="Command result is unknown. Check the native session before trying again.",
        result={"deliveryStatus": "unknown"},
    )


def _compact_ack(value, native, msg):
    row = _data(value, dict)
    if (
        row.get("id") != msg
        or row.get("sessionID") != native
        or row.get("type") != "compaction"
        or row.get("delivery") != "queue"
        or not isinstance(row.get("time"), dict)
    ):
        raise OpenCodeProtocolError()
    _timestamp(row["time"].get("created"))


async def _observe_command(control, native, old_head, old_busy, entry, text, msg, cwd):
    # /command returns 204 and assigns its own user ID. Only bind a single
    # new user turn with the expected native expansion and previous head.
    # Compaction has its own ID and does not add a user turn.
    for delay in (0, 0.05, 0.15, 0.30, 0.5):
        if delay:
            await asyncio.sleep(delay)
        detail = await control.detail(native)
        busy = detail.stamp.busy
        if detail.cwd != cwd or detail.archived_at is not None:
            return False
        if busy is None or busy == old_busy:
            continue
        head = old_head
        if entry.command.id == "compact":
            if await control._head(native) != old_head:
                return False
            try:
                row = _data(await control.client.message(native, msg), dict)
            except OpenCodeHTTPError as error:
                if error.status_code == 404:
                    continue
                raise
            if row.get("id") != msg or row.get("type") != "compaction":
                return False
        else:
            value = await control.client.read_json(
                control.client._session_path(native, "/message"),
                params={"order": "desc", "type": "user", "limit": 2},
            )
            rows = value.get("data") if isinstance(value, dict) else None
            if not isinstance(rows, list) or not all(
                isinstance(row, dict) and row.get("type") == "user" for row in rows
            ):
                raise OpenCodeProtocolError()
            if not rows or rows[0].get("id") == old_head:
                continue
            if len(rows) != (2 if old_head else 1) or (
                old_head and rows[1].get("id") != old_head
            ):
                return False
            row = rows[0]
            head = _text(row.get("id"))
            expected = entry.template.replace("$ARGUMENTS", text).strip()
            if (
                not head.startswith("msg_")
                or row.get("text") != expected
                or any(row.get(k) for k in ("files", "agents", "skills"))
            ):
                return False
        if (
            not isinstance(row.get("time"), dict)
            or _timestamp(row["time"].get("created")) < busy
        ):
            return False
        checked = await control.detail(native)
        if (
            checked.stamp.busy != busy
            or checked.cwd != cwd
            or checked.archived_at is not None
        ):
            return False
        control.store.activity(control.source.generation, native, head=head, busy=busy)
        return True
    return False


async def execute_command(control, aa, native, command, raw, args, client_id):
    text = _arguments(command, raw, args, client_id)
    async with control.serial(aa):
        native = control.resolve(aa, native)
        generation = control.source.generation
        key = digest([generation, native, "command", client_id])
        op_id = "command-" + key
        fingerprint = digest([command, text])
        old = control.store.operation(generation, native, op_id)
        if old:
            await control.detail(native)
            if old["kind"] != "command" or old["fingerprint"] != fingerprint:
                raise RuntimeConflictError(
                    "OpenCode command ID already used for a different command"
                )
            return _outcome(command, old["status"])
        before = await control.detail(native)
        if command == "compact":
            entry = _Entry(RuntimeCommand("compact", "Compact conversation"))
        else:
            entry = (await _catalog(control, before.cwd)).get(command)
        if (
            not entry
            or not entry.command.enabled
            or (text and not entry.command.accepts_args)
        ):
            raise RuntimeInvalidRequestError(
                "Unsupported OpenCode command or arguments"
            )
        detail, state = await control.observe(native, require_unstaged=True)
        if (
            before.cwd != detail.cwd
            or detail.archived_at is not None
            or state.status not in ("idle", "error")
        ):
            raise RuntimeConflictError(
                "OpenCode commands require an idle project session"
            )
        await control._assert_activity(native, detail)
        old_head = control.store.binding(generation, native)["head"]
        msg = "msg_" + key[:32]
        body = (
            {"id": msg, "delivery": "queue"}
            if command == "compact"
            else {"name": command, "text": text, "delivery": "queue"}
        )
        path = control.client._session_path(
            native, "/compact" if command == "compact" else "/command"
        )
        op, fresh = control.store.prepare(
            generation, native, op_id, fingerprint, "command", client_id
        )
        if not fresh:
            return _outcome(command, op["status"])
        status = "prepared"
        try:
            control.check()
            try:
                value = await control.client.write_json(path, body)
            except OpenCodeHTTPError as error:
                if 400 <= error.status_code < 500:
                    status = "rejected"
            except (OpenCodeTransportError, OpenCodeProtocolError):
                pass
            else:
                control.check()
                if command == "compact":
                    _compact_ack(value, native, msg)
                elif value is not None:
                    raise OpenCodeProtocolError()
                if await _observe_command(
                    control,
                    native,
                    old_head,
                    detail.stamp.busy,
                    entry,
                    text,
                    msg,
                    detail.cwd,
                ):
                    status = "accepted"
        except _ERRORS:
            pass
        finally:
            control.request(native)
        control.check()
        if status != "prepared":
            control.store.finish(generation, native, op_id, status)
        return _outcome(command, status)
