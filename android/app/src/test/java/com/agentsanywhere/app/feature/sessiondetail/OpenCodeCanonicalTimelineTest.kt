package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.RemoteTimelineItem
import java.math.BigDecimal
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class OpenCodeCanonicalTimelineTest {
    private val generation = "12345678-1234-4123-8123-123456789abc"
    private val secret = "UNCONFIRMED_PRIVATE_PREFIX"

    private fun flags(hidden: Any = false): JSONObject = JSONObject()
        .put("version", 1).put("sourceGeneration", generation).put("hidden", hidden).put("partial", false)
        .put("livePreview", JSONObject().put("text", secret))

    private fun item(
        seq: Long = 10, revision: Long = seq, text: String = "canonical", hidden: Any = false,
        runtime: String = "opencode", type: String = "message", kind: String = "markdown", id: String = "part",
    ) = RemoteTimelineItem(
        id = id, sessionId = "session", type = type, status = "failed", role = "assistant", text = text,
        content = JSONObject().put("kind", kind).put("text", text).put("opencodeProjection", flags(hidden)),
        source = JSONObject().put("runtime", runtime).put("runtimeId", "native").put("itemType", "text"),
        orderSeq = 1, revision = revision, updatedSeq = seq, createdAt = "created", updatedAt = "updated", contentHash = "server-wire-hash",
    )

    private fun project(vararg items: RemoteTimelineItem, previous: TimelineProjection? = null, replace: Boolean = false) =
        mergeRemoteTimelineItems(previous?.orderingItems.orEmpty(), previous?.messages.orEmpty(), items.toList(), replace)

    private fun older(current: TimelineProjection, page: TimelineProjection): TimelineProjection {
        val order = mergeTimelineOrderingItems(current.orderingItems, page.orderingItems, incomingOpenCodeWinsTies = false)
        return TimelineProjection(order, mergeTimelineMessages(current.messages, page.messages, order, incomingOpenCodeWinsTies = false))
    }

    @Test fun sanitizerCopiesOnlyChangedPathsAndKeepsWireFacts() {
        val raw = item()
        val before = raw.content.toString()
        val clean = canonicalTimelineItem(raw)
        assertNotSame(raw, clean)
        assertNotSame(raw.content, clean.content)
        assertSame(raw.source, clean.source)
        assertEquals(before, raw.content.toString())
        assertTrue(raw.content.getJSONObject("opencodeProjection").has("livePreview"))
        assertFalse(clean.content.getJSONObject("opencodeProjection").has("livePreview"))
        assertEquals(raw.copy(content = clean.content), clean)
        assertEquals("server-wire-hash", clean.contentHash)
        assertSame(clean, canonicalTimelineItem(clean))
    }

    @Test fun ordinaryAndAlreadyCanonicalInputsKeepTheirReferences() {
        for (runtime in listOf("codex", "claude", "dsh", "opencode")) {
            val raw = item(runtime = runtime)
            raw.content.remove("opencodeProjection")
            assertSame(raw, canonicalTimelineItem(raw))
            raw.content.put("opencodeProjection", JSONObject().put("partial", true))
            assertSame(raw, canonicalTimelineItem(raw))
        }
    }

    @Test fun malformedReservedNamespacesAreRemovedWithoutTouchingInput() {
        for (bad in listOf(JSONObject.NULL, false, true, 0, secret, JSONArray().put(secret))) {
            val raw = item()
            raw.content.put("opencodeProjection", bad)
            val before = raw.content.toString()
            val clean = canonicalTimelineItem(raw)
            assertFalse(clean.content.has("opencodeProjection"))
            assertEquals(before, raw.content.toString())
            assertEquals("canonical", clean.text)
        }
    }

    @Test fun anyMarkerValueIsRemovedButOtherFlagsRemain() {
        for (bad in listOf(JSONObject.NULL, false, 0, secret, JSONArray().put(secret), JSONObject().put("text", secret))) {
            val raw = item()
            raw.content.getJSONObject("opencodeProjection").put("livePreview", bad).put("extra", "kept")
            val clean = canonicalTimelineItem(raw)
            assertFalse(clean.content.getJSONObject("opencodeProjection").has("livePreview"))
            assertEquals("kept", clean.content.getJSONObject("opencodeProjection").getString("extra"))
        }
    }

    @Test fun everyActualProjectionBranchStripsRawContentBeforeStringification() {
        for ((type, kind) in listOf("message" to "markdown", "system" to "reasoning", "system" to "runtime",
            "system" to "compact", "tool" to "command", "tool" to "file_change", "tool" to "agent_call",
            "tool" to "mcp", "tool" to "unknown", "artifact" to "image", "marker" to "runtime", "unknown" to "opaque")) {
            val raw = item(type = type, kind = kind)
            val result = project(raw)
            assertTrue("branch $type/$kind must be exercised", result.messages.isNotEmpty())
            result.messages.forEach { row ->
                assertFalse("branch $type/$kind", row.rawContent.contains(secret))
                assertFalse(row.rawContent.contains("\"livePreview\""))
                assertEquals(raw.revision, row.revision)
                assertEquals(raw.updatedSeq, row.updatedSeq)
            }
            assertTrue(raw.content.toString().contains(secret))
        }
    }

    @Test fun failedToHiddenRemovesAnEntireSourceGroupAndRetainsVersion() {
        val visible = project(item())
        val multiple = visible.copy(messages = visible.messages + visible.messages.single().copy(id = "second-row"))
        val hidden = project(item(seq = 20, hidden = true), previous = multiple)
        assertTrue(hidden.messages.isEmpty())
        assertTrue(hidden.orderingItems.single().hidden)
        assertEquals(20L, hidden.orderingItems.single().updatedSeq)
        assertTrue(project(item(hidden = true), replace = true).messages.isEmpty())
    }

    @Test fun flagsRequireOpenCodeAndStrictRawTypes() {
        for (runtime in listOf("codex", "claude", "dsh")) assertTrue(project(item(runtime = runtime, hidden = true)).messages.isNotEmpty())
        for (hidden in listOf("true", 1, "false")) assertTrue(project(item(hidden = hidden)).messages.isNotEmpty())
        for (version in listOf("1", true, 1.1, BigDecimal("1.0000000000000001"))) {
            val raw = item(hidden = true)
            raw.content.getJSONObject("opencodeProjection").put("version", version)
            assertTrue(project(raw).messages.isNotEmpty())
        }
        for (key in listOf("sourceGeneration", "partial")) {
            val raw = item(hidden = true)
            raw.content.getJSONObject("opencodeProjection").put(key, "invalid")
            assertTrue(project(raw).messages.isNotEmpty())
        }
        val partial = item(hidden = true)
        partial.content.getJSONObject("opencodeProjection").put("partial", true)
        assertTrue(project(partial).messages.isNotEmpty())
    }

    @Test fun olderHiddenCannotRemoveNewVisibleEvenWithLargerRevision() {
        val current = project(item(seq = 30, revision = 1, text = "new"))
        val result = project(item(seq = 20, revision = 999, hidden = true), previous = current)
        assertEquals("new", result.messages.single().text)
        assertFalse(result.orderingItems.single().hidden)
    }

    @Test fun newerVisibleCanUnhideButOldVisibleCannotResurrect() {
        val hidden = project(item(seq = 20, hidden = true))
        assertTrue(project(item(seq = 10, revision = 999), previous = hidden).messages.isEmpty())
        val visible = project(item(seq = 30, revision = 1, text = "new"), previous = hidden)
        assertEquals("new", visible.messages.single().text)
    }

    @Test fun emptyVisibleAfterHiddenCannotBeFilledByOldRowsOnEitherMergeSide() {
        val old = project(item(seq = 10))
        val hidden = project(item(seq = 20, hidden = true), previous = old)
        val empty = project(item(seq = 30, text = ""), previous = hidden)
        assertTrue(empty.messages.isEmpty())
        assertFalse(empty.orderingItems.single().hidden)
        assertTrue(older(empty, old).messages.isEmpty())
        val order = mergeTimelineOrderingItems(old.orderingItems, empty.orderingItems)
        assertTrue(mergeTimelineMessages(old.messages, empty.messages, order).isEmpty())
        assertTrue(mergeTimelineMessages(empty.messages, old.messages, order).isEmpty())
    }

    @Test fun snapshotWithOlderItemCannotReplaceNewHiddenOrEmptyVisible() {
        val old = item(seq = 10)
        val hidden = project(item(seq = 20, hidden = true))
        assertTrue(project(old, previous = hidden, replace = true).messages.isEmpty())
        val empty = project(item(seq = 30, text = ""), previous = hidden)
        assertEquals(30L, project(old, previous = empty, replace = true).orderingItems.single().updatedSeq)
        assertTrue(project(old, previous = empty, replace = true).messages.isEmpty())
    }

    @Test fun snapshotOmissionPreservesKnownHiddenEmptyAndVisibleButCreatesNoUnknownTombstones() {
        for (raw in listOf(item(hidden = true), item(text = ""), item())) {
            val known = project(raw)
            val omitted = project(previous = known, replace = true)
            assertEquals(known.orderingItems, omitted.orderingItems)
            assertEquals(known.messages, omitted.messages)
            assertEquals(1, omitted.orderingItems.size)
        }
        assertTrue(project(replace = true).orderingItems.isEmpty())
    }

    @Test fun olderSameSequenceKeepsCurrentOrderingAndBodyIncludingIdenticalRevision() {
        val current = project(item(seq = 30, revision = 2, text = "current"))
        for (revision in listOf(2L, 999L)) {
            val old = project(item(seq = 30, revision = revision, text = "older"))
            val result = older(current, old)
            assertEquals(current.orderingItems, result.orderingItems)
            assertEquals("current", result.messages.single().text)
        }
        val hidden = project(item(seq = 30, revision = 2, hidden = true))
        assertTrue(older(hidden, current).messages.isEmpty())
    }

    @Test fun liveSameSequenceUsesLastIncomingVersionAndBody() {
        val current = project(item(seq = 30, revision = 2, text = "current"))
        assertEquals("incoming", project(item(seq = 30, revision = 2, text = "incoming"), previous = current).messages.single().text)
        assertTrue(project(item(seq = 30, revision = 2, hidden = true), previous = current).messages.isEmpty())
    }

    @Test fun duplicateIdsUseSequenceAndLastTieInsteadOfHigherStaleRevision() {
        val hidden = item(seq = 20, revision = 1, hidden = true)
        val old = item(seq = 10, revision = 999)
        assertTrue(project(hidden, old).messages.isEmpty())
        assertTrue(project(old, hidden).messages.isEmpty())
        assertEquals("last", project(item(text = "first"), item(text = "last")).messages.single().text)
    }

    @Test fun lostIdentityCannotDowngradeKnownOpenCodeVersionArbitration() {
        val hidden = project(item(seq = 20, hidden = true))
        assertTrue(project(item(seq = 10, revision = 999, runtime = "codex"), previous = hidden).messages.isEmpty())
        val mixed = project(item(seq = 20), item(seq = 30, runtime = "codex", text = "winner"), item(seq = 10, revision = 999, runtime = "codex"))
        assertTrue(mixed.orderingItems.single().openCode)
        assertEquals("winner", mixed.messages.single().text)
    }

    @Test fun exactSelectedVersionChecksBothRevisionAndSequenceBeforeGroupShortcuts() {
        val selected = TimelineOrderingItem("part", 1, 2, 30, openCode = true)
        for ((revision, seq) in listOf(1L to 30L, 2L to 29L, 3L to 30L, 2L to 31L)) {
            val row = TimelineMessage("row", sourceItemId = "part", author = MessageAuthor.Agent, text = "stale", revision = revision, updatedSeq = seq)
            assertTrue(mergeTimelineMessages(emptyList(), listOf(row), listOf(selected)).isEmpty())
            assertTrue(mergeTimelineMessages(listOf(row), emptyList(), listOf(selected)).isEmpty())
        }
    }

    @Test fun equalTupleEmptyWinnerIsExplicitForLiveSnapshotAndOlderMerges() {
        val visible = project(item(seq = 30, revision = 2, text = "visible"))
        val empty = item(seq = 30, revision = 2, text = "")
        val liveEmpty = project(empty, previous = visible)
        assertTrue(liveEmpty.orderingItems.single().emptyProjection)
        assertTrue(liveEmpty.messages.isEmpty())
        assertTrue(project(empty, previous = visible, replace = true).messages.isEmpty())
        assertTrue(older(liveEmpty, visible).messages.isEmpty())
        val order = mergeTimelineOrderingItems(visible.orderingItems, liveEmpty.orderingItems)
        assertTrue(mergeTimelineMessages(visible.messages, liveEmpty.messages, order).isEmpty())
        assertEquals("visible", project(item(seq = 30, revision = 2, text = "visible"), previous = liveEmpty).messages.single().text)
    }

    @Test fun losingOpenCodeObservationKeepsIdentityOnTheSelectedOrderingVersion() {
        val current = project(item(seq = 30, revision = 1, runtime = "codex", text = "current"))
        val oldOpenCode = project(item(seq = 10, revision = 999, text = "older"))
        val order = mergeTimelineOrderingItems(current.orderingItems, oldOpenCode.orderingItems)
        assertTrue(order.single().openCode)
        assertEquals(30L, order.single().updatedSeq)
        assertEquals("current", mergeTimelineMessages(current.messages, oldOpenCode.messages, order).single().text)
        val snapshot = project(item(seq = 10, revision = 999), previous = current, replace = true)
        assertTrue(snapshot.orderingItems.single().openCode)
        assertEquals("current", snapshot.messages.single().text)
    }

    @Test fun emptyProjectionSurvivesLearningOpenCodeIdentityFromALosingObservation() {
        val empty = project(item(seq = 30, revision = 1, runtime = "codex", text = ""))
        assertTrue(empty.orderingItems.single().emptyProjection)
        val upgraded = project(item(seq = 10), previous = empty)
        assertTrue(upgraded.orderingItems.single().openCode)
        assertTrue(upgraded.orderingItems.single().emptyProjection)
        assertTrue(older(upgraded, project(item(seq = 30, revision = 1, text = "older"))).messages.isEmpty())
        assertTrue(project(item(seq = 10), previous = empty, replace = true).orderingItems.single().emptyProjection)
    }

    @Test fun alreadyProjectedLegacyJsonIsSanitizedOnBothPublicMergeSidesAndSort() {
        val raw = item(type = "system", kind = "reasoning")
        val row = TimelineMessage("legacy", author = MessageAuthor.Agent, text = "canonical", rawContent = raw.content.toString(2))
        for (rows in listOf(mergeTimelineMessages(listOf(row), emptyList()), mergeTimelineMessages(emptyList(), listOf(row)), sortTimelineMessages(listOf(row)))) {
            assertFalse(rows.single().rawContent.contains(secret))
            assertTrue(row.rawContent.contains(secret))
        }
        val malformed = row.copy(rawContent = JSONObject().put("opencodeProjection", secret).toString())
        assertFalse(sortTimelineMessages(listOf(malformed)).single().rawContent.contains(secret))
    }

    @Test fun canonicalRawJsonAndUserTextAreNotRewrittenOrGloballyCensored() {
        val raw = item(type = "system", kind = "reasoning")
        raw.content.getJSONObject("opencodeProjection").remove("livePreview")
        raw.content.put("rawText", "x".repeat(200_000))
        val row = TimelineMessage("row", author = MessageAuthor.Agent, text = secret, rawContent = raw.content.toString(2))
        assertSame(row, canonicalTimelineMessage(row))
        assertSame(row, sortTimelineMessages(listOf(row)).single())
        val user = row.copy(rawContent = "user pasted livePreview and opencodeProjection: $secret")
        assertSame(user, canonicalTimelineMessage(user))
    }

    @Test fun rawDetectionIsScopedToDirectReservedPropertiesWithoutParsingCanonicalBodies() {
        val content = JSONObject().put("nested", JSONObject().put("livePreview", secret).put("opencodeProjection", secret))
            .put("text", "} [ \\\" livePreview " + "x".repeat(200_000))
            .put("array", JSONArray().put(JSONObject().put("livePreview", true)).put("braces } ["))
            .put("opencodeProjection", JSONObject().put("version", 1).put("nested", JSONObject().put("livePreview", secret)))
        for (indent in listOf(0, 2, 4)) {
            val raw = content.toString(indent)
            assertFalse(rawNeedsCanonicalSanitation(raw))
            val row = TimelineMessage("row", author = MessageAuthor.Agent, text = secret, rawContent = raw)
            assertSame(row, canonicalTimelineMessage(row))
        }
        content.getJSONObject("opencodeProjection").put("livePreview", JSONObject.NULL)
        assertTrue(rawNeedsCanonicalSanitation(content.toString(2)))
        content.put("opencodeProjection", JSONArray().put(secret))
        assertTrue(rawNeedsCanonicalSanitation(content.toString(2)))
        assertFalse(rawNeedsCanonicalSanitation("user pasted \"opencodeProjection\": \"livePreview\""))
    }

    @Test fun ordinaryRuntimesKeepRevisionOrSequencePolicyAndSnapshotReplacement() {
        for (runtime in listOf("codex", "claude", "dsh")) {
            val current = project(item(runtime = runtime, seq = 30, revision = 1, text = "current"))
            val staleRevisionWins = project(item(runtime = runtime, seq = 10, revision = 2, text = "existing policy"), previous = current)
            assertEquals("existing policy", staleRevisionWins.messages.single().text)
            assertTrue(project(previous = current, replace = true).messages.isEmpty())
            assertFalse(current.orderingItems.single().openCode)
        }
    }

    @Test fun attachmentPreviewsAndOptimisticReconciliationStillUseCanonicalMessages() {
        val raw = item(runtime = "codex")
        raw.source.put("clientMessageId", "client-id")
        raw.content.put("attachments", JSONArray().put(JSONObject().put("fileId", "file").put("name", "image").put("mediaType", "image/png")))
        val optimistic = TimelineMessage("client-id", author = MessageAuthor.User, text = "draft", optimistic = true,
            attachments = listOf(TimelineAttachment("file", "image", "image/png", 0, localPreviewUri = "local-preview")))
        val projected = project(raw)
        // Real acknowledgement matching is user-only; do not reinterpret an assistant as one.
        val userRaw = raw.copy(role = "user")
        val user = project(userRaw)
        val merged = mergeOptimisticTimelineMessages(user.messages, listOf(optimistic), emptyList(), user.orderingItems)
        assertTrue(merged.pending.isEmpty())
        assertEquals("local-preview", merged.messages.single().attachments.single().localPreviewUri)
        assertEquals("server-wire-hash", projected.messages.single().contentHash)
        assertFalse(merged.messages.single().rawContent.contains(secret))
    }
}
