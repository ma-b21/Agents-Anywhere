package com.agentsanywhere.app.feature.sessiondetail

import com.agentsanywhere.app.api.OpenCodeCatalogQuery
import com.agentsanywhere.app.api.OpenCodeChoice
import com.agentsanywhere.app.api.OpenCodeScope
import com.agentsanywhere.app.api.openCodeModelRef
import com.agentsanywhere.app.feature.sessions.NewSessionSelections
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class OpenCodeModelChoicesTest {
    private val scope = OpenCodeScope("device", "local", cwd = "/projects/chat")

    private fun choice(provider: String, id: String, variant: String? = null): OpenCodeChoice {
        val encoded = JSONArray().put(provider).put(id).put(variant ?: JSONObject.NULL)
        return OpenCodeChoice(
            "opencode-model:$encoded",
            listOfNotNull("Atlas · Flash", provider, variant).joinToString(" · "),
        )
    }

    @Test fun sameTitleAndDifferentProvidersOrIdsRemainSeparate() {
        val base = choice("relay", "lab/chat").copy(projectDefault = true)
        val high = choice("relay", "lab/chat", "high")
        val sameName = choice("vendor", "lab/chat")
        val alias = choice("relay", "different")
        val groups = openCodeModelGroups(listOf(base, sameName, high, alias))
        assertEquals(listOf("relay/lab/chat", "vendor/lab/chat", "relay/different"), groups.map { it.key.fullName })
        assertEquals("Atlas · Flash", groups.first().title)
        assertEquals(listOf(null, "high"), groups.first().options.map { it.name })
        assertTrue(groups.first().projectDefault)
        assertFalse(groups[1].projectDefault)
        val selected = groups.first().options.last().selectionId
        assertEquals(high.selectionId, selected)
        assertEquals(high.selectionId, NewSessionSelections(model = selected).toMap()["model"])
        assertEquals("plan · relay/lab/chat · high", openCodeSelectionSummary("plan", selected))
    }

    @Test fun variantOnlyQueryDoesNotInventDefaultOrRewriteTheId() {
        val match = choice("本地", "测试", "medium")
        val group = openCodeModelGroups(listOf(match)).single()
        assertEquals("Atlas · Flash", group.title)
        assertEquals("medium", group.options.single().name)
        assertEquals(match.selectionId, group.options.single().selectionId)
        assertEquals("本地/测试 · medium", openCodeSelectionSummary(null, match.selectionId))
        assertEquals("", openCodeSelectionSummary(null, null))
        assertEquals("build", openCodeSelectionSummary("build", null))
    }

    @Test fun honorsProjectHintWithoutChoosingAnUnconfirmedOrDisabledModel() {
        val first = choice("project", "chat")
        val rows = JSONArray()
        listOf(first, choice("other", "chat"), choice("disabled", "chat")).forEachIndexed { i, option ->
            rows.put(JSONObject().put("selectionId", option.selectionId)
                .put("displayName", option.displayName)
                .put("metadata", JSONObject().put("enabled", i != 2)
                    .put("projectDefault", if (i == 0) true else "true")))
        }
        val json = JSONObject().put("catalog", JSONObject().put("runtime", "opencode")
            .put("runtimeId", scope.runtimeId).put("context", JSONObject().put("cwd", scope.cwd))
            .put("models", rows))
        val query = OpenCodeCatalogQuery(scope, "model", "project/chat")
        val models = openCodeModelGroups(query.parse(json))
        assertEquals(listOf(true, false), models.map { it.projectDefault })
        assertEquals(first.selectionId, models.first().options.single().selectionId)
        assertTrue(NewSessionSelections().toMap().isEmpty())
        assertTrue(query.path().contains("query=project%2Fchat"))
        assertTrue(runCatching { query.copy(scope = scope.copy(cwd = "/different")).parse(json) }.isFailure)
    }

    @Test fun invalidChoicesNeverShowAsASelectableModel() {
        listOf("plain", "opencode-model:[1,2,null]", "opencode-model:[\"p\",\"m\",false]",
            "opencode-model:[\"\",\"id\",null]").forEach { id ->
            assertNull(openCodeModelRef(id))
            assertTrue(openCodeModelGroups(listOf(OpenCodeChoice(id, "bad"))).isEmpty())
        }
    }
}
