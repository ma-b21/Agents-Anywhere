package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.RemoteTimelineItem
import java.math.BigDecimal
import java.math.BigInteger
import org.json.JSONObject

/** Sanitize at projection, not at transport ingress: the future owner still
 * needs the original raw marker in the same canonical/gate transaction.
 * contentHash remains a server wire-version fact, not a sanitized-body digest.
 */
internal fun canonicalTimelineItem(item: RemoteTimelineItem): RemoteTimelineItem {
    val content = canonicalTimelineContent(item.content)
    return if (content === item.content && item.wireEvidence == null) item
        else item.copy(content = content, wireEvidence = null)
}

internal fun canonicalTimelineContent(content: JSONObject): JSONObject {
    if (!content.has("opencodeProjection")) return content
    val projection = content.opt("opencodeProjection")
    if (projection is JSONObject && !projection.has("livePreview")) return content
    val result = content.shallowCopy()
    if (projection is JSONObject) {
        result.put("opencodeProjection", projection.shallowCopy().also { it.remove("livePreview") })
    } else {
        result.remove("opencodeProjection")
    }
    return result
}

private fun JSONObject.shallowCopy(): JSONObject = JSONObject().also { copy ->
    keys().forEach { key -> copy.put(key, opt(key)) }
}

private val SOURCE_GENERATION = Regex("[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")

internal fun RemoteTimelineItem.isOpenCodeTimelineItem(): Boolean = source.opt("runtime") == "opencode"

internal fun RemoteTimelineItem.isHiddenOpenCodeItem(): Boolean {
    if (!isOpenCodeTimelineItem()) return false
    val flags = content.opt("opencodeProjection") as? JSONObject ?: return false
    val generation = flags.opt("sourceGeneration") as? String ?: return false
    return projectionVersionOne(flags.opt("version")) && SOURCE_GENERATION.matches(generation) &&
        flags.opt("hidden") == true && flags.opt("partial") == false
}

private fun projectionVersionOne(value: Any?): Boolean = when (value) {
    is Int -> value == 1
    is Long -> value == 1L
    is Double -> value == 1.0
    is BigInteger -> value == BigInteger.ONE
    is BigDecimal -> value.compareTo(BigDecimal.ONE) == 0
    else -> false // Never coerce JSON strings/booleans or truncate fractions.
}

/** Defense for already-projected rows. Canonical JSON with only the flags
 * never needs reparsing on every batch; ordinary text is not global censorship.
 */
internal fun canonicalTimelineMessage(message: TimelineMessage): TimelineMessage {
    val raw = message.rawContent
    if (!rawNeedsCanonicalSanitation(raw)) return message
    val content = runCatching { JSONObject(raw) }.getOrNull() ?: return message
    val canonical = canonicalTimelineContent(content)
    return if (canonical === content) message else message.copy(rawContent = canonical.toString(2))
}

/** Locate ONLY the reserved direct property in JSONObject-serialized content.
 * Nested user JSON may contain livePreview too. Do not reparse a large body
 * every batch merely because that unrelated word/key occurs somewhere else.
 * This scanner skips strings/containers without allocating parsed trees; the
 * real JSONObject parser still validates any value we actually sanitize.
 */
internal fun rawNeedsCanonicalSanitation(raw: String): Boolean {
    if (!raw.contains("\"opencodeProjection\"")) return false
    val projection = directJsonField(raw, skipWhitespace(raw, 0), "opencodeProjection") ?: return false
    return raw.getOrNull(projection) != '{' || directJsonField(raw, projection, "livePreview") != null
}

private fun skipWhitespace(raw: String, start: Int): Int {
    var index = start
    while (index < raw.length && raw[index].isWhitespace()) index++
    return index
}

private fun skipJsonString(raw: String, start: Int): Int? {
    if (raw.getOrNull(start) != '"') return null
    var index = start + 1
    while (index < raw.length) {
        when (raw[index]) {
            '\\' -> index += 2
            '"' -> return index + 1
            else -> index++
        }
    }
    return null
}

private fun skipJsonValue(raw: String, start: Int): Int? {
    if (raw.getOrNull(start) == '"') return skipJsonString(raw, start)
    if (raw.getOrNull(start) != '{' && raw.getOrNull(start) != '[') {
        var index = start
        while (index < raw.length && raw[index] != ',' && raw[index] != '}') index++
        return index.takeIf { it > start }
    }
    var depth = 0
    var index = start
    while (index < raw.length) {
        when (raw[index]) {
            '"' -> { index = skipJsonString(raw, index) ?: return null; continue }
            '{', '[' -> depth++
            '}', ']' -> if (--depth == 0) return index + 1
        }
        index++
    }
    return null
}

private fun directJsonField(raw: String, start: Int, name: String): Int? {
    if (raw.getOrNull(start) != '{') return null
    var index = skipWhitespace(raw, start + 1)
    while (raw.getOrNull(index) == '"') {
        val keyStart = index + 1
        val keyEnd = skipJsonString(raw, index) ?: return null
        index = skipWhitespace(raw, keyEnd)
        if (raw.getOrNull(index) != ':') return null
        val value = skipWhitespace(raw, index + 1)
        if (keyEnd - keyStart - 1 == name.length && raw.regionMatches(keyStart, name, 0, name.length)) return value
        index = skipWhitespace(raw, skipJsonValue(raw, value) ?: return null)
        if (raw.getOrNull(index) != ',') return null
        index = skipWhitespace(raw, index + 1)
    }
    return null
}
