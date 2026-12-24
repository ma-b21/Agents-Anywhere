package com.agentsanywhere.app.ui.screens.devices

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import com.agentsanywhere.app.R
import com.agentsanywhere.app.api.CliUpdateStatus
import com.agentsanywhere.app.feature.devices.CliUpdateAction
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

@Composable
internal fun CliUpdatePrompt(
    connectorId: String,
    runtimeId: String,
    action: CliUpdateAction,
    runtimeName: String? = null,
) = key(connectorId, runtimeId) {
    val request by rememberUpdatedState(action)
    val scope = rememberCoroutineScope()
    var offer by remember { mutableStateOf<CliUpdateStatus?>(null) }
    var dismissed by remember { mutableStateOf<String?>(null) }
    var revision by remember { mutableStateOf(0) }
    var submitting by remember { mutableStateOf(false) }
    var uncertain by remember { mutableStateOf(false) }

    // Effects may restart after navigation. Only the button callback can POST.
    LaunchedEffect(revision) {
        val started = revision
        if (submitting) return@LaunchedEffect
        var first = true
        while (true) {
            val latest = request(connectorId, runtimeId, null).getOrNull()
            if (started != revision || submitting) return@LaunchedEffect
            if (latest != null) {
                offer = latest
                uncertain = false
            } else if (offer?.state == "installing") {
                uncertain = true
            }
            val interval = when {
                latest?.state == "off" -> return@LaunchedEffect
                uncertain -> 10_000L
                latest?.state == "installing" -> 3_000L
                first && latest?.state == "unavailable" -> 20_000L
                else -> 1_800_000L
            }
            first = false
            delay(interval)
        }
    }

    val shown = offer
    if (shown != null && shown.visible && dismissed != shown.version) {
        Surface(shape = MaterialTheme.shapes.medium, tonalElevation = 2.dp) {
            Row(
                Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 4.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Column(Modifier.weight(1f)) {
                    Text(
                        "${runtimeName ?: "Codex"} CLI ${shown.currentVersion} → ${shown.version}",
                        style = MaterialTheme.typography.labelMedium,
                    )
                    Text(
                        stringResource(when {
                            uncertain -> R.string.cli_update_unconfirmed
                            submitting || shown.state == "installing" -> R.string.cli_update_installing
                            shown.state == "ready" -> R.string.cli_update_ready
                            shown.state == "failed" -> R.string.cli_update_failed
                            else -> R.string.cli_update_available
                        }),
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
                if (shown.canInstall && !uncertain) {
                    TextButton(enabled = !submitting, onClick = {
                        if (!submitting && shown == offer) {
                            revision++
                            submitting = true
                            scope.launch {
                                try {
                                    request(connectorId, runtimeId, shown.version)
                                        .onSuccess { offer = it }
                                        .onFailure { uncertain = true }
                                } finally {
                                    submitting = false
                                    revision++
                                }
                            }
                        }
                    }) { Text(stringResource(R.string.cli_update_action)) }
                }
                if (runtimeName == null && !submitting && (uncertain || shown.state != "installing")) {
                    TextButton(onClick = { dismissed = shown.version }) {
                        Text(stringResource(R.string.cli_update_later))
                    }
                }
            }
        }
    }
}
