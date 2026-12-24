package com.agentsanywhere.app.feature.sessiondetail

data class SessionTimelineState(
    val messages: List<TimelineMessage> = emptyList(),
    val orderingItems: List<TimelineOrderingItem> = emptyList(),
    val nextSeq: Long = 0,
    val hasMore: Boolean = false,
    val eventCursor: String = "seq:0",
    val isLoading: Boolean = false,
    val loadingOlder: Boolean = false,
    val errorMessage: String? = null,
    val historyErrorMessage: String? = null,
)

/**
 * Server-owned ordering data kept separately from visible Android rows.
 * Every source item is ordered by the same v2 Timeline contract as Web.
 */
data class TimelineOrderingItem(
    val id: String,
    val orderSeq: Long,
    val revision: Long,
    val updatedSeq: Long,
    val openCode: Boolean = false,
    val hidden: Boolean = false,
    // Preserve even before OpenCode identity is learned. Only OpenCode applies
    // this fence, but a stale identity observation cannot recover lost facts.
    val emptyProjection: Boolean = false,
)

data class TimelineMessage(
    val id: String,
    val sourceItemId: String = id,
    val author: MessageAuthor,
    val text: String,
    val attachments: List<TimelineAttachment> = emptyList(),
    val status: String = "done",
    val type: String = "message",
    val kind: TimelineMessageKind = TimelineMessageKind.Text,
    val title: String = "",
    val subtitle: String = "",
    val badge: String = "",
    val detail: String = "",
    val body: String = "",
    val contentKind: String = "",
    val reasoningSegments: List<String> = emptyList(),
    val command: String = "",
    val output: String = "",
    val input: String = "",
    val toolError: String = "",
    val fileChanges: List<TimelineFileChange> = emptyList(),
    val agentCall: TimelineAgentCall? = null,
    val rawContent: String = "",
    val orderSeq: Long = 0,
    val revision: Long = 1,
    val updatedSeq: Long = 0,
    val clientMessageId: String? = null,
    val contentHash: String = "",
    val sourceRuntime: String? = null,
    val sourceItemType: String? = null,
    val sourceReplacedBy: String? = null,
    val optimistic: Boolean = false,
    val retryAction: RuntimeMessageAction? = null,
    val errorMessage: String? = null,
    val codexInput: CodexMessageInput? = null,
    val ordinaryInput: Boolean = false,
)

data class TimelineFileChange(
    val action: String,
    val path: String,
    val diff: String,
)

data class TimelineAgentCall(
    val action: TimelineAgentCallAction,
    val description: String = "",
    val parentItemId: String? = null,
)

enum class TimelineAgentCallAction {
    Invoke,
    Spawn,
    SendInput,
    Resume,
    Wait,
    Close,
    Unknown,
}

data class TimelineAttachment(
    val fileId: String,
    val name: String,
    val mediaType: String,
    val size: Long,
    val sha256: String? = null,
    val localPreviewUri: String? = null,
) {
    val isImage: Boolean
        get() = mediaType.startsWith("image/")
}

data class AttachmentImageRequest(
    val url: String,
    val authorizationToken: String,
    val cacheKey: String,
)

data class DownloadedAttachment(
    val fileId: String,
    val name: String,
    val mediaType: String,
    val size: Long,
    val sha256: String,
    val bytes: ByteArray,
)

enum class MessageAuthor {
    User,
    Agent,
    Tool,
}

enum class TimelineMessageKind {
    Text,
    Reasoning,
    Command,
    FileChange,
    AgentCall,
    ToolCall,
    Artifact,
    Marker,
    Error,
    Diagnostic,
    System,
}
