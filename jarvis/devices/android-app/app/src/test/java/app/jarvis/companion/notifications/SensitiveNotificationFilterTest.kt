package app.jarvis.companion.notifications

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SensitiveNotificationFilterTest {
    private val filter = SensitiveNotificationFilter()

    @Test
    fun `OTP content is sensitive`() {
        assertTrue(filter.isSensitive("example.mail", "Verification", "Your OTP is 123456"))
    }

    @Test
    fun `banking content is sensitive`() {
        assertTrue(filter.isSensitive("example.bank", "Alert", "Credit card transaction"))
    }

    @Test
    fun `listed wallet package is sensitive without content`() {
        assertTrue(filter.isSensitive("com.google.android.apps.walletnfcrel"))
    }

    @Test
    fun `ordinary notification is allowed through the filter`() {
        assertFalse(filter.isSensitive("example.weather", "Weather", "Sunny today"))
    }
}
