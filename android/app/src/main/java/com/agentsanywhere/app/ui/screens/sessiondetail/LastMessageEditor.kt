package com.agentsanywhere.app.ui.screens.sessiondetail

import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.agentsanywhere.app.R
import com.agentsanywhere.app.feature.sessiondetail.LastEditDraft

internal data class EditLastAction(val target: String, val stop: Boolean, val start: () -> Unit)

@Composable
internal fun LastMessageEditor(
    draft: LastEditDraft,
    ready: Boolean,
    stale: Boolean,
    waiting: Boolean,
    sending: Boolean,
    onChange: (LastEditDraft) -> Unit,
    onCancel: () -> Unit,
    onResend: () -> Unit,
) {
    val focus = remember { FocusRequester() }
    LaunchedEffect(draft.target) { focus.requestFocus() }
    Surface(
        modifier = Modifier.fillMaxWidth().padding(12.dp),
        shape = RoundedCornerShape(20.dp),
        tonalElevation = 3.dp,
        shadowElevation = 2.dp,
    ) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Text(stringResource(R.string.session_edit_hint), fontSize = 12.sp)
            if (draft.files.isNotEmpty()) {
                Row(Modifier.horizontalScroll(rememberScrollState())) {
                    draft.files.forEach { file ->
                        TextButton(
                            enabled = !sending,
                            onClick = { onChange(draft.copy(files = draft.files - file, retryId = null)) },
                        ) {
                            Text(
                                stringResource(R.string.session_edit_remove, file.name),
                                modifier = Modifier.widthIn(max = 180.dp),
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis,
                            )
                        }
                    }
                }
            }
            OutlinedTextField(
                modifier = Modifier.fillMaxWidth().focusRequester(focus),
                value = draft.text,
                label = { Text(stringResource(R.string.session_edit_last)) },
                readOnly = sending,
                onValueChange = { onChange(draft.copy(text = it, retryId = null)) },
                maxLines = 5,
            )
            if (!sending && (stale || !ready)) {
                val notice = when {
                    stale -> R.string.session_edit_stale
                    waiting -> R.string.session_edit_wait
                    else -> R.string.session_edit_blocked
                }
                Text(stringResource(notice), fontSize = 12.sp)
            }
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
                TextButton(enabled = !sending, onClick = onCancel) { Text(stringResource(android.R.string.cancel)) }
                Button(
                    enabled = ready && !sending && !stale && (draft.text.isNotBlank() || draft.files.isNotEmpty()),
                    onClick = onResend,
                ) { Text(stringResource(R.string.session_edit_resend)) }
            }
        }
    }
}
