# Local voice latency budget

These are engineering targets for a CPU/local-first deployment, not guarantees for every
machine. Measure on the target host with the actual models; model size, CPU, audio device,
and Ollama load dominate the result.

| Stage | Target budget | What is measured |
| --- | ---: | --- |
| openWakeWord detection | 50–150 ms | One wake-word inference window |
| Silero VAD | 10–40 ms | One 16 kHz PCM analysis window |
| faster-whisper utterance ASR | 300–1200 ms | One completed utterance, including model warm-up excluded after first run |
| ModelRouter + local Ollama plan | 500–3000 ms | Structured planning and JSON Schema validation |
| Piper/Kokoro synthesis | 100–800 ms | Local WAV generation, excluding playback |
| Simple local end-to-end | **≤ 3 s target** | Wake word/VAD (when enabled) → ASR → plan → speech |
| Optional cloud reasoning | Provider-dependent | Never part of the local-only budget; requires explicit consent and connectivity |

The CLI reports stage timings in milliseconds. A run with no wake-word gate reports `asr_ms`,
`llm_ms`, `tts_ms`, and `total_ms`; wake-word runs also report `wake_word_ms`.

## Measure locally

From the `jarvis/` project directory, after installing the voice extra and configuring local
models:

```bash
# Deterministic pipeline/orchestration smoke; uses local test doubles, not model inference.
jarvis-voice smoke --self-test

# Real microphone → PCM/Silero VAD → faster-whisper → Ollama → Piper, writing a WAV.
jarvis-voice run --mic --seconds 3 --output /tmp/jarvis-response.wav --json

# Same chain with local playback enabled (an audio output device is required).
jarvis-voice run --mic --seconds 3 --play --output /tmp/jarvis-response.wav

# Continuous wake-word/VAD/ASR loop with microphone barge-in during TTS playback:
jarvis-voice run --continuous --mic --wake-word --play --seconds 30 --max-utterances 5

# File-based ASR smoke (the file must be a local WAV or another faster-whisper-supported input).
jarvis-voice run --audio /path/to/utterance.wav --output /tmp/jarvis-response.wav --json
```

For a faster planner-only check, `--text "ping"` skips ASR and is intentionally not represented
as a full microphone smoke test. `jarvis-voice doctor --json` shows model/dependency configuration
without loading weights or making network requests.

## Budget controls

- Start with `gemma3:4b` for simple commands and `qwen3:8b` (or the operator's local reasoning
  model) only for complex requests. Keep `JARVIS_CLOUD_ENABLED=false` for a strictly local deployment.
- Use a small faster-whisper model such as `small`/`base` and int8 CPU compute for the latency target;
  larger models improve accuracy but increase the ASR budget.
- Reuse loaded wake-word, VAD, ASR, embedding, and TTS models. The first inference includes model
  loading and should be measured separately from steady-state latency.
- Use push-to-talk when wake-word detection is not needed. Push-to-talk bypasses only the wake-word
  gate; PCM input still uses Silero VAD before ASR.
- Barge-in stops active local playback when Silero VAD detects user speech. It does not cancel an
  already running cloud request; cloud is disabled by default and complex requests fall back locally
  on failure.
