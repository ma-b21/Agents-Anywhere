package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.*
import com.agentsanywhere.app.feature.auth.AuthSessionReader
import com.agentsanywhere.app.feature.sessions.toAgentSession
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

/** Real decoder, canonical reducers, Controller and owner. No SDK/Compose,
 * transport, credentials, clock sleeps or OpenCode process are involved. */
class SessionPreviewLifecycleTest {
    private val api = SessionsApi()
    private val sessionId = "opencode-" + "a".repeat(64)
    private val runtimeId = "rti_fixture"
    private val sourceGeneration = "12345678-1234-4123-8123-123456789abc"
    private val remoteSession = api.parseSession(JSONObject().put("id", sessionId).put("connectorId", "connector")
        .put("runtime", "opencode").put("runtimeId", runtimeId))
    private val session = remoteSession.toAgentSession(emptyMap())
    private val controller = SessionDetailController(api, object : AuthSessionReader {
        override fun readServerUrl(): String = error("No transport in lifecycle tests")
        override fun readAccessToken(): String = error("No transport in lifecycle tests")
        override fun readSnapshot() = error("No transport in lifecycle tests")
    })

    private fun raw(seq: Long, version: Long = 1, preview: String? = "A", part: Int = 1, text: String = "canonical"): JSONObject {
        val flags = JSONObject().put("version", 1).put("sourceGeneration", sourceGeneration).put("hidden", false).put("partial", false)
        if (preview != null) flags.put("livePreview", JSONObject().put("version", 1).put("provisional", true)
            .put("previewId", preview).put("keyVersion", version).put("text", "PRIVATE-$preview-$version"))
        return JSONObject().put("id", "opencode-item-" + part.toString(16).padStart(64, '0')).put("sessionId", sessionId)
            .put("type", "message").put("role", "assistant").put("status", "running").put("orderSeq", part)
            .put("revision", seq).put("updatedSeq", seq).put("contentHash", "server-hash-$seq").put("createdAt", "")
            .put("source", JSONObject().put("runtime", "opencode").put("runtimeId", runtimeId).put("itemType", "text"))
            .put("content", JSONObject().put("kind", "markdown").put("text", text).put("opencodeProjection", flags))
    }

    private fun envelope(seq: Long, type: String, payload: JSONObject) = JSONObject()
        .put("protocolVersion", "1.0").put("eventId", "$type-$seq").put("sequence", seq).put("cursor", "seq:$seq")
        .put("type", type).put("sessionId", sessionId).put("payload", payload)

    private fun event(raw: JSONObject, connection: Any, received: Double = 0.0): RemoteSessionEventEnvelope =
        api.parseSessionEvent(envelope(raw.getLong("updatedSeq"), "timeline.item_updated", JSONObject().put("item", raw)))
            .withReceipt(SessionEventReceipt(SessionEventOrigin.Live, connection, received))

    private fun subscribed(connection: Any, seq: Long) = api.parseSessionEvent(
        envelope(seq, "session.subscribed", JSONObject().put("eventCursor", "seq:$seq")))
        .withReceipt(SessionEventReceipt(SessionEventOrigin.Live, connection, 0.0))

    private fun snapshot(items: List<JSONObject>): RemoteSessionSnapshot = RemoteSessionSnapshot(
        remoteSession, null, RemoteSessionTimelineSnapshot(items.map { it.toRemoteTimelineItem() }, items.maxOfOrNull { it.getLong("updatedSeq") } ?: 0, false),
        emptyList(), RemoteRuntimeCapabilitySet(0, emptyList()), RemoteRuntimeCapabilitySet(0, emptyList()),
        RemoteSessionRuntimeCatalogs(null, null), "seq:0", null,
    )

    private fun initial(current: SessionDetailState, vararg items: JSONObject) =
        buildInitialSnapshotObservation(sessionId, snapshot(items.toList()), emptyList(), current, controller.optimisticMessages(sessionId))

    private fun older(vararg items: JSONObject) = buildOlderTimelineObservation(RemoteSessionTimelinePage(
        sessionId, items.map { it.toRemoteTimelineItem() }, items.maxOfOrNull { it.getLong("updatedSeq") } ?: 0, false, null,
    ))

    private inner class Fixture {
        val lifecycle = SessionPreviewLifecycle(sessionId, true)
        var connection: Any = Any()
        var generation = 1L
        var state = SessionDetailState(initialized = true).withSession(session)
        init { assertTrue(lifecycle.started(connection, generation, session)) }
        fun apply(vararg events: RemoteSessionEventEnvelope, now: Double = 0.0): SessionPreviewFrame {
            val update = lifecycle.applyEvents(state, events.toList(), emptyList(), controller, now)!!
            state = update.state
            return update.frame
        }
        fun active() {
            val base = maxOf(10L, state.nextSeq)
            apply(subscribed(connection, base), event(raw(base + 1), connection), event(raw(base + 2, 2), connection))
            assertNotNull(lifecycle.frame().view)
        }
        fun reconnect() {
            connection = Any()
            generation += 1
            assertTrue(lifecycle.started(connection, generation, state.session))
        }
        fun merge(request: SessionPreviewRequest, vararg items: JSONObject, now: Double = 0.0) {
            state = lifecycle.mergeInitial(request, state, initial(state, *items), controller, now)!!.state
        }
    }

    @Test fun actualOwnerPathPublishesSeparateCachedFrameAndCanonicalOnlyState() {
        val f = Fixture().also { it.active() }
        val frame = f.lifecycle.frame()
        assertEquals("PRIVATE-A-2", frame.view!!.overlays.single().text)
        assertEquals(30000.0, frame.nextExpiry)
        assertEquals("canonical", f.state.messages.single().text)
        assertFalse(f.state.messages.single().rawContent!!.toString().contains("PRIVATE"))
        repeat(50) { assertSame(frame, f.lifecycle.frame()) }
        assertFalse(frame.toString().contains("PRIVATE"))
    }

    @Test fun sameConnectionRestIsColdDoesNotConsumeLiveFloorOrGrantLifespan() {
        val f = Fixture().also { it.active() }
        f.merge(f.lifecycle.captureRequest()!!, raw(13, 3), now = 20.0)
        assertNull(f.lifecycle.frame().view)
        assertNull(f.lifecycle.frame().nextExpiry)
        f.apply(event(raw(14, 3), f.connection, 21.0), now = 21.0)
        assertNull(f.lifecycle.frame().view) // Same cold version cannot resurrect.
        f.apply(event(raw(15, 4), f.connection, 22.0), now = 22.0)
        assertEquals(30022.0, f.lifecycle.frame().nextExpiry)
    }

    @Test fun initialAndOlderEqualSequenceKeepCurrentWinnerAndDoNotReadClock() {
        val f = Fixture().also { it.active() }
        val frame = f.lifecycle.frame()
        f.merge(f.lifecycle.captureRequest()!!, raw(12, preview = null, text = "wrong equal winner"), now = Double.NaN)
        assertSame(frame, f.lifecycle.frame())
        assertEquals("canonical", f.state.messages.single().text)
        val update = f.lifecycle.mergeOlder(f.lifecycle.captureRequest()!!, f.state,
            older(raw(12, preview = null, text = "wrong older winner")), controller, Double.NaN)!!
        f.state = update.state
        assertSame(frame, update.frame)
        f.apply(event(raw(13, 3), f.connection), now = 1.0)
        assertNotNull(f.lifecycle.frame().view) // NaN on a loser did not close owner.
    }

    @Test fun uninitializedSnapshotUsesIncomingTieWinnerRatherThanCurrentInventory() {
        val f = Fixture().also { it.active() }
        f.state = f.state.copy(initialized = false)
        f.merge(f.lifecycle.captureRequest()!!, raw(12, preview = null, text = "snapshot wins"))
        assertEquals("snapshot wins", f.state.messages.single().text)
        assertTrue(f.state.initialized)
        assertNull(f.lifecycle.frame().view)
        f.apply(event(raw(13, 3), f.connection))
        assertNull(f.lifecycle.frame().view) // Retired by the actual snapshot winner.
    }

    @Test fun duplicateSnapshotTailClearAndHiddenZeroRowWinnersRetirePreview() {
        for (hidden in listOf(false, true)) {
            val f = Fixture().also { it.active() }
            val clear = raw(13, preview = null, text = "")
            clear.getJSONObject("content").getJSONObject("opencodeProjection").put("hidden", hidden)
            f.merge(f.lifecycle.captureRequest()!!, raw(13, 3), clear)
            assertTrue(f.state.messages.isEmpty())
            assertTrue(f.state.timeline.orderingItems.single().emptyProjection)
            assertEquals(13L, f.state.timeline.orderingItems.single().updatedSeq)
            assertNull(f.lifecycle.frame().view)
            f.apply(event(raw(14, 4), f.connection))
            assertNull(f.lifecycle.frame().view)
        }
    }

    @Test fun uninitializedSnapshotLowerSequenceWinnerCannotLeaveNewerPreviewVisible() {
        val f = Fixture().also { it.active() }
        f.state = f.state.copy(initialized = false)
        f.merge(f.lifecycle.captureRequest()!!, raw(11, preview = null, text = "older actual winner"), now = Double.NaN)
        assertEquals(11L, f.state.timeline.orderingItems.single().updatedSeq)
        assertEquals("older actual winner", f.state.messages.single().text)
        assertNull(f.lifecycle.frame().view)
        f.apply(event(raw(13, 3), f.connection))
        assertNull(f.lifecycle.frame().view)
    }

    @Test fun missingLatestNInventoryIsNotDeletionProof() {
        val f = Fixture().also { it.active() }
        val frame = f.lifecycle.frame()
        f.merge(f.lifecycle.captureRequest()!!, now = Double.NaN)
        assertEquals(1, f.state.timeline.orderingItems.size)
        assertEquals(1, f.state.messages.size)
        assertSame(frame, f.lifecycle.frame())
    }

    @Test fun borrowedDtoTamperingClosesPreviewEvenForNonwinningColdInput() {
        for (mode in 0..2) {
            val f = Fixture().also { it.active() }
            val loaded = initial(f.state, raw(9, preview = null))
            val item = loaded.items.single()
            val changed = when (mode) {
                0 -> item.copy(text = "forged text")
                1 -> item.copy(contentHash = "forged server hash")
                else -> item.copy(wireEvidence = null)
            }
            val expected = controller.computeSnapshotWithLiveState(loaded.state, f.state).completeSnapshotLoad()
            val update = f.lifecycle.mergeInitial(f.lifecycle.captureRequest()!!, f.state,
                SessionTimelineObservation(loaded.state, listOf(changed)), controller, Double.NaN)!!
            assertEquals(expected, update.state)
            assertNull(update.frame.view)
            f.apply(event(raw(13, 3), f.connection))
            assertNull(f.lifecycle.frame().view)
        }
    }

    @Test fun sourceScopeMismatchWinnerPreservesCanonicalAndClosesPreview() {
        val f = Fixture().also { it.active() }
        val foreign = raw(13, 3).also { it.getJSONObject("source").put("runtimeId", "rti_other") }
        f.merge(f.lifecycle.captureRequest()!!, foreign)
        assertEquals(13L, f.state.timeline.orderingItems.single().updatedSeq)
        assertNull(f.lifecycle.frame().view)
        f.apply(event(raw(14, 4), f.connection))
        assertNull(f.lifecycle.frame().view)
    }

    @Test fun noSocketHttpWinnerClosesNewOwnerWithoutConsumingInvalidClock() {
        val f = Fixture()
        f.lifecycle.terminated(f.connection)
        val noSocket = f.lifecycle.captureRequest()!!
        assertNull(noSocket.connection)
        f.reconnect()
        f.active()
        f.merge(noSocket, raw(13, 3), now = Double.NaN)
        assertEquals(13L, f.state.timeline.orderingItems.single().updatedSeq)
        assertNull(f.lifecycle.frame().view)
        f.apply(event(raw(14, 4), f.connection))
        assertNull(f.lifecycle.frame().view)
    }

    @Test fun oldSocketLoserDoesNothingButOldSocketWinnerClosesNewOwner() {
        val f = Fixture()
        val oldRequest = f.lifecycle.captureRequest()!!
        f.reconnect()
        f.active()
        val frame = f.lifecycle.frame()
        f.merge(oldRequest, raw(9, preview = null), now = Double.NaN)
        assertSame(frame, f.lifecycle.frame())
        f.apply(event(raw(13, 3), f.connection), now = 1.0)
        assertNotNull(f.lifecycle.frame().view)
        f.merge(oldRequest, raw(14, 4), now = Double.NaN)
        assertNull(f.lifecycle.frame().view)
        assertEquals(14L, f.state.timeline.orderingItems.single().updatedSeq)
        f.apply(event(raw(15, 5), f.connection), now = 2.0)
        assertNull(f.lifecycle.frame().view)
    }

    @Test fun pageIdentityAndVisibilityEpochRejectOldResponsesIncludingAtoBtoA() {
        val a = Fixture().also { it.active() }
        val request = a.lifecycle.captureRequest()!!
        val b = SessionPreviewLifecycle("other", true)
        val newA = Fixture()
        assertFalse(b.accepts(request))
        assertFalse(newA.lifecycle.accepts(request))
        a.lifecycle.visibilityChanged(false)
        assertFalse(a.lifecycle.accepts(request))
        assertNull(a.lifecycle.captureRequest())
        assertNull(a.lifecycle.frame().view)
        a.lifecycle.visibilityChanged(true)
        assertFalse(a.lifecycle.accepts(request))
        assertNull(a.lifecycle.mergeInitial(request, a.state, initial(a.state, raw(90)), controller, 1.0))
        assertNull(a.lifecycle.applyEvents(a.state, listOf(event(raw(13, 3), a.connection)), emptyList(), controller, 1.0))
        a.lifecycle.dispose()
        assertFalse(a.lifecycle.started(Any(), 100, session))
        assertNull(a.lifecycle.captureRequest())
    }

    @Test fun requestIdentityCasPreventsOldFinallyFromUnlockingNewRequest() {
        val f = Fixture()
        val slot = SessionPreviewRequestSlot()
        val old = f.lifecycle.captureRequest()!!
        assertTrue(slot.begin(old))
        assertFalse(slot.begin(f.lifecycle.captureRequest()!!))
        f.lifecycle.visibilityChanged(false)
        slot.clear()
        f.lifecycle.visibilityChanged(true)
        val fresh = f.lifecycle.captureRequest()!!
        assertTrue(slot.begin(fresh))
        assertFalse(slot.finish(old))
        assertFalse(slot.begin(f.lifecycle.captureRequest()!!))
        assertTrue(slot.finish(fresh))
        assertTrue(slot.begin(f.lifecycle.captureRequest()!!))
        assertFalse(old.toString().contains(sessionId))
    }

    @Test fun replacedControllerOrLifecycleOwnerGetsNewPageAndGenerationNamespace() {
        val old = Fixture().also { it.active(); it.reconnect() }
        val oldRequest = old.lifecycle.captureRequest()!!
        old.lifecycle.dispose() // The old keyed DisposableEffect is removed.
        val replacement = Fixture() // Its controller starts generation at 1.
        assertTrue(replacement.lifecycle.canReceive())
        assertFalse(replacement.lifecycle.accepts(oldRequest))
        replacement.active()
        assertNotNull(replacement.lifecycle.frame().view)
        old.lifecycle.terminated(old.connection)
        assertNotNull(replacement.lifecycle.frame().view)
    }

    @Test fun oldOrDuplicateTerminationAndStartCannotCloseOrReopenNewPhysicalOwner() {
        val f = Fixture().also { it.active() }
        val old = f.connection
        f.lifecycle.terminated(old)
        assertNull(f.lifecycle.frame().view)
        assertFalse(f.lifecycle.canReceive())
        assertFalse(f.lifecycle.started(old, 2, session))
        f.reconnect()
        f.active()
        val frame = f.lifecycle.frame()
        f.lifecycle.terminated(old)
        assertSame(frame, f.lifecycle.frame())
        assertFalse(f.lifecycle.started(Any(), 1, session))
        assertSame(frame, f.lifecycle.frame())
        assertTrue(f.lifecycle.matchesConnection(f.connection, f.generation, requireAlive = true))
        f.lifecycle.terminated(f.connection)
        assertNull(f.lifecycle.applyEvents(f.state, emptyList(), emptyList(), controller, 0.0))
    }

    @Test fun expiryOnlyUsesAbsoluteDeadlineAndStaleTimersCannotSweepNewConnection() {
        val f = Fixture().also { it.active() }
        val canonical = f.state
        val scheduled = f.lifecycle.frame()
        assertSame(scheduled, f.lifecycle.sweep(scheduled, 29999.0))
        assertNull(f.lifecycle.sweep(scheduled, 30000.0).view)
        assertSame(canonical, f.state)
        f.reconnect()
        f.apply(subscribed(f.connection, 12), event(raw(13, 3), f.connection, 30001.0),
            event(raw(14, 4), f.connection, 30002.0), now = 30002.0)
        val fresh = f.lifecycle.frame()
        assertNotNull(fresh.view)
        assertSame(fresh, f.lifecycle.sweep(scheduled, Double.NaN))
        assertEquals(60002.0, fresh.nextExpiry)
    }

    @Test fun invalidTimerClockFailsClosedAndDoesNotChangeCanonicalState() {
        for (clock in listOf(Double.NaN, Double.POSITIVE_INFINITY, -1.0)) {
            val f = Fixture().also { it.active() }
            val state = f.state
            assertNull(f.lifecycle.sweep(f.lifecycle.frame(), clock).view)
            assertSame(state, f.state)
            f.apply(event(raw(13, 3), f.connection), now = 1.0)
            assertNull(f.lifecycle.frame().view)
        }
    }

    @Test fun nonWsSessionMetadataChangeClosesScopeWithoutChangingCanonical() {
        for (changed in listOf(session.copy(runtimeId = "rti_other"), session.copy(runtimeType = "codex"), session.copy(id = "other"))) {
            val f = Fixture().also { it.active() }
            assertNull(f.lifecycle.synchronizeScope(f.state.withSession(changed)).view)
            f.apply(event(raw(13, 3), f.connection))
            assertNull(f.lifecycle.frame().view)
        }
    }

    @Test fun pureBuilderAndControllerComputeDoNotMutateOptimisticStoreUntilReconcile() {
        var state = SessionDetailState(initialized = true).withSession(session)
        state = controller.addOptimisticMessage(sessionId, state, "pending", "client-1")
        val stored = controller.optimisticMessages(sessionId)
        val echo = raw(13, preview = null, text = "pending").put("role", "user").also {
            it.getJSONObject("source").put("clientMessageId", "client-1")
        }
        val loaded = initial(state, echo)
        assertFalse(loaded.state.messages.any { it.optimistic })
        assertEquals(stored, controller.optimisticMessages(sessionId))
        val merged = controller.computeSnapshotWithLiveState(loaded.state, state)
        assertEquals(stored, controller.optimisticMessages(sessionId))
        val history = controller.computeOlder(sessionId, state, older(echo).state)
        assertFalse(history.messages.any { it.optimistic })
        assertEquals(stored, controller.optimisticMessages(sessionId))
        val live = controller.computeRealtimeEvents(state, listOf(event(echo, Any())), emptyList())
        assertFalse(live.messages.any { it.optimistic })
        assertEquals(stored, controller.optimisticMessages(sessionId))
        controller.reconcileOptimisticMessages(sessionId, merged)
        assertTrue(controller.optimisticMessages(sessionId).isEmpty())
        assertFalse(loaded.toString().contains("pending"))
    }

    @Test fun builderRejectsSnapshotForAnotherSessionBeforeReturningState() {
        try {
            buildInitialSnapshotObservation("other", snapshot(listOf(raw(13))), emptyList(), null, emptyList())
            fail("Foreign snapshot must not produce a state")
        } catch (_: IllegalArgumentException) { }
    }

    @Test fun ordinaryRuntimeKeepsOriginalBatchCanonicalAndOptimisticSemantics() {
        val lifecycle = SessionPreviewLifecycle(sessionId, true)
        val ordinary = session.copy(runtimeType = "codex")
        val connection = Any()
        assertTrue(lifecycle.started(connection, 1, ordinary))
        val current = controller.addOptimisticMessage(sessionId, SessionDetailState(initialized = true).withSession(ordinary), "pending", "ordinary-client")
        val events = listOf(event(raw(1, preview = null), connection), event(raw(2, preview = null), connection))
        val expected = controller.computeRealtimeEvents(current, events, emptyList())
        val result = lifecycle.applyEvents(current, events, emptyList(), controller, Double.NaN)!!
        assertEquals(expected, result.state)
        assertNull(result.frame.view)
        assertNull(result.frame.nextExpiry)
        assertEquals(1, controller.optimisticMessages(sessionId).size)
    }
}
