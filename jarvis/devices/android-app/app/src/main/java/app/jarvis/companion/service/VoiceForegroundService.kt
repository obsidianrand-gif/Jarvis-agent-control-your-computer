package app.jarvis.companion.service

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import app.jarvis.companion.JarvisApplication
import app.jarvis.companion.MainActivity
import app.jarvis.companion.R

class VoiceForegroundService : Service() {
    private val app: JarvisApplication by lazy { application as JarvisApplication }
    private var wakeLock: PowerManager.WakeLock? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                app.voice.stopAll()
                stopForeground(STOP_FOREGROUND_REMOVE)
                stopSelf()
            }
            ACTION_PUSH_TO_TALK -> {
                showForegroundNotification()
                acquireWakeLock()
                app.voice.togglePushToTalk()
            }
            ACTION_START, null -> {
                showForegroundNotification()
                acquireWakeLock()
                app.voice.startWakeWordIfEnabled()
            }
            else -> {
                showForegroundNotification()
                acquireWakeLock()
            }
        }
        return if (intent?.action == ACTION_STOP) START_NOT_STICKY else START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        app.voice.stopAll()
        releaseWakeLock()
        super.onDestroy()
    }

    private fun showForegroundNotification() {
        val activityIntent = PendingIntent.getActivity(
            this,
            REQUEST_ACTIVITY,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val talkIntent = PendingIntent.getService(
            this,
            REQUEST_PUSH_TO_TALK,
            Intent(this, VoiceForegroundService::class.java).setAction(ACTION_PUSH_TO_TALK),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val notification = NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle(getString(R.string.app_name))
            .setContentText("Voice foreground active · Push to talk")
            .setContentIntent(activityIntent)
            .addAction(android.R.drawable.ic_media_play, "Push to talk", talkIntent)
            .setCategory(NotificationCompat.CATEGORY_SERVICE)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setOngoing(true)
            .build()
        ServiceCompat.startForeground(
            this,
            NOTIFICATION_ID,
            notification,
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE,
        )
    }

    private fun createNotificationChannel() {
        val manager = getSystemService(NotificationManager::class.java) ?: return
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.voice_channel_name),
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = getString(R.string.voice_channel_description)
        }
        manager.createNotificationChannel(channel)
    }

    /** Bounded to reduce battery drain; always-on use requires explicit battery guidance. */
    private fun acquireWakeLock() {
        if (wakeLock?.isHeld == true) return
        val powerManager = getSystemService(PowerManager::class.java) ?: return
        val lock = powerManager.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "Jarvis:Voice")
        lock.setReferenceCounted(false)
        wakeLock = lock
        lock.acquire(WAKE_LOCK_TIMEOUT_MS)
    }

    private fun releaseWakeLock() {
        wakeLock?.let { lock ->
            if (lock.isHeld) lock.release()
        }
        wakeLock = null
    }

    companion object {
        const val ACTION_START = "app.jarvis.companion.action.START_VOICE"
        const val ACTION_STOP = "app.jarvis.companion.action.STOP_VOICE"
        const val ACTION_PUSH_TO_TALK = "app.jarvis.companion.action.PUSH_TO_TALK"
        private const val CHANNEL_ID = "jarvis_voice"
        private const val NOTIFICATION_ID = 7001
        private const val REQUEST_ACTIVITY = 7002
        private const val REQUEST_PUSH_TO_TALK = 7003
        private const val WAKE_LOCK_TIMEOUT_MS = 30 * 60 * 1000L

        fun start(context: Context) {
            context.startForegroundService(
                Intent(context, VoiceForegroundService::class.java).setAction(ACTION_START),
            )
        }

        fun stop(context: Context) {
            context.startForegroundService(
                Intent(context, VoiceForegroundService::class.java).setAction(ACTION_STOP),
            )
        }
    }
}
