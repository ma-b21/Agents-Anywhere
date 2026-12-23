package com.agentsanywhere.app.api

import com.agentsanywhere.app.feature.auth.*
import com.sun.net.httpserver.HttpServer
import java.io.EOFException
import java.io.IOException
import java.net.ConnectException
import java.net.InetSocketAddress
import java.net.SocketException
import java.net.SocketTimeoutException
import java.util.concurrent.CopyOnWriteArrayList
import javax.net.ssl.SSLException
import org.junit.Assert.*
import org.junit.Test

class SessionSnapshotReconnectTest {
    private val snapshot = """{"session":{"id":"s","connectorId":"c","runtime":"opencode"}}"""

    private fun exercise(
        responses: List<Int>,
        auth: Login? = null,
        onRequest: (Int) -> Unit = {},
        action: (SessionsApi, String) -> Unit,
    ): List<String> {
        val calls = CopyOnWriteArrayList<String>()
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        server.createContext("/") { exchange ->
            exchange.use {
                exchange.requestBody.readBytes()
                calls += "${exchange.requestMethod} ${exchange.requestURI}"
                onRequest(calls.size)
                val status = responses.getOrElse(calls.size - 1) { 500 }
                if (status == -1) {
                    exchange.sendResponseHeaders(503, 10)
                    return@createContext
                }
                if (status != 0) {
                    val body = snapshot.toByteArray()
                    exchange.sendResponseHeaders(status, body.size.toLong())
                    exchange.responseBody.write(body)
                }
            }
        }
        server.start()
        return try {
            val origin = "http://127.0.0.1:" + server.address.port
            auth?.snapshot = NativeAuthSnapshot(
                origin, "test", "u", "member", refreshToken = "r", sessionId = "sid", refreshAtMs = Long.MAX_VALUE,
            )
            action(SessionsApi(ApiClient(sessionAuth = auth?.coordinator)), origin)
            calls.toList()
        } finally {
            server.stop(0)
        }
    }

    private class Login : NativeAuthStorage, NativeAuthTransport {
        @Volatile var snapshot: NativeAuthSnapshot? = null
        var refreshes = 0
        val coordinator = NativeAuthCoordinator(this, this, { it is ApiException && it.statusCode == 401 }, {})
        override fun readSnapshot() = snapshot
        override fun replace(expected: NativeAuthSnapshot, replacement: NativeAuthSnapshot): Boolean {
            if (snapshot != expected) return false
            snapshot = replacement
            return true
        }
        override fun clear(expected: NativeAuthSnapshot): Boolean {
            if (snapshot != expected) return false
            snapshot = null
            return true
        }
        override fun refresh(snapshot: NativeAuthSnapshot, attempt: String): RenewableCredentials {
            refreshes++
            return RenewableCredentials("fresh", "r2", "sid", "u", 3600, 2)
        }
        override fun upgrade(snapshot: NativeAuthSnapshot, attempt: String) = error("not expected")
        override fun logout(snapshot: NativeAuthSnapshot) = Unit
    }

    @Test fun aDisconnectedReadCannotCrossLogoutOrAnotherLoginWithTheSameToken() {
        for (logout in listOf(true, false)) {
            val login = Login()
            val calls = exercise(listOf(0, 200), login, onRequest = {
                login.snapshot = if (logout) null else login.snapshot!!.copy(loginGeneration = "new")
            }) { api, url ->
                assertThrows(LoginContextChanged::class.java) { api.getSessionSnapshot(url, "test", "s") }
            }
            assertEquals(1, calls.size)
            assertEquals(0, login.refreshes)
        }
    }

    @Test fun refreshingDoesNotResetTheOneReconnectBudget() {
        for (sequence in listOf(listOf(0, 401, 0, 200), listOf(401, 0, 0, 200))) {
            val login = Login()
            val calls = exercise(sequence, login) { api, url ->
                assertThrows(ApiException::class.java) { api.getSessionSnapshot(url, "test", "s") }
            }
            assertEquals(3, calls.size)
            assertEquals(1, login.refreshes)
        }
    }

    @Test fun interruptedResponseAfterHeadersIsNotReplayed() {
        val calls = exercise(listOf(-1, 200)) { api, url ->
            assertThrows(ApiException::class.java) { api.getSessionSnapshot(url, "test", "s") }
        }
        assertEquals(1, calls.size)
    }

    @Test fun droppedSnapshotReadReopensOnceWithoutChangingTheScope() {
        val calls = exercise(listOf(0, 200)) { api, url ->
            assertEquals("s", api.getSessionSnapshot(url, "test", "s", limit = 32).session.id)
        }
        assertEquals(List(2) { "GET /api/v2/sessions/s/snapshot?limit=32" }, calls)
    }

    @Test fun repeatedDisconnectAndHttpFailuresStop() {
        for ((statuses, count) in listOf(listOf(0, 0) to 2, listOf(401) to 1, listOf(503) to 1)) {
            val calls = exercise(statuses) { api, url ->
                val error = assertThrows(ApiException::class.java) { api.getSessionSnapshot(url, "test", "s") }
                if (statuses.first() != 0) assertEquals(statuses.first(), error.statusCode)
            }
            assertEquals(count, calls.size)
        }
    }

    @Test fun writingAndOtherReadRequestsDoNotReplayAfterDisconnect() {
        val calls = exercise(listOf(0, 0, 0)) { api, url ->
            assertThrows(ApiException::class.java) { api.sendSessionMessage(url, "test", "s", "work", "m") }
            assertThrows(ApiException::class.java) { api.steerSession(url, "test", "s", "adjust", "m2") }
            assertThrows(ApiException::class.java) { api.getSessionRuntimeState(url, "test", "s") }
        }
        assertEquals(listOf(
            "POST /api/v2/sessions/s/runtime/messages",
            "POST /api/v2/sessions/s/runtime/steer",
            "GET /api/v2/sessions/s/runtime/state",
        ), calls)
    }

    @Test fun reconnectOnlyAfterTransientLoss() {
        for (cause in listOf(SocketException(), EOFException(), IOException(EOFException()))) {
            assertTrue(cause.isDisconnectedRead())
        }
        for (cause in listOf(SocketTimeoutException(), ConnectException(), SSLException("test"), IOException("cancelled"))) {
            assertFalse(cause.isDisconnectedRead())
        }
    }
}
