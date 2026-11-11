package com.agentsanywhere.app.feature.realtime

import com.agentsanywhere.app.api.*
import com.agentsanywhere.app.feature.auth.AuthSessionReader
import com.agentsanywhere.app.feature.auth.NativeAuthSnapshot
import java.util.concurrent.CompletableFuture
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import kotlinx.coroutines.*
import okhttp3.*
import okio.ByteString
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

/** Real controller + real parser, with only HTTP/WS transport in memory. No
 * sockets, servers, credentials, SDK or OpenCode process are used.
 */
class SessionRealtimeSequenceTest {
    private fun wire(seq: Any, type: String = "timeline.item_updated") = JSONObject()
        .put("protocolVersion", "1.0").put("eventId", "$type-$seq").put("sequence", seq)
        .put("cursor", "seq:$seq").put("sessionId", "session").put("type", type)
        .put("payload", JSONObject())

    private class MemorySocket : WebSocket {
        override fun request() = Request.Builder().url("https://unit.invalid/").build()
        override fun queueSize() = 0L
        override fun send(text: String) = error("No sends allowed")
        override fun send(bytes: ByteString) = error("No sends allowed")
        override fun close(code: Int, reason: String?) = true
        override fun cancel() = Unit
    }

    private inner class MemoryTransport(val firstFrames: List<String>, val parser: RealtimeApi = RealtimeApi()) : RealtimeTransport by parser {
        val opens = AtomicInteger()
        val secondOpen = CompletableDeferred<Unit>()
        val recoveryStarted = CompletableDeferred<String>()
        val recoveryResponse = CompletableFuture<JSONObject>()
        val cancelRecovery = AtomicBoolean(false)
        override fun createSessionTicket(serverUrl: String, authorizationToken: String, clientId: String, sessionId: String) = RemoteWsTicket("test", "", "")
        override fun sessionWebSocketUrl(serverUrl: String, sessionId: String, ticket: String) = "https://unit.invalid/"
        override fun openWebSocket(url: String, listener: WebSocketListener): WebSocket {
            val socket = MemorySocket()
            val response = Response.Builder().request(socket.request()).protocol(Protocol.HTTP_1_1).code(101).message("test").build()
            listener.onOpen(socket, response)
            if (opens.incrementAndGet() == 1) firstFrames.forEach { listener.onMessage(socket, it) }
            else {
                secondOpen.complete(Unit)
                listener.onMessage(socket, """{"type":"keepalive"}""")
            }
            return socket
        }
        override fun recoverSessionEvents(serverUrl: String, authorizationToken: String, sessionId: String, after: String): RemoteEventRecoveryResponse {
            recoveryStarted.complete(after)
            val response = recoveryResponse.get(4, TimeUnit.SECONDS)
            if (cancelRecovery.get()) throw CancellationException("synthetic independent child cancellation")
            return parser.parseSessionRecovery(response, after)
        }
    }

    private val auth = object : AuthSessionReader {
        override fun readSnapshot() = NativeAuthSnapshot("https://unit.invalid", "synthetic", "test", "test")
        override fun readServerUrl() = error("Use atomic snapshot")
        override fun readAccessToken() = error("Use atomic snapshot")
    }

    private inner class Run(val transport: MemoryTransport) {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        val delivered = CopyOnWriteArrayList<RemoteSessionEventEnvelope>()
        val cursor = AtomicReference("seq:0")
        val failed = CompletableDeferred<String>()
        val liveDelivered = CompletableDeferred<Unit>()
        val advanced = CopyOnWriteArrayList<String>()
        val job = SessionRealtimeController(transport, auth, "test", retryDelay = { 1L }).start(
            scope, "session", cursor = { cursor.get() },
            onEvents = { events ->
                delivered.addAll(events)
                events.maxByOrNull { it.sequence }?.let { event ->
                    if (event.sequence > (eventCursorSequence(cursor.get()) ?: 0)) cursor.set(event.cursor)
                }
                if (events.any { it.type == "timeline.item_updated" && it.sequence == 3L }) liveDelivered.complete(Unit)
            },
            onCursorAdvanced = { advanced.add(it); cursor.set(it) },
            onSnapshotRequired = { error("No snapshot expected") },
            onRuntimeRefreshRequired = { _, _ -> },
            onConnectionChanged = { _, _, _, error -> if (error != null) failed.complete(error) },
        )
        suspend fun stop() {
            transport.recoveryResponse.complete(JSONObject().put("events", JSONArray()).put("nextCursor", "seq:0"))
            job.cancelAndJoin()
            scope.cancel()
        }
    }

    @Test fun malformedFrameRejectsPendingBatchAndReconnectsWithoutAdvancing() = runBlocking {
        val transport = MemoryTransport(listOf(wire(1).toString(), wire("SECRET").toString(), wire(3).toString()))
        val run = Run(transport)
        try {
            withTimeout(5000) {
                assertEquals("Invalid session realtime payload.", run.failed.await())
                transport.secondOpen.await()
            }
            assertTrue(run.job.isActive)
            assertTrue(run.delivered.isEmpty())
            assertTrue(run.advanced.isEmpty())
            assertEquals("seq:0", run.cursor.get())
        } finally { run.stop() }
    }

    @Test fun failedRecoveryBlocksLiveBatchThenReconnectsAtUnchangedCursor() = runBlocking {
        val transport = MemoryTransport(listOf(wire(0, "session.subscribed").toString(), wire(3).toString()))
        val run = Run(transport)
        try {
            withTimeout(5000) {
                assertEquals("seq:0", transport.recoveryStarted.await())
                assertNull(withTimeoutOrNull(100) { run.liveDelivered.await() })
                transport.recoveryResponse.complete(JSONObject().put("events", JSONArray().put(wire("SECRET"))).put("nextCursor", "seq:3"))
                assertEquals("Session event recovery failed.", run.failed.await())
                transport.secondOpen.await()
            }
            assertTrue(run.job.isActive)
            assertTrue(run.delivered.isEmpty())
            assertTrue(run.advanced.isEmpty())
            assertEquals("seq:0", run.cursor.get())
        } finally { run.stop() }
    }

    @Test fun validRecoveryIsDeliveredBeforeQueuedLiveEvents() = runBlocking {
        val transport = MemoryTransport(listOf(wire(0, "session.subscribed").toString(), wire(3).toString()))
        val run = Run(transport)
        try {
            withTimeout(5000) {
                assertEquals("seq:0", transport.recoveryStarted.await())
                assertNull(withTimeoutOrNull(100) { run.liveDelivered.await() })
                transport.recoveryResponse.complete(JSONObject().put("events", JSONArray().put(wire(1)).put(wire(2))).put("nextCursor", "seq:2"))
                run.liveDelivered.await()
            }
            assertEquals(listOf(1L, 2L, 3L), run.delivered.filter { it.type == "timeline.item_updated" }.map { it.sequence })
            assertEquals(listOf("seq:2"), run.advanced.toList())
            assertEquals("seq:3", run.cursor.get())
            assertFalse(run.failed.isCompleted)
        } finally { run.stop() }
    }

    @Test fun independentlyCancelledRecoveryCannotUnlockLiveOrKillParent() = runBlocking {
        val transport = MemoryTransport(listOf(wire(0, "session.subscribed").toString(), wire(3).toString()))
        val run = Run(transport)
        try {
            withTimeout(5000) {
                transport.recoveryStarted.await()
                transport.cancelRecovery.set(true)
                transport.recoveryResponse.complete(JSONObject().put("events", JSONArray()).put("nextCursor", "seq:0"))
                assertEquals("Session event recovery failed.", run.failed.await())
                transport.secondOpen.await()
            }
            assertTrue(run.job.isActive)
            assertTrue(run.delivered.isEmpty())
            assertTrue(run.advanced.isEmpty())
            assertEquals("seq:0", run.cursor.get())
        } finally { run.stop() }
    }

    @Test fun parentCancellationBeforeBlockingRecoveryReturnsCannotPublishCursor() = runBlocking {
        // Repeat the cancellation/HTTP-return interleaving, not just an already
        // suspended cancellable delay. The transport call itself is blocking.
        repeat(20) {
            val transport = MemoryTransport(listOf(wire(0, "session.subscribed").toString(), wire(3).toString()))
            val run = Run(transport)
            try {
                withTimeout(5000) {
                    transport.recoveryStarted.await()
                    run.job.cancel()
                    transport.recoveryResponse.complete(JSONObject().put("events", JSONArray().put(wire(1))).put("nextCursor", "seq:2"))
                    run.job.join()
                }
                assertTrue(run.delivered.isEmpty())
                assertTrue(run.advanced.isEmpty())
                assertEquals("seq:0", run.cursor.get())
                assertEquals(1, transport.opens.get())
            } finally { run.stop() }
        }
    }
}
