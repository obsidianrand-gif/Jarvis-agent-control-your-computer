package app.jarvis.companion.permissions

import android.Manifest
import android.app.Activity
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat

class PermissionManager(private val context: Context) {
    fun hasMicrophonePermission(): Boolean = ContextCompat.checkSelfPermission(
        context,
        Manifest.permission.RECORD_AUDIO,
    ) == PackageManager.PERMISSION_GRANTED

    fun hasNotificationPermission(): Boolean = Build.VERSION.SDK_INT < 33 ||
        ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) ==
        PackageManager.PERMISSION_GRANTED

    fun requestVoicePermissions(activity: Activity) {
        val permissions = mutableListOf(Manifest.permission.RECORD_AUDIO)
        if (Build.VERSION.SDK_INT >= 33 && !hasNotificationPermission()) {
            permissions += Manifest.permission.POST_NOTIFICATIONS
        }
        ActivityCompat.requestPermissions(activity, permissions.toTypedArray(), REQUEST_VOICE)
    }

    fun isNotificationListenerEnabled(): Boolean = enabledComponents(
        "enabled_notification_listeners",
    ).contains(ComponentName(context.packageName, NOTIFICATION_LISTENER_CLASS))

    fun isAccessibilityServiceEnabled(): Boolean = enabledComponents(
        "enabled_accessibility_services",
    ).contains(ComponentName(context.packageName, ACCESSIBILITY_SERVICE_CLASS))

    /**
     * Explicitly enable only the isolated component after disclosure. Android must still grant
     * accessibility access separately; this method never grants that access itself.
     */
    fun setAccessibilityModuleEnabled(enabled: Boolean, disclosureAccepted: Boolean = false) {
        if (enabled) require(disclosureAccepted) { "Accessibility disclosure was not accepted" }
        val component = ComponentName(context.packageName, ACCESSIBILITY_SERVICE_CLASS)
        context.packageManager.setComponentEnabledSetting(
            component,
            if (enabled) PackageManager.COMPONENT_ENABLED_STATE_ENABLED
            else PackageManager.COMPONENT_ENABLED_STATE_DISABLED,
            PackageManager.DONT_KILL_APP,
        )
    }

    fun openNotificationListenerSettings() = openSettings(Settings.ACTION_NOTIFICATION_LISTENER_SETTINGS)
    fun openAccessibilitySettings() = openSettings(Settings.ACTION_ACCESSIBILITY_SETTINGS)
    fun openWriteSettings() = openSettings(
        Intent(
            Settings.ACTION_MANAGE_WRITE_SETTINGS,
            Uri.parse("package:${context.packageName}"),
        ),
    )
    fun openAppSettings() = openSettings(
        Intent(
            Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
            Uri.parse("package:${context.packageName}"),
        ),
    )
    fun openBatterySettings() = openSettings(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)

    fun batteryOptimizationExempted(): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) return true
        val powerManager = context.getSystemService(PowerManager::class.java) ?: return false
        return powerManager.isIgnoringBatteryOptimizations
    }

    /** Called only from an explicit UI action; never requested during service startup. */
    fun requestBatteryExemption(activity: Activity) {
        if (batteryOptimizationExempted()) return
        try {
            activity.startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS))
        } catch (_: Exception) {
            openBatterySettings()
        }
    }

    private fun enabledComponents(setting: String): Set<ComponentName> = Settings.Secure.getString(
        context.contentResolver,
        setting,
    ).orEmpty()
        .split(":")
        .mapNotNull { ComponentName.unflattenFromString(it) }
        .toSet()

    private fun openSettings(intent: Intent) {
        context.startActivity(intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }

    private fun openSettings(action: String) = openSettings(Intent(action))

    companion object {
        private const val REQUEST_VOICE = 7001
        private const val NOTIFICATION_LISTENER_CLASS =
            "app.jarvis.companion.notifications.JarvisNotificationListenerService"
        private const val ACCESSIBILITY_SERVICE_CLASS =
            "app.jarvis.companion.accessibility.JarvisAccessibilityService"
    }
}
