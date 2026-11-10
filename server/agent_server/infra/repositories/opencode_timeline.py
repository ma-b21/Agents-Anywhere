"""Durable OpenCode batches, isolated from the legacy append-order buffer."""

from __future__ import annotations

from sqlalchemy import select

from agent_server.core.models import TimelineItem, TimelineItemIn
from agent_server.core.opencode_timeline import (
    OpenCodeTimelineError,
    projection_changed,
    validate_batch,
)
from agent_server.core.timeline import (
    TimelineBatchWriteResult,
    timeline_item_from_runtime_input,
)
from agent_server.core.utc import utc_now
from agent_server.infra.db import sessions as sessions_t
from agent_server.infra.db import timeline_items as timeline_items_t
from agent_server.infra.repositories.store_support import session_revision_fenced
from agent_server.infra.repositories.timeline import update_source_observed_at


class OpenCodeTimelineRepositoryMixin:
    @session_revision_fenced
    async def sync_opencode_timeline_items(
        self,
        *,
        connector_id: str,
        runtime_id: str,
        session_id: str,
        items: list[TimelineItemIn],
        source_observed_at: str | None = None,
        mark_read_on_change: bool = False,
    ) -> TimelineBatchWriteResult:
        # No payload replay, snapshot deletion, or per-item buffered admission.
        validate_batch(items)
        async with self._timeline_lock(session_id), self._engine.begin() as conn:
            binding = (
                await conn.execute(
                    select(
                        sessions_t.c.connector_id,
                        sessions_t.c.runtime,
                        sessions_t.c.runtime_id,
                        sessions_t.c.external_session_id,
                    ).where(sessions_t.c.id == session_id)
                )
            ).first()
            if (
                binding is None
                or binding.connector_id != connector_id
                or binding.runtime != "opencode"
                or binding.runtime_id != runtime_id
            ):
                raise OpenCodeTimelineError("binding")
            ids, slots = set(), set()
            for item in items:
                if (
                    item.sessionId != session_id
                    or item.source.runtime != "opencode"
                    or item.source.sessionId is None
                    or item.source.sessionId != binding.external_session_id
                ):
                    raise OpenCodeTimelineError("scope")
                if item.id in ids or item.orderSeq in slots:
                    raise OpenCodeTimelineError("duplicate")
                ids.add(item.id)
                slots.add(item.orderSeq)
            # Stay on the same transaction/connection. Opening a third pooled
            # connection while holding the advisory lock and transaction could
            # exhaust the pool under concurrent session reads.
            current = (
                [
                    TimelineItem.model_validate_json(payload)
                    for payload in (
                        await conn.execute(
                            select(timeline_items_t.c.payload_json).where(
                                timeline_items_t.c.session_id == session_id,
                                timeline_items_t.c.id.in_(ids),
                            )
                        )
                    ).scalars()
                ]
                if ids
                else []
            )
            by_id = {item.id: item for item in current}
            changed = []
            highwaters = []
            # Validate the WHOLE notification before making any writes.
            for item in items:
                existing = by_id.get(item.id)
                if projection_changed(existing, item):
                    changed.append(item)
                elif item.revision > existing.revision:
                    highwaters.append(
                        existing.model_copy(update={"revision": item.revision})
                    )
            if slots:
                collision = (
                    await conn.execute(
                        select(timeline_items_t.c.id)
                        .where(
                            timeline_items_t.c.session_id == session_id,
                            timeline_items_t.c.order_seq.in_(slots),
                            timeline_items_t.c.id.not_in(ids),
                        )
                        .limit(1)
                    )
                ).first()
                if collision is not None:
                    raise OpenCodeTimelineError("duplicate")
            now = utc_now()
            first_seq = (
                await self._reserve_session_revisions(
                    conn,
                    session_id,
                    count=len(changed),
                    mark_read=mark_read_on_change,
                )
                if changed
                else 0
            )
            normalized = [
                timeline_item_from_runtime_input(
                    item,
                    existing=by_id.get(item.id),
                    updated_seq=first_seq + index,
                    now=now,
                    order_seq=item.orderSeq,
                    revision=item.revision,
                )
                for index, item in enumerate(changed)
            ]
            await self.timeline.upsert_many(conn, [*highwaters, *normalized])
            await update_source_observed_at(
                conn,
                session_id=session_id,
                source_observed_at=source_observed_at,
            )
        return TimelineBatchWriteResult(
            items=tuple(normalized), changed=bool(normalized)
        )
