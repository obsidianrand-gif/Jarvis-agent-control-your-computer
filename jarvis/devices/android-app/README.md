# JARVIS Android companion — Kotlin + Jetpack Compose scaffold

This is the Step 7 Android scaffold for the local-first JARVIS assistant. The project lives at
`jarvis/devices/android-app/` (the path used by `jarvis/README.md`). It is an application scaffold,
not a claim that model inference, a Tailscale server, or a Play Store release has been verified.

## Included

- Kotlin 2, Jetpack Compose/Material 3, AndroidX Activity and Lifecycle.
- A microphone-type `ForegroundService` with a bounded partial wake lock and a notification
  **Push to talk** action. The wake lock is released on stop and has a 30-minute safety timeout;
  always-on listening requires an explicit battery-optimization decision (see below).
- Push-to-talk PCM capture, a pluggable on-device ASR boundary, a server streaming ASR WebSocket
  client, and Android `TextToSpeech` playback. Wake-word detection is off by default and requires
  an injected, validated local `WakeWordEngine`; no model is downloaded or bundled.
- A Compose chat screen, action log, permission controls, ASR mode selector, wake-word toggle,
  and a persisted global kill switch. Kill switch stops capture/playback and pauses outbox drain.
- Tier 1 device controls using safe Android Intents/system APIs: dialer, SMS composer, alarm,
  volume, brightness, Wi-Fi settings, allowlisted app launch, and media key events.
- Tier 2 Home Assistant, Tasker, and MacroDroid bridges. Actions are allowlisted JSON messages
  sent only through the private mTLS tunnel; there are no direct cloud or plaintext LAN calls.
- A `NotificationListenerService` that drops sensitive packages and OTP/bank-like content before
  any callback. It does not forward notification bodies by default.
- An isolated `app.jarvis.companion.accessibility.JarvisAccessibilityService`, disabled in the
  manifest and with window-content retrieval disabled. It reads no accessibility event content.
- A `wss`-only OkHttp WebSocket client with Android Keystore/mTLS support and a durable SQLite
  outbox. Rows are committed before sending and are marked sent only after a server acknowledgment.

## Security and policy boundaries

1. **MCP/policy remains the control-plane boundary.** Device adapter methods are primitives for
   the policy-gated device adapter. Compose device buttons enqueue allowlisted `device_request`
   messages; they do not execute Intents locally. The private server must re-run the core Policy &
   Consent Gate at dequeue/fire time before invoking an adapter, and must not treat a planner
   response or an old queued row as permission to execute an action. Tier-2 actions follow the same
   rule.
2. **No direct call or SMS send.** Dial and SMS open Android's user-facing flows. The user must
   confirm the destination and press the system call/send button.
3. **No accessibility by default.** The service is `android:enabled="false"`; granting it requires
   a separate Android settings action and the disclosure in the app. It is not used by voice,
   notification, network, or device-control code.
4. **No secrets in source or URLs.** Endpoint URLs cannot contain user-info or use `ws://`.
   Private keys stay in Android Keystore (or an explicitly supplied development keystore). TLS
   hostname and certificate verification are never disabled.
5. **Sensitive notifications stay local.** OTP, banking, password, PIN, wallet, and listed banking
   package notifications are dropped without logging or persistence. Safe notification forwarding
   is intentionally not implemented yet.
6. **Local data protection.** Cloud backup is disabled and cleartext traffic is disabled. Enable
   full-device encryption and keep the SQLite database on the device. The scaffold does not claim
   SQLCipher encryption; add it if the threat model requires encryption at rest beyond device
   encryption.

> **Play Store / accessibility warning:** Accessibility APIs may only be used for a clear,
> user-authorized accessibility purpose and are subject to Google Play policy. This optional
> module must not be used for banking, credential harvesting, covert control, or bypassing Android
> permissions. Do not distribute an enabled power-user build without a separate disclosure,
> revocation flow, event minimization, and Play Store policy review.

## Prerequisites

- JDK 17.
- Android SDK Platform 35 and Android build tools (Android Studio can install them).
- Gradle 8.9+ compatible with Android Gradle Plugin 8.7.3. The repository does not include a
  binary Gradle wrapper JAR; generate a wrapper with the commands below or use Android Studio.
- For remote operation only: Tailscale installed and running on both the phone and the private
  JARVIS host, plus a reachable `wss` endpoint and a server that trusts the device certificate.

## Build

From the repository root:

```bash
cd jarvis/devices/android-app

# Option A: use an installed Gradle 8.9+ distribution.
gradle :app:assembleDebug

# Option B: generate a wrapper once, then use it for subsequent builds.
gradle wrapper --gradle-version 8.9
./gradlew :app:assembleDebug
```

Android Studio can also open this directory and generate the wrapper. If SDK location is not
auto-detected, create an untracked `local.properties` containing your actual SDK path:

```properties
sdk.dir=/absolute/path/to/android-sdk
```

Run the available checks with:

```bash
./gradlew :app:testDebugUnitTest :app:lintDebug :app:assembleDebug
```

The debug APK is written to `app/build/outputs/apk/debug/app-debug.apk`.

## Install

Connect an Android 8.0+ (API 26+) device with USB debugging enabled, then:

```bash
adb devices
adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell am start -n app.jarvis.companion/.MainActivity
```

For a release build, use a separately reviewed signing configuration; do not commit keystores or
key passwords.

## First-run permissions

1. Open **JARVIS Companion** and grant **Microphone** when asked. Notification permission is also
   requested on Android 13+ so the foreground-service action is visible.
2. Tap **Start voice** to create the microphone foreground service. Use the notification's **Push
   to talk** action or the in-app button. Stop voice stops capture and releases the wake lock.
3. If Android kills background listening, review **Settings → Apps → JARVIS → Battery**. Only after
   an explicit in-app request, choose **Unrestricted** if you accept the battery/privacy tradeoff.
   The app never requests this exemption during startup.
4. Brightness changes require **Settings → Apps → Special app access → Modify system settings**.
   The app opens that screen; it does not grant itself access. On Android 10+, Wi-Fi is opened in
   system settings because apps cannot directly toggle it.
5. App launch is deny-by-default. Configure only approved packages in the device adapter, for
   example:

   ```kotlin
   (application as JarvisApplication).devices.configureLaunchPackages(
       setOf("com.example.approved_launcher")
   )
   ```

   Package visibility can make an otherwise valid launch activity invisible; this is reported as
   an error rather than bypassing Android package visibility.

## Private tunnel and mTLS

The app does not connect to a network until an operator enters a `wss` endpoint and Keystore alias
in **Private tunnel** and taps **Connect with mTLS**, or calls `configure` directly. A typical
Android Keystore setup is:

```kotlin
val app = application as JarvisApplication
val alias = "jarvis-device-001"
AndroidKeyStoreTunnelCredentials.ensureKeyPair(app, alias)
val credentials = AndroidKeyStoreTunnelCredentials(app, alias)
app.webSocket.configure("wss://phone.tailscale.net:8443", credentials)
```

The server must trust the corresponding device certificate. For a private Tailscale CA, supply a
trust store to `AndroidKeyStoreTunnelCredentials` or use a development `KeyStoreTunnelCredentials`
with passwords supplied in memory. Do not put passwords in `local.properties`, Git, logs, or the
endpoint. Tailscale provides the private network overlay; it does not replace mTLS authentication.

The outgoing JSON protocol is:

```json
{
  "type": "chat",
  "text": "example",
  "idempotency_key": "generated-by-client"
}
```

Tier-1 UI actions use the same envelope with `type: "device_request"`, `tier: 1`, an allowlisted
`action`, and a JSON `payload`. The server must validate that payload, re-run the Policy & Consent
Gate at dequeue, and only then invoke the corresponding Android Intent adapter.

The server acknowledges with:

```json
{"type":"ack","idempotency_key":"generated-by-client"}
```

A `SENT` or `ACK` status with the same key is also accepted. `WebSocket.send` returning true only
means the frame was queued; it does not mark the SQLite row sent. Pending rows are retried with
bounded exponential backoff after reconnect. The server must deduplicate by idempotency key for
non-idempotent operations. Kill switch pauses draining but does not delete queued user data.

## ASR, wake word, and TTS

- **On-device ASR:** select **Use on-device ASR**. The default engine is intentionally unavailable
  and fails closed. Inject a validated `OnDeviceAsrEngine` through
  `voice.setOnDeviceEngine(...)`; model weights and audio remain local. The scaffold does not
  claim that Android's optional speech services are on-device.
- **Server ASR:** select **Use server ASR** after configuring the mTLS endpoint. The client sends
  `audio`, `end`, and `session_id` JSON frames with Base64 PCM chunks and waits for a `transcript`
  frame. Audio is not written to disk or logs.
- **Wake word:** remains off until both a validated `WakeWordEngine` is injected and the toggle is
  enabled. The foreground service starts it only when enabled. Detection opens push-to-talk; it
  does not execute a device action by itself.
- **TTS:** the app uses Android `TextToSpeech`. A remote passive message of the form
  `{"type":"tts","text":"..."}` requests playback. Remote messages cannot directly invoke device
  actions.

## Device control tiers

| Tier | Mechanisms | Safety behavior |
| --- | --- | --- |
| 1 — Intents/system APIs | Dialer, SMS composer, alarm, music volume, brightness, Wi-Fi settings, allowlisted launch, media keys | Compose buttons queue requests for server-side policy re-evaluation; approved adapter execution uses user-facing confirmation where Android provides it; no direct call/SMS; brightness/Wi-Fi permissions are explicit; app allowlist is empty by default |
| 2 — private bridge | Home Assistant `light.turn_on`, `light.turn_off`, `scene.activate`; Tasker `task.run`; MacroDroid `macro.trigger` | Only allowlisted JSON actions over configured mTLS; queued offline and re-evaluated through the core policy gate at dequeue |

The remote bridge does not accept arbitrary action names or arbitrary network endpoints. Tasker
and MacroDroid must be reached through the approved private bridge, not by exposing their servers
on an unauthenticated LAN.

## Notification listener

Grant **JARVIS safe notification filter** in Android's notification-listener settings only if you
want the filter active. The service inspects title/text only in memory to reject sensitive content;
it does not log, store, or forward it. The safe-notification callback is intentionally a no-op
until an explicit allowlisted forwarding design is implemented.

## Accessibility (optional and isolated)

The accessibility service is a separate package and is disabled in the manifest. The in-app toggle
shows a disclosure; confirmation explicitly enables only that component and then opens Android
settings, where the user must separately grant accessibility access. Turning it off disables the
component and opens the same settings screen for revocation. No event content is read by the
module. Read the **Play Store / accessibility warning** above before any opt-in use.

## Verification boundary

The sandbox used for this scaffold does not provide an Android SDK/Gradle installation, so an APK
build and on-device microphone, TTS, Tailscale, mTLS, Home Assistant, Tasker, MacroDroid, and
Play Store behavior are not claimed as tested here. Run the Gradle unit/lint/assemble commands and
an on-device smoke test with your own approved models and private server before deployment.
