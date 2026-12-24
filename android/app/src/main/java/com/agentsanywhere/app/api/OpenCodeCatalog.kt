package com.agentsanywhere.app.api

import org.json.JSONArray
import org.json.JSONObject

data class OpenCodeScope(
    val connectorId: String,
    val runtimeId: String,
    val cwd: String? = null,
    val sessionId: String? = null,
)

data class OpenCodeChoice(
    val selectionId: String,
    val displayName: String,
    val projectDefault: Boolean = false,
)

data class OpenCodeCatalogQuery(
    val scope: OpenCodeScope,
    val kind: String,
    val query: String = "",
    val refresh: Boolean = false,
) {
    init {
        require(kind == "agent" || kind == "model")
        require(scope.connectorId.isNotBlank() && scope.runtimeId.isNotBlank())
        require(!scope.sessionId.isNullOrBlank() || !scope.cwd.isNullOrBlank())
    }

    fun path(): String {
        val base = if (scope.sessionId != null) {
            "/sessions/${scope.sessionId.urlEncode()}/runtime"
        } else {
            "/connectors/${scope.connectorId.urlEncode()}/runtimes/${scope.runtimeId.urlEncode()}"
        }
        return buildString {
            append("$base/catalogs/$kind?limit=200")
            if (scope.sessionId == null) append("&cwd=${requireNotNull(scope.cwd).urlEncode()}")
            if (query.isNotBlank()) append("&query=${query.trim().urlEncode()}")
            if (refresh) append("&refresh=true")
        }
    }

    fun parse(response: JSONObject): List<OpenCodeChoice> {
        val catalog = response.getJSONObject("catalog")
        require(catalog.opt("runtime") == "opencode" && catalog.opt("runtimeId") == scope.runtimeId)
        val context = catalog.getJSONObject("context")
        if (scope.sessionId != null) {
            require(context.opt("sessionId") == scope.sessionId)
        } else {
            require(context.isNull("sessionId") && context.opt("cwd") == scope.cwd)
        }
        val rows = catalog.getJSONArray(if (kind == "model") "models" else "agents")
        require(rows.length() <= 200)
        return (0 until rows.length()).mapNotNull { index ->
            val item = rows.getJSONObject(index)
            if (item.optJSONObject("metadata")?.opt("enabled") == false) return@mapNotNull null
            val id = item.opt("selectionId") as? String ?: return@mapNotNull null
            if (id.isBlank()) return@mapNotNull null
            OpenCodeChoice(
                id,
                (item.opt("displayName") as? String)?.takeIf(String::isNotBlank) ?: id,
                projectDefault = kind == "model" && item.optJSONObject("metadata")?.opt("projectDefault") == true,
            )
        }.distinctBy { it.selectionId }
    }
}

typealias OpenCodeCatalogLoader = suspend (OpenCodeCatalogQuery) -> Result<List<OpenCodeChoice>>

internal data class OpenCodeModelKey(val provider: String, val model: String) {
    val fullName: String get() = "$provider/$model"
}

internal data class OpenCodeModelRef(val key: OpenCodeModelKey, val variant: String?)

internal fun openCodeModelRef(selection: String?): OpenCodeModelRef? {
    if (selection == null || !selection.startsWith("opencode-model:")) return null
    return runCatching {
        val parts = JSONArray(selection.removePrefix("opencode-model:"))
        require(parts.length() == 3)
        val provider = parts.get(0) as String
        val model = parts.get(1) as String
        val variant = if (parts.isNull(2)) null else parts.get(2) as String
        require(provider.isNotBlank() && model.isNotBlank() && (variant == null || variant.isNotBlank()))
        OpenCodeModelRef(OpenCodeModelKey(provider, model), variant)
    }.getOrNull()
}

fun openCodeModelLabel(selection: String?): String? = openCodeModelRef(selection)?.let {
    listOfNotNull(it.key.model, it.variant).joinToString(" · ")
}

enum class OpenCodeDelivery { Accepted, Rejected, Unknown }

internal fun openCodeDelivery(ack: JSONObject?): OpenCodeDelivery = when {
    ack?.opt("deliveryStatus") == "rejected" -> OpenCodeDelivery.Rejected
    ack != null && ack.opt("ok") != false && ack.opt("created") == true &&
        ack.opt("accepted") == true && ack.opt("deliveryStatus") == "accepted" -> OpenCodeDelivery.Accepted
    else -> OpenCodeDelivery.Unknown
}

fun isOpenCodePath(text: String): Boolean {
    val token = text.trimStart().takeWhile { !it.isWhitespace() }
    return token.startsWith('/') && '/' in token.drop(1)
}
