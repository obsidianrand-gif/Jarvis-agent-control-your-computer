package app.jarvis.companion.voice

import android.content.Context
import android.speech.tts.TextToSpeech
import app.jarvis.companion.KillSwitch
import app.jarvis.companion.data.LocalStore
import app.jarvis.companion.network.JarvisWebSocketClient
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import org.json.JSONObject
import java.util.UUID

/** Coordinates local capture, pluggable ASR, TTS, chat enqueueing, and fail-closed controls. */
class VoiceController(
    private val context: Context,
    private val store: LocalStore,
    private val scope: CoroutineScope,
    private val webSocket: JarvisWebSocketClient,
    private val killSwitch: KillSwitch,
) {
    private val preferences = context.applicationContext.getSharedPreferences(
        "jarvis_voice",
        Context.MODE_PRIVATE,
    )
    private var onDeviceEngine: OnDeviceAsrEngine = UnavailableOnDeviceAsrEngine()
    private var wakeWordEngine: WakeWordEngine = UnavailableWakeWordEngine()
    private var asrClient: StreamingAsrClient? = null
    private var capture: PcmCapture? = null
    private var wakeWordDetector: AudioRecordWakeWordDetector? = null
    private var ttsReady = false

    private val tts = TextToSpeech(context) { status ->
        ttsReady = status == TextToSpeech.SUCCESS
    }

    private val _listening = MutableStateFlow(false)
    val listening: StateFlow<Boolean> = _listening.asStateFlow()
    private val _status = MutableStateFlow("Ready")
    val status: StateFlow<String> = _status.asStateFlow()

    var asrMode: AsrMode
        get() = if (preferences.getString(KEY_ASR_MODE, "on_device") == "server") {
            AsrMode.SERVER
        } else {
            AsrMode.ON_DEVICE
        }
        set(value) {
            preferences.edit().putString(KEY_ASR_MODE, value.name.lowercase()).apply()
        }

    var wakeWordEnabled: Boolean
        get() = preferences.getBoolean(KEY_WAKE_WORD_ENABLED, false)
        set(value) {
            preferences.edit().putBoolean(KEY_WAKE_WORD_ENABLED, value).apply()
            if (!value) stopWakeWord()
        }

    init {
        killSwitch.addListener { engaged ->
            if (engaged) {
                stopAll()
                _status.value = "Kill switch engaged"
            } else {
                _status.value = "Ready"
            }
        }
    }

    /** Supply a validated local model engine; the scaffold does not download model weights. */
    fun setOnDeviceEngine(engine: OnDeviceAsrEngine) {
        onDeviceEngine = engine
    }

    /** Supply a validated local wake-word model; detection remains disabled until enabled. */
    fun setWakeWordEngine(engine: WakeWordEngine) {
        wakeWordEngine = engine
    }

    fun submitText(text: String) {
        val clean = text.trim()
        if (clean.isEmpty()) return
        store.addChatMessage("user", clean)
        if (killSwitch.engaged) {
            store.addAction("chat", "DENIED", "kill switch")
            _status.value = "Kill switch engaged"
            return
        }
        val payload = JSONObject()
            .put("type", "chat")
            .put("text", clean)
            .toString()
        val item = webSocket.enqueueJson(payload)
        val status = if (webSocket.isConnected) "QUEUED" else "OFFLINE_QUEUED"
        store.addAction("chat", status, "outbox_${item.id}")
        _status.value = if (webSocket.isConnected) "Message queued" else "Offline; message queued"
    }

    /** Accept only passive remote TTS/status messages; remote text never executes a device action. */
    fun handleRemoteMessage(message: String) {
        try {
            val json = JSONObject(message)
            when (json.optString("type")) {
                "tts" -> speak(json.optString("text"))
                "action_result" -> store.addAction("remote", "RECEIVED", "server event")
            }
        } catch (_: Exception) {
            store.addAction("remote", "ERROR", "invalid server response")
        }
    }

    fun startPushToTalk() {
        if (killSwitch.engaged) {
            _status.value = "Kill switch engaged"
            return
        }
        if (_listening.value || asrClient != null) return
        scope.launch {
            try {
                val client = when (asrMode) {
                    AsrMode.SERVER -> webSocket.createAsrClient()
                    AsrMode.ON_DEVICE -> OnDeviceAsrClient(onDeviceEngine)
                }
                asrClient = client
                _status.value = "Connecting speech recognizer"
                client.start(UUID.randomUUID().toString())
                capture = PcmCapture(
                    context = context,
                    scope = scope,
                    onChunk = { chunk -> client.sendAudio(chunk) },
                    onError = { _status.value = it },
                )
                capture?.start()
                _listening.value = true
                _status.value = "Listening"
            } catch (cancellation: CancellationException) {
                throw cancellation
            } catch (exception: Exception) {
                capture?.stop()
                capture = null
                asrClient?.cancel()
                asrClient = null
                _listening.value = false
                _status.value = voiceError(exception)
            }
        }
    }

    fun stopPushToTalk() {
        if (!(_listening.value || asrClient != null)) return
        scope.launch {
            capture?.stop()
            capture = null
            val client = asrClient ?: return@launch
            try {
                _status.value = "Processing speech"
                val transcript = client.stop()
                if (transcript.isNotBlank()) submitText(transcript)
                _status.value = "Ready"
            } catch (cancellation: CancellationException) {
                throw cancellation
            } catch (exception: Exception) {
                _status.value = voiceError(exception)
            } finally {
                client.cancel()
                asrClient = null
                _listening.value = false
            }
        }
    }

    fun togglePushToTalk() {
        if (_listening.value || asrClient != null) stopPushToTalk() else startPushToTalk()
    }

    fun startWakeWord() {
        if (killSwitch.engaged || wakeWordDetector != null) return
        scope.launch {
            try {
                val detector = AudioRecordWakeWordDetector(
                    context = context,
                    scope = scope,
                    engine = wakeWordEngine,
                    onDetected = {
                        scope.launch {
                            stopWakeWord()
                            startPushToTalk()
                        }
                    },
                    onError = { _status.value = it },
                )
                detector.start()
                wakeWordDetector = detector
                _status.value = "Wake word listening"
            } catch (cancellation: CancellationException) {
                throw cancellation
            } catch (exception: Exception) {
                _status.value = voiceError(exception)
            }
        }
    }

    fun stopWakeWord() {
        wakeWordDetector?.stop()
        wakeWordDetector = null
        if (!_listening.value) _status.value = "Ready"
    }

    fun startWakeWordIfEnabled() {
        if (wakeWordEnabled) startWakeWord()
    }

    fun speak(text: String) {
        if (text.isBlank()) return
        scope.launch(Dispatchers.Main) {
            if (!ttsReady) {
                _status.value = "Text-to-speech is initializing"
                return@launch
            }
            tts.speak(text, TextToSpeech.QUEUE_FLUSH, null, UUID.randomUUID().toString())
        }
    }

    fun stopPlayback() {
        tts.stop()
    }

    fun stopAll() {
        capture?.stop()
        capture = null
        wakeWordDetector?.stop()
        wakeWordDetector = null
        asrClient?.cancel()
        asrClient = null
        _listening.value = false
        tts.stop()
    }

    fun shutdown() {
        stopAll()
        tts.shutdown()
    }

    private fun voiceError(exception: Exception): String = when (exception) {
        is SecurityException -> "Microphone permission is required"
        is IllegalArgumentException -> "Voice configuration is invalid"
        else -> "Voice capture is unavailable; check ASR configuration"
    }

    companion object {
        private const val KEY_ASR_MODE = "asr_mode"
        private const val KEY_WAKE_WORD_ENABLED = "wake_word_enabled"
    }
}
