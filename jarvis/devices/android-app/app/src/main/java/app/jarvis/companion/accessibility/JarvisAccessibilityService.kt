package app.jarvis.companion.accessibility

import android.accessibilityservice.AccessibilityService
import android.view.accessibility.AccessibilityEvent

/**
 * Isolated, disabled-by-default power-user module. It reads no event content and is not referenced
 * by the voice, device-control, notification, or network implementations.
 *
 * Play Store policy warning: Accessibility APIs require explicit user authorization and a
 * policy-compliant purpose. Never use this module for banking, credential harvesting, or covert
 * control. Enabling it requires a separate disclosure and revocation flow.
 */
class JarvisAccessibilityService : AccessibilityService() {
    override fun onAccessibilityEvent(event: AccessibilityEvent?) = Unit
    override fun onInterrupt() = Unit
}
