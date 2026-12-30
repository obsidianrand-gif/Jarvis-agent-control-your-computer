package app.jarvis.companion

import android.content.Context

/** Persisted, fail-closed switch shared by voice, device actions, and the outbox dispatcher. */
class KillSwitch(context: Context) {
    private val preferences = context.applicationContext.getSharedPreferences(
        "jarvis_controls",
        Context.MODE_PRIVATE,
    )
    private val listeners = mutableListOf<(Boolean) -> Unit>()

    var engaged: Boolean
        get() = preferences.getBoolean(KEY_ENGAGED, false)
        set(value) {
            preferences.edit().putBoolean(KEY_ENGAGED, value).apply()
            listeners.toList().forEach { it(value) }
        }

    fun addListener(listener: (Boolean) -> Unit) {
        listeners += listener
    }

    companion object {
        private const val KEY_ENGAGED = "kill_switch_engaged"
    }
}
