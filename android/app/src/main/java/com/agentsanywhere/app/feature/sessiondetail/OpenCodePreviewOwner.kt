package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.MAX_SAFE_SEQUENCE
import com.agentsanywhere.app.api.RemoteSessionEventEnvelope
import com.agentsanywhere.app.api.RemoteTimelineItem
import com.agentsanywhere.app.api.SessionEventOrigin
import com.agentsanywhere.app.api.eventCursorSequence
import com.agentsanywhere.app.api.safeJsonSequence
import com.agentsanywhere.app.api.toRemoteTimelineItem
import com.agentsanywhere.app.model.AgentDevice
import com.agentsanywhere.app.model.AgentSession
import org.json.JSONObject

internal data class OpenCodePreviewView(
    val scope: OpenCodePreviewScope,
    val overlays: List<OpenCodePreviewOverlay>,
) {
    override fun toString() = "OpenCodePreviewView(<redacted>)"
}

internal class OpenCodePreviewCommit(
    val state: SessionDetailState,
    val view: OpenCodePreviewView?,
    val nextExpiry: Double?,
) {
    override fun toString() = "OpenCodePreviewCommit(<redacted>)"
}

/** Synchronous, caller-serialized kernel for ONE physical WS. No listeners,
 * timers, raw history or second seen table. Screen/HTTP ownership is separate.
 * Never publish canonical and view separately or call this from a render.
 */
internal class OpenCodePreviewOwner(private val sessionId: String, private val connection: Any) {
    private var gate: OpenCodeLivePreviewGate? = null
    private var scope: OpenCodePreviewScope? = null
    private var subscription: Long? = null
    // Scalar pre-lock floor, not another seen/body registry. Unmarked live
    // winners must consume global highwater even before generation is known.
    private var lastLiveSequence = 0L
    private var lastNow = 0.0
    private var isClosed = false
    private var cachedView: OpenCodePreviewView? = null
    private var cachedExpiry: Double? = null

    fun view(): OpenCodePreviewView? = cachedView
    fun nextExpiry(): Double? = cachedExpiry
    fun closed(): Boolean = isClosed

    private class Step(
        val session: AgentSession?,
        val event: RemoteSessionEventEnvelope,
        val items: List<Pair<RemoteTimelineItem, Long>>,
        val snapshot: Boolean,
    )

    /** Compute the WHOLE canonical batch before touching any gate state.
     * Retain only this call's observations, in original lifecycle order.
     * A pure-merge failure propagates with gate/view entirely unchanged.
     */
    fun applyEvents(
        current: SessionDetailState,
        events: List<RemoteSessionEventEnvelope>,
        devices: List<AgentDevice>,
        now: Double,
    ): OpenCodePreviewCommit {
        var next = current
        val steps = mutableListOf<Step>()
        for (event in events) {
            val before = next
            next = reduceRealtimeEvent(before, event, devices)
            if (next === before) continue // Actual reducer rejected/deduplicated it.
            val snapshot = event.type == "timeline.snapshot" && event.sequence >= (eventCursorSequence(before.timeline.eventCursor) ?: 0L)
            val incoming = when (event.type) {
                "timeline.item_created", "timeline.item_updated" -> listOfNotNull(event.payload.item)
                "timeline.snapshot" -> if (snapshot) event.payload.items else emptyList()
                else -> emptyList()
            }
            val previous = before.timeline.orderingItems.associateBy { it.id }
            val winners = next.timeline.orderingItems.associateBy { it.id }
            val candidates = linkedMapOf<String, RemoteTimelineItem>()
            for (item in incoming) {
                val old = candidates[item.id]
                // Known OC identity is sticky; unknown IDs in an OC session
                // are not necessarily OC. Match the actual projection policy.
                val openCode = winners[item.id]?.openCode == true
                if (old == null || if (openCode) item.updatedSeq >= old.updatedSeq
                    else item.revision > old.revision || item.updatedSeq >= old.updatedSeq
                ) candidates[item.id] = item
            }
            val observations = candidates.values.mapNotNull { item ->
                val old = previous[item.id]
                val winner = winners[item.id]
                if (winner == null || !winner.openCode || winner.updatedSeq != item.updatedSeq || winner.revision != item.revision ||
                    (old != null && item.updatedSeq < old.updatedSeq)
                ) null else item to (old?.updatedSeq ?: 0L)
            }
            steps += Step(next.session, event, observations, snapshot)
        }
        // Gate errors must not roll back a successfully computed canonical batch.
        try {
            for (step in steps) advance(step, now)
        } catch (_: Exception) {
            close()
        }
        return OpenCodePreviewCommit(next, cachedView, cachedExpiry)
    }

    private fun advance(step: Step, now: Double) {
        if (isClosed) return
        val event = step.event
        val evidence = event.wireEvidence
        val receipt = evidence?.receipt
        val session = step.session
        if (session?.id != sessionId || session.runtimeType != "opencode" ||
            (scope != null && session.runtimeId != scope!!.runtimeId)
        ) { close(); return }
        // A foreign winning rewrite cannot leave an old overlay covering the
        // new canonical body. Close without advancing any clock/TTL/seen state.
        if (receipt != null && receipt.connection !== connection) {
            if (step.items.isNotEmpty()) close()
            return
        }
        val upsert = event.type == "timeline.item_created" || event.type == "timeline.item_updated"
        if (event.type != "session.subscribed" && step.items.isEmpty() && !step.snapshot && !upsert) return
        if (evidence == null || receipt == null || !validEnvelope(event, evidence.raw) ||
            (receipt.origin == SessionEventOrigin.Recovery && receipt.attempt == null)
        ) { close(); return }
        if (step.snapshot && !associatedSnapshot(event)) { close(); return }
        // A copied payload can erase the candidate itself. Check the accepted
        // envelope even for zero candidates, before treating it as a loser.
        if (upsert) {
            val item = event.payload.item ?: run { close(); return }
            val raw = validatedRawItem(item) ?: run { close(); return }
            if (!associatedUpsert(event, raw, item) || raw.opt("sessionId") != sessionId || event.sequence != item.updatedSeq) {
                close()
                return
            }
            if (step.items.isEmpty()) return // Valid loser: no clock/gate change.
        }
        if (!enter(now)) return
        if (event.type == "session.subscribed") {
            if (receipt.origin == SessionEventOrigin.Live && subscription == null) {
                subscription = event.sequence
                lastLiveSequence = maxOf(lastLiveSequence, event.sequence)
                gate?.subscribe(connection, event.sequence, now)
            }
            refresh(now)
            return
        }
        for ((item, before) in step.items) {
            val raw = validatedRawItem(item) ?: run { close(); return }
            // The whole snapshot array was already validated once above.
            // Do not rescan/decode it for each winning item (quadratic work).
            if (raw.opt("sessionId") != sessionId ||
                (event.type != "timeline.snapshot" && event.sequence != item.updatedSeq)
            ) { close(); return }
            val receivedLive = receipt.origin == SessionEventOrigin.Live && event.type != "timeline.snapshot"
            if (receivedLive && (receipt.receivedAt == null || !receipt.receivedAt.isFinite() || receipt.receivedAt < 0 ||
                    receipt.receivedAt > now || receipt.receivedAt > MAX_SAFE_SEQUENCE.toDouble() - OPENCODE_PREVIEW_TTL_MS)
            ) { close(); return }
            val live = receivedLive && subscription != null && event.sequence > subscription!! &&
                event.sequence > lastLiveSequence && event.sequence > before
            if (receivedLive) lastLiveSequence = maxOf(lastLiveSequence, event.sequence)
            if (gate == null) {
                // Do not bind from stale/unsubscribed live data. An already
                // bound gate can still consume its accepted winner cold below.
                if (receivedLive && !live) continue
                if (!bind(session, raw, before, now)) continue
            }
            if (live) {
                // A live receipt without a valid local clock is not recovery.
                val receivedAt = receipt.receivedAt ?: run { close(); return }
                gate!!.observeLive(connection, evidence.raw, before, receivedAt, now, coldStart = true)
            } else {
                gate!!.observeSnapshot(connection, raw, before, now)
            }
        }
        refresh(now)
    }

    /** Caller already computed the real REST merge and verified request/page/
     * physical-attempt ownership. REST never consumes live floor or grants TTL.
     */
    fun applyColdTimeline(
        before: SessionDetailState,
        after: SessionDetailState,
        items: List<RemoteTimelineItem>,
        incomingWinsTies: Boolean,
        now: Double,
    ): OpenCodePreviewCommit {
        if (isClosed) return OpenCodePreviewCommit(after, null, null)
        try {
            // Validate ALL inputs, including nonwinners, before selecting from
            // borrowed mutable DTOs. None of this promotes a gate or the clock.
            val rawItems = items.associateWith { validatedRawItem(it) ?: error("Invalid timeline evidence.") }
            val selected = selectedOpenCodePreviewItems(before, after, items, incomingWinsTies)
            val session = after.session
            if (session?.id != sessionId || session.runtimeType != "opencode" ||
                (scope != null && session.runtimeId != scope!!.runtimeId) ||
                // An uninitialized snapshot can actually replace a newer
                // local tuple via the reducer's short circuit. Do not hide
                // that canonical rollback under a newer cached overlay.
                selected.any { (item, previous) -> item.updatedSeq < previous }
            ) close()
            else if (selected.isNotEmpty() && enter(now)) {
                for ((item, previous) in selected) {
                    val raw = rawItems.getValue(item)
                    if (raw.opt("sessionId") != sessionId) { close(); break }
                    if (gate == null && !bind(session, raw, previous, now)) continue
                    gate!!.observeSnapshot(connection, raw, previous, now)
                }
                refresh(now)
            }
        } catch (_: Exception) { close() }
        return OpenCodePreviewCommit(after, cachedView, cachedExpiry)
    }

    private fun bind(session: AgentSession, raw: JSONObject, before: Long, now: Double): Boolean {
        val generation = (raw.optJSONObject("content")?.opt("opencodeProjection") as? JSONObject)
            ?.opt("sourceGeneration") as? String ?: return false
        val candidateScope = OpenCodePreviewScope(sessionId, session.runtimeId, generation)
        val candidate = OpenCodeLivePreviewGate(candidateScope, connection)
        candidate.observeSnapshot(connection, raw, before, now)
        if (candidate.stats().closed || candidate.stats().seen != 1) return false
        scope = candidateScope
        gate = candidate
        subscription?.let { candidate.subscribe(connection, it, now) }
        return true
    }

    fun sweep(now: Double): OpenCodePreviewView? {
        if (!isClosed && enter(now)) {
            try { refresh(now) } catch (_: Exception) { close() }
        }
        return cachedView
    }

    fun close() {
        gate?.close(connection)
        isClosed = true
        cachedView = null
        cachedExpiry = null
    }

    private fun enter(now: Double): Boolean {
        if (!now.isFinite() || now < lastNow || now < 0 || now > MAX_SAFE_SEQUENCE.toDouble() - OPENCODE_PREVIEW_TTL_MS) {
            close()
            return false
        }
        lastNow = now
        return true
    }

    private fun refresh(now: Double) {
        val current = gate ?: return
        val overlays = current.snapshot(connection, now)
        cachedExpiry = current.nextExpiry(connection, now)
        if (current.stats().closed) { close(); return }
        if (overlays.isEmpty()) { cachedView = null; return }
        if (cachedView?.overlays != overlays) cachedView = OpenCodePreviewView(scope!!, overlays)
    }
}

/** Selection only, matching actual OC projection and current-wins-ties REST
 * merges. It is not evidence validation and creates no missing-part tombstone.
 */
internal fun selectedOpenCodePreviewItems(
    before: SessionDetailState,
    after: SessionDetailState,
    incoming: List<RemoteTimelineItem>,
    incomingWinsTies: Boolean,
): List<Pair<RemoteTimelineItem, Long>> {
    val previous = before.timeline.orderingItems.associateBy { it.id }
    val winners = after.timeline.orderingItems.associateBy { it.id }
    val candidates = linkedMapOf<String, RemoteTimelineItem>()
    for (item in incoming) {
        val old = candidates[item.id]
        val openCode = winners[item.id]?.openCode == true
        if (old == null || if (openCode) item.updatedSeq >= old.updatedSeq
            else item.revision > old.revision || item.updatedSeq >= old.updatedSeq
        ) candidates[item.id] = item
    }
    return candidates.values.mapNotNull { item ->
        val old = previous[item.id]
        val winner = winners[item.id]
        if (winner == null || !winner.openCode || winner.updatedSeq != item.updatedSeq || winner.revision != item.revision ||
            (old != null && !incomingWinsTies && item.updatedSeq <= old.updatedSeq)
        ) null else item to (old?.updatedSeq ?: 0L)
    }
}

/** Current borrowed object consistency, NOT immutable/receipt-time proof.
 * The real decoder checks all scalar/derived fields; JSONObject equality also
 * requires the actual content/source children rather than lookalike copies.
 */
private fun validatedRawItem(item: RemoteTimelineItem): JSONObject? {
    val raw = item.wireEvidence?.raw ?: return null
    return if (raw.toRemoteTimelineItem().copy(wireEvidence = null) == item.copy(wireEvidence = null)) raw else null
}

private fun validEnvelope(event: RemoteSessionEventEnvelope, raw: JSONObject): Boolean =
    raw.opt("protocolVersion") == "1.0" && raw.opt("protocolVersion") == event.protocolVersion &&
        raw.opt("eventId") == event.eventId && raw.opt("sessionId") == event.sessionId && raw.opt("type") == event.type &&
        safeJsonSequence(raw.opt("sequence")) == event.sequence && raw.opt("cursor") == event.cursor &&
        eventCursorSequence(event.cursor) == event.sequence &&
        (event.type != "session.subscribed" || (raw.optJSONObject("payload")?.let { payload ->
            (!payload.has("eventCursor") || payload.opt("eventCursor") == event.cursor) &&
                event.payload.eventCursor == if (payload.has("eventCursor")) event.cursor else null
        } == true))

private fun associatedUpsert(event: RemoteSessionEventEnvelope, raw: JSONObject, item: RemoteTimelineItem): Boolean {
    val payload = event.wireEvidence?.raw?.optJSONObject("payload") ?: return false
    return payload.opt("item") === raw && event.payload.item === item
}

private fun associatedSnapshot(event: RemoteSessionEventEnvelope): Boolean {
    val payload = event.wireEvidence?.raw?.optJSONObject("payload") ?: return false
    val array = payload.optJSONArray("items") ?: return false
    if (array.length() != event.payload.items.size) return false
    return event.payload.items.indices.all { index ->
        val item = event.payload.items[index]
        val raw = validatedRawItem(item)
        raw != null && array.opt(index) === raw
    }
}
