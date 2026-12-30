package app.jarvis.companion.device

import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.media.AudioManager
import android.net.Uri
import android.net.wifi.WifiManager
import android.os.Build
import android.provider.AlarmClock
import android.provider.Settings
import android.view.KeyEvent
import app.jarvis.companion.KillSwitch
import app.jarvis.companion.data.LocalStore
import app.jarvis.companion.network.JarvisWebSocketClient
import org.json.JSONObject

/**
 * Tier 1 uses user-facing Android Intents or narrowly scoped system APIs. It never directly calls
 * or sends an SMS, and it never disables accessibility or battery protection implicitly.
 */
class DeviceController(
    private val context: Context,
    private val store: LocalStore,
    private val killSwitch: KillSwitch,
    private val remoteBridge: Tier2Bridge,
    private val client: JarvisWebSocketClient? = null,
) {
    private val preferences = context.applicationContext.getSharedPreferences(
        "jarvis_device_controls",
        Context.MODE_PRIVATE,
    )
    private val audioManager = context.getSystemService(AudioManager::class.java)
    private var allowedLaunchPackages = readLaunchPackages()

    fun dial(phoneNumber: String? = null) = protect("dial") {
        val intent = Intent(Intent.ACTION_DIAL)
        if (!phoneNumber.isNullOrBlank()) {
            requireValidPhone(phoneNumber)
            intent.data = Uri.fromParts("tel", phoneNumber, null)
        }
        openIntent(intent)
        record("dial", "INTENT_OPENED")
    }

    /** Opens the system composer; the user must explicitly press send. */
    fun composeSms(phoneNumber: String? = null, body: String? = null) = protect("sms") {
        val intent = Intent(Intent.ACTION_SENDTO)
        if (!phoneNumber.isNullOrBlank()) {
            requireValidPhone(phoneNumber)
            intent.data = Uri.fromParts("smsto", phoneNumber, null)
        }
        if (!body.isNullOrBlank()) intent.putExtra("sms_body", body)
        openIntent(intent)
        record("sms", "COMPOSER_OPENED")
    }

    fun setAlarm(hour: Int? = null, minute: Int? = null, message: String? = null) = protect("alarm") {
        require((hour == null) == (minute == null)) { "Alarm hour and minute must be supplied together" }
        if (hour != null && minute != null) {
            require(hour in 0..23 && minute in 0..59) { "Invalid alarm time" }
        }
        val intent = Intent(AlarmClock.ACTION_SET_ALARM)
        if (hour != null && minute != null) {
            intent.putExtra(AlarmClock.EXTRA_HOUR, hour)
            intent.putExtra(AlarmClock.EXTRA_MINUTES, minute)
        }
        if (!message.isNullOrBlank()) intent.putExtra(AlarmClock.EXTRA_MESSAGE, message)
        openIntent(intent)
        record("alarm", "INTENT_OPENED")
    }

    fun adjustVolume(direction: Int) = protect("volume") {
        require(direction != 0) { "Volume direction is required" }
        val adjustment = if (direction > 0) AudioManager.ADJUST_RAISE else AudioManager.ADJUST_LOWER
        audioManager.adjustStreamVolume(AudioManager.STREAM_MUSIC, adjustment, 0)
        record("volume", if (direction > 0) "RAISED" else "LOWERED")
    }

    fun setBrightness(value: Int) = protect("brightness") {
        require(value in 0..255) { "Brightness must be between 0 and 255" }
        if (!Settings.System.canWrite(context)) {
            throw SecurityException("Write settings permission is required")
        }
        if (!Settings.System.putInt(context.contentResolver, Settings.System.SCREEN_BRIGHTNESS, value)) {
            throw IllegalStateException("Brightness could not be changed")
        }
        record("brightness", "CHANGED")
    }

    fun setWifi(enabled: Boolean) = protect("wifi") {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            // Android 10+ does not permit apps to toggle Wi-Fi directly. Open the user control.
            openIntent(Intent(Settings.ACTION_WIFI_SETTINGS))
            record("wifi", "SETTINGS_OPENED")
        } else {
            val wifiManager = context.getSystemService(WifiManager::class.java)
                ?: throw IllegalStateException("Wi-Fi service is unavailable")
            wifiManager.isWifiEnabled = enabled
            record("wifi", if (enabled) "ENABLED" else "DISABLED")
        }
    }

    fun launchApp(packageName: String) = protect("launch_app") {
        require(packageName.matches(Regex("[A-Za-z0-9_.]+"))) { "Invalid package name" }
        require(packageName in allowedLaunchPackages) { "Package is not on the launch allowlist" }
        val intent = context.packageManager.getLaunchIntentForPackage(packageName)
            ?: throw IllegalArgumentException("Launch activity is not visible")
        openIntent(intent)
        record("launch_app", "INTENT_OPENED")
    }

    /** Configure an explicit package allowlist; there is no arbitrary app-launch fallback. */
    fun configureLaunchPackages(packages: Set<String>) {
        require(packages.all { it.matches(Regex("[A-Za-z0-9_.]+")) }) { "Invalid package name" }
        allowedLaunchPackages = packages.toSet()
        preferences.edit().putString(KEY_ALLOWED_PACKAGES, packages.joinToString(",")).apply()
    }

    fun media(command: String) = protect("media") {
        val keyCode = when (command) {
            "play_pause" -> KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE
            "next" -> KeyEvent.KEYCODE_MEDIA_NEXT
            "previous" -> KeyEvent.KEYCODE_MEDIA_PREVIOUS
            "stop" -> KeyEvent.KEYCODE_MEDIA_STOP
            else -> throw IllegalArgumentException("Unsupported media command")
        }
        val accepted = audioManager.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_DOWN, keyCode))
        audioManager.dispatchMediaKeyEvent(KeyEvent(KeyEvent.ACTION_UP, keyCode))
        if (!accepted) throw IllegalStateException("No media session accepted the key event")
        record("media", command.uppercase())
    }

    /** Queue a tier-1 request for the core gate; the phone never self-approves this request. */
    fun enqueueRequest(action: String, payload: JSONObject = JSONObject()) = protect("request") {
        require(action in ALLOWED_REQUESTS) { "Device request is not allowlisted" }
        val currentClient = client
            ?: throw IllegalStateException("Policy-gated request transport is not configured")
        val envelope = JSONObject()
            .put("type", "device_request")
            .put("tier", 1)
            .put("action", action)
            .put("payload", JSONObject(payload.toString()))
        val item = currentClient.enqueueJson(envelope.toString())
        record("request_$action", "QUEUED", "outbox_${item.id}")
    }

    /** Tier 2 is queued to the private tunnel and remains subject to the core policy gate. */
    fun remote(bridge: BridgeKind, action: String, payload: JSONObject = JSONObject()) = protect("remote") {
        val item = remoteBridge.enqueue(bridge, action, payload)
        record("remote_${bridge.name.lowercase()}", "QUEUED", "outbox_${item.id}")
    }

    private fun protect(action: String, block: () -> Unit) {
        if (killSwitch.engaged) {
            record(action, "DENIED", "kill switch")
            return
        }
        try {
            block()
        } catch (_: SecurityException) {
            record(action, "DENIED", "permission or allowlist")
        } catch (_: IllegalArgumentException) {
            record(action, "DENIED", "invalid action")
        } catch (_: ActivityNotFoundException) {
            record(action, "ERROR", "no activity available")
        } catch (_: Exception) {
            record(action, "ERROR", "action failed")
        }
    }

    private fun openIntent(intent: Intent) {
        context.startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }

    private fun record(action: String, status: String, detail: String = "") {
        store.addAction(action, status, detail)
    }

    private fun requireValidPhone(value: String) {
        require(value.matches(Regex("[+0-9 ()-]+"))) { "Invalid phone number" }
    }

    private fun readLaunchPackages(): Set<String> = preferences
        .getString(KEY_ALLOWED_PACKAGES, "")
        .orEmpty()
        .split(",")
        .map { it.trim() }
        .filter { it.isNotBlank() }
        .toSet()

    companion object {
        private const val KEY_ALLOWED_PACKAGES = "allowed_launch_packages"
        private val ALLOWED_REQUESTS = setOf(
            "dial",
            "sms",
            "alarm",
            "volume",
            "brightness",
            "wifi",
            "launch_app",
            "media",
        )
    }
}
