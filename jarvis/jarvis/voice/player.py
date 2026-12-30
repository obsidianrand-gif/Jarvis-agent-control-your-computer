"""Stoppable local audio playback used by voice barge-in."""

from __future__ import annotations

import threading
import wave
from pathlib import Path
from typing import Any


class LocalAudioPlayer:
    """Play a WAV file on a daemon thread and stop it on user speech."""

    def __init__(self, *, player: Any = None) -> None:
        self._player = player
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.error: Exception | None = None

    def _load(self) -> Any:
        if self._player is not None:
            return self._player
        try:
            import sounddevice as sd
        except ImportError as exc:
            raise RuntimeError(
                "sounddevice is required for local playback; install jarvis[voice]"
            ) from exc
        return sd

    def play(self, path: str | Path) -> None:
        self.stop()
        source = Path(path)
        if not source.is_file():
            raise FileNotFoundError(source)
        # Fail synchronously when the optional playback dependency is absent.
        self._load()
        self.error = None
        stop_event = threading.Event()
        with self._lock:
            self._stop_event = stop_event
            self._thread = threading.Thread(
                target=self._playback,
                args=(source, stop_event),
                name="jarvis-tts-playback",
                daemon=True,
            )
            self._thread.start()

    def _playback(self, source: Path, stop_event: threading.Event) -> None:
        try:
            sd = self._load()
            with wave.open(str(source), "rb") as wav_file:
                channels = wav_file.getnchannels()
                sample_width = wav_file.getsampwidth()
                if sample_width != 2:
                    raise RuntimeError("local playback currently requires signed 16-bit WAV audio")
                rate = wav_file.getframerate()
                with sd.OutputStream(samplerate=rate, channels=channels, dtype="int16") as stream:
                    while not stop_event.is_set():
                        frames = wav_file.readframes(1024)
                        if not frames:
                            break
                        stream.write(frames)
        except Exception as exc:  # surfaced through error/wait for CLI callers
            self.error = exc
        finally:
            # Only the current playback may change the shared state.
            if self._stop_event is stop_event:
                stop_event.set()

    @property
    def is_playing(self) -> bool:
        with self._lock:
            thread = self._thread
            stop_event = self._stop_event
        return bool(thread and thread.is_alive() and not stop_event.is_set())

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
            stop_event = self._stop_event
        stop_event.set()
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lock:
            if self._thread is thread:
                self._thread = None

    def wait(self, timeout: float | None = None) -> None:
        with self._lock:
            thread = self._thread
        if thread:
            thread.join(timeout=timeout)
        if self.error is not None:
            raise RuntimeError("local audio playback failed") from self.error

    def close(self) -> None:
        self.stop()


__all__ = ["LocalAudioPlayer"]
