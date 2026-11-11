package com.agentsanywhere.app.feature.sessiondetail

import java.math.BigDecimal
import java.math.BigInteger
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class OpenCodeLivePreviewGateTest {
    private val scope = OpenCodePreviewScope("opencode-" + "a".repeat(64), "rti_fixture", "c6fbc64b-6391-49f5-aebe-d2e1bec4295a")
    private val ttl = OPENCODE_PREVIEW_TTL_MS
    private val safe = 9_007_199_254_740_991L

    private fun partId(part: Int = 1) = "opencode-item-" + part.toString(16).padStart(64, '0')
    private fun item(seq: Long, part: Int = 1, id: String = "A", version: Long = 1, text: Any? = "provisional", kind: String = "text", preview: Boolean = true): JSONObject {
        val flags = JSONObject().put("version", 1).put("sourceGeneration", scope.sourceGeneration).put("hidden", false).put("partial", false)
        if (preview) flags.put("livePreview", JSONObject().put("version", 1).put("provisional", true).put("previewId", id).put("keyVersion", version).put("text", text ?: JSONObject.NULL))
        return JSONObject().put("id", partId(part)).put("sessionId", scope.sessionId)
            .put("type", if (kind == "text") "message" else "system").put("role", "assistant").put("status", "running").put("updatedSeq", seq)
            .put("source", JSONObject().put("runtime", "opencode").put("runtimeId", scope.runtimeId).put("itemType", kind))
            .put("content", JSONObject().put("kind", if (kind == "text") "markdown" else "reasoning").put("text", "unchanged canonical").put("opencodeProjection", flags))
    }
    private fun flags(value: JSONObject) = value.getJSONObject("content").getJSONObject("opencodeProjection")
    private fun marker(value: JSONObject) = flags(value).getJSONObject("livePreview")
    private fun event(value: JSONObject) = JSONObject().put("type", "timeline.item_updated").put("sessionId", scope.sessionId)
        .put("sequence", value.opt("updatedSeq")).put("payload", JSONObject().put("item", value))
    private class Fixture(val ws: Any, val gate: OpenCodeLivePreviewGate)
    private fun setup(highwater: Long = 10): Fixture {
        val ws = Any()
        return Fixture(ws, OpenCodeLivePreviewGate(scope, ws).also { it.subscribe(ws, highwater, 0.0) })
    }
    private fun live(f: Fixture, value: JSONObject, before: Long = value.getLong("updatedSeq") - 1, received: Double = 0.0, now: Double = received) {
        val original = value.toString()
        f.gate.observeLive(f.ws, event(value), before, received, now)
        assertEquals(original, value.toString())
    }
    private fun assertEmpty(f: Fixture, now: Double = 0.0) = assertTrue(f.gate.snapshot(f.ws, now).isEmpty())
    private fun assertReleased(f: Fixture) = assertEquals(OpenCodePreviewStats(true, 0, 0, 0), f.gate.stats())

    @Test fun integratedColdStartSeedsEachPairButConsumesLiveHighwater() {
        val f = setup()
        f.gate.observeLive(f.ws, event(item(12)), 0, 0.0, 0.0, coldStart = true)
        assertEmpty(f)
        assertEquals(1, f.gate.stats().seen)
        f.gate.observeLive(f.ws, event(item(11, version = 2)), 0, 0.0, 0.0, coldStart = true)
        assertEmpty(f)
        f.gate.observeLive(f.ws, event(item(13, version = 2)), 12, 1.0, 1.0, coldStart = true)
        assertEquals(2L, f.gate.snapshot(f.ws, 1.0).single().keyVersion)
        f.gate.observeLive(f.ws, event(item(14, part = 2)), 0, 1.0, 1.0, coldStart = true)
        assertEquals(1, f.gate.stats().active)
        assertEquals(2, f.gate.stats().seen)
    }

    @Test fun integratedColdStartCannotReviveRetiredPairOrRenewDuplicate() {
        val f = setup()
        for (seq in 11L..12L) f.gate.observeLive(f.ws, event(item(seq, version = seq - 10)), seq - 1, 0.0, 0.0, coldStart = true)
        val expires = f.gate.nextExpiry(f.ws, 0.0)
        f.gate.observeLive(f.ws, event(item(13, version = 2)), 12, 10.0, 10.0, coldStart = true)
        assertEquals(expires, f.gate.nextExpiry(f.ws, 10.0))
        f.gate.observeLive(f.ws, event(item(14, preview = false)), 13, 10.0, 10.0, coldStart = true)
        f.gate.observeLive(f.ws, event(item(15, version = 3)), 14, 10.0, 10.0, coldStart = true)
        assertEmpty(f, 10.0)
    }

    @Test fun invalidScopesFailClosedWithoutCoercion() {
        val scopes = listOf(null, scope.copy(sessionId = "bad"), scope.copy(sourceGeneration = "bad"), scope.copy(runtimeId = ""),
            scope.copy(runtimeId = "a".repeat(129)), scope.copy(runtimeId = "a\nb"), scope.copy(runtimeId = "\u0000"),
            scope.copy(runtimeId = "\u007f"), scope.copy(runtimeId = "\ud800"), scope.copy(runtimeId = "\udfff"))
        for (bad in scopes) {
            val ws = Any()
            val f = Fixture(ws, OpenCodeLivePreviewGate(bad, ws))
            f.gate.subscribe(ws, 10, 0.0)
            live(f, item(11))
            assertReleased(f)
        }
        assertTrue(OpenCodeLivePreviewGate(scope, null).stats().closed)
        assertFalse(OpenCodeLivePreviewGate(scope.copy(runtimeId = "中文🙂"), Any()).stats().closed)
    }

    @Test fun identityValidationRequiresWholeStrings() {
        for (suffix in listOf("\n", "\r", "\r\n", "\u2028", "\u2029")) {
            assertTrue(OpenCodeLivePreviewGate(scope.copy(sessionId = scope.sessionId + suffix), Any()).stats().closed)
            assertTrue(OpenCodeLivePreviewGate(scope.copy(sourceGeneration = scope.sourceGeneration + suffix), Any()).stats().closed)
            val f = setup()
            live(f, item(11, id = "A$suffix"))
            live(f, item(12).put("id", partId() + suffix))
            assertEquals(0, f.gate.stats().seen)
            live(f, item(13))
            f.gate.retirePart(f.ws, partId() + suffix, 99, 0.0)
            assertEquals(1, f.gate.stats().active)
        }
    }

    @Test fun textAndReasoningAreSeparateFromCanonicalAndExpireExactly() {
        for (kind in listOf("text", "reasoning")) {
            val f = setup()
            val value = item(11, kind = kind)
            live(f, value, received = 100.0)
            assertEquals("unchanged canonical", value.getJSONObject("content").getString("text"))
            val overlay = f.gate.snapshot(f.ws, 100.0)
            assertEquals(listOf(OpenCodePreviewOverlay(partId(), "A", 1, "provisional", 30100.0)), overlay)
            assertEquals(30100.0, f.gate.nextExpiry(f.ws, 100.0))
            assertFalse(overlay.toString().contains("provisional"))
            assertNotSame(overlay, f.gate.snapshot(f.ws, 100.0))
            try { (overlay as MutableList).clear(); fail("mutable output") } catch (_: UnsupportedOperationException) { }
            assertEquals(1, f.gate.snapshot(f.ws, 30099.0).size)
            assertEmpty(f, 30100.0)
            assertNull(f.gate.nextExpiry(f.ws, 30100.0))
            assertEquals(OpenCodePreviewStats(false, 1, 0, 0), f.gate.stats())
        }
    }

    @Test fun onlyFirstSubscriptionCountsAndCloseCannotReset() {
        val ws = Any()
        val f = Fixture(ws, OpenCodeLivePreviewGate(scope, ws))
        live(f, item(11))
        assertEmpty(f)
        f.gate.subscribe(ws, 10, 0.0)
        f.gate.subscribe(ws, 999, 0.0)
        live(f, item(11))
        assertEquals(1, f.gate.stats().active)
        f.gate.close(ws)
        f.gate.subscribe(ws, 0, 0.0)
        live(f, item(12, version = 2))
        assertReleased(f)
        for (bad in listOf(-1L, safe + 1)) {
            val another = Fixture(ws, OpenCodeLivePreviewGate(scope, ws))
            another.gate.subscribe(ws, bad, 0.0)
            assertReleased(another)
        }
    }

    @Test fun eventKindsIdentitiesAndSequenceMustMatch() {
        val mutations: List<(JSONObject) -> Unit> = listOf(
            { it.put("sequence", 10) }, { it.put("sequence", 12) }, { it.put("sequence", true) },
            { it.put("type", "timeline.snapshot") }, { it.put("type", "session.meta.updated") }, { it.put("sessionId", "foreign") },
            { it.getJSONObject("payload").getJSONObject("item").put("sessionId", "foreign") },
            { it.getJSONObject("payload").getJSONObject("item").put("updatedSeq", true) },
            { it.getJSONObject("payload").getJSONObject("item").put("id", "bad") }, { it.put("payload", JSONArray()) },
        )
        for (mutate in mutations) {
            val f = setup()
            val entry = event(item(11))
            mutate(entry)
            f.gate.observeLive(f.ws, entry, 10, 0.0, 0.0)
            assertEmpty(f)
        }
        val f = setup()
        f.gate.observeLive(f.ws, event(item(11)).put("type", "timeline.item_created"), 10, 0.0, 0.0)
        assertEquals(1, f.gate.stats().active)
    }

    @Test fun strictPreEventAndGlobalHighwatersRejectLateFrames() {
        for (pre in listOf(11L, 12L, -1L, safe + 1)) {
            val f = setup()
            live(f, item(11), before = pre)
            assertEmpty(f)
        }
        val f = setup()
        live(f, item(15))
        live(f, item(14, part = 2))
        live(f, item(15, part = 2))
        assertEquals(1, f.gate.stats().active)
        live(f, item(16, part = 2))
        assertEquals(2, f.gate.stats().active)
    }

    @Test fun sameVersionsDoNotRenewButHigherVersionMayRestartAfterTtl() {
        val f = setup()
        live(f, item(11))
        live(f, item(12), received = 20000.0)
        assertEquals(ttl, f.gate.nextExpiry(f.ws, 20000.0))
        assertEmpty(f, ttl)
        live(f, item(13), received = ttl + 1)
        assertEmpty(f, ttl + 1)
        live(f, item(14, version = 2, text = "new"), received = ttl + 2)
        assertEquals(2 * ttl + 2, f.gate.nextExpiry(f.ws, ttl + 2))
        live(f, item(15), received = ttl + 3)
        assertEquals("new", f.gate.snapshot(f.ws, ttl + 3).single().text)
    }

    @Test fun bufferedEventsUseReceiptTimeNotProcessingTime() {
        val f = setup()
        f.gate.snapshot(f.ws, 20000.0)
        live(f, item(11), received = 100.0, now = 25000.0)
        assertEquals(30100.0, f.gate.nextExpiry(f.ws, 25000.0))
        assertFalse(f.gate.stats().closed)
        assertEmpty(f, 30100.0)
    }

    @Test fun expiredBufferedVersionIsStillConsumedAndRetiresPreviousGeneration() {
        val f = setup()
        live(f, item(11))
        live(f, item(12, id = "B"), received = 0.0, now = ttl)
        assertEmpty(f, ttl)
        live(f, item(13, id = "B"), received = ttl + 1)
        live(f, item(14, version = 99), received = ttl + 2)
        assertEmpty(f, ttl + 2)
        live(f, item(15, id = "B", version = 2), received = ttl + 3)
        assertEquals("B", f.gate.snapshot(f.ws, ttl + 3).single().previewId)
    }

    @Test fun retiredGenerationCannotDamageItsSuccessor() {
        val f = setup()
        live(f, item(11))
        live(f, item(12, id = "B"))
        live(f, item(13, version = 99))
        assertEquals("B", f.gate.snapshot(f.ws, 0.0).single().previewId)
        live(f, item(14, id = "B", version = 2))
        assertEquals(2L, f.gate.snapshot(f.ws, 0.0).single().keyVersion)
    }

    @Test fun coldAndRecoverySnapshotsNeverActivateAndPreventSameVersionReplay() {
        val f = setup()
        f.gate.observeSnapshot(f.ws, item(11), 10, 0.0)
        live(f, item(12))
        assertEmpty(f)
        live(f, item(13, version = 2))
        assertEquals(1, f.gate.stats().active)
        f.gate.observeSnapshot(f.ws, item(14, version = 3), 13, 0.0)
        assertEmpty(f)
        live(f, item(15, version = 3))
        assertEmpty(f)
        live(f, item(16, version = 4))
        assertEquals(4L, f.gate.snapshot(f.ws, 0.0).single().keyVersion)
    }

    @Test fun snapshotsBeforeSubscriptionConsumeVersionsAndSameSnapshotDoesNotRenew() {
        val ws = Any()
        val f = Fixture(ws, OpenCodeLivePreviewGate(scope, ws))
        f.gate.observeSnapshot(ws, item(11), 0, 0.0)
        f.gate.subscribe(ws, 10, 0.0)
        live(f, item(12))
        assertEmpty(f)
        live(f, item(13, version = 2))
        f.gate.observeSnapshot(ws, item(14, version = 2), 13, 20000.0)
        assertEquals(ttl, f.gate.nextExpiry(ws, 20000.0))
        f.gate.observeSnapshot(ws, item(15, id = "B"), 14, 20000.0)
        assertEmpty(f, 20000.0)
    }

    @Test fun noMarkerAndExplicitRetirementArePermanentForSeenId() {
        for (path in listOf("live", "snapshot", "retire")) {
            val f = setup()
            live(f, item(11))
            when (path) {
                "live" -> live(f, item(12, preview = false))
                "snapshot" -> f.gate.observeSnapshot(f.ws, item(12, preview = false), 11, 0.0)
                else -> f.gate.retirePart(f.ws, partId(), 11, 0.0)
            }
            live(f, item(13, version = 99))
            assertEmpty(f)
            live(f, item(14, id = "B"))
            assertEquals("B", f.gate.snapshot(f.ws, 0.0).single().previewId)
        }
    }

    @Test fun staleSnapshotsAndRetirementsCannotClearCurrentDisplay() {
        val f = setup()
        live(f, item(15))
        f.gate.observeSnapshot(f.ws, item(14, preview = false), 15, 0.0)
        f.gate.observeSnapshot(f.ws, item(14, preview = false), 0, 0.0)
        f.gate.retirePart(f.ws, partId(), 14, 0.0)
        assertEquals(1, f.gate.stats().active)
        for (bad in listOf(-1L, safe + 1)) f.gate.observeSnapshot(f.ws, item(16, preview = false), bad, 0.0)
        assertEquals(1, f.gate.stats().active)
    }

    @Test fun retirementHighwaterIsRetainedOnlyForAlreadySeenParts() {
        for (explicit in listOf(true, false)) {
            val f = setup()
            live(f, item(11))
            if (explicit) f.gate.retirePart(f.ws, partId(), 100, 0.0)
            else f.gate.observeSnapshot(f.ws, item(100, preview = false), 11, 0.0)
            f.gate.observeSnapshot(f.ws, item(99, id = "old"), 0, 0.0)
            assertEquals(1, f.gate.stats().seen)
            live(f, item(101, id = "new"))
            assertEquals("new", f.gate.snapshot(f.ws, 0.0).single().previewId)
        }
    }

    @Test fun nonTextShapesAndBadFlagsRetireInsteadOfDisplaying() {
        val changes = listOf("type" to "tool", "role" to "tool", "type" to "system", "role" to JSONObject.NULL)
        for ((field, value) in changes) {
            val f = setup()
            live(f, item(11).put(field, value))
            assertEmpty(f)
        }
        for ((field, value) in listOf("hidden" to true, "partial" to true, "hidden" to 0, "partial" to 0, "gap" to "oversized_item")) {
            val f = setup()
            live(f, item(11))
            val bad = item(12)
            flags(bad).put(field, value)
            f.gate.observeSnapshot(f.ws, bad, 11, 0.0)
            live(f, item(13, version = 99))
            assertEmpty(f)
        }
    }

    @Test fun ordinaryDoneStatusDoesNotProveNativeEnded() {
        val f = setup()
        live(f, item(11).put("status", "done"))
        assertEquals(1, f.gate.stats().active)
        f.gate.retirePart(f.ws, partId(), 11, 0.0)
        assertEmpty(f)
    }

    @Test fun connectionUsesReferentialNotValueEqualityAndForeignCallsTouchNothing() {
        data class EqualConnection(val id: Int)
        val ws = EqualConnection(1)
        val foreign = EqualConnection(1)
        assertEquals(ws, foreign)
        assertNotSame(ws, foreign)
        val f = Fixture(ws, OpenCodeLivePreviewGate(scope, ws))
        f.gate.subscribe(ws, 10, 0.0)
        live(f, item(11))
        f.gate.subscribe(foreign, -1, Double.NaN)
        f.gate.observeLive(foreign, event(item(999)), 0, Double.POSITIVE_INFINITY, Double.POSITIVE_INFINITY)
        f.gate.observeSnapshot(foreign, item(999, preview = false), 0, Double.NaN)
        f.gate.retirePart(foreign, partId(), 999, Double.NaN)
        f.gate.close(foreign)
        assertTrue(f.gate.snapshot(foreign, Double.NaN).isEmpty())
        assertNull(f.gate.nextExpiry(foreign, Double.NaN))
        assertEquals(OpenCodePreviewStats(false, 1, 1, 11), f.gate.stats())
        assertEquals(1, f.gate.snapshot(ws, 0.0).size)
    }

    @Test fun closedGateCannotAffectNewPhysicalConnection() {
        val f = setup()
        live(f, item(11))
        f.gate.close(f.ws)
        assertReleased(f)
        f.gate.subscribe(f.ws, 0, 0.0)
        live(f, item(12, version = 2))
        assertEmpty(f)
        val newer = setup(12)
        live(newer, item(13))
        f.gate.close(f.ws)
        assertEquals(1, newer.gate.stats().active)
    }

    @Test fun invalidClockRollbackOrFutureReceiptClosesAndReleases() {
        for (bad in listOf(-1.0, Double.NaN, Double.POSITIVE_INFINITY, safe.toDouble() - ttl + 1)) {
            val f = setup()
            live(f, item(11))
            f.gate.snapshot(f.ws, bad)
            assertReleased(f)
        }
        for (received in listOf(-1.0, Double.NaN, Double.POSITIVE_INFINITY, 101.0)) {
            val f = setup()
            live(f, item(11), received = received, now = 100.0)
            assertReleased(f)
        }
        val f = setup()
        live(f, item(11), received = 100.0)
        f.gate.snapshot(f.ws, 99.0)
        assertReleased(f)
    }

    @Test fun fractionalAndMaximumSafeClockAndSequenceRemainExact() {
        val f = setup(safe - 1)
        val now = safe.toDouble() - ttl
        live(f, item(safe, version = safe), received = now)
        assertEquals(safe.toDouble(), f.gate.nextExpiry(f.ws, now))
        assertEquals(safe, f.gate.snapshot(f.ws, now).single().keyVersion)
        val another = setup()
        live(another, item(11), received = 0.5)
        assertEquals(ttl + 0.5, another.gate.nextExpiry(another.ws, 0.5))
    }

    @Test fun strictUtf8AcceptsCompleteEmptyUnicodeAndExact64KiBBodies() {
        for (text in listOf("", "中文", "🙂汉字\n\t\u0000\"\\", "a".repeat(65536), "🙂".repeat(16384))) {
            val f = setup()
            live(f, item(11, text = text))
            assertEquals(text, f.gate.snapshot(f.ws, 0.0).single().text)
            assertEquals(text.toByteArray(Charsets.UTF_8).size, f.gate.stats().activeBytes)
        }
    }

    @Test fun invalidUtf16OrOversizedOrNonStringBodyRetiresWithoutTruncation() {
        for (text in listOf(null, true, 1, JSONArray(), JSONObject(), "\ud800", "\udfff", "a".repeat(65537), "🙂".repeat(16385))) {
            val f = setup()
            live(f, item(11))
            live(f, item(12, version = 2, text = text))
            assertEmpty(f)
            live(f, item(13, version = 3))
            assertEmpty(f)
        }
    }

    @Test fun markerSchemaAndNumericStringsNeverCoerce() {
        val badFields = listOf("version" to 2, "provisional" to false, "provisional" to 1, "previewId" to "bad id",
            "previewId" to "a".repeat(129), "previewId" to "中文", "keyVersion" to true, "keyVersion" to 0,
            "keyVersion" to 1.1, "keyVersion" to safe + 1, "keyVersion" to "1", "version" to "1", "extra" to "x",
            "keyVersion" to BigInteger("9007199254740992"), "keyVersion" to BigDecimal("1.1"))
        for ((key, value) in badFields) {
            val f = setup()
            val bad = item(11)
            marker(bad).put(key, value)
            live(f, bad)
            assertEmpty(f)
        }
    }

    @Test fun rawJsonNumbersPreserveSafeLongsWithoutIntTruncation() {
        for (numeric in listOf<Any>(11, 11L, 11.0, BigInteger("11"), BigDecimal("11.0"))) {
            val f = setup()
            val value = item(11).put("updatedSeq", numeric)
            marker(value).put("keyVersion", numeric)
            live(f, JSONObject(value.toString()))
            assertEquals(11L, f.gate.snapshot(f.ws, 0.0).single().keyVersion)
        }
        val aboveInt = Int.MAX_VALUE.toLong() + 100
        val f = setup(aboveInt - 1)
        live(f, JSONObject(item(aboveInt, version = aboveInt).toString()))
        assertEquals(aboveInt, f.gate.snapshot(f.ws, 0.0).single().keyVersion)
        for (numeric in listOf<Any>("11", true, -1, 11.5, safe + 1, JSONObject.NULL)) {
            val another = setup()
            val value = item(11).put("updatedSeq", numeric)
            another.gate.observeLive(another.ws, event(value), 10, 0.0, 0.0)
            assertEmpty(another)
        }
    }

    @Test(timeout = 2000) fun compactExtremeDecimalExponentsNeverExpandIntoLargeIntegers() {
        for (numeric in listOf(BigDecimal("1E+2147483647"), BigDecimal("1E-2147483647"), BigDecimal("-1E+2147483647"))) {
            val f = setup()
            val value = item(11)
            marker(value).put("keyVersion", numeric)
            live(f, value)
            assertEmpty(f)
        }
    }

    @Test fun scopeMismatchClosesOnlyAfterStalenessChecks() {
        for (section in listOf("runtime", "runtimeId", "sourceGeneration")) {
            val f = setup()
            live(f, item(12))
            val value = item(11)
            if (section == "sourceGeneration") flags(value).put(section, "foreign")
            else value.getJSONObject("source").put(section, "foreign")
            f.gate.observeSnapshot(f.ws, value, 12, 0.0)
            assertFalse(f.gate.stats().closed)
            value.put("updatedSeq", 13)
            f.gate.observeSnapshot(f.ws, value, 12, 0.0)
            assertReleased(f)
        }
    }

    @Test fun seenIncludesExpiredSnapshotAndRetiredIdsAnd65thCloses() {
        val f = setup(0)
        for (index in 1..64) {
            val value = item(index.toLong(), id = "gen_$index")
            if (index % 2 == 1) f.gate.observeSnapshot(f.ws, value, 0, 0.0) else live(f, value)
        }
        f.gate.snapshot(f.ws, ttl)
        assertEquals(64, f.gate.stats().seen)
        live(f, item(65, id = "overflow"), received = ttl)
        assertReleased(f)
        f.gate.subscribe(f.ws, 0, ttl)
        live(f, item(66, id = "gen_1", version = 99), received = ttl)
        assertEmpty(f, ttl)
    }

    @Test fun aggregateBudgetAndNetReplacementAreExactAndOverflowReleasesEverything() {
        val f = setup(0)
        for (part in 1..4) live(f, item(part.toLong(), part = part, text = "🙂".repeat(16384)))
        assertEquals(256 * 1024, f.gate.stats().activeBytes)
        live(f, item(5, version = 2, text = "a".repeat(65536)))
        assertEquals(256 * 1024, f.gate.stats().activeBytes)
        assertFalse(f.gate.stats().closed)
        live(f, item(6, part = 5, text = "x"))
        assertReleased(f)
    }

    @Test fun sweepPrecedesAdmissionAndEmptyBodiesCostZero() {
        val f = setup(0)
        for (part in 1..4) live(f, item(part.toLong(), part = part, text = "a".repeat(65536)))
        live(f, item(5, part = 5, text = "x"), received = ttl)
        live(f, item(6, part = 6, text = ""), received = ttl)
        assertEquals(OpenCodePreviewStats(false, 6, 2, 1), f.gate.stats())
    }

    @Test fun unseenUnmarkedPartsNeverCreateTombstoneRegistry() {
        val f = setup(0)
        for (part in 1..5000) {
            live(f, item(part.toLong(), part = part, preview = false))
            f.gate.retirePart(f.ws, partId(part), part.toLong(), 0.0)
        }
        assertEquals(OpenCodePreviewStats(false, 0, 0, 0), f.gate.stats())
    }

    @Test fun mutableJsonInputsAreNotRetainedOrMutated() {
        val f = setup()
        val value = item(11)
        live(f, value)
        marker(value).put("text", "changed").put("previewId", "changed")
        value.getJSONObject("source").put("runtimeId", "changed")
        assertEquals("provisional", f.gate.snapshot(f.ws, 0.0).single().text)
        assertEquals("A", f.gate.snapshot(f.ws, 0.0).single().previewId)
    }
}
