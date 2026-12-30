"""openWakeWord detector with lazy, local model loading."""

from __future__ import annotations

import os
from typing import Any


class WakeWordDetector:
    def __init__(self, model: str | None = None, *, threshold: float = 0.5) -> None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("threshold must be between 0 and 1")
        self.model_name = model or os.getenv("JARVIS_WAKEWORD_MODEL", "hey_jarvis")
        self.threshold = threshold
        self._model: Any = None

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        try:
            from openwakeword.model import Model
        except ImportError as exc:
            raise RuntimeError("openwakeword is required; install jarvis[voice]") from exc
        # Model weights are local artifacts; no audio or transcripts leave the host.
        self._model = Model(wakeword_models=[self.model_name], inference_framework="tflite")
        return self._model

    def detect(self, audio_chunk: Any) -> dict[str, float]:
        """Return wake-word scores at or above the configured threshold."""
        if isinstance(audio_chunk, (bytes, bytearray, memoryview)):
            import numpy as np

            audio_chunk = (
                np.frombuffer(bytes(audio_chunk), dtype=np.int16).astype(np.float32) / 32768.0
            )
        predictions, _ = self._load().predict(audio_chunk)
        return {
            str(name): float(score)
            for name, score in predictions.items()
            if float(score) >= self.threshold
        }
