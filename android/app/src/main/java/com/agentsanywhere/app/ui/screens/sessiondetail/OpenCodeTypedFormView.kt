package com.agentsanywhere.app.ui.screens.sessiondetail

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.Checkbox
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.agentsanywhere.app.R
import com.agentsanywhere.app.feature.sessiondetail.OpenCodeDraft
import com.agentsanywhere.app.feature.sessiondetail.OpenCodeField
import com.agentsanywhere.app.feature.sessiondetail.evaluateOpenCodeForm

@Composable
internal fun OpenCodeTypedFormView(
    noticeId: String,
    title: String,
    fields: List<OpenCodeField>,
    disabled: Boolean,
    errorMessage: String?,
    modifier: Modifier,
    onSubmit: (Map<String, Any?>) -> Unit,
) {
    var state by remember(noticeId, fields) { mutableStateOf(evaluateOpenCodeForm(fields)) }
    Card(modifier = modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text(title, fontWeight = FontWeight.Bold)
            fields.forEach { field ->
                val draft = state.drafts[field.key] ?: return@forEach
                key(field.key) {
                    OpenCodeFieldInput(field, draft, disabled, field.key in state.invalid) { next ->
                        state = evaluateOpenCodeForm(fields, state.drafts + (field.key to next))
                    }
                }
            }
            if (errorMessage != null) Text(errorMessage)
            if (state.tooLarge) Text(stringResource(R.string.opencode_too_large))
            Button(
                onClick = { state.payload?.let(onSubmit) },
                enabled = !disabled && state.payload != null,
                modifier = Modifier.align(Alignment.End),
            ) {
                Text(stringResource(R.string.session_input_request_submit))
            }
        }
    }
}

@Composable
private fun OpenCodeFieldInput(
    field: OpenCodeField,
    draft: OpenCodeDraft,
    disabled: Boolean,
    invalid: Boolean,
    change: (OpenCodeDraft) -> Unit,
) {
    Text(field.title + if (field.required) " *" else "", fontWeight = FontWeight.SemiBold)
    field.description?.let { Text(it) }
    val multi = field.type == "multiselect"
    val selected = (draft.value as? List<*>)?.filterIsInstance<String>().orEmpty()
    if (field.type == "boolean") {
        listOf(true, false).forEach { value ->
            val label = stringResource(if (value) R.string.opencode_yes else R.string.opencode_no)
            AnswerOption(label, null, draft.value == value, false, disabled) { change(OpenCodeDraft(value)) }
        }
    } else if (field.options != null) {
        field.options.forEach { item ->
            val checked = if (multi) item.value in selected else draft.custom == null && draft.value == item.value
            AnswerOption(item.label.ifEmpty { item.value }, item.description, checked, multi, disabled) {
                if (multi) {
                    val values = if (checked) selected - item.value else selected + item.value
                    change(draft.copy(value = values))
                } else change(OpenCodeDraft(item.value))
            }
        }
        if (field.custom) {
            val allowed = field.options.map { it.value }.toSet()
            val other = if (multi) selected.filterNot { it in allowed }.joinToString("\n")
            else (draft.value as? String)?.takeUnless { it in allowed }.orEmpty()
            OutlinedTextField(
                value = draft.custom ?: other,
                onValueChange = {
                    val answer = if (multi) selected.filter { v -> v in allowed } else it
                    change(OpenCodeDraft(answer, it))
                },
                label = { Text(stringResource(if (multi) R.string.opencode_custom_list else R.string.opencode_custom)) },
                modifier = Modifier.fillMaxWidth(), enabled = !disabled,
            )
        }
    } else {
        OutlinedTextField(
            value = draft.value?.toString().orEmpty(),
            onValueChange = { change(OpenCodeDraft(it)) },
            enabled = !disabled,
            modifier = Modifier.fillMaxWidth(),
            placeholder = { Text(field.placeholder.orEmpty()) },
            keyboardOptions = KeyboardOptions(keyboardType = when (field.type) {
                "integer" -> KeyboardType.Number
                "number" -> KeyboardType.Decimal
                else -> KeyboardType.Text
            }),
        )
    }
    if (invalid && draft.value != null) Text(stringResource(R.string.opencode_invalid))
    if (!field.required) {
        TextButton(enabled = !disabled, onClick = { change(OpenCodeDraft()) }) {
            Text(stringResource(R.string.opencode_omit))
        }
    }
}

@Composable
private fun AnswerOption(
    label: String, description: String?, checked: Boolean, multi: Boolean, disabled: Boolean, select: () -> Unit,
) {
    Row(
        Modifier.fillMaxWidth().toggleable(checked, enabled = !disabled, onValueChange = { select() }).padding(6.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        if (multi) Checkbox(checked, onCheckedChange = null, enabled = !disabled)
        else RadioButton(checked, onClick = null, enabled = !disabled)
        Column {
            Text(label)
            description?.let { Text(it) }
        }
    }
}
