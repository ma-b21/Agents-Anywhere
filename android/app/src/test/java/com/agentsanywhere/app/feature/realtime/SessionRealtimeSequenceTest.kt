package com.agentsanywhere.app.feature.realtime

import com.agentsanywhere.app.api.*
import com.agentsanywhere.app.feature.auth.AuthSessionReader
import com.agentsanywhere.app.feature.auth.NativeAuthSnapshot
import com.agentsanywhere.app.feature.sessiondetail.SessionDetailController
import com.agentsanywhere.app.feature.sessiondetail.SessionDetailState
import com.agentsanywhere.app.feature.sessiondetail.SessionPreviewLifecycle
import java.util.concurrent.CompletableFuture
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference
import kotlinx.coroutines.*
import kotlinx.coroutines.channels.Channel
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
    @Test fun rawFrameOverflowClosesAndDiscardsWithoutSilentLoss() {
        val incoming = Channel<SessionWireFrame>(1)
        var terminated = 0
        val listener = SessionFrameListener(incoming, Any(), { 10.0 })
        listener.onTerminated = { terminated++ }
        val socket = MemorySocket()
        listener.onMessage(socket, "first")
        listener.onMessage(socket, "overflow")
        assertEquals(1, terminated)
        val result = incoming.tryReceive()
        assertTrue(result.isClosed)
        assertTrue(result.exceptionOrNull() is IllegalStateException)
    }

    @Test fun oversizedMultibyteRawFrameClosesBeforeEnqueue() {
        val incoming = Channel<SessionWireFrame>(16)
        var terminated = 0
        val listener = SessionFrameListener(incoming, Any(), { 10.0 })
        listener.onTerminated = { terminated++ }
        listener.onMessage(MemorySocket(), "中".repeat(400_000))
        assertEquals(1, terminated)
        assertTrue(incoming.tryReceive().isClosed)
    }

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

    private inner class MemoryTransport(
        val firstFrames: List<String>, val parser: RealtimeApi = RealtimeApi(),
        val secondFrames: List<String> = listOf("""{"type":"keepalive"}"""), val dropRaw: Boolean = false,
    ) : RealtimeTransport by parser {
        val opens = AtomicInteger()
        val secondOpen = CompletableDeferred<Unit>()
        val recoveryStarted = CompletableDeferred<String>()
        val recoveryResponse = CompletableFuture<JSONObject>()
        val cancelRecovery = AtomicBoolean(false)
        val recoveryPages = ConcurrentLinkedQueue<JSONObject>()
        val requestedCursors = CopyOnWriteArrayList<String>()
        val listeners = CopyOnWriteArrayList<WebSocketListener>()
        val sockets = CopyOnWriteArrayList<WebSocket>()
        override fun parseSessionMessage(text: String): RemoteSessionEventEnvelope? = parser.parseSessionMessage(text)?.let {
            if (dropRaw) it.copy(wireEvidence = null) else it
        }
        override fun createSessionTicket(serverUrl: String, authorizationToken: String, clientId: String, sessionId: String) = RemoteWsTicket("test", "", "")
        override fun sessionWebSocketUrl(serverUrl: String, sessionId: String, ticket: String) = "https://unit.invalid/"
        override fun openWebSocket(url: String, listener: WebSocketListener): WebSocket {
            val socket = MemorySocket()
            listeners.add(listener)
            sockets.add(socket)
            val response = Response.Builder().request(socket.request()).protocol(Protocol.HTTP_1_1).code(101).message("test").build()
            listener.onOpen(socket, response)
            if (opens.incrementAndGet() == 1) firstFrames.forEach { listener.onMessage(socket, it) }
            else {
                secondOpen.complete(Unit)
                secondFrames.forEach { listener.onMessage(socket, it) }
            }
            return socket
        }
        override fun recoverSessionEvents(serverUrl: String, authorizationToken: String, sessionId: String, after: String): RemoteEventRecoveryResponse {
            recoveryStarted.complete(after)
            requestedCursors.add(after)
            val response = recoveryPages.poll() ?: recoveryResponse.get(4, TimeUnit.SECONDS)
            if (cancelRecovery.get()) throw CancellationException("synthetic independent child cancellation")
            return parser.parseSessionRecovery(response, after)
        }
    }

    private val auth = object : AuthSessionReader {
        override fun readSnapshot() = NativeAuthSnapshot("https://unit.invalid", "synthetic", "test", "test")
        override fun readServerUrl() = error("Use atomic snapshot")
        override fun readAccessToken() = error("Use atomic snapshot")
    }

    private inner class Run(val transport: MemoryTransport, clock: () -> Double = { 10.0 }) {
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        val delivered = CopyOnWriteArrayList<RemoteSessionEventEnvelope>()
        val cursor = AtomicReference("seq:0")
        val failed = CompletableDeferred<String>()
        val liveDelivered = CompletableDeferred<Unit>()
        val advanced = CopyOnWriteArrayList<String>()
        val batches = Channel<List<RemoteSessionEventEnvelope>>(Channel.UNLIMITED)
        val job = SessionRealtimeController(transport, auth, "test", retryDelay = { 1L }, clock = clock).start(
            scope, "session", cursor = { cursor.get() },
            onEvents = { events ->
                delivered.addAll(events)
                batches.trySend(events)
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
            batches.close()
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

    @Test fun queuedLiveKeepsReceiveTimeAndRecoveryNeverGainsLiveReceipt() = runBlocking {
        val now = AtomicReference(10.25)
        val forged = wire(3).put("receivedAt", 999).put("origin", "recovery").put("connection", "FORGED")
        val transport = MemoryTransport(listOf(wire(0, "session.subscribed").toString(), forged.toString()))
        val run = Run(transport) { now.get() }
        try {
            withTimeout(5000) {
                transport.recoveryStarted.await()
                now.set(100_000.0)
                transport.recoveryResponse.complete(JSONObject().put("events", JSONArray().put(wire(1)).put(wire(2))).put("nextCursor", "seq:2"))
                run.liveDelivered.await()
            }
            val recovered = run.delivered.filter { it.sequence == 1L || it.sequence == 2L }.map { it.wireEvidence!!.receipt!! }
            val live = run.delivered.single { it.sequence == 3L }.wireEvidence!!.receipt!!
            assertEquals(SessionEventOrigin.Live, live.origin)
            assertEquals(10.25, live.receivedAt!!, 0.0)
            assertNull(live.attempt)
            for (receipt in recovered) {
                assertEquals(SessionEventOrigin.Recovery, receipt.origin)
                assertNull(receipt.receivedAt)
                assertNotNull(receipt.attempt)
                assertSame(live.connection, receipt.connection)
            }
            assertSame(recovered.first().attempt, recovered.last().attempt)
        } finally { run.stop() }
    }

    @Test fun eachRecoveryPageHasAnIndependentAttemptInTheSamePhysicalConnection() = runBlocking {
        val transport = MemoryTransport(listOf(wire(0, "session.subscribed").toString(), wire(3).toString()))
        transport.recoveryPages.add(JSONObject().put("events", JSONArray().put(wire(1))).put("nextCursor", "seq:2"))
        transport.recoveryPages.add(JSONObject().put("events", JSONArray().put(wire(2))).put("nextCursor", "seq:2"))
        val run = Run(transport)
        try {
            withTimeout(5000) { run.liveDelivered.await() }
            assertEquals(listOf("seq:0", "seq:2"), transport.requestedCursors.toList())
            val receipts = run.delivered.filter { it.sequence == 1L || it.sequence == 2L }.map { it.wireEvidence!!.receipt!! }
            assertSame(receipts[0].connection, receipts[1].connection)
            assertNotSame(receipts[0].attempt, receipts[1].attempt)
            assertTrue(receipts.all { it.origin == SessionEventOrigin.Recovery && it.receivedAt == null })
        } finally { run.stop() }
    }

    @Test fun transportWithoutRawEvidenceCannotAcquireReceiptFromDtoReconstruction() = runBlocking {
        val run = Run(MemoryTransport(listOf(wire(3).toString()), dropRaw = true))
        try {
            withTimeout(5000) { run.liveDelivered.await() }
            assertNull(run.delivered.single().wireEvidence)
        } finally { run.stop() }
    }

    @Test fun reconnectUsesDistinctPhysicalIdentityNotJustEqualGenerationValues() = runBlocking {
        val transport = MemoryTransport(listOf(wire(1).toString()), secondFrames = listOf(wire(2).toString()))
        val run = Run(transport)
        try {
            withTimeout(5000) {
                val first = run.batches.receive().single().wireEvidence!!.receipt!!
                transport.listeners[0].onFailure(transport.sockets[0], IllegalStateException("synthetic disconnect"), null)
                transport.secondOpen.await()
                val second = run.batches.receive().single().wireEvidence!!.receipt!!
                assertEquals(SessionEventOrigin.Live, first.origin)
                assertEquals(SessionEventOrigin.Live, second.origin)
                assertNotSame(first.connection, second.connection)
            }
        } finally { run.stop() }
    }

    @Test fun aUnmarkedAEventsAndOriginalReceiptTimesSurviveTheActualBatch() = runBlocking {
        fun candidate(seq: Int, marked: Boolean): String {
            val flags = JSONObject().put("version", 1).put("hidden", false).put("partial", false)
            if (marked) flags.put("livePreview", JSONObject().put("previewId", "A").put("text", "PRIVATE"))
            val item = JSONObject().put("id", "part").put("sessionId", "session").put("type", "message")
                .put("source", JSONObject().put("runtime", "opencode")).put("updatedSeq", seq)
                .put("content", JSONObject().put("kind", "markdown").put("opencodeProjection", flags))
            return wire(seq).put("payload", JSONObject().put("item", item)).toString()
        }
        val samples = AtomicInteger(10)
        val run = Run(MemoryTransport(listOf(candidate(1, true), candidate(2, false), candidate(3, true)))) { samples.getAndIncrement().toDouble() }
        try {
            withTimeout(5000) { run.liveDelivered.await() }
            assertEquals(listOf(1L, 2L, 3L), run.delivered.map { it.sequence })
            assertEquals(listOf(10.0, 11.0, 12.0), run.delivered.map { it.wireEvidence!!.receipt!!.receivedAt })
            assertEquals(listOf(true, false, true), run.delivered.map {
                it.wireEvidence!!.raw.getJSONObject("payload").getJSONObject("item").getJSONObject("content").getJSONObject("opencodeProjection").has("livePreview")
            })
            assertEquals(13, samples.get())
            for (event in run.delivered) assertSame(event.wireEvidence, event.copy().wireEvidence)
        } finally { run.stop() }
    }

    @Test fun originalRetryDelayTrailingLambdaConstructorStillCompiles() {
        val transport = MemoryTransport(emptyList())
        assertNotNull(SessionRealtimeController(transport, auth, "test"))
        assertNotNull(SessionRealtimeController(transport, auth, "test") { 50L })
        assertNotNull(SessionRealtimeController(transport, auth, "test", { 50L }))
        assertNotNull(SessionRealtimeController(transport, auth, "test", retryDelay = { 50L }))
    }

    @Test fun physicalStartedIsAwaitedBeforeOpeningAndTerminationUsesSameIdentity() = runBlocking {
        val transport = MemoryTransport(listOf(wire(1).toString()))
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        val entered = CompletableDeferred<Unit>()
        val install = CompletableDeferred<Unit>()
        val delivered = CompletableDeferred<Unit>()
        val terminated = CompletableDeferred<Pair<Any, Long>>()
        val identity = AtomicReference<Pair<Any, Long>>()
        val controller = SessionRealtimeController(transport, auth, "test", retryDelay = { 1L })
        val job = controller.startWithPhysicalConnection(scope, "session", { "seq:0" },
            onEvents = {
                assertTrue(install.isCompleted)
                assertSame(identity.get().first, it.single().wireEvidence!!.receipt!!.connection)
                delivered.complete(Unit)
            }, onCursorAdvanced = {}, onSnapshotRequired = { error("No snapshot expected") },
            onRuntimeRefreshRequired = { _, _ -> }, onConnectionChanged = { _, _, _, _, _, _ -> },
            observer = object : SessionPhysicalConnectionObserver {
                override suspend fun started(connection: Any, generation: Long) {
                    assertTrue(controller.isCurrentConnection(generation))
                    identity.set(connection to generation)
                    entered.complete(Unit)
                    install.await()
                }
                override fun terminated(connection: Any, generation: Long) { terminated.complete(connection to generation) }
            },
        )
        try {
            withTimeout(5000) {
                entered.await()
                assertEquals(0, transport.opens.get())
                assertTrue(transport.listeners.isEmpty())
                install.complete(Unit)
                delivered.await()
                job.cancelAndJoin()
                val ended = terminated.await()
                assertSame(identity.get().first, ended.first)
                assertEquals(identity.get().second, ended.second)
            }
            assertFalse(controller.isCurrentConnection(identity.get().second))
        } finally { job.cancelAndJoin(); scope.cancel() }
    }

    @Test fun cancelledStartedCannotOpenSocketAndStillNotifiesTermination() = runBlocking {
        val transport = MemoryTransport(emptyList())
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        val entered = CompletableDeferred<Any>()
        val terminated = CompletableDeferred<Any>()
        val controller = SessionRealtimeController(transport, auth, "test", retryDelay = { 1L })
        val job = controller.startWithPhysicalConnection(scope, "session", { "seq:0" }, onEvents = {},
            onCursorAdvanced = {}, onSnapshotRequired = {}, onRuntimeRefreshRequired = { _, _ -> },
            onConnectionChanged = { _, _, _, _, _, _ -> }, observer = object : SessionPhysicalConnectionObserver {
                override suspend fun started(connection: Any, generation: Long) {
                    entered.complete(connection)
                    awaitCancellation()
                }
                override fun terminated(connection: Any, generation: Long) { terminated.complete(connection) }
            },
        )
        try {
            withTimeout(5000) {
                val token = entered.await()
                job.cancelAndJoin()
                assertSame(token, terminated.await())
            }
            assertEquals(0, transport.opens.get())
        } finally { job.cancelAndJoin(); scope.cancel() }
    }

    @Test fun throwingPhysicalObserverDoesNotPreventCleanupOrNextAttempt() = runBlocking {
        val transport = MemoryTransport(listOf(wire(1).toString()))
        val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
        val starts = AtomicInteger()
        val ends = AtomicInteger()
        val delivered = CompletableDeferred<Unit>()
        val controller = SessionRealtimeController(transport, auth, "test", retryDelay = { 1L })
        val job = controller.startWithPhysicalConnection(scope, "session", { "seq:0" },
            onEvents = { delivered.complete(Unit) }, onCursorAdvanced = {}, onSnapshotRequired = {},
            onRuntimeRefreshRequired = { _, _ -> }, onConnectionChanged = { _, _, _, _, _, _ -> },
            observer = object : SessionPhysicalConnectionObserver {
                override suspend fun started(connection: Any, generation: Long) {
                    if (starts.incrementAndGet() == 1) error("synthetic observer installation failure")
                }
                override fun terminated(connection: Any, generation: Long) {
                    ends.incrementAndGet()
                    error("synthetic termination observer failure")
                }
            },
        )
        try {
            withTimeout(5000) { delivered.await(); job.cancelAndJoin() }
            assertEquals(2, starts.get())
            assertEquals(2, ends.get())
            assertEquals(1, transport.opens.get())
            assertFalse(controller.isCurrentConnection(2))
        } finally { job.cancelAndJoin(); scope.cancel() }
    }

    @OptIn(ObsoleteCoroutinesApi::class, ExperimentalCoroutinesApi::class, DelicateCoroutinesApi::class)
    @Test fun nativeTerminationClearsOwnerDuringBlockedRecoveryAndCannotAcknowledgeDroppedData() = runBlocking {
        // A single synthetic UI dispatcher serializes the REAL lifecycle core.
        // This is not an Android Main/Compose test. Cover both event delivery
        // and the empty-page cursor-only recovery branch, ten races each.
        newSingleThreadContext("lifecycle-test").use { serial ->
            for (withEvents in listOf(false, true)) repeat(10) {
                val transport = MemoryTransport(listOf(wire(0, "session.subscribed").toString(), wire(3).toString()))
                val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
                val pageScope = CoroutineScope(SupervisorJob() + serial)
                val host = SessionPreviewLifecycle("session", true)
                val canonical = SessionDetailController(SessionsApi(), auth)
                val cursor = AtomicReference("seq:0")
                val delivered = AtomicInteger()
                val cleared = CompletableDeferred<Unit>()
                val reconnectEntered = CompletableDeferred<Unit>()
                val controller = SessionRealtimeController(transport, auth, "test", retryDelay = { 1L })
                val job = controller.startWithPhysicalConnection(scope, "session", { cursor.get() },
                    onEvents = { events -> withContext(serial) {
                        checkNotNull(host.applyEvents(SessionDetailState(), events, emptyList(), canonical, 10.0)) {
                            "Session physical connection closed."
                        }
                        delivered.incrementAndGet()
                    } },
                    onCursorAdvanced = { next -> withContext(serial) {
                        check(host.canReceive()) { "Session physical connection closed." }
                        cursor.set(next)
                    } }, onSnapshotRequired = { error("No snapshot expected") },
                    onRuntimeRefreshRequired = { _, _ -> }, onConnectionChanged = { _, _, _, _, _, _ -> },
                    observer = object : SessionPhysicalConnectionObserver {
                        override suspend fun started(connection: Any, generation: Long) {
                            if (generation > 1) { reconnectEntered.complete(Unit); awaitCancellation() }
                            withContext(serial) { check(host.started(connection, generation, null)) }
                        }
                        override fun terminated(connection: Any, generation: Long) {
                            pageScope.launch {
                                if (host.matchesConnection(connection, generation)) {
                                    host.terminated(connection)
                                    cleared.complete(Unit)
                                }
                            }
                        }
                    },
                )
                try {
                    withTimeout(5000) {
                        transport.recoveryStarted.await()
                        transport.listeners[0].onClosed(transport.sockets[0], 1000, "synthetic close")
                        cleared.await() // Must NOT wait for the blocked HTTP.
                        assertFalse(transport.recoveryResponse.isDone)
                        withContext(serial) { assertFalse(host.canReceive()); assertNull(host.frame().view) }
                        val events = JSONArray().also { if (withEvents) it.put(wire(1)) }
                        transport.recoveryResponse.complete(JSONObject().put("events", events).put("nextCursor", "seq:2"))
                        reconnectEntered.await()
                    }
                    assertEquals(0, delivered.get())
                    assertEquals("seq:0", cursor.get())
                    assertTrue(job.isActive)
                } finally {
                    transport.recoveryResponse.complete(JSONObject().put("events", JSONArray()).put("nextCursor", "seq:0"))
                    job.cancelAndJoin()
                    scope.cancel()
                    pageScope.cancel()
                }
            }
        }
    }
}
