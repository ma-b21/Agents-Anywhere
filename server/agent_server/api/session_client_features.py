from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException
from starlette.requests import HTTPConnection

from agent_server.core.client_features import (
    CLIENT_FEATURES_HEADER,
    OPENCODE_UI_FEATURE,
    parse_client_features,
)
from agent_server.core.models import (
    SessionCreateAndStartRequest,
    SessionCreateRequest,
)
from agent_server.deps import (
    current_user_id,
    get_device_runtime_service,
    get_store,
)
from agent_server.infra.repositories.facade import Store
from agent_server.services.device_runtimes import (
    DeviceRuntimeError,
    DeviceRuntimeService,
)


def require_runtime_client_features(conn: HTTPConnection, runtime_type: str) -> None:
    if runtime_type != "opencode":
        return
    features = parse_client_features(conn.headers.getlist(CLIENT_FEATURES_HEADER))
    if features is None or OPENCODE_UI_FEATURE not in features:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "client_upgrade_required",
                "message": "Upgrade this client to use OpenCode, or continue in the native client.",
                "requiredFeatures": [OPENCODE_UI_FEATURE],
            },
        )


async def _require_bound_runtime_features(
    conn: HTTPConnection,
    *,
    connector_id: str,
    runtime_type: str,
    runtime_id: str,
    user_id: str,
    device_runtimes: DeviceRuntimeService,
) -> None:
    # Read-only binding check: never ensure_running/activate before the gate.
    # Named instances cannot bypass it by supplying a different runtime type.
    try:
        await device_runtimes.ensure_session_routable(
            connector_id,
            runtime_type=runtime_type,
            runtime_id=runtime_id,
            user_id=user_id,
            ensure_running=False,
        )
    except DeviceRuntimeError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    require_runtime_client_features(conn, runtime_type)


async def require_session_write_client_features(
    session_id: str,
    conn: HTTPConnection,
    user_id: Annotated[str, Depends(current_user_id)],
    db: Annotated[Store, Depends(get_store)],
    device_runtimes: Annotated[
        DeviceRuntimeService, Depends(get_device_runtime_service)
    ],
) -> None:
    try:
        session = await db.get_session(session_id, user_id=user_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="session not found") from None
    await _require_bound_runtime_features(
        conn,
        connector_id=session.connectorId,
        runtime_type=session.runtime,
        runtime_id=session.runtimeId or session.runtime,
        user_id=user_id,
        device_runtimes=device_runtimes,
    )


async def _require_creation_client_features(
    payload: SessionCreateRequest | SessionCreateAndStartRequest,
    conn: HTTPConnection,
    *,
    user_id: str,
    db: Store,
    device_runtimes: DeviceRuntimeService,
) -> None:
    try:
        connector = await db.get_connector(payload.connectorId)
        if connector.userId != user_id:
            raise KeyError(payload.connectorId)
    except KeyError:
        raise HTTPException(status_code=404, detail="connector not found") from None
    await _require_bound_runtime_features(
        conn,
        connector_id=payload.connectorId,
        runtime_type=payload.runtime,
        runtime_id=payload.runtimeId or payload.runtime,
        user_id=user_id,
        device_runtimes=device_runtimes,
    )


async def require_create_client_features(
    payload: SessionCreateRequest,
    conn: HTTPConnection,
    user_id: Annotated[str, Depends(current_user_id)],
    db: Annotated[Store, Depends(get_store)],
    device_runtimes: Annotated[
        DeviceRuntimeService, Depends(get_device_runtime_service)
    ],
) -> None:
    await _require_creation_client_features(
        payload,
        conn,
        user_id=user_id,
        db=db,
        device_runtimes=device_runtimes,
    )


async def require_create_and_start_client_features(
    payload: SessionCreateAndStartRequest,
    conn: HTTPConnection,
    user_id: Annotated[str, Depends(current_user_id)],
    db: Annotated[Store, Depends(get_store)],
    device_runtimes: Annotated[
        DeviceRuntimeService, Depends(get_device_runtime_service)
    ],
) -> None:
    await _require_creation_client_features(
        payload,
        conn,
        user_id=user_id,
        db=db,
        device_runtimes=device_runtimes,
    )
