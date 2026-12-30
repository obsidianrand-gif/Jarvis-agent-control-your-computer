package app.jarvis.companion.device

import app.jarvis.companion.data.OutboxItem
import app.jarvis.companion.network.JarvisWebSocketClient
import org.json.JSONObject

enum class BridgeKind {
    HOME_ASSISTANT,
    TASKER,
    MACRODROID,
}

interface Tier2Bridge {
    fun enqueue(bridge: BridgeKind, action: String, payload: JSONObject): OutboxItem
}

/**
 * Tier 2 actions are JSON messages on the private mTLS tunnel, never direct cloud/LAN calls.
 * This is transport only: the server must re-run the core policy gate before executing a row.
 */
class WebSocketTier2Bridge(
    private val client: JarvisWebSocketClient,
) : Tier2Bridge {
    private val allowedActions = mapOf(
        BridgeKind.HOME_ASSISTANT to setOf("light.turn_on", "light.turn_off", "scene.activate"),
        BridgeKind.TASKER to setOf("task.run"),
        BridgeKind.MACRODROID to setOf("macro.trigger"),
    )

    override fun enqueue(bridge: BridgeKind, action: String, payload: JSONObject): OutboxItem {
        require(action in allowedActions.getValue(bridge)) { "Bridge action is not allowlisted" }
        val envelope = JSONObject()
            .put("type", "device_control")
            .put("tier", 2)
            .put("bridge", bridge.name.lowercase())
            .put("action", action)
            .put("payload", JSONObject(payload.toString()))
        return client.enqueueJson(envelope.toString())
    }
}
