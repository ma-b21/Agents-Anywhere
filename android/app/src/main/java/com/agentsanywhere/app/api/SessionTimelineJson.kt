package com.agentsanywhere.app.api

import org.json.JSONObject

/** Actual REST/snapshot/event decoders. Keep content/source raw for the later
 * canonical + preview transaction; sanitation belongs to projection.
 */
internal fun JSONObject.toRemoteTimelineItem(): RemoteTimelineItem {
    val content = optJSONObject("content") ?: JSONObject()
    return RemoteTimelineItem(
        id = getString("id"),
        sessionId = optString("sessionId", ""),
        type = optString("type", "message"),
        status = optString("status", "done"),
        role = optNullableString("role"),
        text = content.optNullableString("text")
            ?: content.optNullableString("message")
            ?: content.optNullableString("description")
            ?: "",
        content = content,
        source = optJSONObject("source") ?: JSONObject(),
        orderSeq = requireJsonSequence("orderSeq", 0),
        revision = requireJsonSequence("revision", 1),
        updatedSeq = requireJsonSequence("updatedSeq", 0),
        createdAt = optString("createdAt", ""),
        updatedAt = optNullableString("updatedAt"),
        contentHash = optString("contentHash", ""),
        wireEvidence = SessionWireEvidence(this),
    )
}

internal fun JSONObject.toRemoteSessionTimelinePage() = RemoteSessionTimelinePage(
    sessionId = optString("sessionId", ""),
    items = optJSONArray("items").toObjectList { toRemoteTimelineItem() },
    nextSeq = requireJsonSequence("nextSeq", 0),
    hasMore = optBoolean("hasMore", false),
    serverTime = optNullableString("serverTime"),
)

internal fun JSONObject.toRemoteSessionTimelineSnapshot() = RemoteSessionTimelineSnapshot(
    items = optJSONArray("items").toObjectList { toRemoteTimelineItem() },
    nextSeq = requireJsonSequence("nextSeq", 0),
    hasMore = optBoolean("hasMore", false),
)
