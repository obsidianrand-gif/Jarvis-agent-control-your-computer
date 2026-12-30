package app.jarvis.companion.data

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper

data class ChatMessage(
    val id: Long,
    val role: String,
    val body: String,
    val createdAt: Long,
)

data class ActionLogEntry(
    val id: Long,
    val action: String,
    val status: String,
    val detail: String,
    val createdAt: Long,
)

data class OutboxItem(
    val id: Long,
    val idempotencyKey: String,
    val payload: String,
    val status: String,
    val attempts: Int,
    val nextAttemptAt: Long,
)

/**
 * Small local SQLite store for the companion. It deliberately uses SQLiteOpenHelper instead of
 * adding a code-generation dependency to this scaffold. All methods are serialized because the
 * foreground service, UI, and WebSocket callbacks can access the store from different threads.
 */
class LocalStore(context: Context) : SQLiteOpenHelper(
    context.applicationContext,
    DATABASE_NAME,
    null,
    DATABASE_VERSION,
) {
    companion object {
        private const val DATABASE_NAME = "jarvis-companion.sqlite"
        private const val DATABASE_VERSION = 1
        private const val TABLE_CHAT = "chat_messages"
        private const val TABLE_ACTIONS = "action_log"
        private const val TABLE_OUTBOX = "outbox"
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE $TABLE_CHAT (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                role TEXT NOT NULL,
                body TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """.trimIndent(),
        )
        db.execSQL(
            """
            CREATE TABLE $TABLE_ACTIONS (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                status TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            )
            """.trimIndent(),
        )
        db.execSQL(
            """
            CREATE TABLE $TABLE_OUTBOX (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """.trimIndent(),
        )
        db.execSQL(
            "CREATE INDEX idx_outbox_pending ON $TABLE_OUTBOX(status, next_attempt_at)",
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        // Version 1 is the initial scaffold schema. Future migrations must be additive and tested.
    }

    @Synchronized
    fun addChatMessage(role: String, body: String): ChatMessage {
        val createdAt = System.currentTimeMillis()
        val values = ContentValues().apply {
            put("role", role)
            put("body", body)
            put("created_at", createdAt)
        }
        val id = writableDatabase.insert(TABLE_CHAT, null, values)
        return ChatMessage(id, role, body, createdAt)
    }

    @Synchronized
    fun recentChatMessages(limit: Int = 100): List<ChatMessage> {
        val cursor = readableDatabase.query(
            TABLE_CHAT,
            null,
            null,
            null,
            null,
            null,
            "id DESC",
            limit.coerceIn(1, 500).toString(),
        )
        val messages = mutableListOf<ChatMessage>()
        try {
            while (cursor.moveToNext()) {
                messages += ChatMessage(
                    id = cursor.getLong(cursor.getColumnIndexOrThrow("id")),
                    role = cursor.getString(cursor.getColumnIndexOrThrow("role")),
                    body = cursor.getString(cursor.getColumnIndexOrThrow("body")),
                    createdAt = cursor.getLong(cursor.getColumnIndexOrThrow("created_at")),
                )
            }
        } finally {
            cursor.close()
        }
        return messages.asReversed()
    }

    @Synchronized
    fun addAction(action: String, status: String, detail: String = ""): ActionLogEntry {
        val createdAt = System.currentTimeMillis()
        val values = ContentValues().apply {
            put("action", action)
            put("status", status)
            put("detail", detail)
            put("created_at", createdAt)
        }
        val id = writableDatabase.insert(TABLE_ACTIONS, null, values)
        return ActionLogEntry(id, action, status, detail, createdAt)
    }

    @Synchronized
    fun recentActions(limit: Int = 100): List<ActionLogEntry> {
        val cursor = readableDatabase.query(
            TABLE_ACTIONS,
            null,
            null,
            null,
            null,
            null,
            "id DESC",
            limit.coerceIn(1, 500).toString(),
        )
        val actions = mutableListOf<ActionLogEntry>()
        try {
            while (cursor.moveToNext()) {
                actions += ActionLogEntry(
                    id = cursor.getLong(cursor.getColumnIndexOrThrow("id")),
                    action = cursor.getString(cursor.getColumnIndexOrThrow("action")),
                    status = cursor.getString(cursor.getColumnIndexOrThrow("status")),
                    detail = cursor.getString(cursor.getColumnIndexOrThrow("detail")),
                    createdAt = cursor.getLong(cursor.getColumnIndexOrThrow("created_at")),
                )
            }
        } finally {
            cursor.close()
        }
        return actions.asReversed()
    }

    /** Commit an idempotent outbox row before returning it to a network caller. */
    @Synchronized
    fun enqueueOutbox(idempotencyKey: String, payload: String): OutboxItem {
        require(idempotencyKey.isNotBlank()) { "idempotency key is required" }
        require(payload.isNotBlank()) { "outbox payload is required" }
        outboxByKey(idempotencyKey)?.let { return it }
        val now = System.currentTimeMillis()
        val values = ContentValues().apply {
            put("idempotency_key", idempotencyKey)
            put("payload", payload)
            put("status", "PENDING")
            put("attempts", 0)
            put("next_attempt_at", 0L)
            put("last_error", "")
            put("created_at", now)
            put("updated_at", now)
        }
        writableDatabase.insertWithOnConflict(
            TABLE_OUTBOX,
            null,
            values,
            SQLiteDatabase.CONFLICT_IGNORE,
        )
        return outboxByKey(idempotencyKey)
            ?: error("outbox row was not persisted")
    }

    @Synchronized
    fun pendingOutbox(now: Long = System.currentTimeMillis()): List<OutboxItem> {
        val cursor = readableDatabase.query(
            TABLE_OUTBOX,
            null,
            "status = ? AND next_attempt_at <= ?",
            arrayOf("PENDING", now.toString()),
            null,
            null,
            "id ASC",
        )
        val items = mutableListOf<OutboxItem>()
        try {
            while (cursor.moveToNext()) items += readOutbox(cursor)
        } finally {
            cursor.close()
        }
        return items
    }

    @Synchronized
    fun pendingOutboxCount(): Int {
        val cursor = readableDatabase.rawQuery(
            "SELECT COUNT(*) FROM $TABLE_OUTBOX WHERE status = 'PENDING'",
            null,
        )
        try {
            return if (cursor.moveToFirst()) cursor.getInt(0) else 0
        } finally {
            cursor.close()
        }
    }

    @Synchronized
    fun markOutboxSentByKey(idempotencyKey: String) {
        val values = ContentValues().apply {
            put("status", "SENT")
            put("last_error", "")
            put("updated_at", System.currentTimeMillis())
        }
        writableDatabase.update(
            TABLE_OUTBOX,
            values,
            "idempotency_key = ? AND status = 'PENDING'",
            arrayOf(idempotencyKey),
        )
    }

    /** Keep the row pending with bounded exponential backoff; never persist provider error text. */
    @Synchronized
    fun markOutboxFailed(id: Long, now: Long = System.currentTimeMillis()) {
        val item = outboxById(id) ?: return
        val attempts = item.attempts + 1
        val backoff = minOf(300_000L, 1_000L shl (attempts - 1).coerceAtMost(8))
        val values = ContentValues().apply {
            put("attempts", attempts)
            put("next_attempt_at", now + backoff)
            put("last_error", "DELIVERY_FAILED")
            put("updated_at", now)
        }
        writableDatabase.update(TABLE_OUTBOX, values, "id = ?", arrayOf(id.toString()))
    }

    private fun outboxByKey(key: String): OutboxItem? {
        val cursor = readableDatabase.query(
            TABLE_OUTBOX,
            null,
            "idempotency_key = ?",
            arrayOf(key),
            null,
            null,
            null,
            "1",
        )
        try {
            return if (cursor.moveToFirst()) readOutbox(cursor) else null
        } finally {
            cursor.close()
        }
    }

    private fun outboxById(id: Long): OutboxItem? {
        val cursor = readableDatabase.query(
            TABLE_OUTBOX,
            null,
            "id = ?",
            arrayOf(id.toString()),
            null,
            null,
            null,
            "1",
        )
        try {
            return if (cursor.moveToFirst()) readOutbox(cursor) else null
        } finally {
            cursor.close()
        }
    }

    private fun readOutbox(cursor: android.database.Cursor): OutboxItem = OutboxItem(
        id = cursor.getLong(cursor.getColumnIndexOrThrow("id")),
        idempotencyKey = cursor.getString(cursor.getColumnIndexOrThrow("idempotency_key")),
        payload = cursor.getString(cursor.getColumnIndexOrThrow("payload")),
        status = cursor.getString(cursor.getColumnIndexOrThrow("status")),
        attempts = cursor.getInt(cursor.getColumnIndexOrThrow("attempts")),
        nextAttemptAt = cursor.getLong(cursor.getColumnIndexOrThrow("next_attempt_at")),
    )
}
