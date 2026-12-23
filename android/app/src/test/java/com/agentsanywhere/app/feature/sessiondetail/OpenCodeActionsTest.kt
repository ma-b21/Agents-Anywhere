package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.feature.sessions.NewSessionSelections
import com.agentsanywhere.app.ui.screens.sessiondetail.SessionComposerDraftStore
import org.junit.Assert.*
import org.junit.Test

class OpenCodeActionsTest {
    @Test fun attachmentLimitCountsAllFilesAndChecksMimeType() {
        assertEquals("text/plain", openCodeMediaType(" TEXT/PLAIN; charset=UTF-8"))
        val max = OPENCODE_MAX_FILE_BYTES.toLong()
        assertTrue(openCodeFilesAllowed(listOf("image/jpeg" to (max - 1), "text/plain; charset=UTF-8" to 1L)))
        assertFalse(openCodeFilesAllowed(listOf("image/png" to max, "image/png" to 1L)))
        assertFalse(openCodeFilesAllowed(listOf("image/gif" to 1L)))
        assertFalse(openCodeFilesAllowed(listOf("text/plain" to Long.MAX_VALUE)))
    }

    private val id = "session"
    private val runtimeId = "rti_instance"

    private fun facts(status: SessionRuntimeStatus, vararg allowed: String) = SessionDetailState(
        runtime = SessionRuntimeState(id, "opencode", status = status, runtimeId = runtimeId, isLoaded = true),
        capabilities = EffectiveCapabilities(isLoaded = true, capabilities = allowed.map {
            EffectiveCapability(it, "1", "session", "opencode", id, true, true, true, null, emptyMap(), runtimeId)
        }),
        notices = RuntimeNotices(isLoaded = true),
    )

    @Test fun nativeCommandsRequireCurrentExactEnabledNameAndValidArguments() {
        val pending = RuntimeCommands().begin(id)
        val compact = RuntimeCommand("compact", "Compact", null, emptyList(), null, "session", true, null, false, null, emptyMap())
        val project = compact.copy(id = "aa-summary", acceptsArgs = true)
        val ready = pending.apply(requireNotNull(pending.requestKey), listOf(compact, project, compact.copy(id = "goal", enabled = false)))
        assertEquals(compact, ready.openCodeCommand("/compact", id))
        assertEquals(project, ready.openCodeCommand("/aa-summary 文件 1", id))
        assertNull(ready.openCodeCommand("/compact", "other"))
        assertNull(ready.begin(id).openCodeCommand("/compact", id))
        assertNull(ready.copy(stale = true).openCodeCommand("/compact", id))
        for (bad in listOf("/co", "/goal", "/Compact", "/compact title", "/aa-summary a\nb", "/aa-summary " + "x ".repeat(33))) {
            assertNull(ready.openCodeCommand(bad, id))
        }
        assertEquals(OpenCodeInput.UnsupportedCommand, openCodeInput("/aa-summary a\nb", false, false))
    }

    @Test fun noUnconfirmedFirstCommandOrAttachmentFallsBackToPrompt() {
        assertEquals(OpenCodeInput.UnsupportedCommand, openCodeInput(" /unknown", true, false))
        assertEquals(OpenCodeInput.UnsupportedCommand, openCodeInput("/compact", false, true))
        assertEquals(OpenCodeInput.Command, openCodeInput("/unknown", false, false))
        assertEquals(OpenCodeInput.Message, openCodeInput("/home/me/report", true, true))
        assertEquals(OpenCodeInput.Message, openCodeInput("hello", false, false))
    }

    @Test fun reconnectOnlyReenablesActionsForCurrentSessionAndSuccessfulDomains() {
        val idle = SessionRuntimeStatus.Idle
        val data = facts(idle, SESSION_SEND_MESSAGE_CAPABILITY)
        assertNotNull(data.openCodeActions(id, runtimeId, idle))
        assertNull(data.openCodeActions(id, runtimeId, SessionRuntimeStatus.Running))
        assertNull(data.openCodeActions("other", runtimeId, idle))
        assertNull(data.openCodeActions(id, "other", idle))
        assertNull(data.copy(notices = data.notices.copy(errorMessage = "timeout")).openCodeActions(id, runtimeId, idle))
        val cached = data.capabilities
        assertNull(data.copy(capabilities = cached.copy(errorMessage = "timeout")).openCodeActions(id, runtimeId, idle))
        val old = cached.capabilities.single().copy(sessionId = "old")
        assertNull(data.copy(capabilities = cached.copy(capabilities = listOf(old))).openCodeActions(id, runtimeId, idle))
    }

    @Test fun runningNeedsSteerAndInterruptAndApprovalNeedsTheCard() {
        val running = SessionRuntimeStatus.Running
        val busy = facts(running, SESSION_STEER_CAPABILITY, SESSION_INTERRUPT_CAPABILITY)
        assertNotNull(busy.openCodeActions(id, runtimeId, running))
        assertNull(facts(running, SESSION_STEER_CAPABILITY).openCodeActions(id, runtimeId, running))
        val waiting = SessionRuntimeStatus.WaitingApproval
        val noCard = facts(waiting, SESSION_NOTICE_RESPONSE_CAPABILITY)
        assertNull(noCard.openCodeActions(id, runtimeId, waiting))
        val card = RuntimeNotice("n", "interaction", id, "Ask", null, "info", "open", "input_request",
            null, true, 1, 1, emptyMap(), emptyList(), emptyMap(), emptyMap(), null, null, null, null)
        val ready = noCard.copy(notices = RuntimeNotices(listOf(card), isLoaded = true))
        assertNotNull(ready.openCodeActions(id, runtimeId, waiting))
    }

    @Test fun firstMessageDraftPreservesSelectionAndIdUntilEdited() {
        val store = SessionComposerDraftStore()
        val selected = NewSessionSelections(model = "model", agent = "plan")
        store.save(id, "test", emptyList(), "msg", RuntimeMessageAction.Send, selected)
        val restored = store.restore(id, "cancelled")
        assertEquals(selected, restored.openCodeSelections)
        assertEquals("msg", restored.clientMessageId)
        store.save(id, "edited", emptyList(), openCodeSelections = selected)
        assertNull(store.restore(id, "cancelled").clientMessageId)
        assertNull(store.restore("other", "cancelled").openCodeSelections)
    }
}
