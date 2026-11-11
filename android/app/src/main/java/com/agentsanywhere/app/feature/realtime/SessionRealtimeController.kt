package com.agentsanywhere.app.feature.realtime

import com.agentsanywhere.app.api.RealtimeTransport
import com.agentsanywhere.app.api.RemoteSessionEventEnvelope
import com.agentsanywhere.app.api.eventCursorSequence
import com.agentsanywhere.app.api.SessionEventOrigin
import com.agentsanywhere.app.api.SessionEventReceipt
import com.agentsanywhere.app.api.withReceipt
import com.agentsanywhere.app.feature.auth.AuthSessionReader
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.WebSocket
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

class SessionRealtimeController internal constructor(
    private val transport: RealtimeTransport,
    private val sessionStore: AuthSessionReader,
    private val clientId: String,
    private val retryDelay: (Int) -> Long,
    private val clock: () -> Double,
) {
    // Preserve the original four-argument/trailing-lambda retryDelay form.
    constructor(
        transport: RealtimeTransport,
        sessionStore: AuthSessionReader,
        clientId: String,
        retryDelay: (Int) -> Long = ::reconnectDelayMillis,
    ) : this(transport, sessionStore, clientId, retryDelay, SessionMonotonicClock::now)

    private val retryNow = Channel<Unit>(Channel.CONFLATED)
    private val connectionLock = Any()
    private val activeSocket = AtomicReference<WebSocket?>()
    private val activeJob = AtomicReference<Job?>()
    private val generationSequence = AtomicLong(0)
    private val activeConnectionGeneration = AtomicLong(0)
    private val runtimeRefreshSequence = AtomicLong(0)
    private val activeRuntimeRefreshGeneration = AtomicLong(0)

    fun isCurrentConnection(generation: Long): Boolean = activeConnectionGeneration.get() == generation

    fun isCurrentRuntimeRefresh(connectionGeneration: Long, refreshGeneration: Long): Boolean =
        isCurrentConnection(connectionGeneration) && activeRuntimeRefreshGeneration.get() == refreshGeneration

    fun requestImmediateReconnect() {
        synchronized(connectionLock) {
            activeSocket.getAndSet(null)?.cancel()
        }
        retryNow.trySend(Unit)
    }

    fun start(
        scope: CoroutineScope,
        sessionId: String,
        cursor: suspend () -> String,
        onEvents: suspend (List<RemoteSessionEventEnvelope>) -> Unit,
        onCursorAdvanced: suspend (String) -> Unit,
        onSnapshotRequired: suspend (reason: String) -> Unit,
        onRuntimeRefreshRequired: suspend (connectionGeneration: Long, refreshGeneration: Long) -> Unit,
        onConnectionChanged: (connected: Boolean, recovering: Boolean, attempt: Int, error: String?) -> Unit,
    ): Job = startWithPhysicalConnection(
        scope, sessionId, cursor, onEvents, onCursorAdvanced, onSnapshotRequired,
        onRuntimeRefreshRequired,
        onConnectionChanged = { _, _, connected, recovering, attempt, error ->
            onConnectionChanged(connected, recovering, attempt, error)
        }, observer = null,
    )

    internal fun startWithPhysicalConnection(
        scope: CoroutineScope,
        sessionId: String,
        cursor: suspend () -> String,
        onEvents: suspend (List<RemoteSessionEventEnvelope>) -> Unit,
        onCursorAdvanced: suspend (String) -> Unit,
        onSnapshotRequired: suspend (reason: String) -> Unit,
        onRuntimeRefreshRequired: suspend (connectionGeneration: Long, refreshGeneration: Long) -> Unit,
        onConnectionChanged: (connection: Any, generation: Long, connected: Boolean, recovering: Boolean, attempt: Int, error: String?) -> Unit,
        observer: SessionPhysicalConnectionObserver?,
    ): Job {
        val job = scope.launch(Dispatchers.IO) {
        var attempt = 0
        var hasConnected = false
        var lastSnapshotRequiredCursor: String? = null
        suspend fun requestSnapshotOnce(reason: String, connectionGeneration: Long) {
            if (!isCurrentConnection(connectionGeneration)) return
            val currentCursor = cursor()
            if (lastSnapshotRequiredCursor == currentCursor) return
            lastSnapshotRequiredCursor = currentCursor
            onSnapshotRequired(reason)
        }
        while (isActive) {
            val authSnapshot = try { sessionStore.readSnapshot() } catch (_: Exception) {
                delay(1_000)
                continue // Temporary secure-store failure is not a revoked login.
            }
            val serverUrl = authSnapshot?.serverUrl.orEmpty()
            val accessToken = authSnapshot?.accessToken.orEmpty()
            if (serverUrl.isBlank() || accessToken.isBlank()) return@launch
            val connectionGeneration = generationSequence.incrementAndGet()
            synchronized(connectionLock) {
                activeConnectionGeneration.set(connectionGeneration)
            }

            val connection = Any() // One referential token per physical WS.
            val incoming = Channel<SessionWireFrame>(16)
            var socket: WebSocket? = null
            val opened = AtomicBoolean(false)
            val openSignal = CompletableDeferred<Boolean>()
            var recoveryJob: Job? = null
            val recoveryFailure = AtomicReference<Exception?>()
            var runtimeRefreshJob: Job? = null
            var latestRuntimeRefreshGeneration = 0L
            fun notifyTerminated() {
                try { observer?.terminated(connection, connectionGeneration) } catch (_: Exception) {
                    // UI observer failure must not prevent channel/socket cleanup.
                }
            }
            try {
                observer?.started(connection, connectionGeneration)
                currentCoroutineContext().ensureActive()
                if (!isCurrentConnection(connectionGeneration)) return@launch
                val ticket = transport.createSessionTicket(serverUrl, accessToken, clientId, sessionId)
                if (!isCurrentConnection(connectionGeneration)) return@launch
                socket = transport.openWebSocket(
                    transport.sessionWebSocketUrl(serverUrl, sessionId, ticket.ticket),
                    SessionFrameListener(incoming, connection, clock) {
                        opened.set(true)
                        openSignal.complete(true)
                        if (isCurrentConnection(connectionGeneration)) {
                            onConnectionChanged(connection, connectionGeneration, true, hasConnected, 0, null)
                        }
                    }.also { listener -> listener.onTerminated = {
                        // Independent Main dispatch by the observer: never wait
                        // for a blocking HTTP recovery or this job's finally.
                        notifyTerminated()
                        openSignal.complete(false)
                    } },
                )
                val installed = synchronized(connectionLock) {
                    if (!isCurrentConnection(connectionGeneration)) {
                        false
                    } else {
                        activeSocket.getAndSet(socket)?.cancel()
                        true
                    }
                }
                if (!installed) return@launch
                if (!openSignal.await()) throw IllegalStateException("Session WebSocket handshake failed.")

                fun refreshRuntime() {
                    synchronized(connectionLock) {
                        if (!isCurrentConnection(connectionGeneration)) return
                        runtimeRefreshJob?.cancel()
                        val refreshGeneration = runtimeRefreshSequence.incrementAndGet()
                        latestRuntimeRefreshGeneration = refreshGeneration
                        activeRuntimeRefreshGeneration.set(refreshGeneration)
                        runtimeRefreshJob = launch {
                            onRuntimeRefreshRequired(connectionGeneration, refreshGeneration)
                        }
                    }
                }

                fun recoverFrom(recoveryCursor: String) {
                    recoveryJob?.cancel()
                    recoveryJob = launch {
                        var completed = false
                        try {
                            recover(
                                serverUrl = serverUrl,
                                accessToken = accessToken,
                                sessionId = sessionId,
                                initialCursor = recoveryCursor,
                                connection = connection,
                                onEvents = { events ->
                                    if (isCurrentConnection(connectionGeneration)) onEvents(events)
                                },
                                onCursorAdvanced = { recoveredCursor ->
                                    if (isCurrentConnection(connectionGeneration)) {
                                        onCursorAdvanced(recoveredCursor)
                                    }
                                },
                                onSnapshotRequired = { reason ->
                                    requestSnapshotOnce(reason, connectionGeneration)
                                },
                            )
                            currentCoroutineContext().ensureActive()
                            completed = true
                        } catch (cancelled: CancellationException) {
                            throw cancelled
                        } catch (_: Exception) {
                            val failure = IllegalStateException("Session event recovery failed.")
                            recoveryFailure.compareAndSet(null, failure)
                            incoming.close(failure)
                        } finally {
                            if (completed && isActive && isCurrentConnection(connectionGeneration) && recoveryFailure.get() == null) {
                                onConnectionChanged(connection, connectionGeneration, true, false, 0, null)
                            }
                        }
                    }
                }

                suspend fun awaitRecovery() {
                    val recovery = recoveryJob ?: return
                    recovery.join()
                    recoveryFailure.get()?.let { throw it }
                    // join alone does not propagate an independently cancelled
                    // child's result. Parent cancellation still escapes join.
                    check(!recovery.isCancelled) { "Session event recovery failed." }
                }

                if (hasConnected) {
                    onConnectionChanged(connection, connectionGeneration, true, true, 0, null)
                    val recoveryCursor = cursor()
                    if (lastSnapshotRequiredCursor != recoveryCursor) recoverFrom(recoveryCursor)
                    refreshRuntime()
                }
                for (firstMessage in incoming) {
                    // One fixed window from the first event; new messages never
                    // postpone the flush. The reducer merges complete item revisions.
                    val flushDeadline = System.nanoTime() + EVENT_BATCH_WINDOW_MILLIS * 1_000_000L
                    val batch = mutableListOf<RemoteSessionEventEnvelope>()
                    transport.parseSessionMessage(firstMessage.text)?.withReceipt(firstMessage.receipt)?.let(batch::add)
                    var timelineEvents = batch.count(RemoteSessionEventEnvelope::isTimelineUpsert)
                    while (timelineEvents < MAX_TIMELINE_EVENT_BATCH_SIZE && batch.size < MAX_WIRE_EVENT_BATCH_SIZE) {
                        val remaining = remainingBatchMillis(flushDeadline)
                        if (remaining == 0L) break
                        val message = withTimeoutOrNull(remaining) {
                            incoming.receiveCatching().getOrNull()
                        } ?: break
                        transport.parseSessionMessage(message.text)?.let { event ->
                            batch += event.withReceipt(message.receipt)
                            if (event.isTimelineUpsert()) timelineEvents += 1
                        }
                    }
                    // A size-limited batch must not bypass the 30 Hz cadence.
                    delay(remainingBatchMillis(flushDeadline))
                    if (batch.isEmpty()) continue
                    if (!isCurrentConnection(connectionGeneration)) break
                    // Recovery is an atomic response. Do not let a higher live
                    // event advance the cursor past a still-unvalidated page.
                    awaitRecovery()
                    currentCoroutineContext().ensureActive()
                    if (!isCurrentConnection(connectionGeneration)) break
                    batch.forEach { event ->
                        when (event.type) {
                        "session.subscribed" -> {
                            if (!hasConnected) {
                                onConnectionChanged(connection, connectionGeneration, true, true, 0, null)
                                recoverFrom(cursor())
                                refreshRuntime()
                                hasConnected = true
                            }
                        }
                        "session.refetch_required" -> {
                            launch { requestSnapshotOnce("session.refetch_required", connectionGeneration) }
                        }
                        "runtime.refetch_required" -> {
                            refreshRuntime()
                        }
                        else -> Unit
                        }
                    }
                    // A subscription in this batch may have started recovery.
                    awaitRecovery()
                    currentCoroutineContext().ensureActive()
                    if (isCurrentConnection(connectionGeneration)) onEvents(batch)
                }
            } catch (cancelled: CancellationException) {
                throw cancelled
            } catch (error: Exception) {
                if (isCurrentConnection(connectionGeneration)) {
                    onConnectionChanged(connection, connectionGeneration, false, false, attempt, error.message)
                }
            } finally {
                notifyTerminated()
                val wasActiveConnection = synchronized(connectionLock) {
                    val current = isCurrentConnection(connectionGeneration)
                    if (current) activeConnectionGeneration.set(0)
                    activeSocket.compareAndSet(socket, null)
                    current
                }
                activeRuntimeRefreshGeneration.compareAndSet(latestRuntimeRefreshGeneration, 0)
                recoveryJob?.cancel()
                runtimeRefreshJob?.cancel()
                socket?.cancel()
                incoming.close()
                if (wasActiveConnection) onConnectionChanged(connection, connectionGeneration, false, false, attempt, null)
            }
            if (!isActive) break
            if (opened.get()) attempt = 0 else attempt = (attempt + 1).coerceAtMost(30)
            val requested = withTimeoutOrNull(retryDelay(attempt)) { retryNow.receive() } != null
            if (requested) attempt = 0
        }
        }
        activeJob.getAndSet(job)?.cancel()
        job.invokeOnCompletion { activeJob.compareAndSet(job, null) }
        return job
    }

    private suspend fun recover(
        serverUrl: String,
        accessToken: String,
        sessionId: String,
        initialCursor: String,
        connection: Any,
        onEvents: suspend (List<RemoteSessionEventEnvelope>) -> Unit,
        onCursorAdvanced: suspend (String) -> Unit,
        onSnapshotRequired: suspend (reason: String) -> Unit,
    ) {
        var after = initialCursor
        repeat(MAX_RECOVERY_PAGES) {
            val receipt = SessionEventReceipt(SessionEventOrigin.Recovery, connection, attempt = Any())
            val response = transport.recoverSessionEvents(serverUrl, accessToken, sessionId, after)
            // Blocking HTTP need not observe coroutine cancellation. Check at
            // return before any callback can publish a now-cancelled result.
            currentCoroutineContext().ensureActive()
            if (response.snapshotRequired) {
                onSnapshotRequired("events.snapshotRequired")
                return
            }
            val events = response.events.map { it.withReceipt(receipt) }.sortedWith(
                compareBy<RemoteSessionEventEnvelope> { it.sequence }.thenBy { it.eventId },
            )
            if (events.isNotEmpty()) {
                currentCoroutineContext().ensureActive()
                onEvents(events)
            }
            val next = response.nextCursor
            currentCoroutineContext().ensureActive()
            onCursorAdvanced(next)
            val lastEventSequence = response.events.maxOfOrNull { it.sequence } ?: eventCursorSequence(after) ?: 0L
            val nextSequence = eventCursorSequence(next) ?: lastEventSequence
            if (next == after || lastEventSequence >= nextSequence) return
            after = next
        }
        onSnapshotRequired("events.recoveryLimit")
    }

    private companion object {
        const val MAX_RECOVERY_PAGES = 8
        const val MAX_TIMELINE_EVENT_BATCH_SIZE = 100
        const val MAX_WIRE_EVENT_BATCH_SIZE = 128
        const val EVENT_BATCH_WINDOW_MILLIS = 34L
    }
}

private fun RemoteSessionEventEnvelope.isTimelineUpsert(): Boolean =
    type == "timeline.item_created" || type == "timeline.item_updated"

private fun remainingBatchMillis(deadline: Long): Long =
    ((deadline - System.nanoTime() + 999_999L) / 1_000_000L).coerceAtLeast(0L)
