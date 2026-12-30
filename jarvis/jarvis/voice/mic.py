"""Explicit local microphone capture; no device is opened at import time."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any


class Microphone:
    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
        device: Any = None,
        stream: Any = None,
    ) -> None:
        if sample_rate < 8000 or channels not in {1, 2}:
            raise ValueError("invalid microphone format")
        self.sample_rate = sample_rate
        self.channels = channels
        self.device = device
        self._stream = stream

    def _load(self) -> Any:
        if self._stream is not None:
            return self._stream
        try:
            import sounddevice as sd
        except ImportError as exc:
            raise RuntimeError(
                "sounddevice is required for microphone input; install jarvis[voice]"
            ) from exc
        self._stream = sd
        return sd

    def record(self, duration_seconds: float = 5.0) -> bytes:
        """Record one push-to-talk utterance and return signed-16-bit PCM."""
        if not 0.1 <= duration_seconds <= 60:
            raise ValueError("duration_seconds must be between 0.1 and 60")
        sd = self._load()
        frames = int(self.sample_rate * duration_seconds)
        audio = sd.rec(
            frames,
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="int16",
            device=self.device,
        )
        sd.wait()
        return audio.tobytes()

    def stream(self, block_size: int = 1024) -> Iterator[bytes]:
        """Yield PCM blocks until the input stream is closed or interrupted."""
        if block_size < 1:
            raise ValueError("block_size must be positive")
        sd = self._load()
        with sd.RawInputStream(
            samplerate=self.sample_rate,
            blocksize=block_size,
            channels=self.channels,
            dtype="int16",
            device=self.device,
        ) as stream:
            while True:
                data, _ = stream.read(block_size)
                yield data.tobytes()


__all__ = ["Microphone"]
