package com.agentsanywhere.app.feature.sessiondetail

import java.math.BigDecimal
import java.math.BigInteger
import java.util.Collections
import org.json.JSONObject

internal const val OPENCODE_PREVIEW_TTL_MS = 30_000.0
internal const val OPENCODE_PREVIEW_MAX_SEEN = 64
internal const val OPENCODE_PREVIEW_MAX_ACTIVE_BYTES = 256 * 1024
private const val MAX_TEXT_BYTES = 64 * 1024
private const val MAX_SAFE_SEQUENCE = 9_007_199_254_740_991L
private val ITEM_ID = Regex("opencode-item-[0-9a-f]{64}")
private val SESSION_ID = Regex("opencode-[0-9a-f]{64}")
private val GENERATION = Regex("[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
private val PREVIEW_ID = Regex("[A-Za-z0-9_-]{1,128}")
private val MARKER_KEYS = setOf("version", "provisional", "previewId", "keyVersion", "text")
private val FLAG_KEYS = setOf("version", "sourceGeneration", "hidden", "partial", "livePreview")

internal data class OpenCodePreviewScope(val sessionId: String, val runtimeId: String, val sourceGeneration: String)

internal data class OpenCodePreviewOverlay(
    val partId: String,
    val previewId: String,
    val keyVersion: Long,
    val text: String,
    val expiresAt: Double,
) {
    override fun toString() = "OpenCodePreviewOverlay(<redacted>)"
}

internal data class OpenCodePreviewStats(val closed: Boolean, val seen: Int, val active: Int, val activeBytes: Int)

/** Pure, bounded lifecycle gate. No WS/reducer/UI/timers, I/O or publication.
 * A future owner must serialize calls and create exactly one gate per physical WS.
 * JSON shape validation is not source provenance or canonical freshness proof.
 * Raw JSON avoids existing Int DTO truncation; this does not fix those DTOs.
 */
internal class OpenCodeLivePreviewGate(inputScope: OpenCodePreviewScope?, private val connection: Any?) {
    private val scope: OpenCodePreviewScope?
    private var closed = false
    private var subscription: Long? = null
    private var lastLiveSequence = 0L
    private var lastNow = 0.0
    private val seen = linkedMapOf<String, MutableMap<String, Seen>>()
    private var seenCount = 0
    private val active = linkedMapOf<String, Active>()
    private var activeBytes = 0

    private class Seen(var maxVersion: Long = 0, var retired: Boolean = false, var sequence: Long)
    private class Active(val overlay: OpenCodePreviewOverlay, val bytes: Int)
    private class Marker(val previewId: String, val keyVersion: Long, val text: String, val bytes: Int)
    private class Item(val raw: JSONObject, val id: String, val sequence: Long)

    init {
        if (inputScope == null || !SESSION_ID.matches(inputScope.sessionId) || !GENERATION.matches(inputScope.sourceGeneration) ||
            inputScope.runtimeId.isEmpty() || inputScope.runtimeId.length > 128 || textBytes(inputScope.runtimeId) == null ||
            inputScope.runtimeId.any { it.code < 32 || it.code == 127 } || connection == null
        ) {
            scope = null // Do not retain rejected/unbounded identity strings.
            disable()
        } else scope = inputScope.copy()
    }

    private fun disable() {
        closed = true
        active.clear()
        activeBytes = 0
        seen.clear()
        seenCount = 0
    }

    private fun enter(caller: Any?, now: Double): Boolean {
        // Referential identity: foreign callbacks cannot even touch the clock.
        if (caller !== connection || closed) return false
        if (!clock(now) || now < lastNow) {
            disable()
            return false
        }
        lastNow = now
        val iterator = active.values.iterator()
        while (iterator.hasNext()) {
            val value = iterator.next()
            if (value.overlay.expiresAt <= now) {
                activeBytes -= value.bytes
                iterator.remove()
            }
        }
        return true
    }

    private fun removeActive(partId: String) {
        active.remove(partId)?.let { activeBytes -= it.bytes }
    }

    private fun partSequence(partId: String): Long = seen[partId]?.values?.maxOfOrNull { it.sequence } ?: 0L

    private fun retire(partId: String, throughSequence: Long) {
        removeActive(partId)
        seen[partId]?.values?.forEach {
            it.retired = true
            it.sequence = maxOf(it.sequence, throughSequence)
        }
    }

    private fun remember(partId: String, value: Marker, sequence: Long): Seen? {
        seen[partId]?.get(value.previewId)?.let { return it }
        if (seenCount >= OPENCODE_PREVIEW_MAX_SEEN) {
            disable()
            return null
        }
        val entry = Seen(sequence = sequence)
        seen.getOrPut(partId) { linkedMapOf() }[value.previewId] = entry
        seenCount += 1
        return entry
    }

    private fun item(value: JSONObject?): Item? {
        if (value == null || value.opt("sessionId") != scope?.sessionId) return null
        val id = value.opt("id") as? String ?: return null
        if (!ITEM_ID.matches(id)) return null
        val sequence = sequence(value.opt("updatedSeq")) ?: return null
        return Item(value, id, sequence)
    }

    private fun marker(item: Item): Marker? {
        val source = item.raw.opt("source") as? JSONObject
        val content = item.raw.opt("content") as? JSONObject
        val flags = content?.opt("opencodeProjection") as? JSONObject
        if (source == null || source.opt("runtime") != "opencode" || source.opt("runtimeId") != scope?.runtimeId ||
            (flags != null && flags.opt("sourceGeneration") != scope?.sourceGeneration)
        ) {
            disable()
            return null
        }
        if (content == null || flags == null || sequence(flags.opt("version")) != 1L ||
            flags.opt("hidden") != false || flags.opt("partial") != false || flags.keys().asSequence().toSet() != FLAG_KEYS ||
            item.raw.opt("role") != "assistant" ||
            !((source.opt("itemType") == "text" && item.raw.opt("type") == "message" && content.opt("kind") == "markdown") ||
                (source.opt("itemType") == "reasoning" && item.raw.opt("type") == "system" && content.opt("kind") == "reasoning"))
        ) return null
        val value = flags.opt("livePreview") as? JSONObject ?: return null
        if (value.keys().asSequence().toSet() != MARKER_KEYS || sequence(value.opt("version")) != 1L || value.opt("provisional") != true) return null
        val id = value.opt("previewId") as? String ?: return null
        if (!PREVIEW_ID.matches(id)) return null
        val version = sequence(value.opt("keyVersion"))?.takeIf { it > 0 } ?: return null
        val text = value.opt("text") as? String ?: return null
        val bytes = textBytes(text) ?: return null
        return Marker(id, version, text, bytes)
    }

    fun subscribe(caller: Any?, highwater: Long, now: Double) {
        if (!enter(caller, now) || subscription != null) return
        if (!validSequence(highwater)) { disable(); return }
        subscription = highwater
        lastLiveSequence = highwater
    }

    fun observeLive(caller: Any?, event: JSONObject?, preEventItemSequence: Long, receivedAt: Double, now: Double) {
        if (!enter(caller, now) || subscription == null || event == null || event.opt("sessionId") != scope?.sessionId ||
            event.opt("type") !in listOf("timeline.item_created", "timeline.item_updated") || !validSequence(preEventItemSequence)
        ) return
        val eventSequence = sequence(event.opt("sequence")) ?: return
        val payload = event.opt("payload") as? JSONObject ?: return
        val item = item(payload.opt("item") as? JSONObject) ?: return
        if (eventSequence != item.sequence || eventSequence <= subscription!! || eventSequence <= preEventItemSequence ||
            eventSequence <= lastLiveSequence || eventSequence < partSequence(item.id)
        ) return
        if (!clock(receivedAt) || receivedAt > now) { disable(); return }
        lastLiveSequence = eventSequence
        observe(item, true, receivedAt, now)
    }

    fun observeSnapshot(caller: Any?, value: JSONObject?, preMergeItemSequence: Long, now: Double) {
        if (!enter(caller, now) || !validSequence(preMergeItemSequence)) return
        val item = item(value) ?: return
        if (item.sequence < preMergeItemSequence || item.sequence < partSequence(item.id)) return
        observe(item, false, now, now)
    }

    private fun observe(item: Item, live: Boolean, receivedAt: Double, now: Double) {
        val value = marker(item)
        if (closed) return
        if (value == null) { retire(item.id, item.sequence); return }
        val entry = remember(item.id, value, item.sequence) ?: return
        if (entry.retired) return
        val newer = value.keyVersion > entry.maxVersion
        entry.sequence = maxOf(entry.sequence, item.sequence)
        if (!newer) return
        seen[item.id]?.forEach { (id, other) -> if (id != value.previewId) other.retired = true }
        entry.maxVersion = value.keyVersion
        removeActive(item.id)
        // Expired/baseline versions still consume seen state: redelivery cannot
        // grant another lifespan or resurrect an older preview generation.
        val expiresAt = receivedAt + OPENCODE_PREVIEW_TTL_MS
        if (!live || expiresAt <= now) return
        if (activeBytes + value.bytes > OPENCODE_PREVIEW_MAX_ACTIVE_BYTES) { disable(); return }
        active[item.id] = Active(OpenCodePreviewOverlay(item.id, value.previewId, value.keyVersion, value.text, expiresAt), value.bytes)
        activeBytes += value.bytes
    }

    fun retirePart(caller: Any?, partId: String, throughSequence: Long, now: Double) {
        if (!enter(caller, now) || !ITEM_ID.matches(partId) || !validSequence(throughSequence) || throughSequence < partSequence(partId)) return
        retire(partId, throughSequence)
    }

    fun close(caller: Any?) {
        if (caller === connection) disable()
    }

    fun snapshot(caller: Any?, now: Double): List<OpenCodePreviewOverlay> {
        if (!enter(caller, now)) return emptyList()
        return Collections.unmodifiableList(active.values.map { it.overlay.copy() })
    }

    fun nextExpiry(caller: Any?, now: Double): Double? {
        if (!enter(caller, now)) return null
        return active.values.minOfOrNull { it.overlay.expiresAt }
    }

    fun stats() = OpenCodePreviewStats(closed, seenCount, active.size, activeBytes)
}

private fun validSequence(value: Long) = value in 0..MAX_SAFE_SEQUENCE

// Never optLong/optInt: those APIs coerce strings/booleans and may truncate.
private fun sequence(value: Any?): Long? {
    val number = when (value) {
        is Int -> value.toLong()
        is Long -> value
        is Double -> if (value.isFinite() && value >= 0 && value <= MAX_SAFE_SEQUENCE.toDouble() && value % 1.0 == 0.0) value.toLong() else return null
        is BigInteger -> if (value.signum() >= 0 && value <= BigInteger.valueOf(MAX_SAFE_SEQUENCE)) value.toLong() else return null
        is BigDecimal -> try {
            // Compare magnitude before exact integer conversion: a compact JSON
            // exponent like 1e2147483647 must not allocate an enormous integer.
            if (value.signum() == 0) return 0L
            if (value < BigDecimal.ONE || value > BigDecimal.valueOf(MAX_SAFE_SEQUENCE)) return null
            value.toBigIntegerExact().let { if (it.signum() >= 0 && it <= BigInteger.valueOf(MAX_SAFE_SEQUENCE)) it.toLong() else return null }
        } catch (_: ArithmeticException) { return null }
        else -> return null
    }
    return number.takeIf(::validSequence)
}

private fun clock(value: Double) = value.isFinite() && value >= 0 && value <= MAX_SAFE_SEQUENCE.toDouble() - OPENCODE_PREVIEW_TTL_MS

// Java encoders replace isolated surrogates: validate/count without allocating
// another body and without silently repairing malformed UTF-16.
private fun textBytes(value: String): Int? {
    if (value.length > MAX_TEXT_BYTES) return null
    var bytes = 0
    var index = 0
    while (index < value.length) {
        val unit = value[index].code
        if (unit in 0xd800..0xdbff) {
            if (index + 1 >= value.length || value[index + 1].code !in 0xdc00..0xdfff) return null
            index += 1
            bytes += 4
        } else if (unit in 0xdc00..0xdfff) return null
        else bytes += if (unit < 0x80) 1 else if (unit < 0x800) 2 else 3
        if (bytes > MAX_TEXT_BYTES) return null
        index += 1
    }
    return bytes
}
