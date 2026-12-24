package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.RemoteTimelineItem
import org.json.JSONArray
import org.json.JSONObject

data class CodexMessageInput(
    val sessionId: String,
    val questions: List<RuntimeInputRequestQuestion> = emptyList(),
    val answered: Set<String> = emptySet(),
)

internal data class CodexQuestionMenu(
    val itemId: String,
    val questions: List<RuntimeInputRequestQuestion>,
    val replacesText: Boolean,
)

internal data class CodexReply(
    val action: RuntimeMessageAction,
    val clientMessageId: String,
    val content: String,
)

private fun Any?.nonBlank(): String? = (this as? String)?.takeIf(String::isNotBlank)

internal fun RemoteTimelineItem.codexInput(): CodexMessageInput? {
    if (type != "message" || source.opt("runtime") != "codex" || status == "failed") return null
    if (role == "user") {
        val values = content.optJSONArray("codexReplyIds") ?: return null
        val answered = (0 until values.length()).mapNotNull { values.opt(it).nonBlank() }.toSet()
        return CodexMessageInput(sessionId, answered = answered)
    }
    if (role != "assistant") return null
    val raw = content.optJSONArray("codexQuestions") ?: return null
    if (raw.length() == 0) return null
    val seen = mutableSetOf<String>()
    val questions = (0 until raw.length()).map { index ->
        val q = raw.optJSONObject(index) ?: return null
        val id = q.opt("id").nonBlank() ?: return null
        if (!seen.add(id)) return null
        val title = q.opt("title").nonBlank() ?: return null
        val labels = q.optJSONArray("options") ?: return null
        val options = (0 until labels.length()).map { option ->
            val label = labels.opt(option).nonBlank() ?: return null
            RuntimeInputRequestOption(option.toString(), label, null)
        }
        RuntimeInputRequestQuestion(id, title, null, multiple = false, allowCustom = true, options = options)
    }
    return CodexMessageInput(sessionId, questions)
}

internal fun openCodexQuestions(messages: List<TimelineMessage>, sessionId: String): Map<String, CodexQuestionMenu> {
    val answered = mutableSetOf<String>()
    val candidates = mutableListOf<TimelineMessage>()
    for (message in messages) {
        val input = message.codexInput ?: continue
        if (input.sessionId != sessionId) continue
        answered.addAll(input.answered)
        if (input.questions.isNotEmpty()) candidates.add(message)
    }
    return buildMap {
        for (item in candidates) {
            val all = item.codexInput?.questions ?: continue
            val remaining = all.filter { answered.add(it.id) }
            if (remaining.isEmpty()) continue
            val plainText = all.joinToString("\n\n") { q ->
                (listOf(q.prompt) + q.options.map { "- " + it.label }).joinToString("\n")
            }
            put(item.id, CodexQuestionMenu(item.id, remaining, remaining.size == all.size && item.text == plainText))
        }
    }
}

internal fun CodexQuestionMenu.replyContent(drafts: Map<String, RuntimeInputRequestDraft>): String? {
    if (questions.isEmpty()) return null
    val replies = JSONArray()
    for (q in questions) {
        val draft = drafts[q.id] ?: return null
        val answer = if (draft.useCustom) {
            draft.customText.trim().takeIf(String::isNotEmpty) ?: return null
        } else {
            val optionId = draft.optionIds.singleOrNull() ?: return null
            q.options.find { it.id == optionId }?.label ?: return null
        }
        replies.put(JSONObject().put("questionItemId", q.id).put("question", q.prompt).put("answer", answer))
    }
    return "<send_user_message_question_reply>\n$replies\n</send_user_message_question_reply>"
}

// Keep unconfirmed sends independent of focus changes and partial answers on other devices.
internal data class CodexDraft(
    val fields: Map<RuntimeInputRequestQuestion, RuntimeInputRequestDraft> = emptyMap(),
    val attempt: CodexReply? = null,
    val accepted: Set<String> = emptySet(),
    val busy: Boolean = false,
) {
    fun forMenu(menu: CodexQuestionMenu) =
        menu.questions.associate { it.id to (fields[it] ?: RuntimeInputRequestDraft()) }

    fun edit(question: RuntimeInputRequestQuestion, field: RuntimeInputRequestDraft): CodexDraft {
        val single = CodexQuestionMenu("", listOf(question), false)
        val next = copy(fields = fields + (question to field))
        // Re-focusing the custom text field can re-emit an unchanged value.
        return if (attempt != null && single.replyContent(forMenu(single)) != single.replyContent(next.forMenu(single))) {
            next.copy(attempt = null)
        } else next
    }

    fun retryFor(content: String?) = attempt?.takeIf { it.content == content }

    fun submitted(menu: CodexQuestionMenu) = copy(
        fields = fields - menu.questions.toSet(),
        attempt = null,
        accepted = accepted + menu.questions.map { it.id },
        busy = false,
    )
}
