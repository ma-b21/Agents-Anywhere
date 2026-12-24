from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from agent_server.core.api_namespace import api_v2_path
from agent_server.core.capabilities import (
    CATALOG_AGENT,
    CATALOG_MODEL,
    CATALOG_PERMISSION,
    RUNTIME_ATTACHMENT,
    SESSION_INTERRUPT,
    SESSION_SEND_MESSAGE,
    SESSION_STEER,
)
from agent_server.core.models import (
    InlineAttachmentRef,
    MessageCreateRequest,
    MessageEditRequest,
    RpcResponsePayload,
    SessionCreateAndStartRequest,
    SessionCreateRequest,
    SessionRuntimeState,
    SessionSelectionPatchRequest,
    SessionStatus,
    SessionSteerRequest,
    SessionView,
)
from agent_server.core.protocol import ProtocolCapabilitySet
from agent_server.core.runtime_identity import (
    SessionRuntimeBindingError,
    resolve_session_runtime_binding,
)
from agent_server.core.utc import utc_now
from agent_server.infra.connector_rpc import (
    ConnectorOfflineError,
    ConnectorRpcError,
    ConnectorRpcManager,
)
from agent_server.infra.redis_coordinator import RedisCoordinator
from agent_server.infra.repositories.projects import _clean_workspace_path
from agent_server.services.device_runtimes import (
    DeviceRuntimeError,
    DeviceRuntimeService,
)
from agent_server.services.effective_capabilities import (
    derive_session_effective_capabilities,
    read_session_capability_facts,
)
from agent_server.services.opencode_attachments import MAX_TOTAL_BYTES, validate_file
from agent_server.services.repository_ports import SessionRunRepository
from agent_server.services.session_control import SessionControl


class SessionRunError(RuntimeError):
    status_code = 500

    def __init__(self, detail: Any) -> None:
        super().__init__(detail)
        self.detail = detail


class SessionRunNotFoundError(SessionRunError):
    status_code = 404


class SessionRunConflictError(SessionRunError):
    status_code = 409


class SessionRunUpstreamError(SessionRunError):
    status_code = 502


class SessionRunTimeoutError(SessionRunError):
    status_code = 504


class SessionRunInvalidConfigError(SessionRunError):
    status_code = 422


SESSION_SOURCE_ERROR_CODES = {
    "archived": "session_archived",
    "unavailable": "session_unavailable",
    "deleted": "session_deleted",
    "missing": "session_missing",
}


@dataclass(frozen=True, slots=True)
class PersistedInlineAttachment:
    file_id: str
    name: str
    media_type: str
    size: int
    sha256: str


class SessionRunService:
    def __init__(
        self,
        store: SessionRunRepository,
        manager: ConnectorRpcManager,
        device_runtimes: DeviceRuntimeService,
        *,
        session_control: SessionControl | None = None,
    ) -> None:
        self._store = store
        self._manager = manager
        self._device_runtimes = device_runtimes
        self._session_control = session_control or SessionControl(RedisCoordinator())

    async def create_session(
        self,
        payload: SessionCreateRequest,
        *,
        user_id: str,
    ) -> dict[str, Any]:
        try:
            connector = await self._store.get_connector(payload.connectorId)
            if connector.userId != user_id:
                raise KeyError(payload.connectorId)
        except KeyError:
            raise SessionRunNotFoundError("connector not found") from None
        project_id, project_cwd = await self._validate_project_binding(
            payload.projectId,
            connector_id=payload.connectorId,
            cwd=payload.cwd,
            user_id=user_id,
        )
        payload.cwd = project_cwd
        runtime_id = _request_runtime_id(payload)
        await self._require_runtime_instance(
            payload.connectorId,
            payload.runtime,
            runtime_id,
            user_id=user_id,
            require_running=False,
        )

        connector_result = None
        if payload.externalSessionId is not None:
            session = await self._store.create_session(
                connector_id=payload.connectorId,
                project_id=project_id,
                user_id=user_id,
                runtime=payload.runtime,
                runtime_id=runtime_id,
                external_session_id=payload.externalSessionId,
                title=payload.title,
                cwd=payload.cwd,
            )
            return {"session": session, "connectorResult": connector_result}

        raise SessionRunInvalidConfigError(
            "new sessions must use /sessions/create-and-start"
        )

    async def create_and_start_session(
        self,
        payload: SessionCreateAndStartRequest,
        *,
        user_id: str,
    ) -> dict[str, Any]:
        try:
            connector = await self._store.get_connector(payload.connectorId)
            if connector.userId != user_id:
                raise KeyError(payload.connectorId)
        except KeyError:
            raise SessionRunNotFoundError("connector not found") from None
        project_id, project_cwd = await self._validate_project_binding(
            payload.projectId,
            connector_id=payload.connectorId,
            cwd=payload.cwd,
            user_id=user_id,
        )
        payload.cwd = project_cwd
        runtime_id = _request_runtime_id(payload)
        await self._require_runtime_instance(
            payload.connectorId,
            payload.runtime,
            runtime_id,
            user_id=user_id,
            require_running=True,
        )
        if not await self._manager.is_online(payload.connectorId):
            raise SessionRunConflictError("connector is offline")
        if payload.runtime == "opencode":
            _require_opencode_id(payload.clientMessageId)
            _require_opencode_content(payload.content, has_files=bool(payload.attachments))
            _require_opencode_selections(payload.selections)
            _opencode_inline_manifest(payload.attachments)
            if payload.runtimeOptions:
                raise SessionRunInvalidConfigError("Unsupported OpenCode runtime options")
            # A UI feature marker is not evidence that native writes have passed
            # their probe gate. Check the runtime's live availability before
            # creating even a platform placeholder.
            await self._require_runtime_capability(
                payload.connectorId,
                payload.runtime,
                runtime_id,
                SESSION_SEND_MESSAGE,
                user_id=user_id,
            )
        if payload.attachments:
            await self._require_runtime_capability(
                payload.connectorId,
                payload.runtime,
                runtime_id,
                RUNTIME_ATTACHMENT,
                user_id=user_id,
                attachment_media_types=[attachment.mediaType for attachment in payload.attachments],
            )

        if payload.runtime == "opencode":
            # Allocate the same platform row across retries and Server workers.
            # The full input fingerprint is checked by the native admission log.
            key = json.dumps(
                ["aa-create-v1", user_id, payload.connectorId, runtime_id, payload.clientMessageId],
                ensure_ascii=True, separators=(",", ":"),
            )
            session_id = "opencode-" + hashlib.sha256(key.encode()).hexdigest()
            async with self._session_control.fence(session_id):
                try:
                    existing = await self._store.get_session(session_id, user_id=user_id)
                except KeyError:
                    existing = None
                if existing is not None:
                    if (
                        existing.id != session_id
                        or existing.connectorId != payload.connectorId
                        or existing.runtime != "opencode"
                        or _session_runtime_id(existing) != runtime_id
                        or existing.projectId != project_id
                        or existing.archived
                    ):
                        raise SessionRunConflictError("OpenCode creation identity conflict")
                    return await self._recover_opencode_create(existing, payload)
                return await self._create_and_start_bound_session(
                    payload, user_id=user_id, project_id=project_id,
                    runtime_id=runtime_id, session_id=session_id,
                )
        return await self._create_and_start_bound_session(
            payload, user_id=user_id, project_id=project_id, runtime_id=runtime_id,
        )

    async def _create_and_start_bound_session(
        self,
        payload: SessionCreateAndStartRequest,
        *,
        user_id: str,
        project_id: str,
        runtime_id: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        selections = _selections_from_mapping(payload.selections)
        session = await self._store.create_session(
            connector_id=payload.connectorId,
            project_id=project_id,
            user_id=user_id,
            runtime=payload.runtime,
            runtime_id=runtime_id,
            external_session_id=None,
            title=payload.title,
            cwd=payload.cwd,
            selections=selections,
            takeover=payload.runtime != "opencode",
            **({"session_id": session_id, "initial_status": "blocked"}
               if payload.runtime == "opencode" else {}),
        )
        params: dict[str, Any] = {
            "runtime": payload.runtime,
            "runtimeId": runtime_id,
            "sessionId": session.id,
            "content": payload.content,
        }
        if payload.title is not None:
            params["title"] = payload.title
        if payload.cwd is not None:
            params["cwd"] = payload.cwd
        if selections:
            params["selections"] = selections
        if payload.runtimeOptions:
            params["runtimeOptions"] = dict(payload.runtimeOptions)
        if payload.clientMessageId:
            params["clientMessageId"] = payload.clientMessageId
        persisted_attachment_refs: list[dict[str, Any]] = []
        if payload.attachments:
            persisted_attachments = await self._persist_inline_attachments(
                session_id=session.id,
                user_id=user_id,
                attachments=payload.attachments,
            )
            persisted_attachment_refs = [
                _timeline_payload_from_persisted_inline_attachment(attachment)
                for attachment in persisted_attachments
            ]
            params["attachments"] = [
                _connector_attachment_reference_payload(attachment)
                for attachment in persisted_attachments
            ]
            params["timelineAttachments"] = persisted_attachment_refs

        if payload.runtime != "opencode":
            await self._store.start_active_run(
                session_id=session.id,
                runtime=payload.runtime,
                runtime_id=runtime_id,
                params=params,
            )
        try:
            connector_result = await self._manager.request(
                payload.connectorId,
                "session.create",
                params,
                timeout=60,
            )
        except ConnectorOfflineError as exc:
            if payload.runtime == "opencode":
                return await self._opencode_create_unknown(session, persisted_attachment_refs)
            await self._store.clear_active_run(session.id)
            raise SessionRunConflictError(str(exc)) from exc
        except ConnectorRpcError as exc:
            if payload.runtime == "opencode":
                return await self._opencode_create_unknown(session, persisted_attachment_refs)
            await self._store.clear_active_run(session.id)
            raise SessionRunUpstreamError(exc.message or exc.code) from exc
        except TimeoutError:
            if payload.runtime != "opencode":
                raise
            return await self._opencode_create_unknown(session, persisted_attachment_refs)

        if payload.runtime == "opencode":
            await self._session_control.assert_owned(session.id)
            return await self._finish_opencode_create(
                session,
                connector_result,
                payload=payload,
                runtime_id=runtime_id,
                attachments=persisted_attachment_refs,
            )

        if not isinstance(connector_result, dict):
            await self._mark_create_and_start_failed(
                session.id,
                runtime=payload.runtime,
                code="invalid_connector_result",
                message="connector did not return a session result",
            )
            raise SessionRunUpstreamError("connector did not return a session result")
        try:
            resolve_session_runtime_binding(
                connector_result,
                session_id=session.id,
                runtime_type=payload.runtime,
                runtime_id=runtime_id,
            )
        except SessionRuntimeBindingError as exc:
            await self._mark_create_and_start_failed(
                session.id,
                runtime=payload.runtime,
                code="invalid_runtime_binding",
                message=str(exc),
            )
            raise SessionRunUpstreamError(str(exc)) from exc
        external_session_id = connector_result.get("externalSessionId")
        if external_session_id is not None and (
            not isinstance(external_session_id, str) or not external_session_id
        ):
            await self._mark_create_and_start_failed(
                session.id,
                runtime=payload.runtime,
                code="missing_external_session_id",
                message="connector returned an invalid external session id",
            )
            raise SessionRunUpstreamError("connector returned an invalid external session id")
        await self._store.start_active_run(
            session_id=session.id,
            runtime=payload.runtime,
            runtime_id=runtime_id,
            external_session_id=external_session_id if isinstance(external_session_id, str) else None,
            params=params,
        )
        session = await self._store.upsert_connector_session(
            connector_id=payload.connectorId,
            session_id=session.id,
            runtime=payload.runtime,
            runtime_id=runtime_id,
            external_session_id=external_session_id if isinstance(external_session_id, str) else None,
            title=payload.title,
            cwd=payload.cwd,
            last_synced_at=utc_now(),
            origin="platform",
        )
        return {
            "session": session,
            "connectorResult": connector_result,
            "attachments": persisted_attachment_refs,
        }

    async def _opencode_create_unknown(
        self, session: SessionView, attachments: list[dict[str, Any]]
    ) -> dict[str, Any]:
        # The RPC may have reached native admission. Retain the platform identity
        # for reconciliation instead of inviting a second create operation.
        session = await self._store.get_session(session.id)
        return {
            "session": session,
            "connectorResult": {
                "ok": False,
                "created": False,
                "sessionId": session.id,
                "runtime": session.runtime,
                "runtimeId": _session_runtime_id(session),
                "deliveryStatus": "unknown",
                "code": "opencode_create_result_unknown",
                "message": "OpenCode creation result is unknown; reconcile this session before retrying.",
            },
            "attachments": attachments,
        }

    async def _recover_opencode_create(
        self, session: SessionView, payload: SessionCreateAndStartRequest
    ) -> dict[str, Any]:
        # No new uploads, DB row, takeover or native POST on replay. Older
        # Connectors reject unknown runtimeOptions and cannot accidentally write.
        params = {
            "runtime": session.runtime,
            "runtimeId": _session_runtime_id(session),
            "sessionId": session.id,
            "content": payload.content,
            "cwd": payload.cwd,
            "title": payload.title,
            "selections": _selections_from_mapping(payload.selections),
            "clientMessageId": payload.clientMessageId,
            "runtimeOptions": {"reconcileOnly": True},
        }
        if payload.attachments:
            # A replay never receives a usable download reference. The GET-only
            # Connector check compares names, sizes, MIME types and SHA-256s.
            params["attachments"] = _opencode_inline_manifest(payload.attachments)
        try:
            result = await self._manager.request(
                session.connectorId, "session.create", params, timeout=30
            )
        except (ConnectorOfflineError, TimeoutError):
            return await self._opencode_create_unknown(session, [])
        except ConnectorRpcError as exc:
            if exc.code == "runtime_conflict":
                raise SessionRunConflictError("OpenCode creation identity conflict") from exc
            return await self._opencode_create_unknown(session, [])
        await self._session_control.assert_owned(session.id)
        return await self._finish_opencode_create(
            session, result, payload=payload, runtime_id=_session_runtime_id(session),
            attachments=[], replay=True,
        )

    async def _finish_opencode_create(
        self,
        session: SessionView,
        connector_result: object,
        *,
        payload: SessionCreateAndStartRequest,
        runtime_id: str,
        attachments: list[dict[str, Any]],
        replay: bool = False,
    ) -> dict[str, Any]:
        invalid = not isinstance(connector_result, dict) or any(
            connector_result.get(field) != expected
            for field, expected in (
                ("sessionId", session.id),
                ("runtime", "opencode"),
                ("runtimeId", runtime_id),
            )
        )
        if not invalid:
            try:
                resolve_session_runtime_binding(
                    connector_result,
                    session_id=session.id,
                    runtime_type="opencode",
                    runtime_id=runtime_id,
                )
            except SessionRuntimeBindingError:
                invalid = True
        if not invalid:
            native_id = connector_result.get("externalSessionId")
            created = connector_result.get("created")
            invalid = (
                type(created) is not bool
                or (
                    native_id is not None
                    and (
                        not isinstance(native_id, str)
                        or re.fullmatch(r"ses[A-Za-z0-9_-]{0,253}", native_id) is None
                    )
                )
                or (created and native_id is None)
                or (replay and session.externalSessionId is not None
                    and native_id != session.externalSessionId)
                or (
                    connector_result.get("ok") is not False
                    and (
                        not created
                        or connector_result.get("accepted") is not True
                        or connector_result.get("deliveryStatus") != "accepted"
                    )
                )
            )
        if invalid:
            return await self._opencode_create_unknown(session, attachments)
        if native_id is not None and (not replay or session.externalSessionId is None):
            # A candidate native ID may be known even when creation timed out.
            # Persist its binding, but do not infer that the native session
            # exists or grant takeover until Connector confirms created=true.
            session = await self._store.upsert_connector_session(
                connector_id=payload.connectorId,
                session_id=session.id,
                runtime="opencode",
                runtime_id=runtime_id,
                external_session_id=native_id,
                title=payload.title,
                cwd=payload.cwd,
                last_synced_at=utc_now(),
                origin="platform",
            )
        if created and not replay:
            await self._session_control.assert_owned(session.id)
            session = await self._store.set_takeover(session.id, True)
        if replay:
            session = await self._store.get_session(session.id)
        # Neither inbox admission nor an interrupt ACK is an execution fact.
        # Read-sync owns active-run creation/cleanup, including fast terminals
        # that may arrive before this RPC returns.
        return {
            "session": session,
            "connectorResult": connector_result,
            "attachments": attachments,
        }

    async def _validate_project_binding(
        self,
        project_id: str | None,
        *,
        connector_id: str,
        cwd: str | None,
        user_id: str,
    ) -> tuple[str, str]:
        if not project_id:
            raise SessionRunInvalidConfigError(
                {
                    "code": "project_required",
                    "message": "a project must be selected for every session",
                }
            )
        try:
            project = await self._store.get_project(project_id, user_id=user_id)
        except KeyError:
            raise SessionRunNotFoundError("project not found") from None
        if project.connectorId != connector_id:
            raise SessionRunInvalidConfigError(
                {
                    "code": "project_workspace_mismatch",
                    "message": (
                        "project connector and workspace must match the session"
                    ),
                }
            )
        if cwd is None:
            # Keep the connector request and the persisted session on the
            # project's canonical workspace path.
            cwd = project.workspacePath
        else:
            try:
                _cleaned_cwd, cwd_key = _clean_workspace_path(cwd, None)
                _project_path, project_key = _clean_workspace_path(
                    project.workspacePath,
                    None,
                )
            except ValueError:
                cwd_key = ""
                project_key = "__invalid__"
            if cwd_key != project_key:
                raise SessionRunInvalidConfigError(
                    {
                        "code": "project_workspace_mismatch",
                        "message": (
                            "project connector and workspace must match the session"
                        ),
                    }
                )
        return project.id, project.workspacePath

    async def _mark_create_and_start_failed(
        self,
        session_id: str,
        *,
        runtime: str,
        code: str,
        message: str,
    ) -> None:
        await self._store.clear_active_run(session_id)

    async def send_message(
        self,
        session_id: str,
        payload: MessageCreateRequest,
        *,
        user_id: str,
    ) -> RpcResponsePayload:
        try:
            session = await self._store.get_session(session_id, user_id=user_id)
        except KeyError:
            raise SessionRunNotFoundError("session not found") from None

        if session.archived:
            raise SessionRunConflictError(_session_source_error_detail(session))
        if not session.takeover:
            raise SessionRunConflictError(
                "session is read-only until takeover is enabled"
            )
        editing = isinstance(payload, MessageEditRequest)
        if editing:
            _validate_edit_target(session, payload.targetItemId)
            if (
                payload.selections
                or not payload.clientMessageId.strip()
                or not (payload.content.strip() or payload.attachments)
            ):
                raise SessionRunInvalidConfigError("Invalid replacement message")
        if session.runtime == "opencode":
            _require_opencode_id(payload.clientMessageId)
            _require_opencode_content(
                payload.content, has_files=bool(payload.attachments)
            )
            _require_opencode_selections(payload.selections)
        elif payload.selections:
            raise SessionRunInvalidConfigError("Inline selections require OpenCode")
        if not await self._manager.is_online(session.connectorId):
            raise SessionRunConflictError("connector is offline")
        await self._ensure_session_runtime_running(session, user_id=user_id)
        runtime_status = await self._read_runtime_status(session)
        if runtime_status not in {"idle", "error"}:
            raise SessionRunConflictError(f"session is {runtime_status}")
        await self._require_session_capability(
            session,
            SESSION_SEND_MESSAGE,
            user_id=user_id,
            require_edit=editing,
        )
        params: dict[str, Any] = {
            "sessionId": session_id,
            "runtime": session.runtime,
            "runtimeId": _session_runtime_id(session),
            "content": payload.content,
        }
        if isinstance(payload, MessageEditRequest):
            params["targetItemId"] = payload.targetItemId
        if payload.selections:
            params["selections"] = dict(payload.selections)
        if session.cwd:
            params["cwd"] = session.cwd
        if session.externalSessionId:
            params["externalSessionId"] = session.externalSessionId
        if payload.clientMessageId:
            params["clientMessageId"] = payload.clientMessageId
        if payload.attachments:
            attachment_payloads = await self._attachment_payloads(
                session_id=session_id,
                user_id=user_id,
                file_ids=[a.fileId for a in payload.attachments],
                metadata_only=session.runtime == "opencode",
            )
            await self._require_session_capability(
                session,
                RUNTIME_ATTACHMENT,
                user_id=user_id,
                attachment_media_types=[
                    item["mediaType"] for item in attachment_payloads
                ],
            )
            if session.runtime == "opencode":
                _check_opencode_uploads(attachment_payloads)
            params["attachments"] = attachment_payloads
            params["timelineAttachments"] = [
                _timeline_attachment_payload(item) for item in attachment_payloads
            ]

        # Edit admission can lose a race with a new prompt after the status read.
        # Let the Connector's running/idle events own the run record in this
        # case. A rejected edit must never replace or clear the newer run.
        track_request = session.runtime != "opencode" and not editing
        if track_request:
            await self._store.start_active_run(
                session_id=session_id,
                runtime=session.runtime,
                runtime_id=_session_runtime_id(session),
                external_session_id=session.externalSessionId,
                params=params,
            )
        try:
            result = await self._manager.request(
                session.connectorId,
                "session.edit_last" if editing else "session.send_message",
                params,
            )
        except TimeoutError as exc:
            raise SessionRunTimeoutError(
                "Message result unknown. Check the session before retrying."
            ) from exc
        except ConnectorOfflineError as exc:
            if track_request:
                await self._store.clear_active_run(session_id)
            raise SessionRunConflictError(str(exc)) from exc
        except ConnectorRpcError as exc:
            if track_request:
                await self._store.clear_active_run(session_id)
            if editing:
                raise _edit_rpc_error(exc) from exc
            raise SessionRunUpstreamError(exc.message or exc.code) from exc
        if session.runtime == "opencode":
            await self._require_opencode_ack(session, result)
        elif isinstance(result, dict) and result.get("ok") is False:
            if track_request:
                await self._store.clear_active_run(session_id)
            await self._persist_operation_source_state(session, result)
            code = result.get("code")
            message = result.get("message")
            raise SessionRunConflictError(
                {
                    "code": code
                    if isinstance(code, str)
                    else "runtime_operation_failed",
                    "message": (
                        message
                        if isinstance(message, str)
                        else "runtime operation failed"
                    ),
                }
            )
        elif editing and (
            not isinstance(result, dict)
            or result.get("externalSessionId") != session.externalSessionId
        ):
            raise SessionRunUpstreamError("Could not confirm the edited Codex session")
        return RpcResponsePayload(ok=True, result=result)

    async def _require_opencode_ack(
        self,
        session: SessionView,
        result: object,
        *,
        interrupt: bool = False,
    ) -> None:
        if not isinstance(result, dict) or any(
            result.get(field) != expected
            for field, expected in (
                ("sessionId", session.id),
                ("runtime", session.runtime),
                ("runtimeId", _session_runtime_id(session)),
                ("externalSessionId", session.externalSessionId),
            )
        ):
            raise SessionRunUpstreamError("OpenCode returned an invalid operation binding")
        if result.get("ok") is False:
            await self._persist_operation_source_state(session, result)
            code, message = result.get("code"), result.get("message")
            raise SessionRunConflictError(
                {
                    "code": code if isinstance(code, str) else "runtime_operation_failed",
                    "message": message if isinstance(message, str) else "runtime operation failed",
                }
            )
        if interrupt:
            valid = type(result.get("interrupted")) is bool and result.get("status") == "stopping"
        else:
            valid = result.get("accepted") is True and result.get("deliveryStatus") == "accepted"
        if not valid:
            raise SessionRunUpstreamError("OpenCode returned an invalid operation acknowledgement")

    async def _persist_operation_source_state(
        self,
        session: SessionView,
        result: dict[str, Any],
    ) -> None:
        source_state = result.get("sourceState")
        if not isinstance(source_state, dict):
            return
        availability = source_state.get("availability")
        observation_origin = source_state.get("observationOrigin")
        if availability not in SESSION_SOURCE_ERROR_CODES:
            return
        if observation_origin not in {"event", "inventory", "operation"}:
            return
        if source_state.get("sessionId") not in {None, session.id}:
            return
        if source_state.get("runtime") not in {None, session.runtime}:
            return
        reason = source_state.get("reason")
        observed_at = source_state.get("observedAt")
        await self._store.update_session_source_state(
            session.id,
            availability=availability,
            reason=reason if isinstance(reason, str) else None,
            observed_at=observed_at if isinstance(observed_at, str) else None,
            observation_origin=observation_origin,
        )

    async def _read_runtime_status(self, session: SessionView) -> SessionStatus:
        params: dict[str, Any] = {
            "sessionId": session.id,
            "runtime": session.runtime,
            "runtimeId": _session_runtime_id(session),
        }
        if session.externalSessionId:
            params["externalSessionId"] = session.externalSessionId
        try:
            result = await self._manager.request(
                session.connectorId,
                "session.state",
                params,
                timeout=10,
            )
        except ConnectorOfflineError as exc:
            raise SessionRunConflictError(str(exc)) from exc
        except ConnectorRpcError as exc:
            raise SessionRunUpstreamError(exc.message or exc.code) from exc
        if not isinstance(result, dict):
            if session.runtime == "opencode":
                raise SessionRunConflictError("OpenCode session state is not calibrated")
            return "idle"
        state = result.get("state")
        if not isinstance(state, dict):
            if session.runtime == "opencode":
                raise SessionRunConflictError("OpenCode session state is not calibrated")
            return "idle"
        try:
            resolve_session_runtime_binding(
                state,
                session_id=session.id,
                runtime_type=session.runtime,
                runtime_id=_session_runtime_id(session),
            )
        except SessionRuntimeBindingError as exc:
            raise SessionRunUpstreamError(str(exc)) from exc
        status = state.get("status")
        if session.runtime == "opencode" and (
            not isinstance(status, str)
            or status == "disconnected"
            or not isinstance(state.get("metadata"), dict)
            or state["metadata"].get("stateCalibrated") is not True
        ):
            raise SessionRunConflictError("OpenCode session state is not calibrated")
        if status in {
            "idle",
            "waiting",
            "pending",
            "running",
            "stopping",
            "waiting_approval",
            "error",
            "blocked",
        }:
            return status
        if session.runtime == "opencode":
            raise SessionRunConflictError("OpenCode session state is not calibrated")
        return "idle"

    async def update_session_selections(
        self,
        session_id: str,
        payload: SessionSelectionPatchRequest,
        *,
        user_id: str,
    ) -> tuple[SessionRuntimeState, dict[str, Any] | None]:
        try:
            session = await self._store.get_session(session_id, user_id=user_id)
        except KeyError:
            raise SessionRunNotFoundError("session not found") from None
        if not session.takeover:
            raise SessionRunConflictError("session is read-only until takeover is enabled")
        if not await self._manager.is_online(session.connectorId):
            raise SessionRunConflictError("connector is offline")
        if session.runtime == "opencode":
            _require_opencode_selections(payload.selections)
        for selection_type, capability_id in (
            ("model", CATALOG_MODEL),
            ("permission", CATALOG_PERMISSION),
            ("agent", CATALOG_AGENT),
        ):
            if selection_type in payload.selections:
                await self._require_session_capability(
                    session,
                    capability_id,
                    user_id=user_id,
                )
        await self._ensure_session_runtime_running(session, user_id=user_id)
        params: dict[str, Any] = {
            "sessionId": session_id,
            "runtime": session.runtime,
            "runtimeId": _session_runtime_id(session),
            "selections": payload.selections,
        }
        if session.externalSessionId:
            params["externalSessionId"] = session.externalSessionId
        try:
            result = await self._manager.request(
                session.connectorId,
                "session.selections.update",
                params,
                timeout=30,
            )
        except ConnectorOfflineError as exc:
            raise SessionRunConflictError(str(exc)) from exc
        except ConnectorRpcError as exc:
            raise SessionRunUpstreamError(exc.message or exc.code) from exc
        if isinstance(result, dict) and result.get("ok") is False:
            code = result.get("code")
            message = result.get("message")
            raise SessionRunUpstreamError(
                str(message or code or "runtime rejected selection update")
            )
        if session.runtime == "opencode":
            raw = result.get("state") if isinstance(result, dict) else None
            if (
                not isinstance(raw, dict)
                or raw.get("sessionId") != session.id
                or raw.get("runtimeId") != _session_runtime_id(session)
                or raw.get("runtime") != session.runtime
                or raw.get("externalSessionId") != session.externalSessionId
                or not isinstance(raw.get("selections"), dict)
                or any(raw["selections"].get(key) != value for key, value in payload.selections.items())
            ):
                raise SessionRunUpstreamError("Unconfirmed OpenCode selections")
        try:
            state = _runtime_state_from_selection_result(
                session,
                payload.selections,
                result,
            )
        except SessionRuntimeBindingError as exc:
            raise SessionRunUpstreamError(str(exc)) from exc
        return state, result if isinstance(result, dict) else None

    async def steer_session(
        self,
        session_id: str,
        payload: SessionSteerRequest,
        *,
        user_id: str,
    ) -> RpcResponsePayload:
        try:
            session = await self._store.get_session(session_id, user_id=user_id)
        except KeyError:
            raise SessionRunNotFoundError("session not found") from None
        if not session.takeover:
            raise SessionRunConflictError(
                "session is read-only until takeover is enabled"
            )
        if not await self._manager.is_online(session.connectorId):
            raise SessionRunConflictError("connector is offline")
        await self._ensure_session_runtime_running(session, user_id=user_id)
        runtime_status = await self._read_runtime_status(session)
        if runtime_status != "running":
            raise SessionRunConflictError("session is not running")
        if session.runtime == "opencode":
            _require_opencode_id(payload.clientMessageId)
            _require_opencode_content(payload.content, has_files=bool(payload.attachments))
        await self._require_session_capability(
            session,
            SESSION_STEER,
            user_id=user_id,
        )

        params: dict[str, Any] = {
            "sessionId": session_id,
            "runtime": session.runtime,
            "runtimeId": _session_runtime_id(session),
            "content": payload.content,
        }
        external_session_id = session.externalSessionId
        if external_session_id:
            params["externalSessionId"] = external_session_id
        if session.cwd:
            params["cwd"] = session.cwd
        if payload.clientMessageId:
            params["clientMessageId"] = payload.clientMessageId
        if payload.attachments:
            attachment_payloads = await self._attachment_payloads(
                session_id=session_id,
                user_id=user_id,
                file_ids=[attachment.fileId for attachment in payload.attachments],
                metadata_only=session.runtime == "opencode",
            )
            await self._require_session_capability(
                session,
                RUNTIME_ATTACHMENT,
                user_id=user_id,
                attachment_media_types=[item["mediaType"] for item in attachment_payloads],
            )
            if session.runtime == "opencode":
                _check_opencode_uploads(attachment_payloads)
            params["attachments"] = attachment_payloads
            params["timelineAttachments"] = [
                _timeline_attachment_payload(item) for item in attachment_payloads
            ]

        try:
            result = await self._manager.request(
                session.connectorId,
                "session.steer",
                params,
            )
        except ConnectorOfflineError as exc:
            raise SessionRunConflictError(str(exc)) from exc
        except ConnectorRpcError as exc:
            raise SessionRunUpstreamError(exc.message or exc.code) from exc
        if session.runtime == "opencode":
            await self._require_opencode_ack(session, result)
        return RpcResponsePayload(ok=True, result=result)

    async def _require_runtime_capability(
        self,
        connector_id: str,
        runtime: str,
        runtime_id: str,
        capability_id: str,
        *,
        user_id: str,
        attachment_media_types: list[str] | None = None,
    ) -> None:
        if runtime == "opencode":
            # Discovery cannot know whether a specific instance was started
            # with local write opt-in. Use the live, instance-bound RPC.
            try:
                response = await self._manager.request(
                    connector_id, "runtime.capabilities",
                    {"runtime": runtime, "runtimeId": runtime_id}, timeout=10,
                )
            except ConnectorOfflineError as exc:
                raise SessionRunConflictError(str(exc)) from exc
            except TimeoutError as exc:
                raise SessionRunTimeoutError("OpenCode runtime capabilities timed out") from exc
            except ConnectorRpcError as exc:
                raise SessionRunUpstreamError(exc.message or exc.code) from exc
            raw = response.get("capabilitySet") if isinstance(response, dict) else None
            if not isinstance(raw, dict) or any(
                row.get("runtime") != runtime or row.get("runtimeId") != runtime_id
                or row.get("sessionId") is not None for row in (response, raw)
            ):
                raise SessionRunUpstreamError("Invalid OpenCode runtime capability binding")
            try:
                capability_set = ProtocolCapabilitySet.model_validate(raw, strict=True)
            except ValueError as exc:
                raise SessionRunUpstreamError("Invalid OpenCode runtime capabilities") from exc
            matches = [
                item for item in capability_set.capabilities
                if item.capabilityId == capability_id
            ]
            if (
                len(matches) != 1 or matches[0].sessionId is not None
                or not {"scope", "available", "supported", "allowed"}.issubset(matches[0].model_fields_set)
            ):
                raise SessionRunConflictError(f"runtime capability is unavailable: {capability_id}")
        else:
            capability_set = ProtocolCapabilitySet.model_validate(
                await self._store.get_protocol_capabilities(
                    connector_id,
                    user_id=user_id,
                )
            )
        capability = next(
            (
                item
                for item in capability_set.capabilities
                if item.runtime == runtime
                and item.scope == "runtime"
                and item.capabilityId == capability_id
                and _capability_runtime_id(item) == runtime_id
            ),
            None,
        )
        if capability is None and runtime != "opencode":
            capability = next(
                (
                    item
                    for item in capability_set.capabilities
                    if item.runtime == runtime
                    and item.scope == "runtime"
                    and item.capabilityId == capability_id
                    and _capability_runtime_id(item) is None
                ),
                None,
            )
        if capability is None or not (
            capability.supported and capability.available and capability.allowed
        ):
            raise SessionRunConflictError(
                f"runtime capability is unavailable: {capability_id}"
            )

        if attachment_media_types:
            _validate_attachment_mime_types(_capability_metadata(capability), attachment_media_types)

    async def _require_session_capability(
        self,
        session: SessionView,
        capability_id: str,
        *,
        user_id: str,
        attachment_media_types: list[str] | None = None,
        require_edit: bool = False,
    ) -> None:
        try:
            capability_set = await read_session_capability_facts(
                self._manager, session, runtime_id=_session_runtime_id(session),
            )
        except ConnectorOfflineError as exc:
            raise SessionRunConflictError(str(exc)) from exc
        except TimeoutError as exc:
            raise SessionRunTimeoutError({
                "code": "runtime_capabilities_timeout",
                "message": "connector session capabilities request timed out",
            }) from exc
        except ConnectorRpcError as exc:
            raise SessionRunUpstreamError(exc.message or exc.code) from exc
        except ValueError as exc:
            raise SessionRunUpstreamError(str(exc)) from exc
        online_session = session.model_copy(update={"connectorStatus": "online"})
        effective = derive_session_effective_capabilities(
            session=online_session,
            runtime_capabilities=capability_set,
        )
        capability = next(
            (
                item
                for item in effective.capabilities
                if item.capabilityId == capability_id
            ),
            None,
        )
        if capability is None or not (
            capability.supported and capability.available and capability.allowed
        ):
            raise SessionRunConflictError(
                f"session capability is unavailable: {capability_id}"
            )

        if require_edit and not any(
            item.capabilityId == SESSION_SEND_MESSAGE and item.supported and item.allowed
            and _capability_metadata(item).get("editLastMessage") is True
            for item in effective.capabilities
        ):
            raise SessionRunConflictError("This connector does not support editing the last message")
        if attachment_media_types:
            _validate_attachment_mime_types(_capability_metadata(capability), attachment_media_types)

    async def _require_runtime_instance(
        self,
        connector_id: str,
        runtime: str,
        runtime_id: str,
        *,
        user_id: str,
        require_running: bool,
    ) -> None:
        try:
            await self._device_runtimes.ensure_session_routable(
                connector_id,
                runtime_type=runtime,
                runtime_id=runtime_id,
                user_id=user_id,
                ensure_running=require_running,
            )
        except DeviceRuntimeError as exc:
            self._raise_device_runtime_error(exc)

    async def _ensure_session_runtime_running(
        self,
        session: SessionView,
        *,
        user_id: str,
    ) -> None:
        await self._require_runtime_instance(
            session.connectorId,
            session.runtime,
            _session_runtime_id(session),
            user_id=user_id,
            require_running=True,
        )

    @staticmethod
    def _raise_device_runtime_error(exc: DeviceRuntimeError) -> None:
        if exc.status_code == 404:
            raise SessionRunNotFoundError(exc.message) from exc
        if exc.status_code == 422:
            raise SessionRunInvalidConfigError(exc.detail) from exc
        if exc.status_code == 502:
            raise SessionRunUpstreamError(exc.detail) from exc
        raise SessionRunConflictError(exc.detail) from exc

    async def _attachment_payloads(
        self,
        *,
        session_id: str,
        user_id: str,
        file_ids: list[str],
        metadata_only: bool = False,
    ) -> list[dict[str, Any]]:
        read = self._store.read_uploaded_file_metadata if metadata_only else self._store.read_uploaded_file
        payloads: list[dict[str, Any]] = []
        for file_id in file_ids:
            try:
                metadata = await read(
                    session_id=session_id,
                    file_id=file_id,
                    user_id=user_id,
                )
            except KeyError:
                raise SessionRunNotFoundError(f"attachment not found: {file_id}") from None
            except ValueError as exc:
                raise SessionRunInvalidConfigError(str(exc)) from exc
            payloads.append(
                {
                    "fileId": metadata.get("fileId") or file_id,
                    "name": metadata.get("name") or file_id,
                    "mediaType": metadata.get("mediaType") or "",
                    "size": metadata.get("size"),
                    "sha256": metadata.get("sha256"),
                    "downloadUrl": api_v2_path(f"/connector/sessions/{session_id}/attachments/{file_id}/content"),
                    "platformOpenUrl": api_v2_path(f"/sessions/{session_id}/attachments/{file_id}/open"),
                }
            )
        return payloads

    async def _persist_inline_attachments(
        self,
        *,
        session_id: str,
        user_id: str,
        attachments: list[InlineAttachmentRef],
    ) -> list[PersistedInlineAttachment]:
        """Persist create-and-start inline attachments into session file storage.

        Side effects:
        - decodes request base64
        - writes each attachment into the server session-scoped file store
        """

        persisted: list[PersistedInlineAttachment] = []
        for attachment in attachments:
            data = _decode_inline_attachment(attachment)
            saved = await self._store.save_user_uploaded_file(
                session_id=session_id,
                user_id=user_id,
                name=attachment.name,
                data=data,
                media_type=attachment.mediaType.split(";", 1)[0].strip().lower()
                if session_id.startswith("opencode-") else attachment.mediaType,
            )
            persisted.append(
                PersistedInlineAttachment(
                    file_id=str(saved["fileId"]),
                    name=str(saved["name"]),
                    media_type=str(saved.get("mediaType") or ""),
                    size=int(saved["size"]),
                    sha256=str(saved["sha256"]),
                )
            )
        return persisted

    async def interrupt_session(
        self,
        session_id: str,
        *,
        user_id: str,
        edit_target: str | None = None,
    ) -> RpcResponsePayload:
        return await self._interrupt_session(
            session_id, user_id=user_id, require_takeover=True, edit_target=edit_target
        )

    async def interrupt_session_internal(
        self,
        session_id: str,
        *,
        user_id: str,
    ) -> RpcResponsePayload:
        return await self._interrupt_session(session_id, user_id=user_id, require_takeover=False)

    async def _interrupt_session(
        self,
        session_id: str,
        *,
        user_id: str,
        require_takeover: bool,
        edit_target: str | None = None,
    ) -> RpcResponsePayload:
        try:
            session = await self._store.get_session(session_id, user_id=user_id)
        except KeyError:
            raise SessionRunNotFoundError("session not found") from None
        if require_takeover and not session.takeover:
            raise SessionRunConflictError("session is read-only until takeover is enabled")
        if edit_target is not None:
            _validate_edit_target(session, edit_target)
        if require_takeover:
            await self._require_session_capability(
                session,
                SESSION_INTERRUPT,
                user_id=user_id,
                require_edit=edit_target is not None,
            )
        await self._ensure_session_runtime_running(session, user_id=user_id)
        params: dict[str, Any] = {
            "sessionId": session_id,
            "runtime": session.runtime,
            "runtimeId": _session_runtime_id(session),
        }
        if edit_target is not None:
            params.update(targetItemId=edit_target, externalSessionId=session.externalSessionId)
        try:
            result = await self._manager.request(
                session.connectorId,
                "session.interrupt_for_edit" if edit_target is not None else "session.interrupt",
                params,
            )
        except TimeoutError as exc:
            raise SessionRunTimeoutError("Stop result unknown. Check the session before retrying.") from exc
        except ConnectorOfflineError as exc:
            raise SessionRunConflictError(str(exc)) from exc
        except ConnectorRpcError as exc:
            if edit_target is not None:
                raise _edit_rpc_error(exc) from exc
            raise SessionRunUpstreamError(exc.message or exc.code) from exc
        if session.runtime == "opencode":
            await self._require_opencode_ack(session, result, interrupt=True)
        elif edit_target is None:
            await self._store.clear_active_run(session_id)
        elif not isinstance(result, dict) or result.get("ok") is False or not (
            result.get("interrupted") is True or result.get("alreadyStopped") is True
        ):
            raise SessionRunConflictError("Could not confirm the requested turn stopped")
        return RpcResponsePayload(ok=True, result=result)


def _edit_rpc_error(exc: ConnectorRpcError) -> SessionRunError:
    if exc.code in {"runtime_conflict", "runtime_unsupported"}:
        return SessionRunConflictError(exc.message or exc.code)
    if exc.code == "runtime_invalid_request":
        return SessionRunInvalidConfigError(exc.message or exc.code)
    return SessionRunUpstreamError(exc.message or exc.code)


def _validate_edit_target(session: SessionView, target: str) -> None:
    if (
        session.runtime not in {"codex", "opencode"}
        or not session.externalSessionId or session.archived
        or not target.strip()
    ):
        raise SessionRunConflictError("This session does not support editing the last message")


def _session_source_error_detail(session: SessionView) -> dict[str, str]:
    availability = session.sourceAvailability
    code = SESSION_SOURCE_ERROR_CODES.get(availability, "session_archived")
    if session.userArchived and session.archiveSource == "user":
        message = "session is archived in Agents Anywhere"
    else:
        message = f"session is {availability} in the local runtime"
    return {"code": code, "message": message}


def _require_opencode_selections(values: dict[str, str | None]) -> None:
    def valid(value: object) -> bool:
        return (
            isinstance(value, str) and 0 < len(value) <= 512
            and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)
        )

    for key, selection in values.items():
        if key == "agent" and valid(selection):
            continue
        if key == "model" and isinstance(selection, str) and selection.startswith("opencode-model:") and len(selection) <= 4096:
            try:
                parts = json.loads(selection.removeprefix("opencode-model:"))
            except (ValueError, RecursionError):
                parts = None
            if (
                isinstance(parts, list) and len(parts) == 3
                and valid(parts[0]) and valid(parts[1])
                and (parts[2] is None or valid(parts[2]))
                and selection == "opencode-model:" + json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
            ):
                continue
        raise SessionRunInvalidConfigError("Invalid OpenCode agent or model selection")


def _check_opencode_uploads(items: list[dict[str, Any]]) -> None:
    total = 0
    ids = set()
    for item in items:
        try:
            validate_file(item["name"], item["mediaType"], item["size"])
        except ValueError as error:
            raise SessionRunInvalidConfigError(str(error)) from None
        if item["fileId"] in ids:
            raise SessionRunInvalidConfigError("Duplicate OpenCode attachment")
        ids.add(item["fileId"])
        total += item["size"]
        if total > MAX_TOTAL_BYTES:
            raise SessionRunInvalidConfigError("OpenCode attachments exceed 1 MiB in total")


def _opencode_inline_manifest(files: list[InlineAttachmentRef]) -> list[dict[str, Any]]:
    """Check the full request before creating a platform session or writing files."""
    result = []
    total = 0
    for index, file in enumerate(files):
        if len(file.contentBase64) > 4 * ((MAX_TOTAL_BYTES - total + 2) // 3):
            raise SessionRunInvalidConfigError("OpenCode attachments exceed 1 MiB in total")
        data = _decode_inline_attachment(file)
        total += len(data)
        try:
            mime = validate_file(file.name, file.mediaType, len(data), data)
        except ValueError as error:
            raise SessionRunInvalidConfigError(str(error)) from None
        result.append({
            "fileId": f"file_replay_{index}", "name": file.name, "mediaType": mime,
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        })
    _check_opencode_uploads(result)
    return result


def _require_opencode_content(value: str, *, has_files: bool = False) -> None:
    if value.lstrip().startswith("/") and not re.match(r"^/[^\s/]*/", value.lstrip()):
        raise SessionRunInvalidConfigError("Use the OpenCode command endpoint for slash commands")
    if (not value.strip() and not has_files) or len(value) > 262144:
        raise SessionRunInvalidConfigError("OpenCode requires text up to 262144 characters or attachments")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise SessionRunInvalidConfigError("Invalid OpenCode input encoding") from exc


def _require_opencode_id(value: str | None) -> None:
    if not value or not value.strip() or len(value) > 512 or any(
        ord(char) < 32 or ord(char) == 127 for char in value
    ):
        raise SessionRunInvalidConfigError("OpenCode requires a stable clientMessageId")


def _selections_from_mapping(value: dict[str, str | None]) -> dict[str, str]:
    return {key: item for key, item in value.items() if isinstance(item, str) and item}


def _request_runtime_id(
    payload: SessionCreateRequest | SessionCreateAndStartRequest,
) -> str:
    return payload.runtimeId or payload.runtime


def _session_runtime_id(session: SessionView) -> str:
    return session.runtimeId or session.runtime


def _capability_runtime_id(capability: Any) -> str | None:
    value = getattr(capability, "runtimeId", None)
    return value if isinstance(value, str) and value else None


def _runtime_state_from_selection_result(
    session: SessionView,
    selections: dict[str, str | None],
    result: object,
) -> SessionRuntimeState:
    now = utc_now()
    raw_state = result.get("state") if isinstance(result, dict) else None
    if isinstance(raw_state, dict):
        session_id, runtime, runtime_id = resolve_session_runtime_binding(
            raw_state,
            session_id=session.id,
            runtime_type=session.runtime,
            runtime_id=_session_runtime_id(session),
        )
        return SessionRuntimeState.model_validate(
            {
                "sessionId": session_id,
                "runtime": runtime,
                "runtimeId": runtime_id,
                "externalSessionId": raw_state.get("externalSessionId")
                or session.externalSessionId,
                "status": raw_state.get("status") or "idle",
                "selections": raw_state.get("selections")
                if isinstance(raw_state.get("selections"), dict)
                else selections,
                "statusReason": raw_state.get("statusReason"),
                "error": raw_state.get("error")
                if isinstance(raw_state.get("error"), dict)
                else None,
                "metadata": raw_state.get("metadata")
                if isinstance(raw_state.get("metadata"), dict)
                else {},
                "updatedSeq": session.updatedSeq,
                "createdAt": now,
                "updatedAt": now,
            }
        )
    return SessionRuntimeState(
        sessionId=session.id,
        runtime=session.runtime,
        runtimeId=_session_runtime_id(session),
        externalSessionId=session.externalSessionId,
        status="idle",
        selections=selections,
        updatedSeq=session.updatedSeq,
        createdAt=now,
        updatedAt=now,
    )


def _timeline_attachment_payload(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "fileId": value.get("fileId"),
        "name": value.get("name"),
        "mediaType": value.get("mediaType"),
        "size": value.get("size"),
        "sha256": value.get("sha256"),
    }


def _connector_attachment_reference_payload(attachment: PersistedInlineAttachment) -> dict[str, Any]:
    return {
        "fileId": attachment.file_id,
        "name": attachment.name,
        "mediaType": attachment.media_type,
        "size": attachment.size,
        "sha256": attachment.sha256,
    }


def _timeline_payload_from_persisted_inline_attachment(
    attachment: PersistedInlineAttachment,
) -> dict[str, Any]:
    return {
        "fileId": attachment.file_id,
        "name": attachment.name,
        "mediaType": attachment.media_type,
        "size": attachment.size,
        "sha256": attachment.sha256,
    }


def _decode_inline_attachment(attachment: InlineAttachmentRef) -> bytes:
    try:
        data = base64.b64decode(attachment.contentBase64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SessionRunInvalidConfigError(
            f"attachment {attachment.fileId} contentBase64 is invalid"
        ) from exc
    if attachment.size is not None and attachment.size != len(data):
        raise SessionRunInvalidConfigError(
            f"attachment {attachment.fileId} size does not match content"
        )
    if attachment.sha256 is not None:
        actual_sha256 = hashlib.sha256(data).hexdigest()
        if attachment.sha256 != actual_sha256:
            raise SessionRunInvalidConfigError(
                f"attachment {attachment.fileId} sha256 does not match content"
            )
    return data


def _capability_metadata(capability: Any) -> dict[str, Any]:
    """Optional runtime restrictions a capability may not publish at all."""
    metadata = getattr(capability, "metadata", None)
    return metadata if isinstance(metadata, dict) else {}


def _validate_attachment_mime_types(metadata: dict[str, Any], media_types: list[str]) -> None:
    """Enforce optional runtime MIME restrictions on stored upload metadata."""
    if "allowedMimeTypes" not in metadata:
        return
    raw = metadata["allowedMimeTypes"]
    allowed = {
        value.strip().lower() for value in raw if isinstance(value, str)
        and re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", value.strip().lower())
    } if isinstance(raw, list) else set()
    for media_type in media_types:
        normalized = media_type.split(";", 1)[0].strip().lower()
        if normalized not in allowed:
            raise SessionRunConflictError(f"attachment type is not supported by this runtime: {normalized}")
