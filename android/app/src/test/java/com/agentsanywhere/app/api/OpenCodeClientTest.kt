package com.agentsanywhere.app.api

import com.agentsanywhere.app.feature.sessions.NewSessionSelections
import com.sun.net.httpserver.HttpServer
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.net.InetSocketAddress
import java.util.concurrent.CopyOnWriteArrayList

class OpenCodeClientTest {
    private val scope = OpenCodeScope("c", "named", cwd = "D:/工程 A&b")
    private val model = """opencode-model:["local","coder","high"]"""
    private val catalog = """{"catalog":{"runtime":"opencode","runtimeId":"named","context":{"cwd":"D:/工程 A&b"},"agents":[
        {"selectionId":"plan","displayName":"Plan"},{"selectionId":"gone","metadata":{"enabled":false}},{"selectionId":"plan"}
    ]}}"""

    @Test fun catalogRequiresMatchingRuntimeAndContextAndEncodesQueries() {
        val query = OpenCodeCatalogQuery(scope, "agent", " a&? ", refresh = true)
        assertEquals("/connectors/c/runtimes/named/catalogs/agent?limit=200&cwd=D%3A%2F%E5%B7%A5%E7%A8%8B%20A%26b&query=a%26%3F&refresh=true", query.path())
        assertEquals(listOf(OpenCodeChoice("plan", "Plan")), query.parse(JSONObject(catalog)))
        listOf("opencode", "named", "工程").forEach {
            assertTrue(runCatching { query.parse(JSONObject(catalog.replace(it, "wrong"))) }.isFailure)
        }
        val sessionQuery = OpenCodeCatalogQuery(scope.copy(cwd = null, sessionId = "sess"), "agent")
        assertEquals("/sessions/sess/runtime/catalogs/agent?limit=200", sessionQuery.path())
        assertTrue(runCatching { sessionQuery.parse(JSONObject(catalog)) }.isFailure)
        val response = JSONObject(catalog)
        response.getJSONObject("catalog").getJSONObject("context").put("sessionId", "sess")
        assertEquals("plan", sessionQuery.parse(response).single().selectionId)
        assertTrue(runCatching { query.parse(response) }.isFailure)
        assertEquals("coder · high", openCodeModelLabel(model))
        assertNull(openCodeModelLabel("unknown"))
    }

    @Test fun deliveryAcceptsConnectorResultWithoutOkAndRequiresActualConfirmation() {
        val ack = JSONObject("""{"created":true,"accepted":true,"deliveryStatus":"accepted"}""")
        assertEquals(OpenCodeDelivery.Accepted, openCodeDelivery(ack))
        assertEquals(OpenCodeDelivery.Unknown, openCodeDelivery(ack.put("ok", false)))
        assertEquals(OpenCodeDelivery.Rejected, openCodeDelivery(ack.put("deliveryStatus", "rejected")))
        assertEquals(OpenCodeDelivery.Unknown, openCodeDelivery(JSONObject().put("ok", true)))
        assertEquals(OpenCodeDelivery.Unknown, openCodeDelivery(null))
    }

    @Test fun multiSegmentUnixPathsAreNotSlashCommands() {
        assertTrue(isOpenCodePath("  /home/me/例子 测试"))
        assertFalse(isOpenCodePath("/unknown test /tmp/file"))
        assertFalse(isOpenCodePath("/compact"))
    }

    @Test fun sendsOnlyAuthenticatedFeatureHeaderAndPreservesTypedPayloads() {
        data class Call(val method: String, val path: String, val feature: String?, val body: JSONObject)
        val calls = CopyOnWriteArrayList<Call>()
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            val path = exchange.requestURI.path
            val input = exchange.requestBody.bufferedReader().use { it.readText() }
            calls.add(Call(exchange.requestMethod, path, exchange.requestHeaders.getFirst("X-AA-Client-Features"),
                JSONObject(input.ifEmpty { "{}" })))
            val json = when {
                path.endsWith("/agent") -> catalog
                path.endsWith("/commands") && "cmd_good" in input -> """{"ok":true,"command":"compact","result":{"deliveryStatus":"accepted"}}"""
                path.endsWith("/commands") && "cmd_rejected" in input -> """{"ok":false,"command":"compact","code":"opencode_command_rejected","result":{"deliveryStatus":"rejected"}}"""
                path.endsWith("/commands") && "cmd_mismatch" in input -> """{"ok":false,"command":"compact","code":"opencode_command_rejected","result":{"deliveryStatus":"unknown"}}"""
                path.endsWith("/steer") -> """{"ok":true,"result":{"accepted":true,"steered":true}}"""
                else -> """{"ok":true}"""
            }.toByteArray()
            exchange.responseHeaders.set("Content-Type", "application/json")
            exchange.sendResponseHeaders(200, json.size.toLong())
            exchange.responseBody.use { it.write(json) }
        }
        server.start()
        try {
            val origin = "http://127.0.0.1:" + server.address.port
            val client = ApiClient()
            val api = SessionsApi(client)
            client.getJson(origin, "/public")
            val choices = api.openCodeCatalog(origin, "example", OpenCodeCatalogQuery(scope, "agent"))
            assertEquals("plan", choices.single().selectionId)
            val selection = NewSessionSelections(agent = "plan", model = model).toMap()
            assertTrue(api.sendSessionMessage(origin, "example", "s", "hello", "m1", selections = selection).ok)
            assertTrue(api.steerSession(origin, "example", "s", "more", "m2").ok)
            val answers = mapOf("enabled" to false, "limit" to 0, "kinds" to listOf("one", "two"))
            assertTrue(api.respondRuntimeNotice(origin, "example", "s", "card", "submit", mapOf("answers" to answers)).ok)
            assertTrue(api.executeSessionRuntimeCommand(origin, "example", "s", "compact", raw = "/compact", clientCommandId = "cmd_good").ok)
            assertTrue(runCatching {
                api.executeSessionRuntimeCommand(origin, "example", "s", "compact", raw = "/compact", clientCommandId = "cmd_bad")
            }.isFailure)
            assertTrue(runCatching {
                api.executeSessionRuntimeCommand(origin, "example", "s", "compact", clientCommandId = "cmd_rejected")
            }.exceptionOrNull() is OpenCodeCommandRejected)
            assertFalse(api.executeSessionRuntimeCommand(origin, "example", "s", "compact", clientCommandId = "cmd_mismatch").ok)
            assertEquals(9, calls.size)
            assertEquals("cmd_good", calls[5].body.getString("clientCommandId"))
            assertNull(calls[0].feature)
            assertTrue(calls.drop(1).all { it.feature == "opencode-ui-v1" })
            assertEquals("POST", calls[2].method)
            assertEquals(selection, calls[2].body.getJSONObject("selections").toMap())
            assertEquals("/api/v2/sessions/s/runtime/steer", calls[3].path)
            assertEquals("m2", calls[3].body.getString("clientMessageId"))
            assertFalse(calls[3].body.has("selections"))
            assertEquals(answers, calls[4].body.getJSONObject("input").getJSONObject("answers").toMap())
        } finally {
            server.stop(0)
        }
    }
}
