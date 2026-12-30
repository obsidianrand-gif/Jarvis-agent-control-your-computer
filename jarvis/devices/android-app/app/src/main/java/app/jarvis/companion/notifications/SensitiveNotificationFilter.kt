package app.jarvis.companion.notifications

/** Conservative in-memory filter. Sensitive text is never logged, stored, or forwarded. */
class SensitiveNotificationFilter(
    private val sensitivePackages: Set<String> = DEFAULT_SENSITIVE_PACKAGES,
) {
    fun isSensitive(packageName: String, title: String = "", text: String = ""): Boolean {
        if (packageName in sensitivePackages) return true
        return SENSITIVE_CONTENT.containsMatchIn("$title $text")
    }

    companion object {
        val DEFAULT_SENSITIVE_PACKAGES: Set<String> = setOf(
            "com.google.android.apps.walletnfcrel",
            "com.paypal.android.p2p",
            "com.chase.android",
            "com.wellsfargo",
            "com.bofa",
            "com.americanexpress.android.acoms",
        )

        private val SENSITIVE_CONTENT = Regex(
            "\\b(otp|one[- ]time (password|passcode)|verification code|bank(?:ing)?|" +
                "credit card|debit card|password|passcode|pin)\\b",
            RegexOption.IGNORE_CASE,
        )
    }
}
