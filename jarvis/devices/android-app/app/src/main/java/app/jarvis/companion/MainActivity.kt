package app.jarvis.companion

import android.content.Intent
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.viewModels
import app.jarvis.companion.ui.JarvisScreen

class MainActivity : ComponentActivity() {
    private val viewModel: JarvisViewModel by viewModels()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent { JarvisScreen(viewModel) }
    }

    override fun onResume() {
        super.onResume()
        viewModel.refresh()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        if (intent.getBooleanExtra(EXTRA_PUSH_TO_TALK, false)) viewModel.pushToTalk()
    }

    companion object {
        const val EXTRA_PUSH_TO_TALK = "app.jarvis.companion.extra.PUSH_TO_TALK"
    }
}
