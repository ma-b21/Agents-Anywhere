package com.agentsanywhere.app.ui.screens.devices

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Checkbox
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import com.agentsanywhere.app.R
import com.agentsanywhere.app.feature.devices.DeviceRuntime
import com.agentsanywhere.app.feature.devices.OpenCodeConnection
import com.agentsanywhere.app.feature.devices.sourceChallenge

@Composable
internal fun OpenCodeDeviceSettings(
    runtime: DeviceRuntime?,
    enabled: Boolean,
    save: (Map<String, Any?>) -> Unit,
) {
    var editing by remember(runtime?.id, runtime?.updatedAt) { mutableStateOf(false) }
    val challenge = runtime?.sourceChallenge()
    Column {
        if (challenge != null && runtime != null) {
            Text(stringResource(R.string.opencode_source))
            challenge.choices.forEach { choice ->
                TextButton(
                    enabled = enabled,
                    onClick = {
                        save(runtime.config.orEmpty() + mapOf(
                            "sourceDecision" to choice, "sourceConfirmation" to challenge.confirmation,
                        ))
                    },
                ) {
                    Text(stringResource(if (choice == "continue") R.string.opencode_continue else R.string.opencode_new))
                }
            }
        }
        TextButton(onClick = { editing = true }, enabled = enabled) {
            Text(stringResource(R.string.opencode_add))
        }
    }
    if (!editing) return
    var draft by remember(runtime?.config) { mutableStateOf(OpenCodeConnection(runtime?.config)) }
    AlertDialog(
        onDismissRequest = { editing = false },
        title = { Text(stringResource(R.string.opencode_add)) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Checkbox(draft.endpointMode, { draft = draft.copy(endpointMode = it) })
                    Text(stringResource(R.string.opencode_mode))
                }
                if (draft.endpointMode) {
                    ConfigField(stringResource(R.string.opencode_endpoint), draft.endpoint) { draft = draft.copy(endpoint = it) }
                    ConfigField(stringResource(R.string.opencode_env), draft.passwordEnv) { draft = draft.copy(passwordEnv = it) }
                    ConfigField(stringResource(R.string.opencode_user), draft.username) { draft = draft.copy(username = it) }
                    ConfigField("Source ID", draft.sourceId) { draft = draft.copy(sourceId = it) }
                    if (!draft.valid()) Text(stringResource(R.string.opencode_invalid))
                } else {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Checkbox(draft.attachOnly, { draft = draft.copy(attachOnly = it) })
                        Text(stringResource(R.string.opencode_attach))
                    }
                    ConfigField(stringResource(R.string.opencode_path), draft.path) { draft = draft.copy(path = it) }
                    ConfigField("registrationFile", draft.registration) { draft = draft.copy(registration = it) }
                }
            }
        },
        confirmButton = {
            TextButton(enabled = enabled && draft.valid(), onClick = { editing = false; save(draft.config()) }) {
                Text(stringResource(R.string.opencode_start))
            }
        },
        dismissButton = {
            TextButton(onClick = { editing = false }) { Text(stringResource(R.string.common_cancel)) }
        },
    )
}

@Composable
private fun ConfigField(name: String, value: String, onChange: (String) -> Unit) {
    OutlinedTextField(value = value, onValueChange = onChange, label = { Text(name) },
        modifier = Modifier.fillMaxWidth(), singleLine = true)
}
