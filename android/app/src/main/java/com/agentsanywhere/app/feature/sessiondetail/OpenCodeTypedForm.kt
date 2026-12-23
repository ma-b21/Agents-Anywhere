package com.agentsanywhere.app.feature.sessiondetail

import org.json.JSONObject
import java.time.LocalDate
import java.time.OffsetDateTime

private const val MAX_NUMBER = 9007199254740991L
private const val MAX_TEXT = 16384
private val types = setOf("string", "boolean", "number", "integer", "multiselect")
private val formats = setOf("date", "date-time", "email", "uri")
private val numeric = Regex("""[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?""")

internal data class OpenCodeOption(val value: String, val label: String, val description: String?)
internal data class OpenCodeRule(val key: String, val equal: Boolean, val value: Any)
internal data class OpenCodeField(
    val key: String,
    val type: String,
    val title: String,
    val description: String?,
    val required: Boolean,
    val options: List<OpenCodeOption>?,
    val custom: Boolean,
    val conditions: List<OpenCodeRule>,
    val initial: Any?,
    val min: Double,
    val max: Double,
    val pattern: OpenCodePattern?,
    val format: String?,
    val placeholder: String?,
)

internal data class OpenCodePattern(val chars: Set<Char>, val min: Int, val max: Int) {
    fun matches(text: String): Boolean = text.length in min..max && text.all { it in chars }
}

private fun parsePattern(value: String): OpenCodePattern {
    // Parse only the connector's bounded ASCII grammar, never a user-supplied regex.
    val shape = Regex("""\^\[([A-Za-z0-9 _./:@-]{1,96})\](\+|\*|\{[0-9]{1,5}(?:,[0-9]{1,5})?\})?\$""")
    val (group, repeat) = requireNotNull(shape.matchEntire(value)).destructured
    val chars = mutableSetOf<Char>()
    var i = 0
    while (i < group.length) {
        if (i + 2 < group.length && group[i + 1] == '-') {
            require(group.substring(i, i + 3) in setOf("a-z", "A-Z", "0-9"))
            chars.addAll(group[i]..group[i + 2])
            i += 3
        } else {
            require(group[i] != '-' || i == 0 || i == group.lastIndex)
            chars.add(group[i++])
        }
    }
    val bounds = when (repeat) {
        "+" -> listOf(1, MAX_TEXT)
        "*" -> listOf(0, MAX_TEXT)
        "" -> listOf(1)
        else -> repeat.trim('{', '}').split(',').map { it.toInt() }
    }
    require(bounds.first() in 0..bounds.last() && bounds.last() <= MAX_TEXT)
    return OpenCodePattern(chars, bounds.first(), bounds.last())
}

private fun String.sizeInCodePoints() = codePointCount(0, length)

private fun matchesFormat(value: String, kind: String): Boolean {
    if (value.any { it.code < 32 || it.isWhitespace() }) return false
    return when (kind) {
        "email" -> {
            val parts = value.split('@')
            val name = parts.first()
            value.length <= 254 && parts.size == 2 && name.length in 1..64 && !name.startsWith('.') &&
                !name.endsWith('.') && ".." !in name &&
                name.matches(Regex("""[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+""")) &&
                parts.last().split('.').all {
                    it.length in 1..63 && it.matches(Regex("[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"))
                }
        }
        "uri" -> value.substringBefore(':').matches(Regex("[A-Za-z][A-Za-z0-9+.-]*")) && ':' in value
        "date" -> value.matches(Regex("""\d{4}-\d{2}-\d{2}""")) &&
            runCatching { LocalDate.parse(value).year > 0 }.getOrDefault(false)
        "date-time" -> value.matches(Regex("""\d{4}-\d{2}-\d{2}T\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)""")) &&
            runCatching { OffsetDateTime.parse(value).year > 0 }.getOrDefault(false)
        else -> false
    }
}

private fun OpenCodeField.valid(value: Any): Boolean {
    fun allowed(v: String) = v.sizeInCodePoints() <= MAX_TEXT && (custom || options == null || options.any { it.value == v })
    return when (type) {
        "boolean" -> value is Boolean
        "number", "integer" -> value is Number && value.toDouble() in min..max &&
            (type != "integer" || value.toDouble() % 1.0 == 0.0)
        "string" -> value is String && allowed(value) && value.sizeInCodePoints().toDouble() in min..max &&
            (pattern == null || pattern.matches(value)) && (format == null || matchesFormat(value, format))
        "multiselect" -> value is List<*> && value.size.toDouble() in min..max &&
            value.toSet().size == value.size && value.all { it is String && allowed(it) }
        else -> false
    }
}

internal fun parseOpenCodeForm(ui: Map<String, Any?>?): List<OpenCodeField>? = runCatching {
    require(ui != null && ui["component"] == "typedForm" && ui["version"] in listOf<Any>(1, 1L))
    require(ui.keys.all { it in setOf("component", "version", "fields") } && JSONObject(ui).toString().toByteArray().size <= 131072)
    val fields = ui["fields"] as List<*>
    require(fields.size in 1..64)
    val seen = linkedMapOf<String, OpenCodeField>()
    fields.forEach { raw ->
        val row = raw as Map<*, *>
        fun text(key: String) = row[key]?.let { it as String }
        fun flag(key: String) = row[key]?.let { it as Boolean } ?: false
        fun bound(key: String, fallback: Long) = (row[key]?.let { it as Number } ?: fallback).toDouble()
        val key = row["key"] as String
        val type = row["type"] as String
        require(key.sizeInCodePoints() in 1..128 && key !in seen && key !in setOf("__proto__", "constructor", "prototype"))
        require(type in types)
        val keys = setOf("key", "type", "title", "description", "required", "when", "default") + when (type) {
            "string" -> setOf("format", "pattern", "placeholder", "minLength", "maxLength", "options", "custom")
            "integer", "number" -> setOf("minimum", "maximum")
            "multiselect" -> setOf("options", "custom", "minItems", "maxItems")
            else -> emptySet()
        }
        require(row.keys.all { it in keys })
        require((text("title")?.sizeInCodePoints() ?: 0) <= 512 && (text("description")?.sizeInCodePoints() ?: 0) <= 4096)
        val conditions = (row["when"]?.let { it as List<*> }).orEmpty().map {
            val condition = it as Map<*, *>
            val name = condition["key"] as String
            val prior = seen.getValue(name)
            val value = requireNotNull(condition["value"])
            require(condition["op"] in setOf("eq", "neq"))
            require(when (prior.type) {
                "string" -> value is String
                "boolean" -> value is Boolean
                "number", "integer" -> value is Number && value.toDouble() in -MAX_NUMBER.toDouble()..MAX_NUMBER.toDouble() &&
                    (prior.type != "integer" || value.toDouble() % 1.0 == 0.0)
                else -> false
            })
            OpenCodeRule(name, condition["op"] == "eq", value)
        }
        require(conditions.size <= 32)
        val options = row["options"]?.let { items ->
            require(type == "string" || type == "multiselect")
            require(items is List<*> && items.size <= 128)
            items.map { item ->
                val option = item as Map<*, *>
                OpenCodeOption(option["value"] as String, option["label"] as String, option["description"] as? String)
            }.also { require(it.distinctBy(OpenCodeOption::value).size == it.size) }
        }
        require(type != "multiselect" || options != null)
        val (min, max) = when (type) {
            "string" -> bound("minLength", 0) to bound("maxLength", MAX_TEXT.toLong())
            "multiselect" -> bound("minItems", 0) to bound("maxItems", 128)
            else -> bound("minimum", -MAX_NUMBER) to bound("maximum", MAX_NUMBER)
        }
        require(min <= max && min >= -MAX_NUMBER && max <= MAX_NUMBER)
        if (type == "string" || type == "multiselect") {
            require(min >= 0 && max <= (if (type == "string") MAX_TEXT else 128) && min % 1.0 == 0.0 && max % 1.0 == 0.0)
        }
        val format = text("format")
        require(format == null || format in formats)
        val field = OpenCodeField(
            key, type, text("title") ?: key, text("description"), flag("required"), options, flag("custom"),
            conditions, row["default"], min, max, text("pattern")?.let(::parsePattern),
            format, text("placeholder") ?: format ?: text("pattern"),
        )
        require(field.initial == null || field.valid(field.initial))
        seen[key] = field
    }
    seen.values.toList()
}.getOrNull()

internal data class OpenCodeDraft(val value: Any? = null, val custom: String? = null)

internal data class OpenCodeAnswers(
    val drafts: Map<String, OpenCodeDraft>,
    val invalid: Set<String>,
    val tooLarge: Boolean,
    val payload: Map<String, Any?>?,
)

internal fun evaluateOpenCodeForm(
    fields: List<OpenCodeField>,
    previous: Map<String, OpenCodeDraft> = emptyMap(),
): OpenCodeAnswers {
    val drafts = linkedMapOf<String, OpenCodeDraft>()
    val answers = linkedMapOf<String, Any>()
    val invalid = mutableSetOf<String>()
    for (field in fields) {
        val visible = field.conditions.all { rule ->
            val value = answers[rule.key] ?: return@all false
            val same = if (value is Number && rule.value is Number) {
                value.toDouble() == rule.value.toDouble()
            } else value == rule.value
            same == rule.equal
        }
        if (!visible) continue
        val draft = previous[field.key] ?: OpenCodeDraft(
            field.initial ?: if (field.type == "multiselect" && field.required && field.min == 0.0) emptyList<String>() else null,
        )
        drafts[field.key] = draft
        val raw = draft.value
        val value = when {
            field.type == "multiselect" && field.custom && !draft.custom.isNullOrEmpty() ->
                (raw as? List<*>).orEmpty() + draft.custom.lines().filter { it.isNotEmpty() }
            raw is String && field.type in setOf("integer", "number") -> when {
                raw.isBlank() -> null
                raw.length > 512 || !numeric.matches(raw) -> raw
                else -> runCatching {
                    val decimal = raw.toBigDecimal()
                    require(decimal.scale() in -512..1024)
                    if (field.type == "integer") decimal.longValueExact()
                    else decimal.toDouble().also { require(it != 0.0 || decimal.signum() == 0) }
                }.getOrNull() ?: raw
            }
            else -> raw
        }
        if (value == null && !field.required) continue
        if (value == null || !field.valid(value)) invalid.add(field.key)
        else answers[field.key] = value
    }
    val payload = mapOf("answers" to answers)
    val tooLarge = JSONObject(payload).toString().toByteArray().size > 65536
    return OpenCodeAnswers(drafts, invalid, tooLarge, payload.takeIf { invalid.isEmpty() && !tooLarge })
}
