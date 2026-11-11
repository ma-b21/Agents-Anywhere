package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.*
import com.agentsanywhere.app.feature.sessions.toAgentSession
import com.agentsanywhere.app.model.AgentDevice

/** Short-lived request result, never stored as canonical state. The raw items
 * remain borrowed references, not receipt-time or immutable identity proof.
 */
internal class SessionTimelineObservation<T>(val state: T, val items: List<RemoteTimelineItem>) {
    override fun toString() = "SessionTimelineObservation(<redacted>)"
}

/** Pure projection: no optimisticStore mutation on the IO response path. */
internal fun buildInitialSnapshotObservation(
    sessionId: String,
    snapshot: RemoteSessionSnapshot,
    devices: List<AgentDevice>,
    currentState: SessionDetailState?,
    storedMessages: List<TimelineMessage>,
): SessionTimelineObservation<SessionDetailState> {
    require(snapshot.session.id == sessionId) { "Snapshot session does not match request." }
    val projection = mergeRemoteTimelineItems(emptyList(), emptyList(), snapshot.timeline.items, replace = true)
    val messages = mergeOptimisticTimelineMessages(
        realMessages = projection.messages,
        currentMessages = currentState?.messages.orEmpty(),
        storedMessages = storedMessages,
        orderingItems = projection.orderingItems,
    ).messages
    val state = SessionDetailState(
        meta = SessionMeta(snapshot.session.toAgentSession(devices.associateBy { it.id }), snapshot.serverTime),
        timeline = SessionTimelineState(
            messages = messages,
            orderingItems = projection.orderingItems,
            nextSeq = snapshot.timeline.nextSeq,
            hasMore = snapshot.timeline.hasMore,
            eventCursor = snapshot.eventCursor,
        ),
        runtime = snapshot.state.toSessionRuntimeState(snapshot.serverTime),
        capabilities = snapshot.effectiveCapabilities.toEffectiveCapabilities(snapshot.session.connectorId, snapshot.serverTime),
        runtimeCapabilities = snapshot.runtimeCapabilities.toRuntimeCapabilities(),
        notices = RuntimeNotices(
            notices = mergeRuntimeNotices(emptyList(), snapshot.notices, replace = true),
            serverTime = snapshot.serverTime,
            isLoaded = true,
            eventSequence = eventCursorSequence(snapshot.eventCursor) ?: 0L,
        ),
        catalogs = RuntimeCatalogs(snapshot.catalogs.model, snapshot.catalogs.permission),
        commands = currentState?.commands ?: RuntimeCommands(),
        realtime = (currentState?.realtime ?: SessionRealtimeState()).copy(
            cursor = snapshot.eventCursor, recovering = false, lastErrorMessage = null,
        ),
        initialized = true,
        actionError = currentState?.actionError,
        takeoverInFlight = currentState?.takeoverInFlight ?: false,
        sending = currentState?.sending ?: messages.hasPendingOptimisticSend(),
        interrupting = currentState?.interrupting ?: false,
        selectionUpdating = currentState?.selectionUpdating ?: false,
        commandExecuting = currentState?.commandExecuting ?: false,
        respondingNoticeIds = currentState?.respondingNoticeIds.orEmpty(),
    )
    return SessionTimelineObservation(state, snapshot.timeline.items)
}

internal fun buildOlderTimelineObservation(page: RemoteSessionTimelinePage): SessionTimelineObservation<SessionTimelineState> {
    val projection = mergeRemoteTimelineItems(emptyList(), emptyList(), page.items, replace = true)
    return SessionTimelineObservation(SessionTimelineState(
        messages = projection.messages,
        orderingItems = projection.orderingItems,
        nextSeq = page.nextSeq,
        hasMore = page.hasMore,
    ), page.items)
}
