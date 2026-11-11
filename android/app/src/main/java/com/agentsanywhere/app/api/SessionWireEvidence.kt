package com.agentsanywhere.app.api

import org.json.JSONObject

internal enum class SessionEventOrigin { Live, Recovery }

/** Local receipt only. Identity tokens must not reference sockets/controllers. */
class SessionEventReceipt internal constructor(
    internal val origin: SessionEventOrigin,
    internal val connection: Any,
    internal val receivedAt: Double? = null,
    internal val attempt: Any? = null,
) {
    override fun toString() = "SessionEventReceipt(<redacted>)"
}

/** Borrowed raw JSON, NOT immutable identity/freshness proof. A DTO copy can
 * retain old evidence; the future serial owner must revalidate raw + winner.
 * No registry or deep body copy. Canonical projection drops this reference.
 */
class SessionWireEvidence internal constructor(
    internal val raw: JSONObject,
    internal val receipt: SessionEventReceipt? = null,
) {
    internal fun withReceipt(value: SessionEventReceipt) = SessionWireEvidence(raw, value)
    override fun toString() = "SessionWireEvidence(<redacted>)"
}

internal fun RemoteSessionEventEnvelope.withReceipt(receipt: SessionEventReceipt): RemoteSessionEventEnvelope {
    val evidence = wireEvidence ?: return this // Never reconstruct JSON from DTOs.
    return copy(wireEvidence = evidence.withReceipt(receipt))
}
