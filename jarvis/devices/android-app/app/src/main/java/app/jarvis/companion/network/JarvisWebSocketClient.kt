package app.jarvis.companion.network

import app.jarvis.companion.KillSwitch
import app.jarvis.companion.data.LocalStore
import app.jarvis.companion.data.OutboxItem
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.util.UUID

/**
 * mTLS WebSocket transport with a durable, idempotent offline outbox.
 *
 * Outgoing JSON must be an object. The client adds `idempotency_key` before committing the row.
 * The server acknowledges with `{"type":"ack","idempotency_key":"..."}` or a `SENT`/`ACK`
 * status. A successful `WebSocket.send` alone is deliberately not treated as delivery.
 */
class JarvisWebSocketClient(
    private val store: LocalStore,
    private val scope: CoroutineScope,
    private val killSwitch: KillSwitch,
    private val onStatus: (String) -> Unit = {},
    private val onMessage: (String) -> Unit = {},
) {
    private val lock = Any()
    private val inFlight = mutableMapOf<Long, String>()
    private var client: OkHttpClient? = null
    private var socket: WebSocket? = null
    private var endpoint: String? = null
    private var credentials: TunnelCredentials? = null
    private var reconnectScheduled = false
    private var drainScheduled = false
    private var closed = false

    @Volatile
    private var paused = killSwitch.engaged

    val isConnected: Boolean
        get() = socket != null

    init {
        killSwitch.addListener { engaged ->
            paused = engaged
            if (!engaged) drain()
        }
    }

    @Synchronized
    fun configure(endpoint: String, credentials: TunnelCredentials) {
        val validatedEndpoint = validateWebSocketEndpoint(endpoint)
        closeSocket()
        closed = false
        this.endpoint = validatedEndpoint
        this.credentials = credentials
        client = newMutualTlsClient(credentials)
        connect()
    }

    @Synchronized
    fun connect() {
        if (closed || socket != null) return
        val currentClient = client ?: return
        val currentEndpoint = endpoint ?: return
        val request = Request.Builder().url(currentEndpoint).build()
        socket = currentClient.newWebSocket(request, listener)
    }

    /** Persist first, then make a best-effort write. The row remains pending until acknowledged. */
    fun enqueueJson(payload: String): OutboxItem {
        val json = try {
            JSONObject(payload)
        } catch (exception: Exception) {
            throw IllegalArgumentException("Outbox payload must be a JSON object", exception)
        }
        val idempotencyKey = UUID.randomUUID().toString()
        json.put("idempotency_key", idempotencyKey)
        val item = store.enqueueOutbox(idempotencyKey, json.toString())
        scope.launch(Dispatchers.IO) { drain() }
        return item
    }

    fun drain() {
        if (paused || closed) return
        val currentSocket = socket ?: return
        val pending = store.pendingOutbox()
        for (item in pending) {
            val shouldWrite = synchronized(lock) {
                if (item.id in inFlight) {
                    false
                } else {
                    inFlight[item.id] = item.idempotencyKey
                    true
                }
            }
            if (!shouldWrite) continue
            if (!currentSocket.send(item.payload)) {
                synchronized(lock) { inFlight -= item.id }
                store.markOutboxFailed(item.id)
                break
            }
        }
    }

    fun createAsrClient(): WebSocketStreamingAsrClient {
        val currentEndpoint = endpoint
            ?: throw IllegalStateException("Private WebSocket endpoint is not configured")
        val currentCredentials = credentials
            ?: throw IllegalStateException("mTLS credentials are not configured")
        return WebSocketStreamingAsrClient(currentEndpoint, currentCredentials)
    }

    @Synchronized
    fun close() {
        closed = true
        closeSocket()
        client?.dispatcher?.executorService?.shutdown()
        client?.connectionPool?.evictAll()
        client = null
    }

    private fun closeSocket() {
        socket?.close(1000, "closed")
        socket = null
        synchronized(lock) { inFlight.clear() }
    }

    private fun scheduleReconnect() {
        if (closed || reconnectScheduled || endpoint == null) return
        reconnectScheduled = true
        scope.launch {
            delay(5_000)
            reconnectScheduled = false
            if (!closed && socket == null) connect()
        }
    }

    /** Re-evaluate durable backoff deadlines while a connection remains open. */
    private fun scheduleDrainLoop() {
        if (drainScheduled || closed) return
        drainScheduled = true
        scope.launch {
            while (!closed && socket != null) {
                delay(1_000)
                drain()
            }
            drainScheduled = false
        }
    }

    private fun handleMessage(message: String) {
        val acknowledgment = acknowledgmentKey(message)
        if (acknowledgment != null) {
            synchronized(lock) {
                val acknowledgedIds = inFlight.filter { it.value == acknowledgment }.keys
                acknowledgedIds.forEach { inFlight.remove(it) }
            }
            store.markOutboxSentByKey(acknowledgment)
            onStatus("acknowledged")
            return
        }
        onMessage(message)
    }

    private fun acknowledgmentKey(message: String): String? {
        return try {
            val json = JSONObject(message)
            val key = json.optString("idempotency_key")
            if (key.isBlank()) return null
            val type = json.optString("type")
            val status = json.optString("status")
            if (
                type.equals("ack", ignoreCase = true) ||
                status.equals("sent", ignoreCase = true) ||
                status.equals("ack", ignoreCase = true)
            ) {
                key
            } else {
                null
            }
        } catch (_: Exception) {
            null
        }
    }

    private val listener = object : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: Response) {
            onStatus("connected")
            scope.launch(Dispatchers.IO) { drain() }
            scheduleDrainLoop()
        }

        override fun onMessage(webSocket: WebSocket, text: String) {
            handleMessage(text)
        }

        override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
            if (socket === webSocket) socket = null
            webSocket.close(code, reason)
        }

        override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
            if (socket === webSocket) socket = null
            val failedIds = synchronized(lock) {
                val ids = inFlight.keys.toList()
                inFlight.clear()
                ids
            }
            failedIds.forEach { store.markOutboxFailed(it) }
            onStatus("offline")
            scheduleReconnect()
        }

        override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
            if (socket === webSocket) socket = null
            val failedIds = synchronized(lock) {
                val ids = inFlight.keys.toList()
                inFlight.clear()
                ids
            }
            failedIds.forEach { store.markOutboxFailed(it) }
            onStatus("offline")
            scheduleReconnect()
        }
    }
}
