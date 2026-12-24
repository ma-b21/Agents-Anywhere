package com.agentsanywhere.app.ui.screens.sessiondetail

import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.agentsanywhere.app.R
import com.agentsanywhere.app.api.OpenCodeCatalogLoader
import com.agentsanywhere.app.api.OpenCodeCatalogQuery
import com.agentsanywhere.app.api.OpenCodeChoice
import com.agentsanywhere.app.api.OpenCodeModelKey
import com.agentsanywhere.app.api.OpenCodeScope
import com.agentsanywhere.app.feature.sessiondetail.openCodeModelGroups
import com.agentsanywhere.app.feature.sessiondetail.openCodeSelectionSummary
import com.agentsanywhere.app.ui.designsystem.AABottomSheet
import com.agentsanywhere.app.ui.designsystem.AABottomSheetDefaults
import com.agentsanywhere.app.ui.designsystem.AABottomSheetItem
import com.composables.icons.lucide.Lucide
import com.composables.icons.lucide.RefreshCw
import kotlinx.coroutines.delay
import kotlinx.coroutines.ensureActive
import kotlin.coroutines.coroutineContext

@Composable
internal fun OpenCodeSettingsSheet(
    scope: OpenCodeScope,
    agent: String?,
    model: String?,
    enabled: Boolean,
    load: OpenCodeCatalogLoader,
    dismiss: () -> Unit,
    choose: (String, String) -> Unit,
) = key(scope) {
    var agentPage by remember { mutableStateOf(false) }
    val kind = if (agentPage) "agent" else "model"
    var search by remember(kind) { mutableStateOf("") }
    var revision by remember(kind) { mutableStateOf(0) }
    var result by remember(kind, search, revision, enabled) { mutableStateOf<Result<List<OpenCodeChoice>>?>(null) }
    var variantKey by remember(kind, search, revision, enabled) { mutableStateOf<OpenCodeModelKey?>(null) }
    val focus = LocalFocusManager.current
    val palette = AABottomSheetDefaults.colors()
    val rows = result?.getOrNull()
    val groups = remember(rows, agentPage) {
        if (agentPage) emptyList() else openCodeModelGroups(rows.orEmpty())
    }
    val variants = groups.firstOrNull { it.key == variantKey }
    val defaultLabel = stringResource(R.string.session_runtime_effort_default)
    val projectDefault = stringResource(R.string.opencode_project_default)
    val currentLabel = stringResource(R.string.opencode_current_model)

    LaunchedEffect(kind, search, revision, enabled) {
        if (!enabled) return@LaunchedEffect
        if (search.isNotEmpty()) delay(250)
        val value = load(OpenCodeCatalogQuery(scope, kind, search, refresh = revision > 0))
        coroutineContext.ensureActive()
        result = value
    }

    fun select(id: String) {
        if (!enabled) return
        choose(kind, id)
        dismiss()
    }

    AABottomSheet(
        title = when {
            !enabled -> stringResource(R.string.opencode_choose)
            variants != null -> stringResource(R.string.opencode_select_variant)
            agentPage -> stringResource(R.string.opencode_agent)
            else -> stringResource(R.string.session_runtime_select_model)
        },
        onDismissRequest = dismiss,
        onBack = if (agentPage || variants != null) ({
            focus.clearFocus()
            variantKey = null
            agentPage = false
        }) else null,
    ) {
        if (!enabled) {
            val current = openCodeSelectionSummary(agent, model)
            if (current.isNotBlank()) Text(current, modifier = Modifier.padding(12.dp))
            Text(stringResource(R.string.opencode_idle_required), color = palette.secondaryContent,
                modifier = Modifier.padding(12.dp))
        } else if (variants != null) {
            Text(variants.key.fullName, color = palette.secondaryContent, fontSize = 13.sp,
                modifier = Modifier.padding(12.dp))
            variants.options.forEach { option ->
                AABottomSheetItem(
                    text = option.name ?: defaultLabel,
                    selected = option.selectionId == model,
                    onClick = { select(option.selectionId) },
                )
            }
        } else {
            if (!agentPage) {
                AABottomSheetItem(
                    text = stringResource(R.string.opencode_agent),
                    supportingText = agent ?: defaultLabel,
                    showChevron = true,
                    onClick = { focus.clearFocus(); agentPage = true },
                )
            }
            Row(Modifier.fillMaxWidth().padding(start = 8.dp, bottom = 8.dp),
                verticalAlignment = Alignment.CenterVertically) {
                OutlinedTextField(
                    value = search,
                    onValueChange = { search = it.take(512); revision = 0 },
                    label = { Text(stringResource(R.string.opencode_search)) },
                    singleLine = true, modifier = Modifier.weight(1f),
                )
                IconButton(onClick = { revision++ }, enabled = result != null) {
                    Icon(Lucide.RefreshCw, stringResource(R.string.opencode_refresh),
                        modifier = Modifier.size(20.dp))
                }
            }
            when {
                result == null -> CircularProgressIndicator(
                    modifier = Modifier.align(Alignment.CenterHorizontally).padding(24.dp).size(24.dp),
                    color = palette.content, strokeWidth = 2.dp,
                )
                rows == null -> AABottomSheetItem(
                    text = stringResource(R.string.common_retry),
                    errorMessage = stringResource(R.string.opencode_catalog_error),
                    onClick = { revision++ },
                )
                rows.isEmpty() || (!agentPage && groups.isEmpty()) ->
                    Text(stringResource(R.string.opencode_empty), color = palette.secondaryContent,
                        modifier = Modifier.padding(12.dp))
                agentPage -> rows.forEach { option ->
                    AABottomSheetItem(
                        text = option.displayName,
                        selected = option.selectionId == agent,
                        onClick = { select(option.selectionId) },
                    )
                }
                else -> groups.forEach { group ->
                    val selected = group.options.firstOrNull { it.selectionId == model }
                    val single = group.options.singleOrNull()
                    AABottomSheetItem(
                        text = group.title,
                        supportingText = listOfNotNull(
                            currentLabel.takeIf { selected != null && single == null },
                            group.key.fullName,
                            projectDefault.takeIf { group.projectDefault },
                            selected?.name ?: single?.name,
                        ).joinToString(" · "),
                        selected = if (single == null) null else selected != null,
                        showChevron = single == null,
                        onClick = {
                            if (single != null) select(single.selectionId)
                            else {
                                focus.clearFocus()
                                variantKey = group.key
                            }
                        },
                    )
                }
            }
        }
    }
}
