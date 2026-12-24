package com.agentsanywhere.app.feature.devices

typealias ConfigureOpenCode = suspend (String, String?, OpenCodeSetup) -> Result<DeviceRuntime>

// Only the add flow can name a new or cleared instance. Editing the connection
// or confirming its source must never rename or create an instance.
data class OpenCodeSetup(val config: Map<String, Any?>, val name: String? = null)

internal fun openCodeInstanceName(value: String, otherNames: Collection<String>): String? {
    fun normalized(name: String) = java.text.Normalizer.normalize(name, java.text.Normalizer.Form.NFKC)
        .trim().replace(Regex("\\s+"), " ")
    if (value.any(Char::isISOControl)) return null
    val name = normalized(value)
    return name.takeIf {
        it.isNotBlank() && it.codePointCount(0, it.length) <= 128 &&
            otherNames.none { other -> normalized(other).equals(it, ignoreCase = true) }
    }
}

private val sourceMessage = Regex(
    "OpenCode source is quarantined; verify the source before importing; " +
        "set sourceDecision=(new|continue/new) and sourceConfirmation=([0-9a-f]{64}) in runtime configuration",
)

data class OpenCodeSourceChallenge(val choices: List<String>, val confirmation: String)

fun DeviceRuntime.sourceChallenge(): OpenCodeSourceChallenge? {
    if (type != "opencode" || config == null || !configured) return null
    val match = sourceMessage.matchEntire(error?.get("message") as? String ?: return null) ?: return null
    return OpenCodeSourceChallenge(match.groupValues[1].split('/'), match.groupValues[2])
}

data class OpenCodeConnection(
    val endpointMode: Boolean,
    val attachOnly: Boolean,
    val path: String,
    val registration: String,
    val endpoint: String,
    val username: String,
    val passwordEnv: String,
    val sourceId: String,
) {
    constructor(config: Map<String, Any?>?) : this(
        config?.get("connectionMode") == "endpoint", config?.get("startupMode") == "attach",
        config?.get("executablePath") as? String ?: "", config?.get("registrationFile") as? String ?: "",
        config?.get("endpoint") as? String ?: "", config?.get("username") as? String ?: "",
        config?.get("passwordEnv") as? String ?: "", config?.get("sourceId") as? String ?: "",
    )

    fun valid(): Boolean {
        if (!endpointMode) return true
        if (passwordEnv.isBlank() && username.isNotBlank()) return false
        if (passwordEnv.isNotBlank() && !Regex("[A-Za-z_][A-Za-z0-9_]{0,127}").matches(passwordEnv.trim())) return false
        val uri = runCatching { java.net.URI(endpoint.trim()) }.getOrNull() ?: return false
        val host = uri.host?.lowercase() ?: return false
        val octets = host.split('.')
        val loopback = host in setOf("localhost", "[::1]") ||
            (octets.size == 4 && octets.first() == "127" && octets.all {
                val n = it.toIntOrNull()
                n != null && n in 0..255 && n.toString() == it
            })
        return uri.scheme?.lowercase() in setOf("http", "https") && loopback &&
            uri.rawUserInfo == null && uri.rawQuery == null && uri.rawFragment == null &&
            !uri.rawAuthority.endsWith(':') && (uri.port == -1 || uri.port in 1..65535) &&
            uri.rawPath.orEmpty() in setOf("", "/")
    }

    fun config(): Map<String, Any?> = buildMap {
        fun optional(name: String, value: String) {
            value.trim().takeIf(String::isNotBlank)?.let { put(name, it) }
        }
        put("connectionMode", if (endpointMode) "endpoint" else "discovery")
        put("startupMode", if (endpointMode || attachOnly) "attach" else "auto")
        if (endpointMode) {
            optional("endpoint", endpoint)
            optional("passwordEnv", passwordEnv)
            optional("username", username)
            optional("sourceId", sourceId)
        } else {
            optional("executablePath", path)
            optional("registrationFile", registration)
        }
    }
}
