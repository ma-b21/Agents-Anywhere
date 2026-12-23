package com.agentsanywhere.app.feature.sessions

import com.agentsanywhere.app.feature.devices.DeviceRuntime
import com.agentsanywhere.app.feature.devices.DeviceRuntimeStatus
import com.agentsanywhere.app.feature.devices.OpenCodeConnection
import com.agentsanywhere.app.feature.devices.sourceChallenge
import org.junit.Assert.*
import org.junit.Test

class OpenCodeSelectionTest {
    private val runtime = DeviceRuntime(
        connectorId = "c", id = "named", type = "opencode", displayName = "Local",
        present = true, configured = true, active = true, status = DeviceRuntimeStatus.Running,
        discovery = emptyMap(), schema = null, uiSchema = emptyMap(), config = emptyMap(),
        error = null, lastDiscoveredAt = null, updatedAt = null,
    )

    @Test fun nativeSelectionsKeepAgentSeparateFromPermissions() {
        val selections = NewSessionSelections(model = "model", agent = "plan")
        assertEquals(mapOf("agent" to "plan", "model" to "model"), selections.toMap())
        assertEquals(mapOf("permission" to "ask"), NewSessionSelections(permission = "ask").toMap())
    }

    @Test fun namedRuntimeMustBeWritableAndNeverRequestsGenericCatalog() {
        val original = NewSessionRuntimeSelectionState(connectorId = "c", selectedRuntimeId = "named",
            runtimes = listOf(runtime)).beginRuntimeDetails()
        val key = requireNotNull(original.requestKey)
        val send = NewSessionRuntimeCapability("session.send_message", "1", "runtime", "opencode",
            null, true, true, true, null, emptyMap(), runtimeId = "named")
        val facts = NewSessionRuntimeCapabilities("c", 0L, listOf(send, send.copy(capabilityId = "catalog.model")), null)
        val loaded = original.applyCapabilities(key, facts)
        assertTrue(loaded.readyForCreate)
        assertFalse(loaded.canUseModelCatalog)
        assertFalse(loaded.modelCatalog.loading)
        assertFalse(loaded.beginRuntimeDetails().applyCapabilities(key, facts).readyForCreate)
        assertFalse(loaded.failCapabilities(key, "lost connection").readyForCreate)
        for (disabled in listOf(send.copy(runtimeId = "other"), send.copy(allowed = false), send.copy(available = false))) {
            assertFalse(original.applyCapabilities(key, facts.copy(capabilities = listOf(disabled))).readyForCreate)
        }
    }

    @Test fun challengeRequiresExactCurrentConfigurationAndAllowedActions() {
        val token = "a".repeat(64)
        val message = "OpenCode source is quarantined; verify the source before importing; " +
            "set sourceDecision=continue/new and sourceConfirmation=$token in runtime configuration"
        val current = runtime.copy(error = mapOf("message" to message))
        assertEquals(listOf("continue", "new"), current.sourceChallenge()?.choices)
        assertEquals(token, current.sourceChallenge()?.confirmation)
        assertNull(current.copy(config = null).sourceChallenge())
        assertNull(current.copy(type = "codex").sourceChallenge())
        assertNull(current.copy(error = mapOf("message" to "$message!")).sourceChallenge())
        assertEquals(listOf("new"), current.copy(error = mapOf("message" to message.replace("continue/", ""))).sourceChallenge()?.choices)
    }

    @Test fun endpointAcceptsLoopbackAndEnvironmentNamesOnly() {
        val auto = OpenCodeConnection(null)
        assertEquals(mapOf("connectionMode" to "discovery", "startupMode" to "auto"), auto.config())
        val endpoint = auto.copy(endpointMode = true, endpoint = "http://127.0.0.1:4050", passwordEnv = "OC_TOKEN")
        assertTrue(endpoint.valid())
        assertEquals("attach", endpoint.config()["startupMode"])
        assertFalse(endpoint.config().containsKey("executablePath"))
        assertFalse(endpoint.copy(passwordEnv = "bad var").valid())
        for (url in listOf("http://remote.example:123", "http://localhost:8080/secret", "https://a@localhost:123",
            "http://127.0.0.1:8000?token=x", "file:///tmp/file")) {
            assertFalse(url, endpoint.copy(endpoint = url).valid())
        }
    }
}
