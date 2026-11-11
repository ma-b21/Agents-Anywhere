package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.*
import com.agentsanywhere.app.feature.sessions.toAgentSession
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class OpenCodePreviewOwnerTest {
    private val api = SessionsApi()
    private val sessionId = "opencode-" + "a".repeat(64)
    private val runtimeId = "rti_fixture"
    private val generation = "12345678-1234-4123-8123-123456789abc"
    private val session = api.parseSession(JSONObject().put("id", sessionId).put("connectorId", "connector")
        .put("runtime", "opencode").put("runtimeId", runtimeId)).toAgentSession(emptyMap())

    private fun raw(seq: Long, version: Long = 1, preview: String? = "A", part: Int = 1, text: String = "canonical"): JSONObject {
        val flags = JSONObject().put("version", 1).put("sourceGeneration", generation).put("hidden", false).put("partial", false)
        if (preview != null) flags.put("livePreview", JSONObject().put("version", 1).put("provisional", true)
            .put("previewId", preview).put("keyVersion", version).put("text", "PRIVATE-$preview-$version"))
        return JSONObject().put("id", "opencode-item-" + part.toString(16).padStart(64, '0')).put("sessionId", sessionId)
            .put("type", "message").put("role", "assistant").put("status", "running").put("orderSeq", part)
            .put("revision", seq).put("updatedSeq", seq).put("contentHash", "hash-$seq").put("createdAt", "")
            .put("source", JSONObject().put("runtime", "opencode").put("runtimeId", runtimeId).put("itemType", "text"))
            .put("content", JSONObject().put("kind", "markdown").put("text", text).put("opencodeProjection", flags))
    }

    private fun event(raw: JSONObject, ws: Any, received: Double = 0.0, recovery: Boolean = false, id: String = "e-${raw.getLong("updatedSeq")}"): RemoteSessionEventEnvelope {
        val seq = raw.getLong("updatedSeq")
        return api.parseSessionEvent(envelope(seq, "timeline.item_updated", JSONObject().put("item", raw), id))
            .withReceipt(if (recovery) SessionEventReceipt(SessionEventOrigin.Recovery, ws, attempt = Any())
                else SessionEventReceipt(SessionEventOrigin.Live, ws, received))
    }

    private fun envelope(seq: Long, type: String, payload: JSONObject, id: String = "$type-$seq") = JSONObject()
        .put("protocolVersion", "1.0").put("eventId", id).put("sequence", seq).put("cursor", "seq:$seq")
        .put("type", type).put("sessionId", sessionId).put("payload", payload)

    private fun subscribed(ws: Any, seq: Long = 10) = api.parseSessionEvent(envelope(seq, "session.subscribed", JSONObject().put("eventCursor", "seq:$seq")))
        .withReceipt(SessionEventReceipt(SessionEventOrigin.Live, ws, 0.0))

    private fun snapshot(ws: Any, items: List<JSONObject>, seq: Long) = api.parseSessionEvent(
        envelope(seq, "timeline.snapshot", JSONObject().put("items", JSONArray(items))))
        .withReceipt(SessionEventReceipt(SessionEventOrigin.Recovery, ws, attempt = Any()))

    private class Fixture(val ws: Any, val owner: OpenCodePreviewOwner, var state: SessionDetailState)
    private fun setup(): Fixture {
        val ws = Any()
        val f = Fixture(ws, OpenCodePreviewOwner(sessionId, ws), SessionDetailState(initialized = true).withSession(session))
        apply(f, listOf(subscribed(ws)))
        return f
    }
    private fun apply(f: Fixture, events: List<RemoteSessionEventEnvelope>, now: Double = 0.0): OpenCodePreviewCommit =
        f.owner.applyEvents(f.state, events, emptyList(), now).also { f.state = it.state }
    private fun active(): Fixture = setup().also { f -> apply(f, listOf(event(raw(11), f.ws), event(raw(12, 2), f.ws))) }
    private fun flags(raw: JSONObject) = raw.getJSONObject("content").getJSONObject("opencodeProjection")

    @Test fun unknownPairsSeedColdAndOnlyNewLiveVersionGetsOriginalReceiveTtl() {
        val f = setup()
        val first = raw(11)
        val original = first.toString()
        apply(f, listOf(event(first, f.ws, received = 2.0)), now = 100.0)
        assertNull(f.owner.view())
        assertEquals(original, first.toString())
        val commit = apply(f, listOf(event(raw(12, 2), f.ws, received = 3.0)), now = 200.0)
        assertEquals("PRIVATE-A-2", commit.view!!.overlays.single().text)
        assertEquals(30003.0, commit.nextExpiry)
        assertEquals("canonical", commit.state.messages.single().text)
        assertFalse(commit.state.messages.toString().contains("PRIVATE"))
        apply(f, listOf(event(raw(13, 2), f.ws, received = 500.0)), now = 500.0)
        assertSame(commit.view, f.owner.view()) // No redraw or renewed lifespan.
        apply(f, listOf(event(raw(14, 1, part = 2), f.ws)), now = 500.0)
        assertEquals(1, f.owner.view()!!.overlays.size)
    }

    @Test fun clearInSameBatchPermanentlyRetiresPreviewInsteadOfBeingCoalescedAway() {
        val f = active()
        val result = apply(f, listOf(event(raw(13, preview = null), f.ws), event(raw(14, 3), f.ws)))
        assertNull(result.view)
        assertEquals(14L, result.state.timeline.orderingItems.single().updatedSeq)
        apply(f, listOf(event(raw(15, 1, "B"), f.ws), event(raw(16, 2, "B"), f.ws)))
        assertEquals("B", f.owner.view()!!.overlays.single().previewId)
        apply(f, listOf(event(raw(17, 9), f.ws)))
        assertEquals("B", f.owner.view()!!.overlays.single().previewId) // Retired A cannot replace B.
    }

    @Test fun canonicalHiddenAndZeroRowTransitionsStillReachRetirement() {
        for (hidden in listOf(true, false)) {
            val f = active()
            val clear = raw(13, preview = null, text = "")
            flags(clear).put("hidden", hidden)
            val result = apply(f, listOf(event(clear, f.ws), event(raw(14, 3, text = ""), f.ws)))
            assertNull(result.view)
            assertTrue(result.state.messages.isEmpty())
            assertTrue(result.state.timeline.orderingItems.single().emptyProjection)
        }
    }

    @Test fun staleSnapshotAndLoserUpsertCannotRetireCurrentPreview() {
        val f = active()
        val before = f.owner.view()
        apply(f, listOf(event(raw(9, preview = null), f.ws), snapshot(f.ws, listOf(raw(10, preview = null)), 10)), now = 10.0)
        assertSame(before, f.owner.view())
        assertFalse(f.owner.closed())
    }

    @Test fun equalTupleWinnerClearsColdAndCannotRenewOrResurrect() {
        val f = active()
        apply(f, listOf(event(raw(12, preview = null), f.ws, id = "new-id-same-tuple")), now = 100.0)
        assertNull(f.owner.view())
        apply(f, listOf(event(raw(13, 3), f.ws)), now = 100.0)
        assertNull(f.owner.view())
        assertFalse(f.owner.closed())
    }

    @Test fun preLockUnmarkedUpsertsConsumeGlobalFloorBeforeScopeExists() {
        val f = setup()
        apply(f, listOf(event(raw(30, preview = null, part = 2), f.ws), event(raw(20), f.ws), event(raw(25, 2), f.ws)))
        assertNull(f.owner.view())
        apply(f, listOf(event(raw(31, 3), f.ws)))
        assertNull(f.owner.view()) // >floor, but first known pair is still cold.
        apply(f, listOf(event(raw(32, 4), f.ws)))
        assertEquals(4L, f.owner.view()!!.overlays.single().keyVersion)
    }

    @Test fun globallyOldCanonicalWinnerIsColdAndClearsAnExistingOverlay() {
        val f = active()
        apply(f, listOf(event(raw(30, preview = null, part = 2), f.ws)))
        assertNotNull(f.owner.view())
        apply(f, listOf(event(raw(13, 3), f.ws)), now = 100.0)
        assertNull(f.owner.view())
        apply(f, listOf(event(raw(31, 4), f.ws)), now = 100.0)
        assertEquals(4L, f.owner.view()!!.overlays.single().keyVersion)
    }

    @Test fun recoveryAndLiveSnapshotsAreColdAndCannotExtendLifespan() {
        val f = active()
        apply(f, listOf(event(raw(13, 3), f.ws, recovery = true)), now = 100.0)
        assertNull(f.owner.view())
        apply(f, listOf(event(raw(14, 4), f.ws)), now = 100.0)
        assertNotNull(f.owner.view())
        val snap = snapshot(f.ws, listOf(raw(15, 5)), 15)
        val liveSnap = snap.withReceipt(SessionEventReceipt(SessionEventOrigin.Live, f.ws, 100.0))
        apply(f, listOf(liveSnap), now = 100.0)
        assertNull(f.owner.view())
        apply(f, listOf(event(raw(16, 5), f.ws)), now = 100.0)
        assertNull(f.owner.view())
    }

    @Test fun snapshotDuplicateWinnersAndMissingInventoryMatchActualProjection() {
        val f = active()
        val result = apply(f, listOf(snapshot(f.ws, listOf(raw(13, 3), raw(13, preview = null)), 13)))
        assertNull(result.view)
        assertEquals(13L, result.state.timeline.orderingItems.single().updatedSeq)
        apply(f, listOf(event(raw(14, 4), f.ws)))
        assertNull(f.owner.view())
        val g = active()
        val before = g.owner.view()
        apply(g, listOf(snapshot(g.ws, emptyList(), 13)))
        assertSame(before, g.owner.view())
        assertEquals(1, g.state.timeline.orderingItems.size)
    }

    @Test fun copiedSnapshotDropTailDropAllOrReorderCannotForgeRawArrayAssociation() {
        for (mode in 0..2) {
            val f = active()
            val real = snapshot(f.ws, listOf(raw(13, 3), raw(13, preview = null)), 13)
            val items = when (mode) { 0 -> real.payload.items.take(1); 1 -> emptyList(); else -> real.payload.items.reversed() }
            val forged = real.copy(payload = real.payload.copy(items = items))
            apply(f, listOf(forged))
            assertTrue("mode=$mode", f.owner.closed())
            assertNull(f.owner.view())
        }
    }

    @Test fun copiedEnvelopeOrItemWithStaleEvidenceClosesButKeepsCanonicalResult() {
        val changes: List<(RemoteSessionEventEnvelope) -> RemoteSessionEventEnvelope> = listOf(
            { it.copy(eventId = "forged-event-id") },
            { it.copy(sequence = 14, cursor = "seq:14") },
            { it.copy(payload = it.payload.copy(item = it.payload.item!!.copy(text = "forged canonical"))) },
            { it.copy(payload = it.payload.copy(item = it.payload.item!!.copy(contentHash = "forged-hash"))) },
            { it.copy(wireEvidence = null) },
            { it.copy(payload = it.payload.copy(item = it.payload.item!!.copy(wireEvidence = null))) },
        )
        for (change in changes) {
            val f = active()
            val e = change(event(raw(13, 3), f.ws))
            val expected = reduceRealtimeEvent(f.state, e, emptyList())
            val result = apply(f, listOf(e))
            assertEquals(expected, result.state)
            assertTrue(f.owner.closed())
            assertNull(result.view)
        }
    }

    @Test fun copiedUpsertCannotHideRawClearByRemovingTheCandidate() {
        for (mode in 0..1) {
            val f = active()
            val real = event(raw(13, preview = null), f.ws)
            val changed = if (mode == 0) null else real.payload.item!!.copy(
                id = "unrelated-ordinary-id", source = JSONObject().put("runtime", "codex"),
            )
            val copied = real.copy(payload = real.payload.copy(item = changed))
            val expected = reduceRealtimeEvent(f.state, copied, emptyList())
            assertEquals(expected, apply(f, listOf(copied)).state)
            assertTrue(f.owner.closed())
            assertNull(f.owner.view())
        }
    }

    @Test fun nonWinnerSnapshotDtoScalarsCannotChangeWhichRawInputWon() {
        val f = active()
        val real = snapshot(f.ws, listOf(raw(13, 3), raw(13, preview = null)), 13)
        val changed = real.payload.items.last().copy(updatedSeq = 11, revision = 11)
        val copied = real.copy(payload = real.payload.copy(items = listOf(real.payload.items.first(), changed)))
        val result = apply(f, listOf(copied))
        assertEquals(13L, result.state.nextSeq)
        assertTrue(f.owner.closed())
        assertNull(result.view)
    }

    @Test fun fullSnapshotValidationIsLinearInItemCount() {
        class Counted : JSONObject() {
            var reads = 0
            override fun opt(name: String): Any? { reads += 1; return super.opt(name) }
        }
        val f = setup()
        val items = (1..40).map { part ->
            val original = raw(20, part = part)
            Counted().also { counted -> original.keys().forEach { key -> counted.put(key, original.opt(key)) } }
        }
        val event = snapshot(f.ws, items, 20)
        items.forEach { it.reads = 0 }
        apply(f, listOf(event))
        assertFalse(f.owner.closed())
        // Generous linear budget, not a wall-clock benchmark. Revalidating the
        // full array once per winner used tens of thousands of these reads.
        assertTrue("reads=${items.sumOf { it.reads }}", items.sumOf { it.reads } < items.size * 100)
        assertEquals(40, f.state.timeline.orderingItems.size)
    }

    @Test fun rawEnvelopeItemSequenceScopeOrSubtreeMismatchCannotSilentlyLeaveOldPreview() {
        for (mode in 0..2) {
            val f = active()
            val item = raw(13, preview = null)
            if (mode == 1) item.put("sessionId", "foreign")
            val wire = envelope(if (mode == 0) 14 else 13, "timeline.item_updated", JSONObject().put("item", item))
            var e = api.parseSessionEvent(wire).withReceipt(SessionEventReceipt(SessionEventOrigin.Live, f.ws, 0.0))
            if (mode == 2) e = e.copy(payload = e.payload.copy(item = JSONObject(item.toString()).toRemoteTimelineItem()))
            apply(f, listOf(e))
            assertTrue(f.owner.closed())
            assertNull(f.owner.view())
        }
    }

    @Test fun foreignWinnerClosesWithoutClockButForeignLoserDoesNotTouchIt() {
        val f = active()
        val before = f.owner.view()
        apply(f, listOf(event(raw(9, preview = null), Any())), now = Double.NaN)
        assertSame(before, f.owner.view())
        assertFalse(f.owner.closed())
        val result = apply(f, listOf(event(raw(13, preview = null), Any())), now = Double.NaN)
        assertTrue(f.owner.closed())
        assertNull(result.view)
        assertEquals(13L, result.state.nextSeq)
    }

    @Test fun generationAndSessionRuntimeChangePermanentlyCloseOwner() {
        val f = active()
        val otherGeneration = raw(13, 3).also { flags(it).put("sourceGeneration", "22345678-1234-4123-8123-123456789abc") }
        apply(f, listOf(event(otherGeneration, f.ws)))
        assertTrue(f.owner.closed())
        apply(f, listOf(event(raw(14, 4), f.ws)))
        assertNull(f.owner.view())
        val g = active()
        val changed = api.parseSessionEvent(envelope(13, "session.meta.updated", JSONObject().put("session",
            JSONObject().put("id", sessionId).put("connectorId", "connector").put("runtime", "codex").put("updatedSeq", 13))))
        apply(g, listOf(changed))
        assertTrue(g.owner.closed())
        assertEquals("codex", g.state.session!!.runtimeType)
    }

    @Test fun cachedReadsExpiryAndCloseNeverResampleOrRenewAnything() {
        val f = active()
        val view = f.owner.view()
        repeat(100) { assertSame(view, f.owner.view()); assertEquals(30000.0, f.owner.nextExpiry()) }
        assertSame(view, f.owner.sweep(29999.0))
        assertNull(f.owner.sweep(30000.0))
        assertNull(f.owner.nextExpiry())
        apply(f, listOf(event(raw(13, 2), f.ws, received = 30000.0)), now = 30000.0)
        assertNull(f.owner.view())
        f.owner.close()
        apply(f, listOf(event(raw(14, 3), f.ws, received = 30001.0)), now = 30001.0)
        assertNull(f.owner.view())
        assertFalse(view.toString().contains("PRIVATE"))
    }

    @Test fun badProcessingOrReceiptClockClosesEvenBeforeScopeBinding() {
        for (clock in listOf(Double.NaN, Double.POSITIVE_INFINITY, -1.0)) {
            val f = setup()
            apply(f, listOf(event(raw(11), f.ws)), now = clock)
            assertTrue(f.owner.closed())
            val g = setup()
            apply(g, listOf(event(raw(11), g.ws, received = clock)))
            assertTrue(g.owner.closed())
        }
        val f = active()
        f.owner.sweep(100.0)
        assertNull(f.owner.sweep(99.0))
        assertTrue(f.owner.closed())
    }

    @Test fun wholeBatchPureFailureDoesNotPartiallyRetireSubscribeOrCloseGate() {
        val f = active()
        val before = f.owner.view()
        val bad = event(raw(14, 4), f.ws).let { e ->
            val content = object : JSONObject() { override fun opt(name: String): Any? = error("fixed merge failure") }
            e.copy(payload = e.payload.copy(item = e.payload.item!!.copy(content = content)))
        }
        try {
            apply(f, listOf(event(raw(13, preview = null), f.ws), bad), now = 100.0)
            fail("Expected pure computation to fail")
        } catch (_: IllegalStateException) { }
        assertSame(before, f.owner.view())
        assertEquals(30000.0, f.owner.nextExpiry())
        assertFalse(f.owner.closed())
        val scopeChange = api.parseSessionEvent(envelope(13, "session.meta.updated", JSONObject().put("session",
            JSONObject().put("id", sessionId).put("connectorId", "connector").put("runtime", "codex").put("updatedSeq", 13))))
        try {
            apply(f, listOf(scopeChange, bad), now = Double.NaN)
            fail("Scope/clock must not mutate gate until pure batch succeeds")
        } catch (_: IllegalStateException) { }
        assertSame(before, f.owner.view())
        assertFalse(f.owner.closed())
        apply(f, listOf(event(raw(13, 3), f.ws)), now = 100.0)
        assertEquals(3L, f.owner.view()!!.overlays.single().keyVersion)
    }
}
