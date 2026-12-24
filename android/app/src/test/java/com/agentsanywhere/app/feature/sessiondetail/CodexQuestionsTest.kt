package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.RemoteTimelineItem
import com.agentsanywhere.app.ui.screens.sessiondetail.CodexDraftStore
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class CodexQuestionsTest {
    private val ids = listOf(0, 1).map { """["request_user_input_async","call_题/1",$it]""" }
    private val questions = JSONArray()
        .put(JSONObject().put("id", ids[0]).put("title", "环境？").put("options", JSONArray(listOf("预发", "线上"))))
        .put(JSONObject().put("id", ids[1]).put("title", "时间？").put("options", JSONArray()))
    private val ask = RemoteTimelineItem(
        id = "item", sessionId = "s", type = "message", status = "done", role = "assistant",
        text = "环境？\n- 预发\n- 线上\n\n时间？",
        content = JSONObject().put("codexQuestions", questions),
        source = JSONObject().put("runtime", "codex"), orderSeq = 1, revision = 1, updatedSeq = 1,
        createdAt = "", updatedAt = null,
    )
    private val done = ask.copy(
        id = "reply", orderSeq = 2, updatedSeq = 2, role = "user",
        text = "预发", content = JSONObject().put("codexReplyIds", JSONArray(ids)),
    )

    private fun menus(vararg input: RemoteTimelineItem): Map<String, CodexQuestionMenu> {
        val projection = mergeRemoteTimelineItems(emptyList(), emptyList(), input.toList(), true)
        return openCodexQuestions(projection.messages, "s")
    }

    @Test fun projectionCanReplyWithOptionsAndFreeText() {
        val menu = menus(ask).getValue("item")
        assertTrue(menu.replacesText)
        assertEquals(ids, menu.questions.map { it.id })
        val answer = RuntimeInputRequestDraft(optionIds = listOf("1"))
        assertNull(menu.replyContent(mapOf(ids[0] to answer)))
        val custom = RuntimeInputRequestDraft(useCustom = true, customText = "  明天\n\"上午\" ")
        val wire = menu.replyContent(mapOf(ids[0] to answer, ids[1] to custom))!!
        assertTrue(wire.startsWith("<send_user_message_question_reply>\n"))
        assertTrue(wire.endsWith("\n</send_user_message_question_reply>"))
        val sent = JSONArray(wire.substringAfter('\n').substringBeforeLast('\n'))
        assertEquals(ids[0], sent.getJSONObject(0).getString("questionItemId"))
        assertEquals("环境？", sent.getJSONObject(0).getString("question"))
        assertEquals("线上", sent.getJSONObject(0).getString("answer"))
        assertEquals("明天\n\"上午\"", sent.getJSONObject(1).getString("answer"))
        assertNull(menu.replyContent(mapOf(ids[0] to answer.copy(optionIds = listOf("9")), ids[1] to custom)))
    }

    @Test fun quotedAttachmentNamesAreNotTruncated() {
        val answered = done.copy(text = "> 文件？\n\n[Attached file: docs.txt (text/plain, 512 bytes) at /private/path]\n\n> 时间？\n\n明天")
        val result = mergeRemoteTimelineItems(emptyList(), emptyList(), listOf(answered), true)
        assertEquals(answered.text, result.messages.single().text)
    }

    @Test fun answersAreScopedToCodexSessionAndRole() {
        assertTrue(menus(ask, done).isEmpty())
        assertTrue(menus(ask.copy(source = JSONObject().put("runtime", "opencode"))).isEmpty())
        assertTrue(menus(ask.copy(content = JSONObject())).isEmpty())
        assertTrue(menus(ask.copy(content = JSONObject().put("codexQuestions", JSONArray().put(questions.get(0)).put(questions.get(0))))).isEmpty())
        assertTrue(menus(ask.copy(role = "user")).isEmpty())
        assertTrue(menus(ask.copy(sessionId = "other")).isEmpty())
        for (wrong in listOf(done.copy(sessionId = "other"), done.copy(role = "assistant"), done.copy(status = "failed"))) {
            assertEquals(1, menus(ask, wrong).size)
        }
    }

    @Test fun partialRemoteReplyAndFocusDoNotDiscardFieldsOrReplayOldSteer() {
        val store = CodexDraftStore()
        val state = store.draft("s", "item")
        val menu = menus(ask).getValue("item")
        val fields = mapOf(
            menu.questions[0] to RuntimeInputRequestDraft(optionIds = listOf("0")),
            menu.questions[1] to RuntimeInputRequestDraft(useCustom = true, customText = "  明天"),
        )
        state.value = CodexDraft(fields)
        val wire = menu.replyContent(state.value.forMenu(menu))!!
        val attempt = CodexReply(RuntimeMessageAction.Steer, "opt_1", wire)
        state.value = state.value.copy(attempt = attempt)
        val again = store.draft("s", "item").value
        assertEquals(attempt, again.retryFor(menu.replyContent(again.forMenu(menu))))
        assertNull(store.draft("another", "item").value.attempt)
        val second = menu.questions[1]
        val unchanged = again.edit(second, fields.getValue(second).copy(customText = "明天  "))
        assertEquals(attempt, unchanged.retryFor(wire))
        val changed = unchanged.edit(second, fields.getValue(second).copy(customText = "改日"))
        assertNull(changed.edit(second, fields.getValue(second)).retryFor(wire))
        val remaining = menus(ask, done.copy(
            content = JSONObject().put("codexReplyIds", JSONArray(listOf(ids[0]))),
        )).getValue("item")
        assertFalse(remaining.replacesText)
        val newWire = remaining.replyContent(again.forMenu(remaining))!!
        assertTrue(newWire.contains("明天"))
        assertFalse(newWire.contains("环境"))
        assertNull(again.retryFor(newWire))
        assertEquals(setOf(ids[1]), again.submitted(remaining).accepted)
    }
}
