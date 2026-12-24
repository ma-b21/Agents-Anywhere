package com.agentsanywhere.app.ui.screens.sessiondetail

import androidx.compose.foundation.border
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.MutableState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import com.agentsanywhere.app.feature.sessiondetail.CodexDraft
import com.agentsanywhere.app.feature.sessiondetail.CodexQuestionMenu
import com.agentsanywhere.app.feature.sessiondetail.CodexReply
import com.agentsanywhere.app.feature.sessiondetail.RuntimeMessageAction
import com.agentsanywhere.app.feature.sessiondetail.replyContent
import com.agentsanywhere.app.R
import com.agentsanywhere.app.ui.designsystem.LocalAAColors
import java.util.UUID

// Account-scoped and memory only. Scrolling out of LazyColumn must not clear a failed steer.
internal class CodexDraftStore {
    private val entries = LinkedHashMap<Pair<String, String>, MutableState<CodexDraft>>(16, 0.75f, true)

    fun draft(sessionId: String, itemId: String): MutableState<CodexDraft> {
        val current = entries.getOrPut(sessionId to itemId) { mutableStateOf(CodexDraft()) }
        if (entries.size > 64) entries.remove(entries.keys.first())
        return current
    }
}

internal data class CodexReplyChannel(
    val store: CodexDraftStore,
    val action: RuntimeMessageAction?,
    val sending: Boolean,
    val submit: (CodexReply, (Boolean) -> Unit) -> Unit,
)

@Composable
internal fun CodexQuestionCard(
    sessionId: String,
    menu: CodexQuestionMenu?,
    channel: CodexReplyChannel?,
    original: @Composable () -> Unit,
) {
    if (menu == null || channel == null) {
        original()
        return
    }
    var draft by remember(channel.store, sessionId, menu.itemId) { channel.store.draft(sessionId, menu.itemId) }
    val active = menu.copy(questions = menu.questions.filter { it.id !in draft.accepted })
    if (!menu.replacesText || active.questions.size != menu.questions.size) original()
    if (active.questions.isEmpty()) return
    val fields = draft.forMenu(active)
    val content = active.replyContent(fields)
    val action = channel.action
    val retry = draft.retryFor(content)
    val stale = retry != null && action != null && retry.action != action
    val busy = draft.busy || channel.sending
    val colors = LocalAAColors.current
    Column(
        modifier = Modifier.fillMaxWidth().border(1.dp, colors.border, RoundedCornerShape(16.dp)).padding(14.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        RuntimeInputRequestFields(
            questions = active.questions,
            drafts = fields,
            disabled = busy,
            onDraftChange = { id, field ->
                val question = active.questions.first { it.id == id }
                draft = draft.edit(question, field)
            },
        )
        if (stale) Text(stringResource(R.string.codex_reply_changed_action), color = colors.muted)
        TextButton(
            enabled = !busy && !stale && action != null && content != null,
            modifier = Modifier.align(Alignment.End),
            onClick = {
                if (!draft.busy && action != null && content != null && !stale) {
                    val request = retry ?: CodexReply(action, "opt_${UUID.randomUUID()}", content)
                    draft = draft.copy(attempt = request, busy = true)
                    channel.submit(request) { ok ->
                        draft = if (ok) draft.submitted(active) else draft.copy(busy = false)
                    }
                }
            },
        ) {
            Text(stringResource(when {
                retry != null -> R.string.common_retry
                action == RuntimeMessageAction.Steer -> R.string.codex_reply_steer
                else -> R.string.session_input_request_submit
            }))
        }
    }
}
