package app.jarvis.companion.voice

import kotlinx.coroutines.CoroutineScope

/** Model-specific wake-word decision boundary. Audio chunks remain in memory. */
interface WakeWordEngine {
    suspend fun detect(chunk: ByteArray): Boolean
}

class UnavailableWakeWordEngine : WakeWordEngine {
    override suspend fun detect(chunk: ByteArray): Boolean {
        throw IllegalStateException(
            "Wake-word model is not configured; provide a validated local wake-word engine",
        )
    }
}

/** Runs a local wake-word engine over PCM chunks; detection never persists raw audio. */
class AudioRecordWakeWordDetector(
    context: android.content.Context,
    scope: CoroutineScope,
    private val engine: WakeWordEngine,
    private val onDetected: () -> Unit,
    private val onError: (String) -> Unit = {},
) {
    private val capture = PcmCapture(
        context = context,
        scope = scope,
        onChunk = { chunk ->
            if (engine.detect(chunk)) onDetected()
        },
        onError = onError,
    )

    fun start() = capture.start()
    fun stop() = capture.stop()
}
