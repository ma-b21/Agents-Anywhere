package com.agentsanywhere.app.api

import com.agentsanywhere.app.feature.auth.AuthSessionReader
import com.agentsanywhere.app.feature.auth.NativeAuthSnapshot
import com.agentsanywhere.app.feature.devices.DeviceRuntimeList
import com.agentsanywhere.app.feature.devices.DeviceRuntimeManagementState
import com.agentsanywhere.app.feature.devices.openCodeInstanceName
import com.agentsanywhere.app.feature.devices.toDeviceRuntime
import com.agentsanywhere.app.feature.sessiondetail.SessionDetailController
import com.agentsanywhere.app.feature.sessiondetail.SessionDetailState
import com.agentsanywhere.app.feature.sessiondetail.SessionRuntimeStatus
import com.agentsanywhere.app.feature.sessiondetail.openCodeActions
import com.agentsanywhere.app.feature.sessions.ProjectSessionStatusFilter
import com.agentsanywhere.app.feature.sessions.SessionsController
import com.agentsanywhere.app.feature.sessions.SessionsState
import com.agentsanywhere.app.feature.sessions.mergedWithRefresh
import com.agentsanywhere.app.feature.sessions.projectHasVisibleSessions
import com.sun.net.httpserver.HttpServer
import java.net.InetSocketAddress
import java.util.concurrent.CopyOnWriteArrayList
import kotlinx.coroutines.runBlocking
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class OpenCodeDashboardTest {
    private fun auth(origin: String) = object : AuthSessionReader {
        override fun readServerUrl() = origin
        override fun readAccessToken() = "example"
        override fun readSnapshot() = NativeAuthSnapshot(origin, "example", "u", "user")
    }
    private val descriptor = """{"connectorId":"c","runtimeType":"opencode","present":true,"available":false,"schema":{"type":"object"},"maxInstances":1}"""
    private val types = """{"connectorId":"c","runtimeTypes":[$descriptor]}"""

    private fun withApi(
        respond: (String) -> Pair<Int, String>,
        verify: (String, List<String>) -> Unit,
    ) {
        val requests = CopyOnWriteArrayList<String>()
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            val path = exchange.requestURI.toString().removePrefix("/api/v2")
            requests.add(exchange.requestMethod + " " + path)
            val (status, body) = respond(path)
            val bytes = body.toByteArray()
            exchange.responseHeaders.set("Content-Type", "application/json")
            exchange.sendResponseHeaders(status, bytes.size.toLong())
            exchange.responseBody.use { it.write(bytes) }
        }
        server.start()
        try {
            verify("http://127.0.0.1:" + server.address.port, requests)
        } finally {
            server.stop(0)
        }
    }

    @Test fun homeLoadsProjectsBeyondFirstPageEvenWhenSidebarCountsLag() {
        val first = (1..100).joinToString(",") { """{"id":"s$it","connectorId":"c","runtime":"codex"}""" }
        val oc = """{"id":"oc","projectId":"p","connectorId":"c","runtimeType":"opencode","runtimeId":"rti_one","runtimeName":"OpenCode"}"""
        withApi({ path ->
            200 to when (path) {
                "/sessions/list" -> """{"sessions":[$first,$oc,{"id":"old","connectorId":"c","archived":true}]}"""
                "/projects" -> """{"projects":[{"id":"p","name":"Work","workspacePath":"/work","connectorId":"c","userId":"u","sidebarSessionCounts":{"active":0,"archived":0}}]}"""
                "/connectors" -> """{"connectors":[{"id":"c","name":"Laptop","status":"online"}]}"""
                else -> "{}"
            }
        }) { origin, requests ->
            val controller = SessionsController(SessionsApi(), DevicesApi(), FilesApi(), auth(origin))
            val loaded = runBlocking { controller.loadSessions().getOrThrow() }
            val state = SessionsState().mergedWithRefresh(loaded, 1)
            assertEquals(101, state.sessions.size)
            assertEquals("old", state.archivedSessions.single().id)
            assertFalse(state.activeHasMore || state.archivedHasMore)
            val session = state.sessions.single { it.projectId == "p" }
            assertEquals("rti_one", session.runtimeId)
            assertEquals("OpenCode", session.runtimeContextLabel)
            assertTrue(projectHasVisibleSessions(state.projects.single(), state.sessions, ProjectSessionStatusFilter.Active))
            assertFalse(projectHasVisibleSessions(state.projects.single(), state.sessions, ProjectSessionStatusFilter.Archived))
            assertEquals(listOf("GET /sessions/list", "GET /connectors", "GET /projects"), requests)
        }
    }

    @Test fun controlViewCanSendWhileTheNoticeSnapshotIsNotYetSealed() {
        val scope = """"runtime":"opencode","runtimeId":"rti_one","sessionId":"s""""
        withApi({ path ->
            when (path) {
                "/sessions/s/runtime/state" -> 200 to """{"state":{$scope,"status":"idle","metadata":{"blockingPending":false,"activityCalibrated":true,"stateCalibrated":true}}}"""
                "/sessions/s/runtime/capabilities" -> 200 to """{"connectorId":"c","capabilitySet":{"revision":1,"capabilities":[{$scope,"scope":"session","capabilityId":"session.send_message","supported":true,"available":true,"allowed":true}]}}"""
                "/sessions/s/runtime/notices" -> 502 to """{"detail":{"code":"notice_snapshot_not_ready","message":"Not ready"}}"""
                else -> 404 to "{}"
            }
        }) { origin, requests ->
            val controller = SessionDetailController(SessionsApi(), auth(origin))
            val fresh = runBlocking { controller.refreshRuntimeLiveDomains("s", SessionDetailState()) }
            assertEquals("notice_snapshot_not_ready", fresh.notices.errorCode)
            assertFalse(fresh.notices.isLoaded)
            assertNotNull(fresh.openCodeActions("s", "rti_one", SessionRuntimeStatus.Idle))
            assertNull(fresh.openCodeActions("s", "rti_other", SessionRuntimeStatus.Idle))
            assertEquals(3, requests.size)
        }
    }

    @Test fun newInstanceNamesAreCheckedAgainstOtherAgents() {
        val names = listOf("Work", "Remote Agent")
        assertEquals("开发 OpenCode", openCodeInstanceName("  开发  OpenCode  ", names))
        for (name in listOf("  ", "wOrK", "Ｗｏｒｋ", "remote   Agent", "a\nb", "x".repeat(129))) {
            assertNull(openCodeInstanceName(name, names))
        }
    }

    @Test fun oldServerKeepsBothCursorsAndServerErrorsAreNotSilenced() {
        withApi({ path ->
            if (path == "/sessions/list") 404 to "{}"
            else 200 to """{"sessions":[],"hasMore":true,"nextCursor":"${if ("archived=true" in path) "old" else "new"}"}"""
        }) { origin, requests ->
            val result = SessionsApi().listSessionInventory(origin, "example")
            assertEquals(RemoteSessionPageInfo(true, "new"), result.activePage)
            assertEquals(RemoteSessionPageInfo(true, "old"), result.archivedPage)
            assertEquals(3, requests.size)
        }
        withApi({ 503 to "{}" }) { origin, requests ->
            val error = runCatching { SessionsApi().listSessionInventory(origin, "example") }.exceptionOrNull()
            assertEquals(503, (error as ApiException).statusCode)
            assertEquals(listOf("GET /sessions/list"), requests)
        }
    }

    @Test fun onlyReportedConfigurableTypesEnableAddingOnTheirOwnDevice() {
        assertTrue(JSONObject(types).supportsOpenCode("c"))
        assertTrue(runCatching { JSONObject(types).supportsOpenCode("elsewhere") }.isFailure)
        for (invalid in listOf(
            "", descriptor.replace("opencode", "codex"), descriptor.replace("true", "false"),
            descriptor.replace("\"c\"", "\"elsewhere\""), descriptor.replace("{\"type\":\"object\"}", "null"),
            descriptor.replace(":1}", ":0}"),
        )) {
            assertFalse(JSONObject(types.replace(descriptor, invalid)).supportsOpenCode("c"))
        }
    }

    @Test fun refreshDiscoversTypesAndKeepsTheSameInstanceWhenUnconfigured() {
        withApi({ path ->
            200 to if (path.endsWith("/runtimes")) {
                """{"connectorId":"c","runtimes":[{"runtimeId":"rti_reuse","runtimeType":"opencode","present":true,"configured":false,"schema":{"type":"object"}}]}"""
            } else types
        }) { origin, requests ->
            val api = DevicesApi()
            assertTrue(api.supportsOpenCode(origin, "example", "c", refresh = false))
            assertTrue(api.supportsOpenCode(origin, "example", "c", refresh = true))
            val current = api.listDeviceRuntimes(origin, "example", "c").runtimes.single().toDeviceRuntime()
            val loaded = DeviceRuntimeManagementState().replace(DeviceRuntimeList("c", listOf(current), null, true))
            assertTrue(loaded.canConfigureOpenCode)
            assertFalse(loaded.openCodeInstance!!.configured)
            assertEquals("rti_reuse", loaded.openCodeInstance!!.id)
            assertTrue(loaded.copy(openCodeSupported = null).canConfigureOpenCode)
            assertFalse(loaded.copy(openCodeSupported = false).canConfigureOpenCode)
            assertNull(loaded.copy(connectorId = "elsewhere").openCodeInstance)
            assertEquals(listOf("GET /connectors/c/runtime-types", "POST /connectors/c/runtime-types/discover",
                "GET /connectors/c/runtimes"), requests)
        }
    }
}
