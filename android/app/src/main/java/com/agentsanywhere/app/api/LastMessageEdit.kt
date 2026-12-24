package com.agentsanywhere.app.api

import org.json.JSONArray
import org.json.JSONObject

internal data class LastMessageReplacement(
    val content: String,
    val clientMessageId: String,
    val fileIds: List<String>,
)

internal fun lastMessageEditBody(targetItemId: String, replacement: LastMessageReplacement?): JSONObject {
    require(targetItemId.isNotBlank())
    val body = JSONObject().put("targetItemId", targetItemId)
    if (replacement == null) return body.put("action", "stop")
    require(replacement.clientMessageId.isNotBlank() && (replacement.content.isNotBlank() || replacement.fileIds.isNotEmpty()))
    return body.put("action", "resend")
        .put("content", replacement.content)
        .put("clientMessageId", replacement.clientMessageId)
        .put("attachments", JSONArray(replacement.fileIds.map { JSONObject().put("fileId", it) }))
}
