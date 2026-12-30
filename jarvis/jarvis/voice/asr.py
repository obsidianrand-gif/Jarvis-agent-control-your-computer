"""Local faster-whisper speech recognition."""

from __future__ import annotations

import inspect
import io
import os
import tempfile
import wave
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any


def pcm_to_wav(pcm: bytes | bytearray, *, sample_rate: int = 16000) -> bytes:
    """Wrap mono signed-16-bit PCM chunks in a local WAV container."""
    if sample_rate < 8000:
        raise ValueError("sample_rate must be at least 8000 Hz")
    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(bytes(pcm))
    return output.getvalue()


class LocalASR:
    def __init__(
        self,
        model_size: str | None = None,
        *,
        device: str = "cpu",
        compute_type: str = "int8",
        language: str | None = None,
    ) -> None:
        self.model_size = model_size or os.getenv("JARVIS_WHISPER_MODEL", "small")
        self.device = device
        self.compute_type = compute_type
        self.language = language or os.getenv("JARVIS_ASR_LANGUAGE")
        self._model: Any = None

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise RuntimeError("faster-whisper is required; install jarvis[voice]") from exc
        self._model = WhisperModel(
            self.model_size,
            device=self.device,
            compute_type=self.compute_type,
        )
        return self._model

    def _transcribe_source(self, source: Any, language: str | None = None) -> dict[str, Any]:
        segments, info = self._load().transcribe(
            source,
            language=language or self.language,
            vad_filter=True,
        )
        segment_list = list(segments)
        return {
            "text": " ".join(segment.text.strip() for segment in segment_list).strip(),
            "language": info.language,
            "duration_seconds": float(info.duration),
        }

    def transcribe(
        self, audio: str | Path | bytes | bytearray | Any, *, language: str | None = None
    ) -> dict[str, Any]:
        """Transcribe a local file/path, encoded audio bytes, or PCM array.

        Encoded bytes are treated as a temporary local media file and deleted
        immediately after inference; no audio is uploaded to a cloud service.
        """
        if isinstance(audio, (bytes, bytearray)):
            with tempfile.NamedTemporaryFile(suffix=".wav") as temporary:
                temporary.write(bytes(audio))
                temporary.flush()
                return self._transcribe_source(temporary.name, language=language)
        source = str(audio) if isinstance(audio, Path) else audio
        return self._transcribe_source(source, language=language)

    def transcribe_pcm(
        self,
        pcm: bytes | bytearray,
        *,
        sample_rate: int = 16000,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Transcribe raw mono signed-16-bit PCM without external storage."""
        return self.transcribe(pcm_to_wav(pcm, sample_rate=sample_rate), language=language)

    def transcribe_stream(
        self,
        chunks: Iterable[bytes | bytearray],
        *,
        sample_rate: int = 16000,
        language: str | None = None,
        vad: Any = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield transcripts for VAD-delimited utterances from PCM chunks."""
        stream = StreamingASR(self, sample_rate=sample_rate, vad=vad)
        for chunk in chunks:
            yield from stream.feed(chunk, language=language)
        final = stream.finalize(language=language)
        if final is not None:
            yield final


class StreamingASR:
    """Segment PCM with optional Silero VAD and transcribe each utterance.

    faster-whisper performs the actual inference on each completed utterance;
    this class provides incremental audio ingestion and bounded buffering rather
    than claiming word-level streaming from a non-streaming model API.
    """

    def __init__(
        self,
        asr: LocalASR | Any = None,
        *,
        sample_rate: int = 16000,
        vad: Any = None,
        max_seconds: float = 30.0,
    ) -> None:
        if max_seconds <= 0:
            raise ValueError("max_seconds must be positive")
        self.asr = asr or LocalASR()
        self.sample_rate = sample_rate
        self.vad = vad
        self.max_bytes = int(sample_rate * 2 * max_seconds)
        self._buffer = bytearray()
        self._in_speech = False

    def _transcribe(self, pcm: bytes, language: str | None) -> dict[str, Any] | None:
        if not pcm:
            return None
        wav = pcm_to_wav(pcm, sample_rate=self.sample_rate)
        target = getattr(self.asr, "transcribe_pcm", None)
        if callable(target):
            # Avoid double-wrapping when a custom transcriber accepts PCM directly.
            try:
                parameters = inspect.signature(target).parameters
            except (TypeError, ValueError):
                parameters = {}
            if "sample_rate" in parameters:
                return target(pcm, sample_rate=self.sample_rate, language=language)
        return self.asr.transcribe(wav, language=language)

    def feed(
        self, chunk: bytes | bytearray, *, language: str | None = None
    ) -> list[dict[str, Any]]:
        if not isinstance(chunk, (bytes, bytearray)):
            raise TypeError("streaming ASR chunks must be bytes")
        if not chunk:
            return []
        speech = True
        if self.vad is not None:
            speech = bool(self.vad.is_speech(chunk))
        completed: list[dict[str, Any]] = []
        if self.vad is not None:
            if speech and not self._in_speech:
                self._buffer.clear()
                self._in_speech = True
            if not speech and self._in_speech:
                final = self._transcribe(bytes(self._buffer), language)
                self._buffer.clear()
                self._in_speech = False
                if final is not None:
                    completed.append(final)
                return completed
            if not self._in_speech:
                return completed
        self._buffer.extend(chunk)
        if len(self._buffer) >= self.max_bytes:
            final = self._transcribe(bytes(self._buffer), language)
            self._buffer.clear()
            if final is not None:
                completed.append(final)
        return completed

    def finalize(self, *, language: str | None = None) -> dict[str, Any] | None:
        pcm = bytes(self._buffer)
        self._buffer.clear()
        self._in_speech = False
        return self._transcribe(pcm, language)

    def reset(self) -> None:
        self._buffer.clear()
        self._in_speech = False
        if self.vad is not None and hasattr(self.vad, "reset"):
            self.vad.reset()


__all__ = ["LocalASR", "StreamingASR", "pcm_to_wav"]
