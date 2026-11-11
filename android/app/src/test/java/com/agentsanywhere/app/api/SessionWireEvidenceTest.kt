package com.agentsanywhere.app.api

import com.agentsanywhere.app.feature.realtime.SessionFrameListener
import com.agentsanywhere.app.feature.realtime.SessionMonotonicClock
import com.agentsanywhere.app.feature.realtime.SessionWireFrame
import com.agentsanywhere.app.feature.sessiondetail.canonicalTimelineItem
import com.agentsanywhere.app.feature.sessiondetail.mergeRemoteTimelineItems
import kotlinx.coroutines.channels.Channel
import okhttp3.Request
import okhttp3.WebSocket
import okio.ByteString
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class SessionWireEvidenceTest {
    private fun rawItem(marker: Boolean = true): JSONObject = JSONObject().put("id", "part").put("type", "system")
        .put("content", JSONObject().put("kind", "reasoning").put("text", "canonical").put("opencodeProjection",
            JSONObject().put("partial", false).also { if (marker) it.put("livePreview", "PRIVATE") }))
        .put("source", JSONObject().put("runtime", "opencode")).put("orderSeq", 1).put("revision", 1).put("updatedSeq", 1)

    private fun rawEvent(): JSONObject = JSONObject().put("protocolVersion", "1.0").put("eventId", "e")
        .put("sequence", 1).put("cursor", "seq:1").put("type", "timeline.item_updated").put("sessionId", "session")
        .put("payload", JSONObject().put("item", rawItem()))

    @Test fun itemAndEnvelopeEvidenceRetainExactBorrowedRawWithoutReceipt() {
        val raw = rawEvent().put("receivedAt", 999).put("connection", "FORGED").put("origin", "live")
        val event = SessionsApi().parseSessionEvent(raw)
        assertSame(raw, event.wireEvidence!!.raw)
        assertNull(event.wireEvidence!!.receipt)
        val item = event.payload.item!!
        assertSame(raw.getJSONObject("payload").getJSONObject("item"), item.wireEvidence!!.raw)
        assertNotSame(raw, item.wireEvidence!!.raw) // No back-reference to whole envelope.
        assertSame(item.content, item.wireEvidence!!.raw.getJSONObject("content"))
        item.content.put("borrowed", true)
        assertTrue(item.wireEvidence!!.raw.getJSONObject("content").getBoolean("borrowed"))
    }

    @Test fun canonicalAlwaysDropsEvidenceEvenWithoutMarkerAndPreservesWireFacts() {
        for (marker in listOf(false, true)) {
            val raw = rawItem(marker)
            val before = raw.toString()
            val decoded = raw.toRemoteTimelineItem()
            val canonical = canonicalTimelineItem(decoded)
            assertNull(canonical.wireEvidence)
            assertNotSame(decoded, canonical)
            if (!marker) assertSame(decoded.content, canonical.content)
            assertSame(decoded.source, canonical.source)
            assertEquals(decoded.copy(content = canonical.content, wireEvidence = null), canonical)
            assertEquals(before, raw.toString())
            assertSame(raw, decoded.wireEvidence!!.raw)
            assertSame(canonical, canonicalTimelineItem(canonical))
            val rows = mergeRemoteTimelineItems(emptyList(), emptyList(), listOf(decoded), replace = true).messages
            assertFalse(rows.single().rawContent.contains("PRIVATE"))
            assertFalse(rows.single().rawContent.contains("wireEvidence"))
        }
    }

    @Test fun localReceiptOverwritesUnknownReceiptAndDtoCopiesDoNotProveFreshness() {
        val event = SessionsApi().parseSessionEvent(rawEvent())
        val old = SessionEventReceipt(SessionEventOrigin.Recovery, Any(), attempt = Any())
        val local = SessionEventReceipt(SessionEventOrigin.Live, Any(), receivedAt = 12.5)
        val observed = event.withReceipt(old).withReceipt(local)
        assertSame(local, observed.wireEvidence!!.receipt)
        assertSame(event.wireEvidence!!.raw, observed.wireEvidence!!.raw)
        val changedDto = observed.copy(sequence = 999)
        assertSame(observed.wireEvidence, changedDto.wireEvidence)
        assertEquals(1L, safeJsonSequence(changedDto.wireEvidence!!.raw.opt("sequence")))
        // The later owner must compare raw tuple/scope/winner, not trust copy.
        val withoutRaw = event.copy(wireEvidence = null)
        assertSame(withoutRaw, withoutRaw.withReceipt(local))
        assertNull(withoutRaw.withReceipt(local).wireEvidence)
    }

    @Test fun evidenceAndReceiptStringificationNeverIncludesBodiesOrTokens() {
        val evidence = SessionWireEvidence(JSONObject().put("body", "PRIVATE"),
            SessionEventReceipt(SessionEventOrigin.Live, "PRIVATE", 1.0, "PRIVATE"))
        assertEquals("SessionWireEvidence(<redacted>)", evidence.toString())
        assertEquals("SessionEventReceipt(<redacted>)", evidence.receipt.toString())
        assertEquals("SessionWireFrame(<redacted>)", SessionWireFrame("PRIVATE", evidence.receipt!!).toString())
    }

    private val socket = object : WebSocket {
        override fun request(): Request = error("No network")
        override fun queueSize() = 0L
        override fun send(text: String) = error("No network")
        override fun send(bytes: ByteString) = error("No network")
        override fun close(code: Int, reason: String?) = true
        override fun cancel() = Unit
    }

    @Test fun listenerSamplesExactlyOnceAtEntryAndDoesNotRenewQueuedFrames() {
        val incoming = Channel<SessionWireFrame>(Channel.UNLIMITED)
        val connection = Any()
        var now = 10.25
        var samples = 0
        val listener = SessionFrameListener(incoming, connection, { samples++; now })
        listener.onMessage(socket, "first")
        now = 20.5
        listener.onMessage(socket, "second")
        now = 100_000.0 // Flush/parsing delay cannot grant new receive time.
        val first = incoming.tryReceive().getOrThrow()
        val second = incoming.tryReceive().getOrThrow()
        assertEquals(2, samples)
        assertEquals(10.25, first.receipt.receivedAt!!, 0.0)
        assertEquals(20.5, second.receipt.receivedAt!!, 0.0)
        assertSame(connection, first.receipt.connection)
        assertSame(connection, second.receipt.connection)
        assertEquals(SessionEventOrigin.Live, first.receipt.origin)
        assertNull(first.receipt.attempt)
        assertEquals("first", first.text)
        incoming.close()
    }

    @Test fun invalidLocalClockIsNotRepairedAndConnectionsUseReferentialIdentity() {
        val incoming = Channel<SessionWireFrame>(Channel.UNLIMITED)
        for (now in listOf(Double.NaN, Double.POSITIVE_INFINITY, -1.0)) {
            val connection = Any()
            SessionFrameListener(incoming, connection, { now }).onMessage(socket, "frame")
            val receipt = incoming.tryReceive().getOrThrow().receipt
            assertEquals(now, receipt.receivedAt!!, 0.0)
            assertSame(connection, receipt.connection)
            assertNotSame(Any(), receipt.connection)
        }
        incoming.close()
    }

    @Test fun sharedDefaultClockHasOneNonnegativeMonotonicDomain() {
        val first = SessionMonotonicClock.now()
        val second = SessionMonotonicClock.now()
        assertTrue(first.isFinite() && first >= 0.0)
        assertTrue(second >= first)
    }
}
