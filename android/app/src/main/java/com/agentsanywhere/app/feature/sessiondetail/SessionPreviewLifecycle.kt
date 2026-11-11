package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.RemoteSessionEventEnvelope
import com.agentsanywhere.app.model.AgentDevice
import com.agentsanywhere.app.model.AgentSession
import java.util.concurrent.atomic.AtomicReference

internal class SessionPreviewRequest internal constructor(
    internal val page: Any,
    internal val epoch: Long,
    internal val connection: Any?,
    internal val generation: Long,
) {
    override fun toString() = "SessionPreviewRequest(<redacted>)"
}

/** Request identity, not a Boolean: an old finally cannot unlock a new load. */
internal class SessionPreviewRequestSlot {
    private val active = AtomicReference<SessionPreviewRequest?>()
    fun begin(request: SessionPreviewRequest): Boolean = active.compareAndSet(null, request)
    fun finish(request: SessionPreviewRequest): Boolean = active.compareAndSet(request, null)
    fun clear() { active.set(null) }
}

internal data class SessionPreviewFrame(
    val view: OpenCodePreviewView? = null,
    val nextExpiry: Double? = null,
    val connection: Any? = null,
    val epoch: Long = 0,
) {
    override fun toString() = "SessionPreviewFrame(<redacted>)"
}

internal class SessionPreviewUpdate(val state: SessionDetailState, val frame: SessionPreviewFrame) {
    override fun toString() = "SessionPreviewUpdate(<redacted>)"
}

/** Screen's Main thread serializes ALL calls. No Compose, socket, timer, raw
 * history or callbacks. Returns precomputed state/frame; publication and then
 * optimisticStore reconciliation belong to the caller, never to an updater.
 */
internal class SessionPreviewLifecycle(private val sessionId: String?, initiallyVisible: Boolean) {
    private val page = Any()
    private var epoch = 0L
    private var visible = initiallyVisible
    private var disposed = false
    private var connection: Any? = null
    private var generation = 0L
    private var connectionAlive = false
    private var runtimeId: String? = null
    private var owner: OpenCodePreviewOwner? = null
    private var cachedFrame = SessionPreviewFrame()

    fun frame(): SessionPreviewFrame = cachedFrame
    fun active(): Boolean = !disposed && visible
    fun canReceive(): Boolean = active() && connectionAlive

    fun captureRequest(): SessionPreviewRequest? = if (!active()) null else
        SessionPreviewRequest(page, epoch, connection.takeIf { connectionAlive }, generation)

    fun accepts(request: SessionPreviewRequest): Boolean = active() && request.page === page && request.epoch == epoch

    fun matchesConnection(token: Any, expectedGeneration: Long, requireAlive: Boolean = false): Boolean =
        active() && token === connection && expectedGeneration == generation && (!requireAlive || connectionAlive)

    fun started(token: Any, newGeneration: Long, session: AgentSession?): Boolean {
        if (!active() || newGeneration <= generation || token === connection) return false
        owner?.close()
        connection = token
        generation = newGeneration
        connectionAlive = true
        runtimeId = session?.runtimeId
        owner = if (sessionId != null && session?.id == sessionId && session.runtimeType == "opencode")
            OpenCodePreviewOwner(sessionId, token) else null
        refreshFrame()
        return true
    }

    fun terminated(token: Any) {
        if (token !== connection) return
        connectionAlive = false
        owner?.close()
        refreshFrame()
    }

    fun visibilityChanged(nextVisible: Boolean) {
        if (disposed || visible == nextVisible) return
        visible = nextVisible
        epoch += 1
        connectionAlive = false
        owner?.close()
        refreshFrame()
    }

    fun dispose() {
        if (disposed) return
        disposed = true
        visible = false
        epoch += 1
        connectionAlive = false
        owner?.close()
        refreshFrame()
    }

    /** Also used by non-WS session metadata commits before atomic publication. */
    fun synchronizeScope(state: SessionDetailState): SessionPreviewFrame {
        val session = state.session
        if (session?.id != sessionId || session?.runtimeType != "opencode" || session.runtimeId != runtimeId) owner?.close()
        refreshFrame()
        return cachedFrame
    }

    fun closePreview(): SessionPreviewFrame {
        owner?.close()
        refreshFrame()
        return cachedFrame
    }

    fun applyEvents(
        current: SessionDetailState,
        events: List<RemoteSessionEventEnvelope>,
        devices: List<AgentDevice>,
        controller: SessionDetailController,
        now: Double,
    ): SessionPreviewUpdate? {
        if (!active() || !connectionAlive) return null
        val next = if (current.session?.runtimeType == "opencode") {
            owner?.applyEvents(current, events, devices, now)?.state
                ?: events.fold(current) { state, event -> reduceRealtimeEvent(state, event, devices) }
        } else controller.computeRealtimeEvents(current, events, devices)
        synchronizeScope(next)
        return SessionPreviewUpdate(next, cachedFrame)
    }

    fun mergeInitial(
        request: SessionPreviewRequest,
        current: SessionDetailState,
        loaded: SessionTimelineObservation<SessionDetailState>,
        controller: SessionDetailController,
        now: Double,
    ): SessionPreviewUpdate? {
        if (!accepts(request)) return null
        val next = controller.computeSnapshotWithLiveState(loaded.state, current).completeSnapshotLoad()
        return mergeCold(request, current, next, loaded.items, incomingWinsTies = !current.initialized, now)
    }

    fun mergeOlder(
        request: SessionPreviewRequest,
        current: SessionDetailState,
        loaded: SessionTimelineObservation<SessionTimelineState>,
        controller: SessionDetailController,
        now: Double,
    ): SessionPreviewUpdate? {
        if (!accepts(request) || sessionId == null) return null
        val next = controller.computeOlder(sessionId, current, loaded.state)
        return mergeCold(request, current, next, loaded.items, incomingWinsTies = false, now)
    }

    private fun mergeCold(
        request: SessionPreviewRequest,
        before: SessionDetailState,
        after: SessionDetailState,
        items: List<com.agentsanywhere.app.api.RemoteTimelineItem>,
        incomingWinsTies: Boolean,
        now: Double,
    ): SessionPreviewUpdate {
        // Canonical calculation has completed. Never read the NEW physical
        // owner and relabel an old/no-socket request as its cold observation.
        synchronizeScope(after)
        val current = owner
        if (current != null) {
            if (connectionAlive && request.connection === connection && request.generation == generation) {
                current.applyColdTimeline(before, after, items, incomingWinsTies, now)
            } else if (selectedOpenCodePreviewItems(before, after, items, incomingWinsTies).isNotEmpty()) {
                current.close() // Old HTTP winner: no clock/seen/TTL advancement.
            }
        }
        refreshFrame()
        return SessionPreviewUpdate(after, cachedFrame)
    }

    fun sweep(frame: SessionPreviewFrame, now: Double): SessionPreviewFrame {
        if (!active() || !connectionAlive || frame.connection !== connection || frame.epoch != epoch) return cachedFrame
        owner?.sweep(now)
        refreshFrame()
        return cachedFrame
    }

    private fun refreshFrame() {
        val next = SessionPreviewFrame(owner?.view(), owner?.nextExpiry(), connection, epoch)
        if (cachedFrame != next) cachedFrame = next
    }
}
