package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.OpenCodeCatalogQuery
import com.agentsanywhere.app.api.OpenCodeScope
import com.agentsanywhere.app.api.openCodeDelivery
import com.agentsanywhere.app.api.openCodeModelLabel
import java.io.File
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class OpenCodeClientCasesTest {
    private fun load(path: String): JSONObject {
        val file = sequenceOf(".", "..", "../..").map { File(it, "contracts/$path") }.first(File::isFile)
        return JSONObject(file.readText(Charsets.UTF_8))
    }

    private val cases = load("opencode/aa-client-cases.json")

    private fun rows(name: String) = cases.getJSONArray(name).let { array ->
        (0 until array.length()).map(array::getJSONObject)
    }

    @Test fun projectScopeVariantPathAndDeliveryMatchWebAndWindows() {
        val source = cases.getJSONObject("scope")
        val scope = OpenCodeScope(source.getString("connectorId"), source.getString("runtimeId"), source.getString("cwd"))
        val query = OpenCodeCatalogQuery(scope, "model")
        val options = query.parse(cases)
        assertEquals(2, options.size)
        options.forEach { assertEquals(it.displayName, openCodeModelLabel(it.selectionId)) }
        for (other in listOf(scope.copy(cwd = scope.cwd + "/other"), scope.copy(runtimeId = "rti_other"))) {
            assertTrue(runCatching { query.copy(scope = other).parse(cases) }.isFailure)
        }
        rows("input").forEach { row ->
            val text = row.getString("text")
            val expected = if (row.getBoolean("command")) OpenCodeInput.Command else OpenCodeInput.Message
            assertEquals(text, expected, openCodeInput(text, prepared = false, hasAttachments = false))
        }
        rows("delivery").forEach { row ->
            assertEquals(row.getString("outcome"), openCodeDelivery(row.optJSONObject("reply")).name.lowercase())
        }
    }

    @Test fun typedAnswersKeepZeroFalseArraysAndConditionalOmission() {
        val schema = load("protocol/1.0/fixtures/valid/typed-form/mixed.json")
        val fields = requireNotNull(parseOpenCodeForm(schema.toMap()))
        rows("forms").forEach { row ->
            val drafts = row.getJSONObject("drafts").toMap().mapValues { OpenCodeDraft(it.value) }
            val answer = evaluateOpenCodeForm(fields, drafts).payload
            assertEquals(row.optJSONObject("payload")?.toMap(), answer)
        }
    }
}
