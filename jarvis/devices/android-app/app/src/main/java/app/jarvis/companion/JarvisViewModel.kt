package app.jarvis.companion

import android.app.Application
import app.jarvis.companion.data.ActionLogEntry
import app.jarvis.companion.data.ChatMessage
import app.jarvis.companion.device.BridgeKind
import app.jarvis.companion.network.AndroidKeyStoreTunnelCredentials
import app.jarvis.companion.permissions.PermissionManager
import app.jarvis.companion.voice.AsrMode
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

data class JarvisUiState(
    val messages: List<ChatMessage> = emptyList(),
    val actions: List<ActionLogEntry> = emptyList(),
    val killSwitch: Boolean = false,
    val microphoneGranted: Boolean = false,
    val notificationListenerEnabled: Boolean = false,
    val accessibilityEnabled: Boolean = false,
    val batteryExempted: Boolean = false,
    val pendingOutbox: Int = 0,
    val listening: Boolean = false,
    val status: String = "Ready",
    val asrMode: AsrMode = AsrMode.ON_DEVICE,
    val wakeWordEnabled: Boolean = false,
    val tunnelStatus: String = "Not configured",
)

class JarvisViewModel(application: Application) : AndroidViewModel(application) {
    private val app = application as JarvisApplication
    val permissions = PermissionManager(app)
    private val _uiState = MutableStateFlow(JarvisUiState())
    val uiState: StateFlow<JarvisUiState> = _uiState.asStateFlow()

    init {
        viewModelScope.launch {
            app.voice.listening.collect { listening ->
                _uiState.update { it.copy(listening = listening) }
            }
        }
        viewModelScope.launch {
            app.voice.status.collect { status ->
                _uiState.update { it.copy(status = status) }
            }
        }
        viewModelScope.launch {
            app.tunnelStatus.collect { status ->
                _uiState.update { it.copy(tunnelStatus = status) }
            }
        }
        refresh()
    }

    fun refresh() {
        viewModelScope.launch {
            val messages = withContext(Dispatchers.IO) { app.store.recentChatMessages() }
            val actions = withContext(Dispatchers.IO) { app.store.recentActions() }
            val pending = withContext(Dispatchers.IO) { app.store.pendingOutboxCount() }
            _uiState.update {
                it.copy(
                    messages = messages,
                    actions = actions,
                    pendingOutbox = pending,
                    killSwitch = app.killSwitch.engaged,
                    microphoneGranted = permissions.hasMicrophonePermission(),
                    notificationListenerEnabled = permissions.isNotificationListenerEnabled(),
                    accessibilityEnabled = permissions.isAccessibilityServiceEnabled(),
                    batteryExempted = permissions.batteryOptimizationExempted(),
                    asrMode = app.voice.asrMode,
                    wakeWordEnabled = app.voice.wakeWordEnabled,
                )
            }
        }
    }

    fun sendMessage(text: String) {
        app.voice.submitText(text)
        refresh()
    }

    fun toggleKillSwitch() {
        app.killSwitch.engaged = !app.killSwitch.engaged
        refresh()
    }

    fun pushToTalk() {
        if (!permissions.hasMicrophonePermission()) return
        app.voice.togglePushToTalk()
        refresh()
    }

    fun setAsrMode(mode: AsrMode) {
        app.voice.asrMode = mode
        refresh()
    }

    fun setWakeWordEnabled(enabled: Boolean) {
        app.voice.wakeWordEnabled = enabled
        refresh()
    }

    fun dial() = app.devices.enqueueRequest("dial").also { refresh() }
    fun composeSms() = app.devices.enqueueRequest("sms").also { refresh() }
    fun setAlarm() = app.devices.enqueueRequest("alarm").also { refresh() }
    fun volumeUp() = app.devices.enqueueRequest(
        "volume",
        JSONObject().put("direction", 1),
    ).also { refresh() }
    fun volumeDown() = app.devices.enqueueRequest(
        "volume",
        JSONObject().put("direction", -1),
    ).also { refresh() }
    fun wifiSettings() = app.devices.enqueueRequest(
        "wifi",
        JSONObject().put("enabled", true),
    ).also { refresh() }
    fun mediaPlayPause() = app.devices.enqueueRequest(
        "media",
        JSONObject().put("command", "play_pause"),
    ).also { refresh() }
    fun launchApp(packageName: String) = app.devices.enqueueRequest(
        "launch_app",
        JSONObject().put("package", packageName),
    ).also { refresh() }

    fun configureTunnel(endpoint: String, alias: String) {
        val cleanEndpoint = endpoint.trim()
        val cleanAlias = alias.trim()
        if (cleanEndpoint.isBlank() || cleanAlias.isBlank()) return
        try {
            AndroidKeyStoreTunnelCredentials.ensureKeyPair(app, cleanAlias)
            app.webSocket.configure(
                cleanEndpoint,
                AndroidKeyStoreTunnelCredentials(app, cleanAlias),
            )
            app.store.addAction("tunnel", "CONFIGURING", "mTLS")
            app.tunnelStatus.value = "Connecting"
        } catch (_: Exception) {
            app.store.addAction("tunnel", "ERROR", "configuration failed")
            app.tunnelStatus.value = "Configuration failed"
        }
        refresh()
    }

    fun remoteAction(bridge: BridgeKind, action: String) {
        app.devices.remote(bridge, action, JSONObject())
        refresh()
    }
}
