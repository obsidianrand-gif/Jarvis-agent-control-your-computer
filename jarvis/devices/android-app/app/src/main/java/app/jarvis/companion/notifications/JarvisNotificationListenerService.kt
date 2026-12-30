package app.jarvis.companion.notifications

import android.app.Notification
import android.service.notification.NotificationListenerService
import android.service.notification.StatusBarNotification

/**
 * NotificationListenerService scaffold. Sensitive packages and OTP/bank-like content are dropped
 * before any callback. Safe notifications are not forwarded by default; an explicit allowlisted
 * forwarder can be added later without changing the sensitive-content boundary.
 */
class JarvisNotificationListenerService : NotificationListenerService() {
    private val filter = SensitiveNotificationFilter()

    override fun onNotificationPosted(sbn: StatusBarNotification?) {
        if (sbn == null) return
        val extras = sbn.notification.extras
        val content = listOf(
            Notification.EXTRA_TITLE,
            Notification.EXTRA_TITLE_BIG,
            Notification.EXTRA_TEXT,
            Notification.EXTRA_BIG_TEXT,
            Notification.EXTRA_SUMMARY_TEXT,
            Notification.EXTRA_INFO_TEXT,
        ).mapNotNull { key -> extras.getCharSequence(key)?.toString() }.joinToString(" ")
        if (filter.isSensitive(sbn.packageName, content)) return
        onSafeNotification(sbn.packageName)
    }

    /** Intentionally no-op: no notification body or sender content is forwarded by this scaffold. */
    protected open fun onSafeNotification(packageName: String) = Unit
}
