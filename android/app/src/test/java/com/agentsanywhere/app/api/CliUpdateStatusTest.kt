package com.agentsanywhere.app.api

import org.json.JSONObject
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class CliUpdateStatusTest {
    private fun status(state: String, version: String = "0.190.0") = JSONObject()
        .put("state", state).put("currentVersion", "0.180.0").put("version", version).toCliUpdateStatus()

    @Test fun onlyExplicitValidOffersAreClickable() {
        for (state in listOf("available", "failed")) assertTrue(status(state).canInstall)
        for (state in listOf("ready", "installing")) {
            assertTrue(status(state).visible)
            assertFalse(status(state).canInstall)
        }
        for (state in listOf("current", "off", "unavailable", "other")) assertFalse(status(state).visible)
        for (version in listOf("latest", "0.190.0rc1", "0.190.0/extra", "")) {
            assertFalse(status("available", version).visible)
        }
    }
}
