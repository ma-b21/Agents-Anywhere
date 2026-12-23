"""OpenCode permission and form projections with fresh, session-bound replies."""

from __future__ import annotations

import json
import re

from connector.runtime_protocol import RuntimeConflictError, RuntimeInvalidRequestError
from connector.runtime_protocol.typed_forms import (
    TypedFormValidationError,
    parse_typed_form,
    typed_form_action,
    validate_typed_answers,
)
from connector.runtimes.opencode.control_store import digest
from connector.runtimes.opencode.errors import (
    OpenCodeHTTPError,
    OpenCodeProtocolError,
    OpenCodeTransportError,
)
from connector.runtimes.opencode.session_sync import _data
from connector.runtimes.opencode.sessions import _text


def _forms(fields):
    if not isinstance(fields, list) or not fields:
        raise TypedFormValidationError("Invalid native fields")
    public = []
    full = []
    hidden = set()
    for field in fields:
        if not isinstance(field, dict) or type(field.get("hidden", False)) is not bool:
            raise TypedFormValidationError("Invalid field")
        item = {k: v for k, v in field.items() if k != "hidden"}
        if not isinstance(item.get("key"), str):
            raise TypedFormValidationError("Invalid field key")
        if field.get("hidden"):
            if item.get("required") and item.get("default") is None:
                raise TypedFormValidationError("Missing hidden default")
            hidden.add(item["key"])
        else:
            public.append(item)
        full.append(item)

    def parse(rows):
        return parse_typed_form(
            {"component": "typedForm", "version": 1, "fields": rows}
        )

    native = parse(full)
    # Never expose a hidden key/value through a when rule, including as a
    # comparison operand. Such dependencies require native handling.
    if any(cond.key in hidden for f in native.fields for cond in f.when):
        raise TypedFormValidationError("Hidden condition requires native handling")
    return parse(public), native, hidden


def _answers(row, submitted):
    public, native, hidden = _forms(row["fields"])
    answers = validate_typed_answers(public, submitted)
    for field in native.fields:
        if field.key not in hidden or not field.required:
            continue
        if all(
            cond.key in answers
            and ((answers[cond.key] == cond.value) == (cond.op == "eq"))
            for cond in field.when
        ):
            answers[field.key] = field.default
    return validate_typed_answers(native, {"answers": answers})


def public_request(kind, row, session_id):
    """Build only public, bounded input definitions. No native metadata/defaults."""
    if (
        not isinstance(row, dict)
        or not isinstance(row.get("id"), str)
        or not re.fullmatch(
            r"per[A-Za-z0-9_-]{1,253}"
            if kind == "permission"
            else r"frm_[A-Za-z0-9_-]{1,252}",
            row["id"],
        )
    ):
        return None
    try:
        if kind == "permission":
            action = _text(row.get("action"), limit=120)
            resources = row.get("resources")
            if not isinstance(resources, list) or not resources or len(resources) > 32:
                return None
            # Only one-time allow/reject are exposed. Broader "always"
            # rules and save patterns must be configured in the native UI.
            scope = [_text(name, limit=4096, multiline=True) for name in resources]
            title = "OpenCode · " + action
            message = "\n".join(
                json.dumps(resource, ensure_ascii=False) for resource in scope
            )
            actions = [
                {"actionId": "once", "label": "Allow once", "style": "primary"},
                {"actionId": "reject", "label": "Reject", "style": "danger"},
            ]
        else:
            public, _, _ = _forms(row.get("fields"))
            title = _text(row.get("title"), limit=512, multiline=True)
            message = "Answer in an updated client or in OpenCode."
            actions = [typed_form_action(public)]
        value = {
            "type": "interaction",
            "title": title,
            "message": message,
            "interactionType": "approval" if kind == "permission" else "input_request",
            "responseRequired": True,
            "blocking": {"scope": "session", "targetId": session_id},
            "actions": actions,
        }
        if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > 96 * 1024:
            return None
        # A stale card must not approve a changed request, even after a
        # native ID is reused. Do not hash hidden fields into public IDs.
        value["noticeId"] = "opencode-notice-" + digest(
            [
                session_id,
                kind,
                row["id"],
                value,
                scope if kind == "permission" else None,
            ]
        )
        return value
    except (
        TypedFormValidationError,
        OpenCodeProtocolError,
        UnicodeError,
        RecursionError,
    ):
        return None


async def _pending(control, native, aa, notice_id):
    for kind, read in (
        ("permission", control.client.pending_permissions),
        ("form", control.client.pending_forms),
    ):
        rows = _data(await read(native), list)
        control.check()
        if len(rows) > 512:
            raise OpenCodeProtocolError()
        match = None
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("sessionID") != native:
                raise OpenCodeProtocolError()
            ident = _text(row.get("id"))
            if ident in seen:
                raise OpenCodeProtocolError()
            seen.add(ident)
            public = public_request(kind, row, aa)
            if public and public["noticeId"] == notice_id:
                match = (kind, row)
        if match:
            return match
    return None


async def respond(control, aa, notice_id, action_id, input_data=None):
    async with control.serial(aa):
        native = control.resolve(aa)
        try:
            detail, state = await control.observe(native)
            await control._assert_activity(native, detail)
            pending = await _pending(control, native, aa, notice_id)
            if not pending:
                raise RuntimeConflictError(
                    "OpenCode request was handled elsewhere or is no longer available"
                )
            if state.status != "waiting_approval":
                raise RuntimeConflictError(
                    "OpenCode request changed; refresh before responding"
                )
            kind, row = pending
            if kind == "permission":
                if action_id not in ("once", "reject") or input_data not in (None, {}):
                    raise RuntimeInvalidRequestError(
                        "Invalid OpenCode permission response"
                    )
                body = {"decision": action_id}
            else:
                if action_id != "submit":
                    raise RuntimeInvalidRequestError("Invalid OpenCode form action")
                invalid = False
                try:
                    body = {"answer": _answers(row, input_data)}
                except TypedFormValidationError:
                    invalid = True
                if invalid:
                    raise RuntimeInvalidRequestError(
                        "Check the answers against the current form"
                    )
            generation = control.source.generation
            op_id = "reply-" + digest([kind, row["id"]])
            op, fresh = control.store.prepare(
                generation, native, op_id, digest(notice_id), "interaction"
            )
            if not fresh:
                if op["status"] != "rejected":
                    raise RuntimeConflictError(
                        "Response already sent or uncertain; check native OpenCode"
                    )
                control.store.finish(generation, native, op_id, "prepared")
            failed = False
            try:
                path = control.client._session_path(
                    native, f"/{kind}/{row['id']}/reply"
                )
                response = await control.client.write_json(path, body)
                control.check()
                failed = response is not None
            except OpenCodeHTTPError as exc:
                control.check()
                if exc.status_code in (400, 422):
                    control.store.finish(generation, native, op_id, "rejected")
                failed = True
            except (OpenCodeTransportError, OpenCodeProtocolError):
                failed = True
            if failed:
                raise RuntimeConflictError(
                    "OpenCode response was not confirmed; refresh the request"
                )
            control.store.finish(generation, native, op_id, "accepted")
            source = row.get("source")
            if (
                kind == "permission"
                and action_id == "reject"
                and detail.stamp.busy_outstanding
                and isinstance(source, dict)
                and source.get("type") == "tool"
                and isinstance(source.get("messageID"), str)
                and source["messageID"].startswith("msg_")
            ):
                # 2.2.6 can leave the previous idle stamp in place after a
                # declined tool. Persist only the execution/message witness.
                key = "decline-" + digest(detail.stamp.busy)
                proof = digest(source["messageID"])
                control.store.prepare(generation, native, key, proof, "interaction")
                control.store.finish(generation, native, key, "accepted")
            return control.result(aa, native, noticeId=notice_id, accepted=True)
        finally:
            control.request(native)
