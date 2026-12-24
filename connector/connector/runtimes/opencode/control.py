"""Native session controls; durable admission != execution completion.

Only explicit AA calls write. Reconnect/synchronization never replays POSTs.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from connector.runtime_protocol import RuntimeOperationResult
from connector.runtime_protocol.errors import (
    RuntimeConflictError,
    RuntimeInvalidRequestError,
    RuntimeUnavailableError,
)
from connector.runtimes.opencode import edit
from connector.runtimes.opencode.attachments import (
    inline_files,
    manifest,
    native_manifest,
)
from connector.runtimes.opencode.control_store import digest
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.session_sync import (
    _active,
    _data,
    _is_agent_reminder,
    _pending_count,
    _verified_decline,
)
from connector.runtimes.opencode.sessions import _text, parse_native_session
from connector.runtimes.opencode.state import ActivityObservation, project_session_state


def _input(content, client_id, attachments):
    descriptors = manifest(attachments)
    if (
        not isinstance(content, str)
        or (not content.strip() and not attachments)
        or len(content) > 262144
        or not isinstance(client_id, str)
        or not 1 <= len(client_id) <= 512
        or any(ord(c) < 32 or ord(c) == 127 for c in client_id)
    ):
        raise RuntimeInvalidRequestError(
            "OpenCode requires text or attachments and a stable clientMessageId"
        )
    if content.lstrip().startswith("/") and not re.match(
        r"^/[^\s/]*/", content.lstrip()
    ):
        raise RuntimeInvalidRequestError(
            "Use the OpenCode command endpoint for slash commands"
        )
    try:
        content.encode("utf-8")
        client_id.encode("utf-8")
    except UnicodeError:
        raise RuntimeInvalidRequestError("Invalid OpenCode input encoding") from None

    return descriptors


def _fingerprint(value, descriptors):
    return digest([value, descriptors] if descriptors else value)


def _selections(selections):
    result = {}
    for key, value in (selections or {}).items():
        if value is None:
            continue
        if key == "agent":
            result["agent"] = _text(value)
        elif key == "model":
            invalid = False
            try:
                if not isinstance(value, str) or not value.startswith(
                    "opencode-model:"
                ):
                    raise ValueError()
                parts = json.loads(value[len("opencode-model:") :])
                if not isinstance(parts, list) or len(parts) != 3:
                    raise ValueError()
                provider, model, variant = parts
                result["model"] = {"providerID": _text(provider), "id": _text(model)}
                if variant is not None:
                    result["model"]["variant"] = _text(variant)
            except (ValueError, TypeError, OpenCodeProtocolError):
                invalid = True
            if invalid:
                raise RuntimeInvalidRequestError("Invalid OpenCode model selection")
        else:
            raise RuntimeInvalidRequestError("Unsupported OpenCode selection")
    return result


class OpenCodeControl:
    def __init__(
        self, *, client, identity, source, runtime_id, guard, request, download=None
    ):
        self.download = download
        self.client, self.identity, self.source = client, identity, source
        self.runtime_id, self.guard, self.request = runtime_id, guard, request
        self.store = identity.controls
        self._locks = {}

    def check(self):
        self.guard()
        self.identity.assert_current(self.source)
        self.identity.assert_endpoint(self.source, self.client.endpoint.url)
        if self.client._closed:
            raise RuntimeUnavailableError("OpenCode control connection is closed")

    @asynccontextmanager
    async def serial(self, aa):
        self.check()
        _text(aa)
        if aa not in self._locks:
            if len(self._locks) >= 32:
                raise RuntimeUnavailableError(
                    "OpenCode control concurrency limit reached"
                )
            self._locks[aa] = [asyncio.Lock(), 0]
        entry = self._locks[aa]
        entry[1] += 1
        try:
            async with entry[0]:
                self.check()
                yield
        finally:
            entry[1] -= 1
            if not entry[1]:
                del self._locks[aa]

    def resolve(self, aa, native=None, *, owned=True):
        self.check()
        native = native or self.store.native_for(self.source.generation, aa)
        if native is None or self.identity.session_id(self.source, native) != aa:
            raise RuntimeInvalidRequestError(
                "OpenCode native session binding is unavailable"
            )
        b = self.store.binding(self.source.generation, native)
        if owned and (b is None or not b["takeover"]):
            raise RuntimeConflictError("Explicit OpenCode session takeover is required")
        return native

    def result(self, aa, native, *, ok=True, code=None, **fields):
        return RuntimeOperationResult(
            ok=ok,
            code=code,
            result={
                "sessionId": aa,
                "externalSessionId": native,
                "runtime": "opencode",
                "runtimeId": self.runtime_id,
                **fields,
            },
        )

    async def detail(self, native, *, require_unstaged=False):
        self.check()
        data = _data(await self.client.session_detail(native), dict)
        if require_unstaged and data.get("revert") is not None:
            # Any native /prompt would commit a pending revert, even one
            # staged outside AA or left uncertain after a dropped response.
            raise RuntimeConflictError("Resolve the existing OpenCode revert first")
        result = parse_native_session(data, expected_id=native)
        self.check()
        self.identity.assert_anchor(self.source, native, result.stamp.created)
        b = self.store.binding(self.source.generation, native)
        if (
            b is not None
            and b["created"] is not None
            and b["created"] != result.stamp.created
        ):
            raise RuntimeConflictError("OpenCode native session identity changed")
        return result

    async def observe(self, native, *, require_unstaged=False):
        before = await self.detail(native, require_unstaged=require_unstaged)
        active = _active(await self.client.active(), native)
        self.check()
        inbox = _pending_count(
            await self.client.inbox(native), native, prefix="msg_", limit=100000
        )
        self.check()
        permissions = _pending_count(
            await self.client.pending_permissions(native),
            native,
            prefix="per",
            limit=512,
        )
        self.check()
        forms = _pending_count(
            await self.client.pending_forms(native), native, prefix="frm_", limit=512
        )
        self.check()
        declined = await _verified_decline(
            self.client,
            self.identity,
            self.source,
            before,
            active,
            inbox,
            permissions or forms,
        )
        after = await self.detail(native, require_unstaged=require_unstaged)
        if before.revision != after.revision:
            raise RuntimeConflictError(
                "OpenCode session changed during control calibration"
            )
        return after, project_session_state(
            after,
            ActivityObservation(
                active, inbox, bool(permissions or forms), True, declined
            ),
            identity=self.identity,
            source=self.source,
            runtime_id=self.runtime_id,
        )

    async def create(
        self,
        aa,
        content,
        *,
        title=None,
        cwd=None,
        selections=None,
        attachments=(),
        client_message_id=None,
        runtime_options=None,
    ):
        descriptors = _input(content, client_message_id, attachments)
        selection = _selections(selections)
        reconcile = runtime_options == {"reconcileOnly": True}
        if runtime_options and not reconcile:
            raise RuntimeInvalidRequestError("Unsupported OpenCode runtime options")
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            raise RuntimeInvalidRequestError(
                "OpenCode requires an absolute project directory"
            )
        _text(cwd, limit=32768)
        if title is not None:
            _text(title, limit=32768, empty=True, multiline=True)
        async with self.serial(aa):
            generation = self.source.generation
            self.store.claim_create(generation, aa, client_message_id)
            native = (
                self.store.native_for(generation, aa)
                or "ses_" + digest([generation, aa])[:32]
            )
            body = {"id": native, "location": {"directory": cwd}, **selection}
            if title is not None:
                body["title"] = title
            fingerprint = _fingerprint([body, content, client_message_id], descriptors)
            if reconcile:
                return await self._reconcile_create(
                    aa,
                    native,
                    client_message_id,
                    fingerprint,
                    body,
                    selection,
                    content,
                    descriptors,
                )
            binding = self.store.bind(generation, native, aa, origin="created")
            if binding["origin"] != "created" or binding["released"]:
                raise RuntimeConflictError(
                    "OpenCode create cannot replace an imported or released binding"
                )
            op, fresh = self.store.prepare(
                generation,
                native,
                "create",
                fingerprint,
                "create",
                client_message_id,
            )
            created = None
            if fresh:
                self.check()
                try:
                    response = await self.client.write_json("/api/session", body)
                    self.check()
                    created = parse_native_session(
                        _data(response, dict), expected_id=native
                    )
                except OpenCodeHTTPError as exc:
                    if 400 <= exc.status_code < 500:
                        self.store.finish(generation, native, "create", "rejected")
                    return self.result(
                        aa,
                        native,
                        ok=False,
                        code="opencode_create_failed",
                        created=False,
                        deliveryStatus="rejected"
                        if 400 <= exc.status_code < 500
                        else "unknown",
                    )
                except (OpenCodeTransportError, OpenCodeProtocolError):
                    return self.result(
                        aa,
                        native,
                        ok=False,
                        code="opencode_delivery_unknown",
                        created=False,
                        deliveryStatus="unknown",
                    )
            elif op["status"] == "rejected":
                return self.result(
                    aa,
                    native,
                    ok=False,
                    code="opencode_create_failed",
                    created=False,
                    deliveryStatus="rejected",
                )
            else:
                try:
                    created = await self.detail(native)
                except (
                    OpenCodeHTTPError,
                    OpenCodeTransportError,
                    OpenCodeProtocolError,
                ):
                    return self.result(
                        aa,
                        native,
                        ok=False,
                        code="opencode_delivery_unknown",
                        created=False,
                        deliveryStatus="unknown",
                    )
            self.check()
            if op["status"] != "accepted" and (
                created.cwd != cwd
                or (title is not None and created.title != title)
                or not self._selection_matches(created, selection)
            ):
                raise RuntimeConflictError(
                    "OpenCode creation parameters require native reconciliation"
                )
            self.store.update_binding(
                generation, native, takeover=True, created=created.stamp.created
            )
            self.store.finish(generation, native, "create", "accepted")
            self.request(native)
            msg = "msg_" + digest([generation, native, client_message_id])[:32]
            files = []
            if self.store.operation(generation, native, msg) is None:
                try:
                    files = await inline_files(
                        self.download, self.check, aa, attachments, descriptors
                    )
                except (RuntimeInvalidRequestError, RuntimeUnavailableError):
                    self.check()
                    return self.result(
                        aa,
                        native,
                        ok=False,
                        code="opencode_attachment_failed",
                        created=True,
                        accepted=False,
                        deliveryStatus="rejected",
                        clientMessageId=client_message_id,
                    )
                try:
                    detail, state = await self.observe(native)
                    await self._assert_activity(native, detail)
                    if state.status not in ("idle", "error"):
                        raise RuntimeConflictError(
                            "OpenCode created session is not idle"
                        )
                except RuntimeConflictError:
                    return self.result(
                        aa,
                        native,
                        ok=False,
                        code="opencode_external_activity",
                        created=True,
                        accepted=False,
                        deliveryStatus="rejected",
                    )
                except (
                    OpenCodeHTTPError,
                    OpenCodeTransportError,
                    OpenCodeProtocolError,
                ):
                    return self.result(
                        aa,
                        native,
                        ok=False,
                        code="opencode_delivery_unknown",
                        created=True,
                        accepted=False,
                        deliveryStatus="unknown",
                    )
            return await self._prompt(
                aa,
                native,
                content,
                client_message_id,
                "queue",
                created=True,
                descriptors=descriptors,
                attachments=attachments,
                files=files,
                selections=selection,
            )

    async def _reconcile_create(
        self, aa, native, client_id, fingerprint, body, selection, content, descriptors
    ):
        """Probe an earlier request without creating, selecting, sending or taking over."""
        generation = self.source.generation
        binding = self.store.binding(generation, native)
        op = self.store.operation(generation, native, "create")
        if op is None or binding is None:
            return self.result(
                aa,
                None,
                ok=False,
                code="opencode_create_result_unknown",
                created=False,
                accepted=False,
                deliveryStatus="unknown",
            )
        if (
            binding["origin"] != "created"
            or binding["aa"] != aa
            or op["clientId"] != client_id
            or op["fingerprint"] != fingerprint
        ):
            raise RuntimeConflictError("OpenCode creation identity conflict")
        msg = "msg_" + digest([generation, native, client_id])[:32]
        prompt = self.store.operation(generation, native, msg)
        if prompt and (
            prompt["kind"] != "queue"
            or prompt["clientId"] != client_id
            or prompt["fingerprint"]
            != _fingerprint(self._prompt_body(msg, content, "queue"), descriptors)
            or prompt["choices"] != digest(selection)
        ):
            raise RuntimeConflictError("OpenCode first message identity conflict")
        created = False
        status = "unknown"
        try:
            if op["status"] == "rejected":
                status = "rejected"
            else:
                detail = await self.detail(native)
                if op["status"] != "accepted" and (
                    detail.cwd != body["location"]["directory"]
                    or ("title" in body and detail.title != body["title"])
                    or not self._selection_matches(detail, selection)
                ):
                    raise RuntimeConflictError("OpenCode creation identity conflict")
                created = True
                if prompt is not None:
                    if prompt["status"] in ("accepted", "observed"):
                        status = "accepted"
                    elif prompt["status"] == "rejected":
                        status = "rejected"
                    elif await self._recover_prompt(native, msg):
                        self.check()
                        self.store.finish(generation, native, msg, "accepted")
                        status = "accepted"
        except (OpenCodeHTTPError, OpenCodeTransportError, OpenCodeProtocolError):
            pass
        self.check()
        if created:
            self.request(native)
        accepted = status == "accepted"
        return self.result(
            aa,
            native,
            ok=accepted,
            created=created,
            accepted=accepted,
            code=None
            if accepted
            else (
                "opencode_delivery_unknown"
                if status == "unknown"
                else "opencode_create_failed"
            ),
            deliveryStatus=status,
            clientMessageId=client_id,
            **({"inboxId": msg, "nativeMessageId": msg} if prompt else {}),
        )

    async def _recover_prompt(self, native, msg):
        # Inbox and messages are separate facts, so a missing inbox item alone
        # must never be interpreted as rejected/not admitted.
        inbox = _data(await self.client.inbox(native), list)
        self.check()
        for item in inbox:
            if not isinstance(item, dict):
                raise OpenCodeProtocolError()
            if item.get("id") == msg:
                self._admission(item, native, msg)
                return True
        try:
            message = _data(await self.client.message(native, msg), dict)
        except OpenCodeHTTPError as exc:
            if exc.status_code == 404:
                return False
            raise
        self.check()
        if message.get("id") != msg or message.get("type") != "user":
            raise OpenCodeProtocolError()
        return True

    @staticmethod
    def _admission(value, native, msg):
        if (
            not isinstance(value, dict)
            or value.get("id") != msg
            or value.get("sessionID") != native
            or value.get("type") != "user"
            or not isinstance(value.get("time"), dict)
            or type(value["time"].get("created")) not in (int, float)
        ):
            raise OpenCodeProtocolError()

    @staticmethod
    def _prompt_body(msg, content, delivery):
        return {"id": msg, "text": content, "delivery": delivery, "resume": True}

    async def _prompt(
        self,
        aa,
        native,
        content,
        client_id,
        delivery,
        *,
        created=False,
        selections=None,
        descriptors,
        attachments,
        files=None,
        edit_head=None,
    ):
        generation = self.source.generation
        msg = "msg_" + digest([generation, native, client_id])[:32]
        body = self._prompt_body(msg, content, delivery)
        if self.store.operation(generation, native, msg) is None:
            self.store.prepare(
                generation,
                native,
                "input-" + msg,
                _fingerprint([content, delivery], descriptors),
                "options",
            )
            self._options(native, msg, selections)
            if descriptors:
                if not files:
                    raise RuntimeInvalidRequestError("Missing OpenCode attachment data")
                # Keep only the scoped AA IDs and a digest. This separate entry
                # survives the selection/input compaction and process restarts.
                self.store.prepare(
                    generation,
                    native,
                    "files-" + msg,
                    digest(descriptors),
                    "options",
                    ",".join(ref.file_id for ref in attachments),
                )
        fingerprint = _fingerprint(body, descriptors)
        op, fresh = self.store.prepare(
            generation,
            native,
            msg,
            fingerprint,
            delivery,
            client_id,
            choices=digest(selections) if selections else None,
        )
        status = op["status"]
        was_observed = status == "observed"
        if was_observed:
            status = "accepted"
        if fresh:
            if files:
                body["files"] = files
            self.check()
            staged = None
            try:
                if edit_head is not None:
                    staged = await edit.stage(self, native, edit_head)
                value = _data(
                    await self.client.write_json(
                        self.client._session_path(native, "/prompt"), body
                    ),
                    dict,
                )
                self.check()
                self._admission(value, native, msg)
                status = "accepted"
            except OpenCodeHTTPError as exc:
                status = "rejected" if 400 <= exc.status_code < 500 else "prepared"
                if staged is not None and status == "rejected":
                    if exc.status_code in {408, 499}:
                        status = "prepared"
                    else:
                        await edit.clear_rejected(self, native, staged)
            except (OpenCodeTransportError, OpenCodeProtocolError):
                status = "prepared"
        elif status == "prepared":
            try:
                if await self._recover_prompt(native, msg):
                    status = "accepted"
            except (OpenCodeHTTPError, OpenCodeTransportError, OpenCodeProtocolError):
                pass
        self.check()
        if status != "prepared" and not was_observed:
            self.store.finish(generation, native, msg, status)
        self.request(native)
        delivery_status = "unknown" if status == "prepared" else status
        return self.result(
            aa,
            native,
            ok=status == "accepted",
            code=None
            if status == "accepted"
            else "opencode_delivery_unknown"
            if status == "prepared"
            else "opencode_prompt_failed",
            created=created,
            accepted=status == "accepted",
            deliveryStatus=delivery_status,
            inboxId=msg,
            nativeMessageId=msg,
            clientMessageId=client_id,
        )

    async def send(
        self,
        aa,
        native,
        content,
        *,
        selections=None,
        attachments=(),
        client_message_id=None,
        cwd=None,
        delivery="queue",
        target_item_id=None,
    ):
        descriptors = _input(content, client_message_id, attachments)
        selection = _selections(selections)
        async with self.serial(aa):
            native = self.resolve(aa, native)
            msg = (
                "msg_"
                + digest([self.source.generation, native, client_message_id])[:32]
            )
            previous = self.store.operation(self.source.generation, native, msg)
            if target_item_id is not None:
                if delivery != "queue" or selection:
                    raise RuntimeInvalidRequestError("Edit cannot steer or switch OpenCode selections")
                if previous is not None:
                    recorded = self.store.operation(self.source.generation, native, "edit-" + msg)
                    if not recorded or recorded["fingerprint"] != digest(target_item_id):
                        raise RuntimeConflictError("OpenCode replacement ID is already in use")
            if previous is not None:
                await self.detail(native)
                return await self._prompt(
                    aa,
                    native,
                    content,
                    client_message_id,
                    delivery,
                    descriptors=descriptors,
                    attachments=attachments,
                    selections=selection,
                )
            creation = self.store.operation(self.source.generation, native, "create")
            if creation and creation["clientId"] == client_message_id:
                raise RuntimeConflictError(
                    "Reconcile the original OpenCode creation first"
                )
            self.store.prepare(
                self.source.generation,
                native,
                "input-" + msg,
                _fingerprint([content, delivery], descriptors),
                "options",
            )
            options = self.store.operation(
                self.source.generation, native, "options-" + msg
            )
            if (
                not selection
                and options is not None
                and options["fingerprint"] != digest({})
            ):
                raise RuntimeConflictError(
                    "Retry the original OpenCode selections explicitly to reconcile their outcome"
                )
            self._options(native, msg, selection)
            files = await inline_files(
                self.download, self.check, aa, attachments, descriptors
            )
            detail, state = await self.observe(native, require_unstaged=True)
            await self._assert_activity(native, detail)
            if cwd is not None and cwd != detail.cwd:
                raise RuntimeInvalidRequestError(
                    "OpenCode session directory cannot be changed by sending"
                )
            if delivery == "queue" and state.status not in ("idle", "error"):
                raise RuntimeConflictError("OpenCode session is not calibrated idle")
            if delivery == "steer" and (
                state.status != "running" or not state.metadata["processActive"]
            ):
                raise RuntimeConflictError(
                    "No OpenCode execution owned by this service is available to steer"
                )
            if selection:
                if state.status not in ("idle", "error"):
                    raise RuntimeConflictError(
                        "OpenCode selections may change only while idle"
                    )
                self._options(native, msg, selection)
                if not await self._select(native, msg, detail, selection):
                    return self.result(
                        aa,
                        native,
                        ok=False,
                        code="opencode_delivery_unknown",
                        accepted=False,
                        deliveryStatus="unknown",
                        phase="selection",
                        clientMessageId=client_message_id,
                    )
                # Recheck external execution immediately before prompt admission.
                detail, updated = await self.observe(native, require_unstaged=True)
                await self._assert_activity(native, detail)
                if updated.status not in (
                    "idle",
                    "error",
                ) or not self._selection_matches(detail, selection):
                    raise RuntimeConflictError(
                        "OpenCode execution started during selection update"
                    )
            edit_head = None
            if target_item_id is not None:
                edit_head = await edit.boundary(self, aa, native, target_item_id)
                self.store.prepare(
                    self.source.generation, native, "edit-" + msg, digest(target_item_id), "options"
                )
            return await self._prompt(
                aa,
                native,
                content,
                client_message_id,
                delivery,
                edit_head=edit_head,
                selections=selection,
                descriptors=descriptors,
                attachments=attachments,
                files=files,
            )

    def _options(self, native, msg, selections):
        # Omitted choices on a retry mean "keep the original", not "replace
        # with defaults". Explicitly different choices with the same ID fail.
        op_id = "options-" + msg
        if (
            not selections
            and self.store.operation(self.source.generation, native, op_id) is not None
        ):
            return
        self.store.prepare(
            self.source.generation, native, op_id, digest(selections or {}), "options"
        )

    async def _head(self, native):
        # Filtering precedes pagination in the native contract. Never scan
        # the entire assistant history to authorize a control operation.
        response = await self.client.read_json(
            self.client._session_path(native, "/message"),
            params={"order": "desc", "limit": 1, "type": "user"},
        )
        self.check()
        if (
            not isinstance(response, dict)
            or set(response) != {"data", "cursor"}
            or not isinstance(response["data"], list)
            or len(response["data"]) > 1
            or not isinstance(response["cursor"], dict)
        ):
            raise OpenCodeProtocolError()
        if not response["data"]:
            if response["cursor"].get("next") is not None:
                raise OpenCodeProtocolError()
            return None
        message = response["data"][0]
        if not isinstance(message, dict) or message.get("type") != "user":
            raise OpenCodeProtocolError()
        return _text(message.get("id"))

    async def _awaiting_delivery(self, native, detail):
        # Native can start the agent-switch reminder before moving our user
        # message out of the inbox. A changing busy stamp in this interval is
        # not sufficient to claim control or to permanently revoke it.
        if not detail.stamp.busy_outstanding:
            return False
        inbox = await self.client.inbox(native)
        self.check()
        if _pending_count(inbox, native, prefix="msg_", limit=100000) != 1:
            return False
        row = next(item for item in inbox["data"] if not _is_agent_reminder(item))
        msg = row.get("id")
        if not isinstance(msg, str) or row.get("delivery") != "queue":
            return False
        op = self.store.operation(self.source.generation, native, msg)
        if not op or op["kind"] != "queue" or op["status"] != "accepted":
            return False
        self._admission(row, native, msg)
        payload = row.get("payload")
        if not isinstance(payload, dict):
            return False
        descriptors = native_manifest(payload.get("files", []))
        return (
            descriptors is not None
            and isinstance(payload.get("text"), str)
            and row["time"]["created"] <= detail.stamp.busy
            and op["fingerprint"]
            == _fingerprint(
                self._prompt_body(msg, payload["text"], "queue"), descriptors
            )
        )

    async def _assert_activity(self, native, detail):
        binding = self.store.binding(self.source.generation, native)
        if binding is None or binding["frozen"] or not binding["confirmed"]:
            raise RuntimeConflictError(
                "OpenCode external activity requires explicit takeover confirmation"
            )
        head = await self._head(native)
        busy = detail.stamp.busy
        if head == binding["head"] and busy == binding["busy"]:
            return
        if head == binding["head"] and (
            await self._awaiting_delivery(native, detail)
            or await self._head(native) != head
        ):
            raise RuntimeConflictError(
                "OpenCode is still delivering the queued message; retry after delivery"
            )
        operation = (
            self.store.operation(self.source.generation, native, head)
            if head is not None
            else None
        )
        if (
            head != binding["head"]
            and operation is not None
            and operation["kind"] in ("queue", "steer")
            and operation["status"] == "accepted"
        ):
            self.store.activity(
                self.source.generation, native, head=head, busy=busy, observed_id=head
            )
            return
        self.store.activity(
            self.source.generation,
            native,
            head=binding["head"],
            busy=binding["busy"],
            frozen=True,
        )
        raise RuntimeConflictError(
            "OpenCode external activity detected; confirm takeover before controlling this execution"
        )

    @staticmethod
    def _selection_matches(detail, selection):
        for key, value in selection.items():
            if key == "agent":
                current = detail.agent
            else:
                current = (
                    {
                        "providerID": detail.model[0],
                        "id": detail.model[1],
                        **({"variant": detail.model[2]} if detail.model[2] else {}),
                    }
                    if detail.model
                    else None
                )
            if current != value:
                return False
        return True

    async def _select(self, native, msg, detail, selection):
        # Validate every previously journaled choice before touching any new
        # one. Record no-op choices too: they belong to this input's intent.
        for key, value in selection.items():
            op_id = "selection-" + key + "-" + msg
            previous = self.store.operation(self.source.generation, native, op_id)
            if previous is not None:
                self.store.prepare(
                    self.source.generation, native, op_id, digest(value), "selection"
                )
                if previous["status"] == "rejected" or not self._selection_matches(
                    detail, {key: value}
                ):
                    return False
        for key, value in selection.items():
            if self._selection_matches(detail, {key: value}):
                op_id = "selection-" + key + "-" + msg
                self.store.prepare(
                    self.source.generation, native, op_id, digest(value), "selection"
                )
                self.store.finish(self.source.generation, native, op_id, "accepted")
        for key, value in selection.items():
            op_id = "selection-" + key + "-" + msg
            previous = self.store.operation(self.source.generation, native, op_id)
            if previous is not None:
                self.store.prepare(
                    self.source.generation, native, op_id, digest(value), "selection"
                )
                # Never POST an uncertain or previously accepted selection
                # again. A native change requires a fresh explicit request.
                if previous["status"] == "rejected" or not self._selection_matches(
                    detail, {key: value}
                ):
                    return False
                self.store.finish(self.source.generation, native, op_id, "accepted")
                continue
            if self._selection_matches(detail, {key: value}):
                continue
            self.store.prepare(
                self.source.generation, native, op_id, digest(value), "selection"
            )
            self.check()
            try:
                await self.client.write_json(
                    self.client._session_path(native, "/" + key), {key: value}
                )
                self.check()
            except OpenCodeHTTPError as exc:
                if 400 <= exc.status_code < 500:
                    self.store.finish(self.source.generation, native, op_id, "rejected")
                return False
            except (OpenCodeTransportError, OpenCodeProtocolError):
                return False
            # A 204 is an ACK, not proof of the subsequently selected model.
            detail = await self.detail(native)
            if not self._selection_matches(detail, {key: value}):
                return False
            self.store.finish(self.source.generation, native, op_id, "accepted")
        return True

    async def update_selections(self, aa, native, selections):
        selection = _selections(selections)
        if not selection or len(selection) != len(selections):
            raise RuntimeInvalidRequestError("Choose an OpenCode agent or model")
        async with self.serial(aa):
            native = self.resolve(aa, native)
            detail, state = await self.observe(native)
            await self._assert_activity(native, detail)
            if state.status not in ("idle", "error"):
                raise RuntimeConflictError(
                    "OpenCode selections may change only while idle"
                )
            try:
                # This explicit PATCH is independent of a future prompt. Each
                # subsequent PATCH reads current native choices before writing.
                if not self._selection_matches(
                    detail, selection
                ) and not await self._select(
                    native, "patch-" + uuid.uuid4().hex, detail, selection
                ):
                    raise RuntimeConflictError(
                        "OpenCode selection unconfirmed; refresh before retrying"
                    )
                detail, state = await self.observe(native)
                await self._assert_activity(native, detail)
                if not self._selection_matches(detail, selection):
                    raise RuntimeConflictError(
                        "OpenCode selections changed during verification"
                    )
                return self.result(
                    aa,
                    native,
                    state={
                        "sessionId": aa,
                        "runtime": "opencode",
                        "runtimeId": self.runtime_id,
                        "externalSessionId": native,
                        "status": state.status,
                        "statusReason": state.status_reason,
                        "selections": dict(state.selections),
                        "metadata": dict(state.metadata),
                    },
                )
            finally:
                self.request(native)

    async def takeover(self, aa, native, takeover):
        if type(takeover) is not bool:
            raise RuntimeInvalidRequestError("Invalid OpenCode takeover")
        async with self.serial(aa):
            native = self.resolve(aa, native, owned=False)
            detail = await self.detail(native)
            head = await self._head(native) if takeover else None
            checked = await self.detail(native) if takeover else detail
            if checked.revision != detail.revision:
                raise RuntimeConflictError(
                    "OpenCode changed during takeover confirmation"
                )
            self.store.bind(
                self.source.generation, native, aa, created=detail.stamp.created
            )
            self.store.update_binding(
                self.source.generation,
                native,
                takeover=takeover,
                created=detail.stamp.created,
            )
            if takeover:
                self.store.activity(
                    self.source.generation,
                    native,
                    head=head,
                    busy=detail.stamp.busy,
                    observed_id=head,
                )
            self.request(native)
            return self.result(
                aa,
                native,
                takeover=takeover,
                releaseStatus="retained" if takeover else "released",
            )

    async def interrupt(self, aa, *, target_item_id=None, expected_native=None):
        async with self.serial(aa):
            native = self.resolve(aa, expected_native)
            detail, state = await self.observe(native)
            await self._assert_activity(native, detail)
            if state.status == "disconnected" or (
                state.status == "running" and not state.metadata["processActive"]
            ):
                raise RuntimeConflictError(
                    "OpenCode execution ownership is unverified; reconcile in the native client"
                )
            if target_item_id is not None:
                if state.status != "running":
                    raise RuntimeConflictError("This OpenCode turn is no longer active")
                await edit.boundary(self, aa, native, target_item_id)
            self.check()
            try:
                value = await self.client.write_json(
                    self.client._session_path(native, "/interrupt"),
                    {},
                    params={"resume": False},
                )
                self.check()
                if (
                    not isinstance(value, dict)
                    or type(value.get("interrupted")) is not bool
                ):
                    raise OpenCodeProtocolError()
            finally:
                if sys.exc_info()[0] is None:
                    self.request(native)
                else:
                    try:
                        self.request(native)
                    except Exception:  # noqa: BLE001, S110 -- preserve cancellation, never log private errors
                        pass
            return self.result(
                aa, native, interrupted=value["interrupted"], status="stopping"
            )
