package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.isOpenCodePath

internal const val OPENCODE_MAX_FILE_BYTES = 1024 * 1024
private val openCodeMimeTypes = setOf("text/plain", "image/png", "image/jpeg")

internal fun openCodeMediaType(type: String) = type.substringBefore(';').trim().lowercase()

internal fun openCodeFilesAllowed(files: List<Pair<String, Long>>): Boolean {
    var remaining = OPENCODE_MAX_FILE_BYTES.toLong()
    for ((type, size) in files) {
        // A document provider can omit the size. Check the stream too.
        if (openCodeMediaType(type) !in openCodeMimeTypes ||
            size !in 0L..remaining
        ) return false
        remaining -= size
    }
    return true
}

internal enum class OpenCodeInput { Message, Command, UnsupportedCommand }

internal fun openCodeInput(text: String, prepared: Boolean, hasAttachments: Boolean): OpenCodeInput = when {
    !text.trimStart().startsWith('/') || isOpenCodePath(text) -> OpenCodeInput.Message
    prepared || hasAttachments || text.trim().any { it.isISOControl() || it == '\u2028' || it == '\u2029' } -> OpenCodeInput.UnsupportedCommand
    else -> OpenCodeInput.Command
}

internal fun RuntimeCommands.openCodeCommand(text: String, sessionId: String?): RuntimeCommand? {
    if (sessionId == null || requestKey?.sessionId != sessionId || !isLoaded || isLoading ||
        stale || errorMessage != null || openCodeInput(text, false, false) != OpenCodeInput.Command
    ) return null
    val raw = text.trim()
    if (raw.length > 4096) return null
    val name = raw.removePrefix("/").substringBefore(' ')
    val command = commands.singleOrNull { it.id == name && it.enabled } ?: return null
    val args = raw.substringAfter(' ', "").trim()
    if (args.isNotEmpty() && (!command.acceptsArgs || args.split(Regex("\\s+")).size > 32)) return null
    return command
}

// A live GET can fail in one domain while keeping the old successful rows in memory.
// Never let a cached idle snapshot authorize the next turn or a different session.
internal fun SessionDetailState.openCodeActions(
    sessionId: String,
    runtimeId: String,
    expectedStatus: SessionRuntimeStatus,
): EffectiveCapabilities? {
    if (!runtime.isLoaded || runtime.errorMessage != null || runtime.sessionId != sessionId ||
        runtime.runtimeId != runtimeId || runtime.runtimeType != "opencode" || runtime.status != expectedStatus
    ) return null
    if (!capabilities.isLoaded || capabilities.errorMessage != null || capabilities.capabilities.any {
            it.scope != "session" || it.runtime != "opencode" || it.runtimeId != runtimeId || it.sessionId != sessionId
        }) return null
    // A large import has no sealed notice snapshot yet. The live state still
    // checks native permissions and forms. Never infer an empty notice list
    // from a timeout, an uncalibrated state, or a pending interaction.
    if (!notices.isLoaded || notices.errorMessage != null) {
        if (notices.errorCode != "notice_snapshot_not_ready" ||
            expectedStatus == SessionRuntimeStatus.WaitingApproval ||
            runtime.metadata["stateCalibrated"] != true || runtime.metadata["activityCalibrated"] != true ||
            runtime.metadata["blockingPending"] != false || notices.notices.any { it.openInteraction }
        ) return null
    }
    fun can(id: String) = capabilities.isUsable(id, runtimeId, "opencode")
    val ready = when (expectedStatus) {
        SessionRuntimeStatus.Idle, SessionRuntimeStatus.Error -> can(SESSION_SEND_MESSAGE_CAPABILITY)
        SessionRuntimeStatus.Running -> can(SESSION_STEER_CAPABILITY) && can(SESSION_INTERRUPT_CAPABILITY)
        SessionRuntimeStatus.WaitingApproval -> can(SESSION_NOTICE_RESPONSE_CAPABILITY) &&
            notices.notices.any { it.sessionId == sessionId && it.openInteraction }
        else -> false
    }
    return capabilities.takeIf { ready }
}
