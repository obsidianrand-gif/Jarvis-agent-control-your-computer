package app.jarvis.companion.voice

import android.util.Base64
import app.jarvis.companion.network.TunnelCredentials
import app.jarvis.companion.network.newMutualTlsClient
import app.jarvis.companion.network.validateWebSocketEndpoint
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.withTimeout
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.io.IOException

enum class AsrMode {
    ON_DEVICE,
    SERVER,
}

interface StreamingAsrClient {
    val mode: AsrMode
    suspend fun start(sessionId: String)
    suspend fun sendAudio(chunk: ByteArray)
    suspend fun stop(): String
    fun cancel()
}

/** Inject a model-backed local engine; no model weights are downloaded or bundled by the app. */
interface OnDeviceAsrEngine {
    suspend fun start(sessionId: String)
    suspend fun sendAudio(chunk: ByteArray)
    suspend fun stop(): String
    fun cancel()
}

class OnDeviceAsrClient(
    private val engine: OnDeviceAsrEngine,
) : StreamingAsrClient {
    override val mode: AsrMode = AsrMode.ON_DEVICE
    override suspend fun start(sessionId: String) = engine.start(sessionId)
    override suspend fun sendAudio(chunk: ByteArray) = engine.sendAudio(chunk)
    override suspend fun stop(): String = engine.stop()
    override fun cancel() = engine.cancel()
}

/** Explicit fail-closed default until an operator supplies and validates a local ASR engine. */
class UnavailableOnDeviceAsrEngine : OnDeviceAsrEngine {
    private fun unavailable(): Nothing =
        throw IllegalStateException(
            "On-device ASR engine is not configured; provide a validated local model engine",
        )

    override suspend fun start(sessionId: String) = unavailable()
    override suspend fun sendAudio(chunk: ByteArray) = unavailable()
    override suspend fun stop(): String = unavailable()
    override fun cancel() = Unit
}

/** Server streaming ASR over the same wss/mTLS trust boundary as device actions. */
class WebSocketStreamingAsrClient(
    endpoint: String,
    private val credentials: TunnelCredentials,
) : StreamingAsrClient {
    override val mode: AsrMode = AsrMode.SERVER
    private val endpoint = validateWebSocketEndpoint(endpoint)
    private var client = newMutualTlsClient(credentials)
    private var socket: WebSocket? = null
    private var sessionId: String = ""
    private var opened = CompletableDeferred<Unit>()
    private var transcript = CompletableDeferred<String>()

    private val listener = object : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: Response) {
            opened.complete(Unit)
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            try {
                val json = JSONObject(text)
                when (json.optString("type")) {
                    "transcript" -> transcript.complete(json.optString("text"))
                    "error" -> transcript.completeExceptionally(IOException("ASR server error"))
                }
            } catch (_: Exception) {
                transcript.completeExceptionally(IOException("Invalid ASR server response"))
            }
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            val failure = IOException("ASR WebSocket disconnected")
            opened.completeExceptionally(failure)
            transcript.completeExceptionally(failure)
        }
    }

    override suspend fun start(sessionId: String) {
        this.sessionId = sessionId
        opened = CompletableDeferred()
        transcript = CompletableDeferred()
        val request = Request.Builder().url(endpoint).build()
        socket = client.newWebSocket(request, listener)
        withTimeout(15_000) { opened.await() }
    }

    override suspend fun sendAudio(chunk: ByteArray) {
        val currentSocket = socket ?: throw IllegalStateException("ASR WebSocket is not connected")
        val message = JSONObject()
            .put("type", "audio")
            .put("session_id", sessionId)
            .put("audio_base64", Base64.encodeToString(chunk, Base64.NO_WRAP))
            .toString()
        if (!currentSocket.send(message)) throw IOException("ASR audio could not be queued")
    }

    override suspend fun stop(): String {
        val currentSocket = socket
            ?: throw IllegalStateException("ASR WebSocket is not connected")
        currentSocket.send(
            JSONObject()
                .put("type", "end")
                .put("session_id", sessionId)
                .toString(),
        )
        return withTimeout(20_000) { transcript.await() }
    }

    override fun cancel() {
        socket?.close(1000, "cancelled")
        socket = null
        client.dispatcher.executorService.shutdown()
        client.connectionPool.evictAll()
    }
}
