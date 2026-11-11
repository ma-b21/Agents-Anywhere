package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.*
import com.agentsanywhere.app.feature.auth.AuthSessionReader
import com.agentsanywhere.app.feature.auth.NativeAuthSnapshot
import com.agentsanywhere.app.feature.sessions.toAgentSession
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class SessionTimelineLongTest {
    private val api = SessionsApi()
    private val session = api.parseSession(JSONObject().put("id", "session").put("connectorId", "connector")).toAgentSession(emptyMap())
    private val controller = SessionDetailController(api, object : AuthSessionReader {
        override fun readServerUrl(): String = error("No credential reads allowed")
        override fun readAccessToken(): String = error("No credential reads allowed")
        override fun readSnapshot(): NativeAuthSnapshot = error("No credential reads allowed")
    })

    private fun item(seq: Long, text: String = "canonical", hidden: Boolean = false) = RemoteTimelineItem(
        id = "part", sessionId = session.id, type = "message", status = "done", role = "assistant", text = text,
        content = JSONObject().put("kind", "markdown").put("text", text).put("opencodeProjection", JSONObject()
            .put("version", 1).put("sourceGeneration", "12345678-1234-4123-8123-123456789abc").put("hidden", hidden).put("partial", false)),
        source = JSONObject().put("runtime", "opencode"), orderSeq = seq, revision = seq, updatedSeq = seq,
        createdAt = "", updatedAt = null,
    )

    private fun state(item: RemoteTimelineItem): SessionDetailState {
        val projection = mergeRemoteTimelineItems(emptyList(), emptyList(), listOf(item), replace = true)
        return SessionDetailState(initialized = true).withSession(session).copy(timeline = SessionTimelineState(
            messages = projection.messages, orderingItems = projection.orderingItems, nextSeq = item.updatedSeq, eventCursor = "seq:${item.updatedSeq}",
        ))
    }

    private fun event(item: RemoteTimelineItem, type: String = "timeline.item_updated") = RemoteSessionEventEnvelope(
        protocolVersion = "1.0", eventId = "event-${item.updatedSeq}-$type", sequence = item.updatedSeq,
        cursor = "seq:${item.updatedSeq}", type = type, sessionId = session.id, emittedAt = null,
        payload = RemoteSessionEventPayload(item = item, items = listOf(item)),
    )

    @Test fun actualControllerAndReducerNeverClampLargeEventCursor() {
        for (seq in listOf(2_147_483_648L, MAX_SAFE_SEQUENCE)) {
            val initial = SessionDetailState(initialized = true).withSession(session)
            val result = controller.applyRealtimeEvent(initial, event(item(seq)), emptyList())
            assertEquals(seq, result.nextSeq)
            assertEquals(seq, result.messages.single().orderSeq)
            assertEquals(seq, result.messages.single().revision)
            assertEquals("seq:$seq", result.timeline.eventCursor)
            assertEquals("seq:$seq", result.realtime.cursor)
        }
    }

    @Test fun actualBatchReducerKeepsLargeWinningTupleAndHiddenEmptyFences() {
        val seq = 2_147_483_650L
        var current = state(item(seq - 2))
        current = controller.applyRealtimeEvents(current, listOf(event(item(seq - 1, hidden = true)), event(item(seq, text = ""))), emptyList())
        assertEquals(seq, current.nextSeq)
        assertTrue(current.messages.isEmpty())
        assertTrue(current.timeline.orderingItems.single().emptyProjection)
        val old = state(item(seq - 2)).timeline
        assertTrue(controller.applyOlder(session.id, current, old).messages.isEmpty())
        assertEquals(seq, controller.applyOlder(session.id, current, old).nextSeq)
    }

    @Test fun actualOlderAndSnapshotMergesCompareLongWithoutNarrowing() {
        val current = state(item(MAX_SAFE_SEQUENCE, "new"))
        val old = state(item(2_147_483_648L, "old"))
        assertEquals("new", controller.applyOlder(session.id, current, old.timeline).messages.single().text)
        val merged = controller.mergeSnapshotWithLiveState(session.id, old, current)
        assertEquals(MAX_SAFE_SEQUENCE, merged.nextSeq)
        assertEquals(MAX_SAFE_SEQUENCE, merged.timeline.orderingItems.single().revision)
        assertEquals("new", merged.messages.single().text)
        val staleSnapshot = controller.applyRealtimeEvent(current, event(item(2_147_483_648L, "stale"), "timeline.snapshot"), emptyList())
        assertEquals("new", staleSnapshot.messages.single().text)
    }

    @Test fun optimisticAndFallbackOrderingCanExceedWireMaximumLocally() {
        val current = state(item(MAX_SAFE_SEQUENCE))
        val optimistic = controller.addOptimisticMessage(session.id, current, "local", "client-local")
        assertEquals(MAX_SAFE_SEQUENCE + 1, optimistic.messages.single { it.optimistic }.orderSeq)
        assertEquals(MAX_SAFE_SEQUENCE, optimistic.nextSeq)
        assertNull(safeJsonSequence(optimistic.messages.single { it.optimistic }.orderSeq))
        val missingOrder = item(1).copy(id = "local-fallback", orderSeq = 0)
        val projected = mergeRemoteTimelineItems(current.timeline.orderingItems, current.messages, listOf(missingOrder), replace = false)
        assertEquals(MAX_SAFE_SEQUENCE + 1, projected.orderingItems.single { it.id == "local-fallback" }.orderSeq)
    }

    @Test fun strictCursorComparisonIgnoresMalformedOrUnsafeIncoming() {
        for (bad in listOf("9", "seq:+9", "seq:09", "seq:9007199254740992")) assertEquals("seq:1", laterEventCursor("seq:1", bad))
        assertEquals("seq:$MAX_SAFE_SEQUENCE", laterEventCursor("seq:2147483648", "seq:$MAX_SAFE_SEQUENCE"))
    }

    @Test fun smallOrdinaryValuesKeepExistingPolicyAfterLongMigration() {
        val old = item(30, "current").copy(source = JSONObject().put("runtime", "codex"), revision = 1)
        val incoming = item(10, "revision-wins").copy(source = JSONObject().put("runtime", "codex"), revision = 2)
        val current = state(old)
        val result = controller.applyRealtimeEvent(current, event(incoming), emptyList())
        assertEquals("revision-wins", result.messages.single().text)
        assertEquals(30L, result.nextSeq)
    }
}
