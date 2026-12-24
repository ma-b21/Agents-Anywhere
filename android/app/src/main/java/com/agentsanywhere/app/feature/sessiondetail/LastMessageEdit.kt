package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.LastMessageReplacement
import com.agentsanywhere.app.api.RemoteTimelineItem

internal fun RemoteTimelineItem.isOrdinaryUserInput(attachmentCount: Int): Boolean {
    if (content.has("attachments") && content.optJSONArray("attachments")?.length() != attachmentCount) return false
    if (content.optJSONObject("content")?.has("attachments") == true) return false
    return when (source.optString("runtime")) {
        "codex" -> source.optString("itemType") == "userMessage" && !content.has("codexReplyIds")
        "opencode" -> {
            val flags = content.optJSONObject("opencodeProjection")
            source.optString("itemType") == "message" && (source.opt("clientMessageId") as? String)?.isNotBlank() == true &&
                flags?.opt("partial") == false && flags.opt("hidden") == false && content.opt("steering") != true
        }
        else -> false
    }
}

internal fun lastEditableMessage(messages: List<TimelineMessage>, runtime: String?): TimelineMessage? =
    messages.lastOrNull { it.author == MessageAuthor.User }?.takeIf {
        runtime in setOf("codex", "opencode") && it.sourceRuntime == runtime &&
            it.type == "message" && it.kind == TimelineMessageKind.Text && it.ordinaryInput &&
            it.sourceItemId.isNotBlank() && !it.optimistic && it.attachments.all { file -> file.fileId.startsWith("file_") }
    }

internal enum class EditAvailability { StopFirst, Ready }

internal fun EffectiveCapabilities.editAvailability(
    runtimeId: String?,
    runtimeType: String?,
    status: SessionRuntimeStatus,
): EditAvailability? {
    if (!isLoaded || errorMessage != null || runtimeType !in setOf("codex", "opencode")) return null
    val send = find(SESSION_SEND_MESSAGE_CAPABILITY, runtimeId, runtimeType) ?: return null
    if (!send.editLastMessage || !send.supported || !send.allowed) return null
    return when {
        status == SessionRuntimeStatus.Running && isUsable(SESSION_INTERRUPT_CAPABILITY, runtimeId, runtimeType) ->
            EditAvailability.StopFirst
        (status == SessionRuntimeStatus.Idle || status == SessionRuntimeStatus.Error) && send.available ->
            EditAvailability.Ready
        else -> null
    }
}

internal data class LastEditDraft(
    val target: String,
    val text: String,
    val files: List<TimelineAttachment>,
    val retryId: String? = null,
) {
    constructor(message: TimelineMessage) : this(
        message.sourceItemId,
        message.text.takeUnless { message.attachments.isNotEmpty() && it in listOf("(No text content.)", "（无文字内容。）") }.orEmpty(),
        message.attachments,
    )

    fun replacement(runtime: String?, id: String) = LastMessageReplacement(
        text.trim().ifEmpty { if (runtime == "codex" && files.isNotEmpty()) "(No text content.)" else "" },
        retryId ?: id,
        files.map { it.fileId },
    )
}
