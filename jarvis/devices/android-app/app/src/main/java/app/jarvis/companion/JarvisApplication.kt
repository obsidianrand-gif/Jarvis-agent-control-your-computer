package app.jarvis.companion

import android.app.Application
import app.jarvis.companion.data.LocalStore
import app.jarvis.companion.device.DeviceController
import app.jarvis.companion.device.WebSocketTier2Bridge
import app.jarvis.companion.network.JarvisWebSocketClient
import app.jarvis.companion.voice.VoiceController
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow

class JarvisApplication : Application() {
    val appScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    val tunnelStatus = MutableStateFlow("Not configured")
    lateinit var store: LocalStore
        private set
    lateinit var killSwitch: KillSwitch
        private set
    lateinit var webSocket: JarvisWebSocketClient
        private set
    lateinit var voice: VoiceController
        private set
    lateinit var devices: DeviceController
        private set

    override fun onCreate() {
        super.onCreate()
        store = LocalStore(this)
        killSwitch = KillSwitch(this)
        webSocket = JarvisWebSocketClient(
            store = store,
            scope = appScope,
            killSwitch = killSwitch,
            onStatus = { status -> tunnelStatus.value = status },
            onMessage = { message ->
                // The callback can arrive after construction but before the voice field is ready.
                if (::voice.isInitialized) voice.handleRemoteMessage(message)
            },
        )
        voice = VoiceController(this, store, appScope, webSocket, killSwitch)
        devices = DeviceController(
            context = this,
            store = store,
            killSwitch = killSwitch,
            remoteBridge = WebSocketTier2Bridge(webSocket),
            client = webSocket,
        )
    }
}
