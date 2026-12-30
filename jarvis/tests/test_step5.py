from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jarvis.cli import main
from jarvis.config import Settings
from jarvis.core.memory import LocalMemory
from jarvis.core.model_router import ModelRouter
from jarvis.core.models import ActionPlan, ActionStep
from jarvis.core.planner import CloudPlanner, PlannerUnavailable
from jarvis.voice.asr import StreamingASR, pcm_to_wav
from jarvis.voice.pipeline import VoicePipeline
from jarvis.voice.tts import KokoroTTS, create_tts
from jarvis.voice.vad import SileroVAD


class FakePlanner:
    def __init__(self, name: str, *, fail: bool = False) -> None:
        self.name = name
        self.fail = fail
        self.calls: list[tuple[str, str | None, bool]] = []

    async def plan(
        self,
        observation: dict[str, Any],
        *,
        session_id: str = "test",
        model: str | None = None,
        consent: bool = False,
        **kwargs: Any,
    ) -> ActionPlan:
        del kwargs
        self.calls.append((observation["text"], model, consent))
        if self.fail:
            raise PlannerUnavailable("cloud unavailable")
        return ActionPlan(
            utterance=observation["text"],
            session_id=session_id,
            steps=(ActionStep("system.ping"),),
        )


class SyncEmbeddings:
    def embed(self, text: str) -> list[float]:
        return [1.0, 0.0] if "cat" in text.lower() else [0.0, 1.0]


class AsyncEmbeddings:
    async def aembed(self, text: str) -> list[float]:
        return [1.0, 0.0] if "cat" in text.lower() else [0.0, 1.0]


class FakeCloudClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"url": url, **kwargs})
        content = json.dumps({"steps": [{"tool_ref": "system.ping"}]})
        return {"choices": [{"message": {"content": content}}]}


class FakeVAD:
    def is_speech(self, chunk: Any) -> bool:
        return chunk != b"silence"

    def reset(self) -> None:
        return


class FakeASR:
    def __init__(self) -> None:
        self.sources: list[Any] = []

    def transcribe(self, audio: Any, **kwargs: Any) -> dict[str, Any]:
        self.sources.append(audio)
        return {"text": "ping", "language": "en", "duration_seconds": 0.1}


class FakeTTS:
    def synthesize(self, text: str, output_path: str | Path) -> dict[str, str | int]:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"local-speech")
        return {"path": str(path), "bytes": path.stat().st_size}


class FakeOrchestrator:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def handle_utterance(
        self,
        text: str,
        *,
        session_id: str | None = None,
        context: dict[str, Any] | None = None,
    ) -> Any:
        del session_id, context
        self.calls.append(text)
        return SimpleNamespace(spoken_response="pong", status="COMPLETED")


class FakePlayer:
    def __init__(self) -> None:
        self.is_playing = False
        self.stopped = 0

    def play(self, path: str | Path) -> None:
        del path
        self.is_playing = True

    def stop(self) -> None:
        self.is_playing = False
        self.stopped += 1


class _NoWakeWord:
    def detect(self, audio: Any) -> dict[str, float]:
        del audio
        raise AssertionError("push-to-talk must bypass wake-word detection")


class _FakeWakeWord:
    def detect(self, audio: Any) -> dict[str, float]:
        del audio
        return {"hey_jarvis": 1.0}


def test_router_rules_and_explicit_consent() -> None:
    settings = Settings(
        cloud_enabled=True,
        cloud_provider="openai",
        cloud_model="cloud-test",
        cloud_api_key="not-used-by-route",
    )
    router = ModelRouter(
        settings,
        fast_model="fast-local",
        reasoning_model="reason-local",
    )
    assert router.route("ping").model == "fast-local"
    assert router.route("ping").provider == "ollama"
    complex_text = "explain quantum computing in detail"
    assert router.route(complex_text, consent=True).provider == "cloud"
    assert router.route(complex_text).provider == "ollama"
    assert router.route(complex_text, consent=True, online=False).reason == "offline_local_fallback"
    private = router.route(
        {"text": "email me at person@example.com", "cloud_consent": True}, consent=True
    )
    assert private.provider == "ollama"
    assert private.reason == "private_data_local_only"
    # An explicit false consent value overrides a nested true value.
    assert (
        router.route(
            {"text": complex_text, "context": {"cloud_consent": True}}, consent=False
        ).provider
        == "ollama"
    )
    settings.privacy_mode = True
    privacy_route = ModelRouter(
        settings, fast_model="fast-local", reasoning_model="reason-local"
    ).route(complex_text, consent=True)
    assert privacy_route.provider == "ollama"
    assert privacy_route.reason == "privacy_mode_local_only"


@pytest.mark.asyncio
async def test_router_executes_cloud_and_falls_back_locally() -> None:
    settings = Settings(
        cloud_enabled=True,
        cloud_provider="openai",
        cloud_model="cloud-test",
        cloud_api_key="not-used-by-fake",
    )
    local = FakePlanner("local")
    cloud = FakePlanner("cloud")
    router = ModelRouter(
        settings,
        local_planner=local,
        cloud_planner=cloud,
        fast_model="fast-local",
        reasoning_model="reason-local",
    )
    await router.plan({"text": "ping"}, session_id="one")
    await router.plan(
        {"text": "explain quantum computing", "cloud_consent": True},
        session_id="two",
    )
    assert [call[1] for call in local.calls] == ["fast-local"]
    assert [call[1] for call in cloud.calls] == ["cloud-test"]
    assert cloud.calls[0][2] is True

    cloud.fail = True
    await router.plan(
        {"text": "explain quantum computing", "cloud_consent": True},
        session_id="three",
    )
    assert local.calls[-1][1] == "reason-local"
    assert router.last_route is not None
    assert router.last_route.reason == "cloud_failure_local_fallback"

    # Private data never reaches the cloud planner even with consent.
    before = len(cloud.calls)
    await router.plan(
        {"text": "send person@example.com", "cloud_consent": True},
        session_id="four",
    )
    assert len(cloud.calls) == before


@pytest.mark.asyncio
async def test_cloud_planner_validates_and_refuses_private_or_unconsented_calls() -> None:
    settings = Settings(
        cloud_enabled=True,
        cloud_provider="openai",
        cloud_model="cloud-test",
        cloud_api_key="secret-for-test",
        cloud_allowed_domains=("api.openai.com",),
    )
    client = FakeCloudClient()
    planner = CloudPlanner(settings, client=client)
    with pytest.raises(PlannerUnavailable, match="consent"):
        await planner.plan({"text": "explain quantum computing"}, session_id="s")
    with pytest.raises(PlannerUnavailable, match="private"):
        await planner.plan(
            {"text": "email person@example.com", "cloud_consent": True},
            session_id="s",
            consent=True,
        )
    assert client.calls == []
    plan = await planner.plan({"text": "explain quantum computing"}, session_id="s", consent=True)
    assert plan.steps[0].tool_ref == "system.ping"
    assert client.calls[0]["json"]["model"] == "cloud-test"


def test_local_memory_sync_persistence(tmp_path: Path) -> None:
    path = tmp_path / "memory.sqlite"
    memory = LocalMemory(path, embeddings=SyncEmbeddings())
    memory.add("cat sleeps", {"kind": "pet"})
    memory.add("solar panels", {"kind": "energy"})
    assert memory.search("cat", limit=1)[0]["text"] == "cat sleeps"
    memory.close()
    reopened = LocalMemory(path, embeddings=SyncEmbeddings())
    assert reopened.search("cat")[0]["text"] == "cat sleeps"
    reopened.close()


@pytest.mark.asyncio
async def test_local_memory_async_embeddings(tmp_path: Path) -> None:
    memory = LocalMemory(tmp_path / "async.sqlite", embeddings=AsyncEmbeddings())
    await memory.aadd("cat sleeps")
    await memory.aadd("solar panels")
    matches = await memory.asearch("cat", limit=1)
    assert matches[0]["text"] == "cat sleeps"
    assert matches[0]["score"] == 1.0
    memory.close()


def test_streaming_asr_uses_vad_boundaries_and_wav() -> None:
    asr = FakeASR()
    stream = StreamingASR(asr, vad=FakeVAD())
    assert stream.feed(b"speech") == []
    completed = stream.feed(b"silence")
    assert len(completed) == 1
    assert completed[0]["text"] == "ping"
    assert isinstance(asr.sources[0], bytes)
    assert asr.sources[0].startswith(b"RIFF")
    assert stream.finalize() is None
    assert pcm_to_wav(b"\x00\x00").startswith(b"RIFF")


@pytest.mark.asyncio
async def test_voice_pipeline_push_to_talk_barge_in_and_latency(tmp_path: Path) -> None:
    orchestrator = FakeOrchestrator()
    player = FakePlayer()
    pipeline = VoicePipeline(
        wakeword=_NoWakeWord(),  # type: ignore[arg-type]
        asr=FakeASR(),
        tts=FakeTTS(),
        vad=FakeVAD(),  # type: ignore[arg-type]
        player=player,  # type: ignore[arg-type]
        orchestrator=orchestrator,
    )
    result = await pipeline.push_to_talk(
        b"audio", wake_word_required=True, output_path=tmp_path / "response.wav"
    )
    assert result["text"] == "ping"
    assert result["response"] == "pong"
    assert {"asr_ms", "llm_ms", "tts_ms", "total_ms"} <= result["latency_ms"].keys()
    player.is_playing = True
    assert await pipeline.barge_in(b"speech") is True
    assert player.stopped == 1


@pytest.mark.asyncio
async def test_continuous_loop_barge_in_stops_active_speech(tmp_path: Path) -> None:
    player = FakePlayer()
    pipeline = VoicePipeline(
        wakeword=_FakeWakeWord(),  # type: ignore[arg-type]
        asr=FakeASR(),
        tts=FakeTTS(),
        vad=FakeVAD(),  # type: ignore[arg-type]
        player=player,  # type: ignore[arg-type]
        orchestrator=FakeOrchestrator(),
    )
    results = await pipeline.run_continuous(
        [b"wake", b"speech", b"silence", b"interrupt"],
        wake_word_required=True,
        wake_window_seconds=0,
        output_path=tmp_path / "continuous.wav",
    )
    assert len(results) == 1
    assert results[0]["response"] == "pong"
    assert player.stopped >= 1


def test_silero_vad_requires_local_model(monkeypatch) -> None:
    monkeypatch.delenv("JARVIS_VAD_MODEL_PATH", raising=False)
    monkeypatch.delenv("JARVIS_SILERO_VAD_MODEL", raising=False)
    with pytest.raises(RuntimeError, match="JARVIS_VAD_MODEL_PATH"):
        SileroVAD().probability(b"\x00\x00")


def test_cli_local_self_test(capsys) -> None:
    assert main(["smoke", "--self-test"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["mode"] == "local-doubles"


def test_settings_accept_comma_separated_model_list() -> None:
    settings = Settings(ollama_models="fast,reason")
    assert settings.ollama_models == ("fast", "reason")


def test_settings_environment_model_lists_support_comma_and_json(monkeypatch) -> None:
    monkeypatch.setenv("JARVIS_OLLAMA_MODELS", "fast,reason")
    monkeypatch.setenv("JARVIS_CLOUD_ALLOWED_DOMAINS", "api.example.com,auth.example.com")
    settings = Settings()
    assert settings.ollama_models == ("fast", "reason")
    assert settings.cloud_allowed_domains == ("api.example.com", "auth.example.com")
    monkeypatch.setenv("JARVIS_OLLAMA_MODELS", '["one", "two"]')
    monkeypatch.setenv("JARVIS_CLOUD_ALLOWED_DOMAINS", '["api.example.com"]')
    settings = Settings()
    assert settings.ollama_models == ("one", "two")
    assert settings.cloud_allowed_domains == ("api.example.com",)


def test_tts_factory_honors_kokoro_provider_without_loading_model(tmp_path: Path) -> None:
    settings = Settings(tts_provider="kokoro", kokoro_model_path=str(tmp_path / "local-kokoro"))
    assert isinstance(create_tts(settings), KokoroTTS)
