package app.jarvis.companion.ui

import android.app.Activity
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import app.jarvis.companion.JarvisViewModel
import app.jarvis.companion.data.ActionLogEntry
import app.jarvis.companion.data.ChatMessage
import app.jarvis.companion.service.VoiceForegroundService
import app.jarvis.companion.voice.AsrMode

@Composable
fun JarvisScreen(viewModel: JarvisViewModel) {
    MaterialTheme {
        val state by viewModel.uiState.collectAsState()
        val context = LocalContext.current
        val activity = context as? Activity
        val permissions = viewModel.permissions
        var message by remember { mutableStateOf("") }
        var packageName by remember { mutableStateOf("") }
        var tunnelEndpoint by remember { mutableStateOf("") }
        var tunnelAlias by remember { mutableStateOf("jarvis-device") }
        var showAccessibilityDisclosure by remember { mutableStateOf(false) }

        Column(
            modifier = Modifier
                .padding(16.dp)
                .verticalScroll(rememberScrollState()),
            verticalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            Text("JARVIS Companion", style = MaterialTheme.typography.headlineSmall)
            Text(state.status, style = MaterialTheme.typography.bodyMedium)
            Text("Offline outbox: ${state.pendingOutbox} pending", style = MaterialTheme.typography.bodySmall)

            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = { VoiceForegroundService.start(context) }) { Text("Start voice") }
                Button(onClick = { VoiceForegroundService.stop(context) }) { Text("Stop") }
            }
            Button(
                onClick = {
                    if (activity != null && !state.microphoneGranted) {
                        permissions.requestVoicePermissions(activity)
                    } else {
                        viewModel.pushToTalk()
                    }
                },
                modifier = Modifier.fillMaxWidth(),
            ) {
                Text(if (state.listening) "Stop push to talk" else "Push to talk")
            }
            Button(
                onClick = { viewModel.toggleKillSwitch() },
                colors = ButtonDefaults.buttonColors(
                    containerColor = if (state.killSwitch) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.secondary,
                ),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Text(if (state.killSwitch) "Kill switch ON — tap to disarm" else "Engage kill switch")
            }

            OutlinedTextField(
                value = message,
                onValueChange = { message = it },
                label = { Text("Message") },
                modifier = Modifier.fillMaxWidth(),
            )
            Button(
                onClick = {
                    viewModel.sendMessage(message)
                    message = ""
                },
                enabled = message.isNotBlank(),
            ) { Text("Send / queue") }

            Text("Permissions and voice", style = MaterialTheme.typography.titleMedium)
            PermissionRow("Microphone", state.microphoneGranted) { granted ->
                if (activity != null) {
                    if (granted) permissions.requestVoicePermissions(activity)
                    else permissions.openAppSettings()
                }
            }
            PermissionRow("Notification listener", state.notificationListenerEnabled) {
                permissions.openNotificationListenerSettings()
            }
            PermissionRow("Accessibility (opt-in)", state.accessibilityEnabled) { enabled ->
                if (enabled) showAccessibilityDisclosure = true
                else {
                    permissions.setAccessibilityModuleEnabled(false)
                    permissions.openAccessibilitySettings()
                }
            }
            PermissionRow("Wake word (model required)", state.wakeWordEnabled) {
                viewModel.setWakeWordEnabled(it)
            }
            Button(
                onClick = {
                    viewModel.setAsrMode(
                        if (state.asrMode == AsrMode.ON_DEVICE) AsrMode.SERVER else AsrMode.ON_DEVICE,
                    )
                },
            ) {
                Text(if (state.asrMode == AsrMode.ON_DEVICE) "Use server ASR" else "Use on-device ASR")
            }
            Button(
                onClick = {
                    if (activity != null) permissions.requestBatteryExemption(activity)
                    else permissions.openBatterySettings()
                },
            ) {
                Text(if (state.batteryExempted) "Battery optimization settings" else "Request battery exemption")
            }
            Button(onClick = { permissions.openWriteSettings() }) { Text("Brightness permission") }

            Text("Private tunnel (optional)", style = MaterialTheme.typography.titleMedium)
            Text(state.tunnelStatus, style = MaterialTheme.typography.bodySmall)
            OutlinedTextField(
                value = tunnelEndpoint,
                onValueChange = { tunnelEndpoint = it },
                label = { Text("wss:// Tailscale endpoint") },
                modifier = Modifier.fillMaxWidth(),
            )
            OutlinedTextField(
                value = tunnelAlias,
                onValueChange = { tunnelAlias = it },
                label = { Text("Android Keystore alias") },
                modifier = Modifier.fillMaxWidth(),
            )
            Button(
                onClick = { viewModel.configureTunnel(tunnelEndpoint, tunnelAlias) },
                enabled = tunnelEndpoint.isNotBlank() && tunnelAlias.isNotBlank(),
            ) { Text("Connect with mTLS") }

            Text("Device controls", style = MaterialTheme.typography.titleMedium)
            Text(
                "Requests are queued for Policy & Consent Gate dispatch.",
                style = MaterialTheme.typography.bodySmall,
            )
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = { viewModel.dial() }) { Text("Dial") }
                Button(onClick = { viewModel.composeSms() }) { Text("SMS") }
                Button(onClick = { viewModel.setAlarm() }) { Text("Alarm") }
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = { viewModel.volumeDown() }) { Text("Vol −") }
                Button(onClick = { viewModel.volumeUp() }) { Text("Vol +") }
                Button(onClick = { viewModel.mediaPlayPause() }) { Text("Media") }
                Button(onClick = { viewModel.wifiSettings() }) { Text("Wi-Fi") }
            }
            OutlinedTextField(
                value = packageName,
                onValueChange = { packageName = it },
                label = { Text("Allowed app package") },
                modifier = Modifier.fillMaxWidth(),
            )
            Button(onClick = { viewModel.launchApp(packageName.trim()) }) { Text("Launch allowed app") }

            Text("Chat", style = MaterialTheme.typography.titleMedium)
            state.messages.takeLast(30).forEach { item -> ChatEntry(item) }
            Text("Action log", style = MaterialTheme.typography.titleMedium)
            state.actions.takeLast(40).forEach { item -> ActionEntry(item) }
        }

        if (showAccessibilityDisclosure) {
            AlertDialog(
                onDismissRequest = { showAccessibilityDisclosure = false },
                title = { Text("Optional accessibility module") },
                text = {
                    Text(
                        "AccessibilityService is disabled by default and isolated from JARVIS controls. " +
                            "Enable it only for an explicit accessibility purpose after reviewing the " +
                            "Play Store policy warning. It must never be used for banking, credential " +
                            "harvesting, or covert control. Confirmation enables only the disabled component; " +
                            "Android settings must grant access separately.",
                    )
                },
                confirmButton = {
                    TextButton(onClick = {
                        showAccessibilityDisclosure = false
                        permissions.setAccessibilityModuleEnabled(
                            true,
                            disclosureAccepted = true,
                        )
                        permissions.openAccessibilitySettings()
                    }) { Text("Enable module and open settings") }
                },
                dismissButton = {
                    TextButton(onClick = { showAccessibilityDisclosure = false }) { Text("Cancel") }
                },
            )
        }
    }
}

@Composable
private fun PermissionRow(label: String, checked: Boolean, onCheckedChange: (Boolean) -> Unit) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(label, modifier = Modifier.fillMaxWidth(0.8f))
        Switch(checked = checked, onCheckedChange = onCheckedChange)
    }
}

@Composable
private fun ChatEntry(item: ChatMessage) {
    Card(modifier = Modifier.fillMaxWidth()) {
        Text("${item.role}: ${item.body}", modifier = Modifier.padding(8.dp))
    }
}

@Composable
private fun ActionEntry(item: ActionLogEntry) {
    Text(
        "${item.action} · ${item.status} ${item.detail}",
        style = MaterialTheme.typography.bodySmall,
        modifier = Modifier.padding(vertical = 2.dp),
    )
}
