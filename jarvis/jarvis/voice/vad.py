"""Local Silero VAD adapter for streaming audio chunks."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any


class SileroVAD:
    """Run a local Silero VAD ONNX model without downloading weights.

    The ONNX model must be supplied with ``JARVIS_VAD_MODEL_PATH`` (or
    ``JARVIS_SILERO_VAD_MODEL``).  An injected session/callable is useful for
    tests and for applications that manage their own runtime.
    """

    def __init__(
        self,
        model_path: str | None = None,
        *,
        threshold: float = 0.5,
        sample_rate: int = 16000,
        session: Any = None,
    ) -> None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("VAD threshold must be between 0 and 1")
        if sample_rate < 8000:
            raise ValueError("Silero VAD requires a sample rate of at least 8000 Hz")
        self.model_path = (
            model_path or os.getenv("JARVIS_VAD_MODEL_PATH") or os.getenv("JARVIS_SILERO_VAD_MODEL")
        )
        self.threshold = threshold
        self.sample_rate = sample_rate
        self._session = session
        self._state: list[Any] | None = None

    def _load(self) -> Any:
        if self._session is not None:
            return self._session
        if not self.model_path:
            raise RuntimeError(
                "Silero VAD model is required; set JARVIS_VAD_MODEL_PATH to a local ONNX file"
            )
        try:
            import onnxruntime
        except ImportError as exc:
            raise RuntimeError(
                "onnxruntime is required for Silero VAD; install jarvis[voice]"
            ) from exc
        self._session = onnxruntime.InferenceSession(
            self.model_path, providers=["CPUExecutionProvider"]
        )
        return self._session

    @staticmethod
    def _audio_array(audio_chunk: Any):
        import numpy as np

        if isinstance(audio_chunk, (bytes, bytearray, memoryview)):
            raw = np.frombuffer(bytes(audio_chunk), dtype=np.int16)
            return (raw.astype(np.float32) / 32768.0).reshape(-1)
        array = np.asarray(audio_chunk)
        if np.issubdtype(array.dtype, np.integer):
            array = array.astype(np.float32) / 32768.0
        else:
            array = array.astype(np.float32)
        return array.reshape(-1)

    def _onnx_probability(self, audio: Any) -> float:
        import numpy as np

        session = self._load()
        inputs = session.get_inputs()
        values: dict[str, Any] = {}
        state_values: dict[str, Any] = {}
        for input_info in inputs:
            name = input_info.name
            shape = input_info.shape or []
            if name.lower() in {"sr", "sample_rate", "samplerate"}:
                values[name] = np.array(self.sample_rate, dtype=np.int64)
            elif "state" in name.lower():
                shape = [int(item) if isinstance(item, int) else 1 for item in shape]
                if len(shape) >= 3:
                    state = np.zeros((2, shape[1], shape[2]), dtype=np.float32)
                elif len(shape) == 2:
                    state = np.zeros((2, shape[1]), dtype=np.float32)
                else:
                    state = np.zeros((2, 1, 64), dtype=np.float32)
                if self._state is not None and len(self._state) > len(state_values):
                    state = self._state[len(state_values)]
                state_values[name] = state
                values[name] = state
            else:
                # Silero releases use either [samples] or [batch, samples].
                values[name] = audio.reshape(1, -1) if len(shape) == 2 else audio
        outputs = session.run(None, values)
        probability = 0.0
        next_state: list[Any] = []
        for output_info, output in zip(session.get_outputs(), outputs, strict=False):
            if "state" in output_info.name.lower():
                next_state.append(output)
            else:
                array = np.asarray(output)
                if array.size:
                    probability = max(probability, float(array.reshape(-1)[-1]))
        self._state = next_state or None
        return max(0.0, min(1.0, probability))

    def probability(self, audio_chunk: Any) -> float:
        """Return the speech probability for one PCM chunk."""
        model = self._load()
        if hasattr(model, "predict") and not hasattr(model, "run"):
            prediction = model.predict(self._audio_array(audio_chunk))
            if isinstance(prediction, Mapping):
                values = [float(value) for value in prediction.values()]
                return max(values, default=0.0)
            if isinstance(prediction, (tuple, list)) and prediction:
                prediction = prediction[0]
            if isinstance(prediction, Mapping):
                return max((float(value) for value in prediction.values()), default=0.0)
            return float(prediction)
        if hasattr(model, "run"):
            return self._onnx_probability(self._audio_array(audio_chunk))
        if callable(model):
            return float(model(audio_chunk))
        raise RuntimeError("unsupported Silero VAD runtime")

    def process(self, audio_chunk: Any) -> dict[str, float | bool]:
        probability = self.probability(audio_chunk)
        return {"speech": probability >= self.threshold, "probability": probability}

    def is_speech(self, audio_chunk: Any) -> bool:
        return bool(self.process(audio_chunk)["speech"])

    def detect(self, audio_chunk: Any) -> dict[str, float]:
        result = self.process(audio_chunk)
        return {"speech": float(result["probability"])} if result["speech"] else {}

    def reset(self) -> None:
        self._state = None


# Alternative spelling used by some applications.
SileroVad = SileroVAD


__all__ = ["SileroVAD", "SileroVad"]
