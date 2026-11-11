package com.agentsanywhere.app.api

import java.math.BigDecimal
import java.math.BigInteger
import java.lang.reflect.InvocationTargetException
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class TimelineSequenceTest {
    private fun item(sequence: Any = 2_147_483_648L) = JSONObject()
        .put("id", "part").put("sessionId", "session").put("type", "message").put("role", "assistant")
        .put("content", JSONObject().put("text", "canonical").put("opencodeProjection", JSONObject().put("livePreview", "raw-only")))
        .put("source", JSONObject().put("runtime", "opencode"))
        .put("orderSeq", sequence).put("revision", sequence).put("updatedSeq", sequence)

    private fun event(sequence: Any = 2_147_483_648L) = JSONObject()
        .put("protocolVersion", "1.0").put("eventId", "e").put("type", "timeline.item_updated")
        .put("sessionId", "session").put("sequence", sequence).put("cursor", "seq:$sequence")
        .put("payload", JSONObject().put("item", item(sequence)))

    @Test fun exactSafeNumbersKeepAllBits() {
        for (value in listOf<Any>(0, 1, Int.MAX_VALUE, 2_147_483_648L, MAX_SAFE_SEQUENCE,
            1.0, BigInteger.valueOf(MAX_SAFE_SEQUENCE), BigDecimal("9007199254740991.000"), BigDecimal("1e3"))) {
            assertEquals((value as Number).toLong(), safeJsonSequence(value))
        }
    }

    @Test fun rejectsCoercionsFractionsAndUnsafeValues() {
        for (value in listOf(null, JSONObject.NULL, true, false, "1", "2147483648", -1, -1L,
            1.25, Double.NaN, Double.POSITIVE_INFINITY, MAX_SAFE_SEQUENCE + 1, Long.MAX_VALUE,
            BigInteger("9007199254740992"), BigDecimal("9007199254740990.9"), BigDecimal("0.001"))) {
            assertNull("must reject $value", safeJsonSequence(value))
        }
    }

    @Test(timeout = 2000) fun compactExtremeExponentsNeverExpandHugeIntegers() {
        assertNull(safeJsonSequence(BigDecimal("1e2147483647")))
        assertNull(safeJsonSequence(BigDecimal("1e-2147483647")))
        assertEquals(0L, safeJsonSequence(BigDecimal("0e2147483647")))
    }

    @Test fun missingDefaultsDoNotRepairPresentBadFields() {
        assertEquals(0L, JSONObject().requireJsonSequence("orderSeq", 0))
        assertEquals(1L, JSONObject().requireJsonSequence("revision", 1))
        for (bad in listOf<Any>(JSONObject.NULL, "1", 1.1, false, -1, MAX_SAFE_SEQUENCE + 1)) {
            assertThrows(IllegalArgumentException::class.java) { JSONObject().put("updatedSeq", bad).requireJsonSequence("updatedSeq", 0) }
        }
        assertThrows(IllegalArgumentException::class.java) { JSONObject().requireJsonSequence("sequence") }
    }

    @Test fun actualItemDecoderKeepsLongAndRawContentReferences() {
        for (sequence in listOf(2_147_483_648L, MAX_SAFE_SEQUENCE)) {
            val raw = item(sequence)
            val before = raw.toString()
            val decoded = raw.toRemoteTimelineItem()
            assertEquals(sequence, decoded.orderSeq)
            assertEquals(sequence, decoded.revision)
            assertEquals(sequence, decoded.updatedSeq)
            assertSame(raw.getJSONObject("content"), decoded.content)
            assertSame(raw.getJSONObject("source"), decoded.source)
            assertEquals(before, raw.toString())
            assertTrue(decoded.content.getJSONObject("opencodeProjection").has("livePreview"))
        }
    }

    @Test fun actualPageAndSnapshotDecodersKeepLongAndRejectWholeBadPage() {
        val raw = JSONObject().put("items", JSONArray().put(item())).put("nextSeq", MAX_SAFE_SEQUENCE)
        assertEquals(MAX_SAFE_SEQUENCE, raw.toRemoteSessionTimelinePage().nextSeq)
        assertEquals(MAX_SAFE_SEQUENCE, raw.toRemoteSessionTimelineSnapshot().nextSeq)
        raw.getJSONArray("items").put(item("12"))
        assertThrows(IllegalArgumentException::class.java) { raw.toRemoteSessionTimelinePage() }
        assertThrows(IllegalArgumentException::class.java) { raw.toRemoteSessionTimelineSnapshot() }
        raw.put("items", JSONArray()).put("nextSeq", "12")
        assertThrows(IllegalArgumentException::class.java) { raw.toRemoteSessionTimelinePage() }
        assertThrows(IllegalArgumentException::class.java) { raw.toRemoteSessionTimelineSnapshot() }
    }

    @Test fun actualItemDecoderDefaultsOnlyMissingFields() {
        val raw = item()
        for (key in listOf("orderSeq", "revision", "updatedSeq")) raw.remove(key)
        val decoded = raw.toRemoteTimelineItem()
        assertEquals(0L, decoded.orderSeq)
        assertEquals(1L, decoded.revision)
        assertEquals(0L, decoded.updatedSeq)
        for (key in listOf("orderSeq", "revision", "updatedSeq")) {
            raw.put(key, JSONObject.NULL)
            assertThrows(IllegalArgumentException::class.java) { raw.toRemoteTimelineItem() }
            raw.remove(key)
        }
    }

    @Test fun cursorSyntaxIsCanonicalAndBounded() {
        for (value in listOf("seq:0", "seq:2147483648", "seq:$MAX_SAFE_SEQUENCE")) assertNotNull(eventCursorSequence(value))
        for (value in listOf("0", "seq:", "seq:+1", "seq:-1", "seq:01", "seq: 1", "seq:1.0", "seq:١", "seq:9007199254740992")) {
            assertNull(value, eventCursorSequence(value))
            assertThrows(IllegalArgumentException::class.java) { requireEventCursor(value) }
        }
        assertThrows(IllegalArgumentException::class.java) { requireEventCursor(1) }
    }

    @Test fun actualSessionApiValidatesEnvelopeAndItemBeforeDtoConversion() {
        val api = SessionsApi()
        assertEquals(MAX_SAFE_SEQUENCE, api.parseSessionEvent(event(MAX_SAFE_SEQUENCE)).payload.item!!.updatedSeq)
        assertThrows(IllegalArgumentException::class.java) { api.parseSessionEvent(event("12")) }
        assertThrows(IllegalArgumentException::class.java) { api.parseSessionEvent(event().put("cursor", "seq:1")) }
        val raw = event()
        raw.getJSONObject("payload").getJSONObject("item").put("revision", 1.25)
        assertThrows(IllegalArgumentException::class.java) { api.parseSessionEvent(raw) }
        val subscribed = event().put("type", "session.subscribed")
        subscribed.getJSONObject("payload").put("eventCursor", "seq:1")
        assertThrows(IllegalArgumentException::class.java) { api.parseSessionEvent(subscribed) }
    }

    @Test fun actualRealtimeParserOnlyIgnoresKeepaliveAndRedactsFailures() {
        val api = RealtimeApi()
        assertNull(api.parseSessionMessage("""{"type":"keepalive"}"""))
        assertEquals(2_147_483_648L, api.parseSessionMessage(event().toString())!!.sequence)
        for (raw in listOf("{SECRET_RAW_BODY", event("SECRET_RAW_BODY").toString(), event().put("cursor", "seq:00").toString())) {
            val error = assertThrows(IllegalArgumentException::class.java) { api.parseSessionMessage(raw) }
            assertEquals("Invalid session realtime payload.", error.message)
            assertNull(error.cause)
        }
    }

    @Test fun actualRecoveryDecoderRejectsBadResponseAtomicallyAndAllowsLegalJumps() {
        val api = RealtimeApi()
        val response = JSONObject().put("events", JSONArray().put(event())).put("nextCursor", "seq:$MAX_SAFE_SEQUENCE")
        assertEquals(MAX_SAFE_SEQUENCE, eventCursorSequence(api.parseSessionRecovery(response, "seq:0").nextCursor))
        response.put("events", JSONArray())
        assertEquals("seq:$MAX_SAFE_SEQUENCE", api.parseSessionRecovery(response, "seq:1").nextCursor)
        response.put("nextCursor", "seq:0")
        assertThrows(IllegalArgumentException::class.java) { api.parseSessionRecovery(response, "seq:1") }
        response.put("events", JSONArray().put(event())).put("nextCursor", "seq:1")
        assertThrows(IllegalArgumentException::class.java) { api.parseSessionRecovery(response, "seq:0") }
        response.put("events", JSONArray().put(event()).put(event("3"))).put("nextCursor", "seq:$MAX_SAFE_SEQUENCE")
        assertThrows(IllegalArgumentException::class.java) { api.parseSessionRecovery(response, "seq:0") }
    }

    @Test fun actualSessionSnapshotDecoderValidatesCursorAndKeepsMissingDefaults() {
        val api = SessionsApi()
        val method = SessionsApi::class.java.getDeclaredMethod("toRemoteSessionSnapshot", JSONObject::class.java).apply { isAccessible = true }
        val response = JSONObject().put("session", JSONObject().put("id", "session").put("connectorId", "connector"))
            .put("timeline", JSONObject().put("items", JSONArray().put(item())).put("nextSeq", MAX_SAFE_SEQUENCE))
            .put("eventCursor", "seq:$MAX_SAFE_SEQUENCE")
        fun decode() = try { method.invoke(api, response) as RemoteSessionSnapshot } catch (error: InvocationTargetException) { throw error.targetException }
        assertEquals(MAX_SAFE_SEQUENCE, decode().timeline.nextSeq)
        response.put("eventCursor", "seq:1")
        assertThrows(IllegalArgumentException::class.java) { decode() }
        response.put("eventCursor", "seq:+1")
        assertThrows(IllegalArgumentException::class.java) { decode() }
        response.remove("eventCursor")
        assertEquals("seq:0", decode().eventCursor)
        response.getJSONObject("timeline").remove("nextSeq")
        assertEquals(0L, decode().timeline.nextSeq)
    }
}
