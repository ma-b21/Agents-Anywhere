package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.RemoteTimelineItem
import com.agentsanywhere.app.api.lastMessageEditBody
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class LastMessageEditTest {
    private val user = RemoteTimelineItem(
        id = "item", sessionId = "s", type = "message", status = "done", role = "user",
        text = "原文\n\n[Attached file: x.txt (text/plain, 4 bytes) at /private/path]",
        content = JSONObject().put("attachments", JSONArray().put(JSONObject().put("fileId", "file_a").put("name", "x.txt"))),
        source = JSONObject().put("runtime", "codex").put("itemType", "userMessage"),
        orderSeq = 1, revision = 1, updatedSeq = 1, createdAt = "", updatedAt = null,
    )
    private fun row(item: RemoteTimelineItem = user) =
        mergeRemoteTimelineItems(emptyList(), emptyList(), listOf(item), true).messages.single()

    @Test fun editingTargetsOnlyTheLatestOrdinaryInput() {
        val original = row()
        assertEquals("item", lastEditableMessage(listOf(original), "codex")?.sourceItemId)
        assertNull(lastEditableMessage(listOf(original), "claude"))
        listOf(
            original.copy(id = "pending", optimistic = true),
            row(user.copy(source = JSONObject().put("runtime", "codex").put("itemType", "steeringUserMessage"))),
            row(user.copy(content = JSONObject().put("codexReplyIds", JSONArray(listOf("q"))))),
            row(user.copy(content = JSONObject().put("attachments", JSONArray().put(JSONObject().put("name", "local"))))),
        ).forEach { assertNull(lastEditableMessage(listOf(original, it), "codex")) }
    }

    @Test fun openCodeRequiresConfirmedCompleteNonSteer() {
        val fields = JSONObject().put("partial", false).put("hidden", false).put("version", 1)
        val native = user.copy(
            text = "hello",
            source = JSONObject().put("runtime", "opencode").put("itemType", "message"),
            content = JSONObject().put("opencodeProjection", fields),
        )
        assertNull(lastEditableMessage(listOf(row(native)), "opencode"))
        native.source.put("clientMessageId", "msg_1")
        assertNotNull(lastEditableMessage(listOf(row(native)), "opencode"))
        native.content.put("steering", true)
        assertNull(lastEditableMessage(listOf(row(native)), "opencode"))
        native.content.remove("steering")
        fields.put("partial", true)
        assertNull(lastEditableMessage(listOf(row(native)), "opencode"))
    }

    @Test fun stopNeverContainsAReplacementAndRetryKeepsTheSubmissionId() {
        val draft = LastEditDraft(row())
        assertEquals("原文", draft.text)
        val stop = lastMessageEditBody(draft.target, null)
        assertEquals(2, stop.length())
        assertEquals("stop", stop.getString("action"))
        val corrected = draft.copy(text = "改后", retryId = "id1")
        val send = lastMessageEditBody(corrected.target, corrected.replacement("codex", "id2"))
        assertEquals("item", send.getString("targetItemId"))
        assertEquals("resend", send.getString("action"))
        assertEquals("改后", send.getString("content"))
        assertEquals("id1", send.getString("clientMessageId"))
        assertEquals("file_a", send.getJSONArray("attachments").getJSONObject(0).getString("fileId"))
        assertTrue(corrected.copy(files = emptyList()).replacement("codex", "id3").fileIds.isEmpty())
        assertEquals(1, draft.files.size)
    }

    @Test fun capabilityIsScopedAndRunningRequiresInterrupt() {
        val send = EffectiveCapability(
            SESSION_SEND_MESSAGE_CAPABILITY, "1", "session", "codex", "s",
            supported = true, available = true, allowed = true, unavailableReason = null,
            parameters = emptyMap(), runtimeId = "r",
        )
        fun availability(status: SessionRuntimeStatus, vararg caps: EffectiveCapability) =
            EffectiveCapabilities(capabilities = caps.toList(), isLoaded = true).editAvailability("r", "codex", status)
        val edit = send.copy(editLastMessage = true)
        val stop = send.copy(capabilityId = SESSION_INTERRUPT_CAPABILITY)
        assertNull(availability(SessionRuntimeStatus.Idle, send))
        assertNull(availability(SessionRuntimeStatus.Idle, edit.copy(runtimeId = "another")))
        assertNull(availability(SessionRuntimeStatus.Running, edit))
        assertNull(availability(SessionRuntimeStatus.Stopping, edit, stop))
        assertEquals(EditAvailability.StopFirst, availability(SessionRuntimeStatus.Running, edit.copy(available = false), stop))
        assertEquals(EditAvailability.Ready, availability(SessionRuntimeStatus.Idle, edit))
        assertEquals(EditAvailability.Ready, availability(SessionRuntimeStatus.Error, edit))
    }
}
