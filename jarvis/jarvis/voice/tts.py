"""Local Piper text-to-speech synthesis."""

from __future__ import annotations

import os
import wave
from pathlib import Path
from typing import Any


class PiperTTS:
    def __init__(self, model_path: str | None = None, *, config_path: str | None = None) -> None:
        self.model_path = model_path or os.getenv("JARVIS_PIPER_MODEL")
        self.config_path = config_path or os.getenv("JARVIS_PIPER_CONFIG")
        self._voice: object | None = None

    def _load(self) -> object:
        if self._voice is not None:
            return self._voice
        if not self.model_path:
            raise NotImplementedError(
                "TODO(Phase 0): provide a local Piper .onnx model via JARVIS_PIPER_MODEL"
            )
        try:
            from piper import PiperVoice
        except ImportError as exc:
            raise RuntimeError("piper-tts is required; install jarvis[voice]") from exc
        kwargs = {"config_path": self.config_path} if self.config_path else {}
        self._voice = PiperVoice.load(self.model_path, **kwargs)
        return self._voice

    def synthesize(self, text: str, output_path: str | Path) -> dict[str, str | int]:
        """Synthesize speech to a local WAV file and return its metadata."""
        if not text.strip():
            raise ValueError("text must not be empty")
        output = Path(output_path).expanduser()
        output.parent.mkdir(parents=True, exist_ok=True)
        voice = self._load()
        # PiperVoice exposes synthesize_wav in the pinned piper-tts API.
        with wave.open(str(output), "wb") as wav_file:
            voice.synthesize_wav(text, wav_file)  # type: ignore[attr-defined]
        return {"path": str(output), "bytes": output.stat().st_size}


class KokoroTTS:
    """Local Kokoro TTS using an existing model directory, never a download."""

    def __init__(
        self,
        model_path: str | None = None,
        *,
        voice: str = "af_heart",
        speed: float = 1.0,
        sample_rate: int = 24000,
        pipeline: Any = None,
    ) -> None:
        self.model_path = model_path or os.getenv("JARVIS_KOKORO_MODEL_PATH")
        self.voice = voice
        self.speed = speed
        self.sample_rate = sample_rate
        self._pipeline = pipeline

    def _load(self) -> Any:
        if self._pipeline is not None:
            return self._pipeline
        if not self.model_path:
            raise NotImplementedError(
                "TODO(Phase 0): provide a local Kokoro model directory via JARVIS_KOKORO_MODEL_PATH"
            )
        if not Path(self.model_path).expanduser().exists():
            raise FileNotFoundError("Kokoro model path must be an existing local directory")
        try:
            from kokoro import KPipeline
        except ImportError as exc:
            raise RuntimeError("kokoro is required for Kokoro TTS; install jarvis[kokoro]") from exc
        self._pipeline = KPipeline(lang_code="a", repo_id=str(Path(self.model_path).expanduser()))
        return self._pipeline

    def synthesize(self, text: str, output_path: str | Path) -> dict[str, str | int]:
        if not text.strip():
            raise ValueError("text must not be empty")
        output = Path(output_path).expanduser()
        output.parent.mkdir(parents=True, exist_ok=True)
        pipeline = self._load()
        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError("numpy is required for Kokoro TTS") from exc
        chunks = []
        for result in pipeline(text, voice=self.voice, speed=self.speed):
            audio = getattr(result, "audio", result)
            array = np.asarray(audio).reshape(-1)
            if array.size:
                chunks.append(array)
        if not chunks:
            raise RuntimeError("Kokoro returned no audio")
        audio = np.concatenate(chunks)
        if np.issubdtype(audio.dtype, np.floating):
            audio = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
        else:
            audio = audio.astype(np.int16)
        with wave.open(str(output), "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(self.sample_rate)
            wav_file.writeframes(audio.tobytes())
        return {"path": str(output), "bytes": output.stat().st_size}


def create_tts(settings: Any = None, *, provider: str | None = None) -> PiperTTS | KokoroTTS:
    """Create the configured local TTS implementation without loading weights."""
    if settings is None:
        from jarvis.config import Settings

        settings = Settings()
    selected = (provider or settings.tts_provider).lower()
    if selected == "piper":
        return PiperTTS()
    if selected == "kokoro":
        return KokoroTTS(settings.kokoro_model_path)
    raise ValueError(f"unsupported JARVIS_TTS_PROVIDER: {selected}")


__all__ = ["KokoroTTS", "PiperTTS", "create_tts"]
