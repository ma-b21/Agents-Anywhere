package com.agentsanywhere.app.ui.screens.sessiondetail

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.agentsanywhere.app.R
import com.agentsanywhere.app.api.OpenCodeCatalogLoader
import com.agentsanywhere.app.api.OpenCodeCatalogQuery
import com.agentsanywhere.app.api.OpenCodeChoice
import com.agentsanywhere.app.api.OpenCodeScope
import com.agentsanywhere.app.api.openCodeModelLabel
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlin.coroutines.coroutineContext

@Composable
internal fun OpenCodeChoiceBar(
    agent: String?,
    model: String?,
    enabled: Boolean,
    onOpen: () -> Unit,
) {
    val label = listOfNotNull(agent, openCodeModelLabel(model)).joinToString(" · ")
    TextButton(onClick = onOpen, enabled = enabled) {
        Text(if (label.isBlank()) stringResource(R.string.opencode_choose) else label,
            maxLines = 1, overflow = TextOverflow.Ellipsis)
    }
}

@Composable
internal fun OpenCodeChoicesDialog(
    scope: OpenCodeScope,
    agent: String?,
    model: String?,
    enabled: Boolean,
    load: OpenCodeCatalogLoader,
    dismiss: () -> Unit,
    choose: (String, String) -> Unit,
) = key(scope) {
    var kind by remember { mutableStateOf("agent") }
    var search by remember { mutableStateOf("") }
    var revision by remember { mutableStateOf(0) }
    var result by remember(kind, search, revision, enabled) { mutableStateOf<Result<List<OpenCodeChoice>>?>(null) }
    LaunchedEffect(kind, search, revision, enabled) {
        if (!enabled) return@LaunchedEffect
        if (search.isNotEmpty()) delay(250)
        val value = load(OpenCodeCatalogQuery(scope, kind, search, refresh = revision > 0))
        coroutineContext.ensureActive()
        result = value
    }
    AlertDialog(
        onDismissRequest = dismiss,
        title = { Text(stringResource(R.string.opencode_choose)) },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Row {
                    listOf("agent", "model").forEach { id ->
                        TextButton(onClick = { kind = id; search = ""; revision = 0 }, enabled = kind != id) {
                            Text(if (id == "agent") "Agent" else stringResource(R.string.opencode_model))
                        }
                    }
                }
                if (enabled) {
                    OutlinedTextField(
                        value = search, onValueChange = { search = it.take(512); revision = 0 },
                        label = { Text(stringResource(R.string.opencode_search)) },
                        singleLine = true, modifier = Modifier.fillMaxWidth(),
                    )
                }
                val rows = result?.getOrNull()
                when {
                    !enabled -> Text(stringResource(R.string.opencode_idle_required))
                    result == null -> CircularProgressIndicator()
                    rows == null -> Text(stringResource(R.string.opencode_catalog_error))
                    rows.isEmpty() -> Text(stringResource(R.string.opencode_empty))
                    else -> LazyColumn(Modifier.heightIn(max = 330.dp)) {
                        items(rows, key = { it.selectionId }) { row ->
                            val selected = row.selectionId == (if (kind == "agent") agent else model)
                            TextButton(onClick = { choose(kind, row.selectionId); dismiss() },
                                modifier = Modifier.fillMaxWidth()) {
                                Text((if (selected) "✓ " else "") + row.displayName,
                                    modifier = Modifier.fillMaxWidth())
                            }
                        }
                    }
                }
            }
        },
        confirmButton = {
            TextButton(onClick = dismiss) { Text(stringResource(R.string.common_cancel)) }
        },
        dismissButton = {
            TextButton(onClick = { revision++ }, enabled = enabled) {
                Text(stringResource(R.string.opencode_refresh))
            }
        },
    )
}
