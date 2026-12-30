"""Local wake-word, VAD, ASR, TTS, and playback components."""

from jarvis.voice.asr import LocalASR, StreamingASR, pcm_to_wav
from jarvis.voice.player import LocalAudioPlayer
from jarvis.voice.tts import KokoroTTS, PiperTTS, create_tts
from jarvis.voice.vad import SileroVAD, SileroVad
from jarvis.voice.wakeword import WakeWordDetector

__all__ = [
    "KokoroTTS",
    "LocalASR",
    "LocalAudioPlayer",
    "PiperTTS",
    "SileroVAD",
    "SileroVad",
    "StreamingASR",
    "WakeWordDetector",
    "create_tts",
    "pcm_to_wav",
]
