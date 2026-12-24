package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.OpenCodeChoice
import com.agentsanywhere.app.api.OpenCodeModelKey
import com.agentsanywhere.app.api.openCodeModelRef

internal data class OpenCodeVariant(val selectionId: String, val name: String?)

internal data class OpenCodeModelGroup(
    val key: OpenCodeModelKey,
    val title: String,
    val projectDefault: Boolean,
    val options: List<OpenCodeVariant>,
)

/** A display name can be shared across providers. Forward the exact received ID on selection. */
internal fun openCodeModelGroups(choices: List<OpenCodeChoice>): List<OpenCodeModelGroup> =
    choices.mapNotNull { choice -> openCodeModelRef(choice.selectionId)?.let { it to choice } }
        .groupBy { (ref, _) -> ref.key }
        .map { (key, rows) ->
            val (ref, first) = rows.first()
            val suffix = listOfNotNull(key.provider, ref.variant).joinToString(" · ", prefix = " · ")
            val title = first.displayName.takeUnless { it == first.selectionId }
                ?.removeSuffix(suffix)?.ifBlank { null } ?: key.model
            OpenCodeModelGroup(
                key, title, rows.any { it.second.projectDefault },
                rows.map { (value, row) -> OpenCodeVariant(row.selectionId, value.variant) },
            )
        }

internal fun openCodeSelectionSummary(agent: String?, model: String?): String =
    openCodeModelRef(model).let { ref ->
        listOfNotNull(agent, ref?.key?.fullName, ref?.variant).joinToString(" · ")
    }
