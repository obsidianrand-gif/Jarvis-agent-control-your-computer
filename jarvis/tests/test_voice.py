from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from jarvis.voice.pipeline import VoicePipeline
from jarvis.voice.tts import PiperTTS
from jarvis.voice.wakeword import WakeWordDetector


class FakeWakeWord:
    def detect(self, chunk: Any) -> dict[str, float]:
        return {"hey_jarvis": 0.9}


class FakeASR:
    def transcribe(self, audio: Any) -> dict[str, Any]:
        return {"text": "turn off lights", "language": "en", "duration_seconds": 1.0}


class FakeTTS:
    def synthesize(self, text: str, output_path: str | Path) -> dict[str, str | int]:
        return {"path": str(output_path), "bytes": len(text)}


@pytest.mark.asyncio
async def test_voice_facade_uses_injected_local_components(tmp_path: Path) -> None:
    pipeline = VoicePipeline(wakeword=FakeWakeWord(), asr=FakeASR(), tts=FakeTTS())  # type: ignore[arg-type]
    assert await pipeline.detect_wake_word(b"audio") == {"hey_jarvis": 0.9}
    assert (await pipeline.transcribe("audio.wav"))["text"] == "turn off lights"
    assert (await pipeline.speak("done", tmp_path / "done.wav"))["bytes"] == 4


def test_unconfigured_models_fail_explicitly(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        WakeWordDetector(threshold=2)
    with pytest.raises(NotImplementedError, match="JARVIS_PIPER_MODEL"):
        PiperTTS().synthesize("hello", tmp_path / "hello.wav")
