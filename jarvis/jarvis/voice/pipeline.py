"""Async local voice pipeline with optional wake-word and barge-in control.

No microphone is opened implicitly.  Callers provide audio chunks/files and may
use push-to-talk instead of wake-word gating.  All model invocations remain local.
"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from jarvis.config import Settings
from jarvis.voice.asr import LocalASR, StreamingASR
from jarvis.voice.player import LocalAudioPlayer
from jarvis.voice.tts import create_tts
from jarvis.voice.vad import SileroVAD
from jarvis.voice.wakeword import WakeWordDetector


class VoicePipeline:
    def __init__(
        self,
        *,
        wakeword: WakeWordDetector | None = None,
        asr: LocalASR | None = None,
        tts: Any = None,
        vad: SileroVAD | None = None,
        player: LocalAudioPlayer | None = None,
        orchestrator: Any = None,
        sample_rate: int = 16000,
        output_dir: str | Path | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.wakeword = wakeword or WakeWordDetector()
        self.asr = asr or LocalASR()
        self.tts = tts if tts is not None else create_tts(self.settings)
        self.vad = vad if vad is not None else SileroVAD(sample_rate=sample_rate)
        self.player = player if player is not None else LocalAudioPlayer()
        self.orchestrator = orchestrator
        self.sample_rate = sample_rate
        self.output_dir = Path(output_dir) if output_dir else None

    async def detect_wake_word(self, audio_chunk: Any) -> dict[str, float]:
        return await asyncio.to_thread(self.wakeword.detect, audio_chunk)

    async def transcribe(
        self, audio: str | Path | Any, *, language: str | None = None
    ) -> dict[str, Any]:
        if language is None:
            return await asyncio.to_thread(self.asr.transcribe, audio)
        return await asyncio.to_thread(self.asr.transcribe, audio, language=language)

    async def transcribe_pcm(
        self, pcm: bytes | bytearray, *, language: str | None = None
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.asr.transcribe_pcm, pcm, sample_rate=self.sample_rate, language=language
        )

    async def transcribe_stream(
        self,
        chunks: Any,
        *,
        language: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield completed utterance transcripts from sync or async PCM chunks."""
        stream = StreamingASR(self.asr, sample_rate=self.sample_rate, vad=self.vad)
        if hasattr(chunks, "__aiter__"):
            async for chunk in chunks:
                for result in await asyncio.to_thread(stream.feed, chunk, language=language):
                    yield result
        else:
            for chunk in chunks:
                for result in await asyncio.to_thread(stream.feed, chunk, language=language):
                    yield result
        final = await asyncio.to_thread(stream.finalize, language=language)
        if final is not None:
            yield final

    async def _transcribe_pcm_with_vad(
        self, pcm: bytes | bytearray, *, language: str | None = None
    ) -> dict[str, Any]:
        stream = StreamingASR(self.asr, sample_rate=self.sample_rate, vad=self.vad)
        transcripts = await asyncio.to_thread(stream.feed, pcm, language=language)
        final = await asyncio.to_thread(stream.finalize, language=language)
        if final is not None:
            transcripts.append(final)
        if not transcripts:
            return {"text": "", "language": language, "duration_seconds": 0.0}
        return {
            **transcripts[-1],
            "text": " ".join(item.get("text", "") for item in transcripts).strip(),
        }

    async def speak(self, text: str, output_path: str | Path) -> dict[str, str | int]:
        return await asyncio.to_thread(self.tts.synthesize, text, output_path)

    def _output_path(self, output_path: str | Path | None) -> Path:
        if output_path is not None:
            return Path(output_path)
        directory = self.output_dir or Path.home() / ".local" / "share" / "jarvis" / "voice"
        return directory / f"response-{uuid.uuid4().hex}.wav"

    @staticmethod
    def _playing(player: Any) -> bool:
        value = getattr(player, "is_playing", False)
        return bool(value() if callable(value) else value)

    async def _start_playback(self, path: str | Path) -> None:
        if self.player is None:
            return
        await asyncio.to_thread(self.player.play, path)

    async def play_speech(self, text: str, output_path: str | Path | None = None) -> dict[str, Any]:
        speech = await self.speak(text, self._output_path(output_path))
        await self._start_playback(speech["path"])
        return speech

    async def stop_speech(self) -> None:
        if self.player is not None:
            await asyncio.to_thread(self.player.stop)

    async def barge_in(self, audio_chunk: Any, *, speech: bool | None = None) -> bool:
        """Stop active TTS when the user speaks; return whether playback stopped."""
        if self.player is None or not self._playing(self.player):
            return False
        if speech is None:
            speech = await asyncio.to_thread(self.vad.is_speech, audio_chunk)
        if not speech:
            return False
        await self.stop_speech()
        return True

    async def _run_orchestrator(
        self,
        text: str,
        *,
        session_id: str | None,
        context: dict[str, Any] | None,
    ) -> Any:
        if self.orchestrator is None:
            raise RuntimeError("an orchestrator is required for end-to-end voice processing")
        handle = getattr(self.orchestrator, "handle_utterance", None)
        observation_style = False
        if callable(handle):
            target = handle
        else:
            run = getattr(self.orchestrator, "run", None)
            if callable(run):
                target = run
                try:
                    first = next(iter(inspect.signature(run).parameters.values()))
                    observation_style = first.name not in {"text", "utterance"}
                except (TypeError, ValueError, StopIteration):
                    observation_style = True
            else:
                target = self.orchestrator if callable(self.orchestrator) else None
                observation_style = True
        if target is None:
            raise TypeError("orchestrator must be callable or expose handle_utterance()")
        kwargs: dict[str, Any] = {}
        try:
            parameters = inspect.signature(target).parameters
            if "session_id" in parameters or any(
                item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters.values()
            ):
                kwargs["session_id"] = session_id
            if "context" in parameters or any(
                item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters.values()
            ):
                kwargs["context"] = context or {}
        except (TypeError, ValueError):
            kwargs = {"session_id": session_id, "context": context or {}}
        if observation_style:
            result = target({"text": text, "context": context or {}}, **kwargs)
        else:
            result = target(text, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def handle_audio(
        self,
        audio: Any = None,
        *,
        text: str | None = None,
        session_id: str | None = None,
        context: dict[str, Any] | None = None,
        push_to_talk: bool = False,
        wake_word_required: bool = False,
        speak_response: bool = True,
        play: bool = False,
        output_path: str | Path | None = None,
        language: str | None = None,
        audio_format: str = "wav",
    ) -> dict[str, Any]:
        """Run audio/text → ASR → orchestrator → optional local speech.

        Wake-word gating is opt-in for file/batch callers.  ``push_to_talk=True``
        explicitly bypasses it.  Playback is opt-in so headless servers never
        unexpectedly open an audio device.
        """
        started = time.perf_counter()
        timings: dict[str, float] = {}
        if wake_word_required and not push_to_talk:
            stage = time.perf_counter()
            detections = await self.detect_wake_word(audio)
            timings["wake_word_ms"] = (time.perf_counter() - stage) * 1000
            if not detections:
                return {
                    "status": "WAKE_WORD_NOT_DETECTED",
                    "text": "",
                    "latency_ms": timings,
                }
        stage = time.perf_counter()
        if text is None:
            if audio is None:
                raise ValueError("audio or text is required")
            if audio_format == "pcm":
                transcript = await self._transcribe_pcm_with_vad(audio, language=language)
            elif audio_format == "pcm_stream":
                transcripts = [
                    item async for item in self.transcribe_stream(audio, language=language)
                ]
                transcript = {
                    "text": " ".join(item.get("text", "") for item in transcripts).strip(),
                    "language": language,
                    "duration_seconds": sum(
                        float(item.get("duration_seconds", 0.0)) for item in transcripts
                    ),
                }
            elif audio_format == "wav":
                transcript = await self.transcribe(audio, language=language)
            else:
                raise ValueError("audio_format must be wav, pcm, or pcm_stream")
        else:
            transcript = {"text": text, "language": language, "duration_seconds": 0.0}
        timings["asr_ms"] = (time.perf_counter() - stage) * 1000
        value = str(transcript.get("text", "")).strip()
        if not value:
            return {
                "status": "EMPTY_TRANSCRIPT",
                "text": "",
                "transcript": transcript,
                "latency_ms": timings,
            }
        stage = time.perf_counter()
        outcome = await self._run_orchestrator(value, session_id=session_id, context=context)
        timings["llm_ms"] = (time.perf_counter() - stage) * 1000
        response = str(
            getattr(outcome, "spoken_response", "")
            or getattr(outcome, "response", "")
            or (outcome.get("spoken_response", "") if isinstance(outcome, dict) else "")
            or "Done"
        )
        speech: dict[str, Any] | None = None
        if speak_response:
            stage = time.perf_counter()
            speech = await self.speak(response, self._output_path(output_path))
            if play:
                await self._start_playback(speech["path"])
            timings["tts_ms"] = (time.perf_counter() - stage) * 1000
        timings["total_ms"] = (time.perf_counter() - started) * 1000
        return {
            "status": getattr(outcome, "status", None)
            or (outcome.get("status") if isinstance(outcome, dict) else "COMPLETED"),
            "text": value,
            "transcript": transcript,
            "outcome": outcome,
            "response": response,
            "speech": speech,
            "latency_ms": timings,
        }

    async def _chunk_iterator(self, chunks: Any) -> AsyncIterator[Any]:
        if hasattr(chunks, "stream") and callable(chunks.stream):
            chunks = chunks.stream()
        if hasattr(chunks, "__aiter__"):
            async for chunk in chunks:
                yield chunk
            return
        iterator = iter(chunks)
        sentinel = object()
        while True:
            chunk = await asyncio.to_thread(next, iterator, sentinel)
            if chunk is sentinel:
                break
            yield chunk

    async def play_with_barge_in(
        self, text: str, chunks: Any, output_path: str | Path | None = None
    ) -> dict[str, Any]:
        """Play speech while consuming microphone chunks and stop on user speech."""
        speech = await self.speak(text, self._output_path(output_path))
        await self._start_playback(speech["path"])
        interrupted = False
        try:
            async for chunk in self._chunk_iterator(chunks):
                if await self.barge_in(chunk):
                    interrupted = True
                    break
        finally:
            await self.stop_speech()
        return {**speech, "interrupted": interrupted}

    async def run_continuous(
        self,
        chunks: Any,
        *,
        wake_word_required: bool = True,
        max_utterances: int = 5,
        duration_seconds: float | None = None,
        session_id: str | None = None,
        context: dict[str, Any] | None = None,
        output_path: str | Path | None = None,
        language: str | None = None,
        wait_for_playback: bool = False,
        play: bool = True,
        wake_window_seconds: float = 0.5,
    ) -> list[dict[str, Any]]:
        """Run a continuous wake-word/VAD/ASR/orchestrator/TTS loop.

        ``chunks`` may be a microphone object with ``stream()``, a sync iterable,
        or an async iterable of PCM chunks.  While playback is active, each new
        chunk is checked for barge-in before it is used for another command.
        """
        if max_utterances < 1:
            raise ValueError("max_utterances must be positive")
        if duration_seconds is not None and duration_seconds <= 0:
            raise ValueError("duration_seconds must be positive")
        if wake_window_seconds < 0:
            raise ValueError("wake_window_seconds must be non-negative")
        stream = StreamingASR(self.asr, sample_rate=self.sample_rate, vad=self.vad)
        wake_detected = not wake_word_required
        wake_buffer = bytearray()
        results: list[dict[str, Any]] = []
        started = time.monotonic()

        async def respond(transcript: dict[str, Any]) -> None:
            value = str(transcript.get("text", "")).strip()
            if not value or len(results) >= max_utterances:
                return
            result = await self.handle_audio(
                text=value,
                session_id=session_id,
                context=context,
                speak_response=True,
                play=play,
                output_path=output_path,
                language=language,
            )
            results.append(result)

        try:
            async for chunk in self._chunk_iterator(chunks):
                if duration_seconds is not None and time.monotonic() - started >= duration_seconds:
                    break
                if self._playing(self.player) and await self.barge_in(chunk):
                    stream.reset()
                    wake_buffer.clear()
                    wake_detected = not wake_word_required
                    continue
                if not wake_detected:
                    if wake_window_seconds:
                        wake_buffer.extend(chunk)
                        minimum = int(self.sample_rate * 2 * wake_window_seconds)
                        if len(wake_buffer) < minimum:
                            continue
                        wake_audio = bytes(wake_buffer)
                        wake_buffer.clear()
                    else:
                        wake_audio = chunk
                    if await self.detect_wake_word(wake_audio):
                        wake_detected = True
                        stream.reset()
                    continue
                completed = await asyncio.to_thread(stream.feed, chunk, language=language)
                for transcript in completed:
                    await respond(transcript)
                    if len(results) >= max_utterances:
                        return results
            final = await asyncio.to_thread(stream.finalize, language=language)
            if final is not None:
                await respond(final)
        finally:
            stream.reset()
            if wait_for_playback and self.player is not None and hasattr(self.player, "wait"):
                await asyncio.to_thread(self.player.wait)
            else:
                await self.stop_speech()
        return results

    async def push_to_talk(self, audio: Any, **kwargs: Any) -> dict[str, Any]:
        """Explicit push-to-talk fallback; no wake-word model is required."""
        return await self.handle_audio(audio, push_to_talk=True, **kwargs)

    # Concise aliases for CLI/application integrations.
    run = handle_audio
    process = handle_audio
    continuous = run_continuous

    def close(self) -> None:
        if self.player is not None:
            self.player.stop()


__all__ = ["VoicePipeline"]
