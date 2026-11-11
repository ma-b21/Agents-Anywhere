package com.agentsanywhere.app.feature.realtime

import com.agentsanywhere.app.api.SessionEventOrigin
import com.agentsanywhere.app.api.SessionEventReceipt
import kotlinx.coroutines.channels.Channel
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener

/** One clock domain for receive timestamps and the future preview owner.
 * Relative origin avoids the unspecified (possibly negative) nanoTime origin.
 * Background invalidation is still required; this is not elapsedRealtime QA.
 */
internal object SessionMonotonicClock {
    private val origin = System.nanoTime()
    fun now(): Double = (System.nanoTime() - origin) / 1_000_000.0
}

internal class SessionWireFrame(val text: String, val receipt: SessionEventReceipt) {
    override fun toString() = "SessionWireFrame(<redacted>)"
}

/** Session-specific; do not alter the dashboard's String channel/listener. */
internal class SessionFrameListener(
    private val incoming: Channel<SessionWireFrame>,
    private val connection: Any,
    private val clock: () -> Double,
    private val onOpenCallback: () -> Unit = {},
) : WebSocketListener() {
    var onTerminated: () -> Unit = {}

    override fun onOpen(webSocket: WebSocket, response: Response) = onOpenCallback()

    override fun onMessage(webSocket: WebSocket, text: String) {
        val receivedAt = clock() // Exactly once at entry, never at queue flush.
        incoming.trySend(SessionWireFrame(text, SessionEventReceipt(SessionEventOrigin.Live, connection, receivedAt)))
    }

    override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
        onTerminated()
        incoming.close()
    }

    override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
        onTerminated()
        incoming.close(t)
    }
}
