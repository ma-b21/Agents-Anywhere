package com.agentsanywhere.app.api

import java.math.BigDecimal
import java.math.BigInteger
import org.json.JSONObject

internal const val MAX_SAFE_SEQUENCE = 9_007_199_254_740_991L

/** Validate the original JSONObject value BEFORE DTO conversion. Never use
 * optLong/getLong here: they accept strings and can truncate fractions.
 * This is not a replacement for the platform's wire JSON parser.
 */
internal fun safeJsonSequence(value: Any?): Long? {
    val number = when (value) {
        is Int -> value.toLong()
        is Long -> value
        is Double -> if (value.isFinite() && value >= 0 && value <= MAX_SAFE_SEQUENCE.toDouble() && value % 1.0 == 0.0) value.toLong() else return null
        is BigInteger -> if (value.signum() >= 0 && value <= BigInteger.valueOf(MAX_SAFE_SEQUENCE)) value.toLong() else return null
        is BigDecimal -> try {
            // Bound magnitude before conversion: a tiny token such as
            // 1e2147483647 must not expand into an enormous BigInteger.
            if (value.signum() == 0) return 0L
            if (value < BigDecimal.ONE || value > BigDecimal.valueOf(MAX_SAFE_SEQUENCE)) return null
            value.toBigIntegerExact().toLong()
        } catch (_: ArithmeticException) { return null }
        else -> return null
    }
    return number.takeIf { it in 0..MAX_SAFE_SEQUENCE }
}

internal fun JSONObject.requireJsonSequence(name: String, missingDefault: Long? = null): Long {
    if (!has(name) && missingDefault != null) return missingDefault
    // Fixed field name only; never include payload values in an error.
    return safeJsonSequence(opt(name)) ?: throw IllegalArgumentException("Invalid sequence field: $name")
}

internal fun requireEventCursor(value: Any?): String {
    val cursor = value as? String ?: throw IllegalArgumentException("Invalid event cursor.")
    require(eventCursorSequence(cursor) != null) { "Invalid event cursor." }
    return cursor
}
