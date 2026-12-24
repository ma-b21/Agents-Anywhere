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
import com.agentsanywhere.app.feature.devices.OpenCodeSetup
import com.agentsanywhere.app.feature.devices.openCodeInstanceName
import com.agentsanywhere.app.feature.devices.sourceChallenge

@Composable
internal fun OpenCodeDeviceSettings(
    runtime: DeviceRuntime?,
    otherNames: List<String>,
    enabled: Boolean,
    save: (OpenCodeSetup) -> Unit,
) {
    val adding = runtime?.configured != true
    var naming by remember(runtime?.id, runtime?.updatedAt) { mutableStateOf(false) }
    var name by remember(runtime?.id, runtime?.updatedAt) { mutableStateOf(runtime?.displayName ?: "OpenCode") }
    var editing by remember(runtime?.id, runtime?.updatedAt) { mutableStateOf(false) }
    val challenge = runtime?.sourceChallenge()
    Column {
        if (challenge != null && runtime != null) {
            Text(stringResource(R.string.opencode_source))
            challenge.choices.forEach { choice ->
                TextButton(
                    enabled = enabled,
                    onClick = {
                        save(OpenCodeSetup(runtime.config.orEmpty() + mapOf(
                            "sourceDecision" to choice, "sourceConfirmation" to challenge.confirmation,
                        )))
                    },
                ) {
                    Text(stringResource(if (choice == "continue") R.string.opencode_continue else R.string.opencode_new))
                }
            }
        }
        TextButton(onClick = {
            if (adding) {
                name = runtime?.displayName ?: "OpenCode"
                naming = true
            } else editing = true
        }, enabled = enabled) {
            Text(stringResource(if (adding) R.string.opencode_new_instance else R.string.opencode_add))
        }
    }
    val normalized = if (adding) openCodeInstanceName(name, otherNames) else null
    if (naming && !editing) {
        AlertDialog(
            onDismissRequest = { naming = false },
            title = { Text(stringResource(R.string.opencode_new_instance)) },
            text = {
                Column {
                    Text(stringResource(R.string.opencode_quick_add_help))
                    ConfigField(stringResource(R.string.opencode_instance_name), name) { name = it }
                    if (normalized == null) Text(stringResource(R.string.opencode_bad_name))
                }
            },
            confirmButton = {
                TextButton(enabled = enabled && normalized != null, onClick = {
                    naming = false
                    save(OpenCodeSetup(OpenCodeConnection(null).config(), normalized))
                }) { Text(stringResource(R.string.opencode_quick_add)) }
            },
            dismissButton = {
                Row {
                    TextButton(onClick = { naming = false }) { Text(stringResource(R.string.common_cancel)) }
                    TextButton(enabled = enabled && normalized != null, onClick = { editing = true }) {
                        Text(stringResource(R.string.opencode_configure))
                    }
                }
            },
        )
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
            TextButton(enabled = enabled && draft.valid() && (!adding || normalized != null), onClick = {
                naming = false
                editing = false
                save(OpenCodeSetup(draft.config(), normalized))
            }) {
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
