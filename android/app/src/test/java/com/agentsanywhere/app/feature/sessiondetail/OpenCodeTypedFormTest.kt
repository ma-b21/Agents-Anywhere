package com.agentsanywhere.app.feature.sessiondetail

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class OpenCodeTypedFormTest {
    private fun parse(vararg fields: String) = parseOpenCodeForm(
        mapOf("component" to "typedForm", "version" to 1L, "fields" to fields.map { JSONObject(it).toMap() }),
    )

    @Test fun requiredEmptyMultiSelectIsAnAnswerButOptionalAbsenceIsOmitted() {
        val fields = requireNotNull(parse(
            """{"key":"a","type":"multiselect","required":true,"options":[],"minItems":0}""",
            """{"key":"b","type":"multiselect","required":false,"options":[]}""",
        ))
        assertEquals(mapOf("a" to emptyList<String>()), evaluateOpenCodeForm(fields).payload?.get("answers"))
    }

    private val toggle = """{"key":"show","type":"boolean","required":true,"default":false}"""
    private val count = """{"key":"n","type":"integer","minimum":-1,"maximum":2,"required":true,"default":0}"""

    @Test fun conditionsUseFalseAndZeroAndDropInactiveDrafts() {
        val fields = requireNotNull(parse(
            toggle, count,
            """{"key":"text","type":"string","default":"first","when":[{"key":"show","op":"eq","value":false},{"key":"n","op":"neq","value":1}]}""",
            """{"key":"child","type":"boolean","default":true,"when":[{"key":"text","op":"neq","value":"no"}]}""",
        ))
        val initial = evaluateOpenCodeForm(fields)
        assertEquals(mapOf("show" to false, "n" to 0, "text" to "first", "child" to true), initial.payload?.get("answers"))
        val edited = initial.drafts + ("text" to OpenCodeDraft("second"))
        val inactive = evaluateOpenCodeForm(fields, edited + ("n" to OpenCodeDraft("1")))
        assertEquals(setOf("show", "n"), inactive.drafts.keys)
        assertEquals(mapOf("show" to false, "n" to 1L), inactive.payload?.get("answers"))
        val restored = evaluateOpenCodeForm(fields, inactive.drafts + ("n" to OpenCodeDraft("0")))
        assertEquals("first", restored.drafts["text"]?.value)
        assertFalse("child" in evaluateOpenCodeForm(fields, edited + ("show" to OpenCodeDraft(true))).drafts)
    }

    @Test fun unknownHiddenDuplicateAndUnsafeDefinitionsReturnToNative() {
        assertNull(parse("""{"key":"secret","type":"string","hidden":true}"""))
        assertNull(parse("""{"key":"url","type":"link"}"""))
        assertNull(parse(toggle, toggle))
        assertNull(parse("""{"key":"foo","type":"string","when":[{"key":"missing","op":"eq","value":1}]}"""))
        assertNull(parse("""{"key":"v","type":"string","pattern":"(a+)+"}"""))
        assertNull(parse("""{"key":"v","type":"integer","default":0.5}"""))
        assertNull(parse("""{"key":"constructor","type":"string"}"""))
        assertNull(parseOpenCodeForm(mapOf("component" to "typedForm", "version" to 2)))
    }

    @Test fun optionalOmissionIsDifferentFromExplicitEmpty() {
        val fields = requireNotNull(parse("""{"key":"optional","type":"string","default":"filled"}""",
            """{"key":"text","type":"string","required":true}"""))
        assertNull(evaluateOpenCodeForm(fields).payload)
        val result = evaluateOpenCodeForm(fields, mapOf("text" to OpenCodeDraft(""), "optional" to OpenCodeDraft()))
        assertEquals(mapOf("text" to ""), result.payload?.get("answers"))
    }

    @Test fun numbersRejectOutOfRangeNonfiniteOrFractionalIntegers() {
        val fields = requireNotNull(parse(count))
        fun payload(v: String) = evaluateOpenCodeForm(fields, mapOf("n" to OpenCodeDraft(v))).payload
        listOf("-1", "0", "1.0", "2").forEach { assertNotNull(it, payload(it)) }
        listOf("", "2.2", "0.9", "-2", "3", "1e500", "1e-999", "1.0000000000000001", "NaN", "Infinity", "1f").forEach { assertNull(it, payload(it)) }
    }

    @Test fun customChoicesKeepPrefixesAndRejectDuplicateOrExtraItems() {
        val options = """[{"value":"a","label":"A"}]"""
        val fields = requireNotNull(parse(
            """{"key":"mode","type":"string","custom":true,"options":$options}""",
            """{"key":"many","type":"multiselect","required":true,"custom":true,"options":$options,"minItems":2,"maxItems":2}""",
        ))
        fun answers(extra: String) = evaluateOpenCodeForm(fields, mapOf(
            "mode" to OpenCodeDraft("a", "a"), "many" to OpenCodeDraft(listOf("a"), extra),
        ))
        assertEquals("a", answers("b").drafts["mode"]?.custom)
        assertEquals(mapOf("mode" to "a", "many" to listOf("a", "原创")), answers("原创").payload?.get("answers"))
        listOf("", "a", "b\nc").forEach { assertNull(answers(it).payload) }
    }

    @Test fun limitedPatternFormatsAndUtf8Budget() {
        val fields = requireNotNull(parse(
            """{"key":"v","type":"string","pattern":"^[a-z0-9]{2,4}$"}""",
            """{"key":"d","type":"string","format":"date"}""",
            """{"key":"e","type":"string","format":"email"}""",
            """{"key":"u","type":"string","maxLength":1}""",
        ))
        val good = mapOf("v" to "a2", "d" to "2024-02-29", "e" to "a@example.com", "u" to "🥝")
        val bad = mapOf("v" to "A", "d" to "2023-02-29", "e" to "a..b@example.com", "u" to "🥝🥝")
        assertNotNull(evaluateOpenCodeForm(fields, good.mapValues { OpenCodeDraft(it.value) }).payload)
        assertEquals(bad.keys, evaluateOpenCodeForm(fields, bad.mapValues { OpenCodeDraft(it.value) }).invalid)
        val large = requireNotNull(parse("""{"key":"x","type":"string"}""", """{"key":"y","type":"string"}"""))
        val draft = OpenCodeDraft("中".repeat(12000))
        val excess = evaluateOpenCodeForm(large, mapOf("x" to draft, "y" to draft))
        assertTrue(excess.tooLarge)
        assertNull(excess.payload)
    }
}
