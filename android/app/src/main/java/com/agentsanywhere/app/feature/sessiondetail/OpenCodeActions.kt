package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.isOpenCodePath

internal enum class OpenCodeInput { Message, Command, UnsupportedCommand }

internal fun openCodeInput(text: String, prepared: Boolean, hasAttachments: Boolean): OpenCodeInput = when {
    !text.trimStart().startsWith('/') || isOpenCodePath(text) -> OpenCodeInput.Message
    prepared || hasAttachments -> OpenCodeInput.UnsupportedCommand
    else -> OpenCodeInput.Command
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
    if (!notices.isLoaded || notices.errorMessage != null) return null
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
