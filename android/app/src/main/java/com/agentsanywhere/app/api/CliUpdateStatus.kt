package com.agentsanywhere.app.api

import org.json.JSONObject

data class CliUpdateStatus(
    val state: String,
    val currentVersion: String,
    val version: String,
) {
    val canInstall: Boolean get() = state == "available" || state == "failed"
    val visible: Boolean get() = canInstall || state == "installing" || state == "ready"
}

private val stableVersion = Regex("""(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}""")

internal fun JSONObject.toCliUpdateStatus(): CliUpdateStatus {
    val value = CliUpdateStatus(optString("state"), optString("currentVersion"), optString("version"))
    if (value.visible && (!stableVersion.matches(value.version) || !stableVersion.matches(value.currentVersion))) {
        return CliUpdateStatus("off", "", "")
    }
    return value
}
