package app.jarvis.companion.voice

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.io.IOException

/** Captures bounded PCM chunks without writing audio to disk or logs. */
class PcmCapture(
    private val context: Context,
    private val scope: CoroutineScope,
    private val onChunk: suspend (ByteArray) -> Unit,
    private val onError: (String) -> Unit = {},
) {
    private var recorder: AudioRecord? = null
    private var job: Job? = null

    @Volatile
    private var running = false

    fun start() {
        if (running) return
        if (
            ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw SecurityException("Microphone permission is required")
        }
        val bufferSize = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        ).coerceAtLeast(1024)
        val audioRecord = AudioRecord(
            MediaRecorder.AudioSource.MIC,
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            bufferSize,
        )
        if (audioRecord.state != AudioRecord.STATE_INITIALIZED) {
            audioRecord.release()
            throw IllegalStateException("Audio recorder could not be initialized")
        }
        recorder = audioRecord
        running = true
        try {
            audioRecord.startRecording()
        } catch (exception: Exception) {
            running = false
            audioRecord.release()
            recorder = null
            throw exception
        }
        job = scope.launch(Dispatchers.IO) {
            try {
                val buffer = ByteArray(bufferSize)
                while (running && isActive) {
                    val count = audioRecord.read(buffer, 0, buffer.size)
                    if (count > 0) {
                        onChunk(buffer.copyOf(count))
                    } else if (count < 0) {
                        throw IOException("Audio capture failed")
                    }
                }
            } catch (cancellation: CancellationException) {
                throw cancellation
            } catch (_: Exception) {
                onError("Audio capture failed")
            } finally {
                running = false
            }
        }
    }

    fun stop() {
        running = false
        job?.cancel()
        job = null
        recorder?.let { audioRecord ->
            try {
                if (audioRecord.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                    audioRecord.stop()
                }
            } catch (_: Exception) {
                // The recorder is already stopped or released.
            }
            audioRecord.release()
        }
        recorder = null
    }

    companion object {
        const val SAMPLE_RATE = 16_000
    }
}
