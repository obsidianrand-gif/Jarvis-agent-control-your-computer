"""Command-line end-to-end voice smoke tests for JARVIS."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any

from jarvis.config import Settings, get_settings
from jarvis.core.audit import AuditLog
from jarvis.core.kill_switch import KillSwitch
from jarvis.core.mcp_bus import MCPBus
from jarvis.core.mcp_registry import DEFAULT_REGISTRY_PATH, MCPRegistry
from jarvis.core.models import ActionPlan, ActionStep, ToolResult
from jarvis.core.orchestrator import Orchestrator
from jarvis.core.planner import StaticPlanner
from jarvis.voice.mic import Microphone
from jarvis.voice.pipeline import VoicePipeline


class _SelfTestBus:
    async def call_tool(self, tool_ref: str, arguments: dict[str, Any]) -> ToolResult:
        return ToolResult(tool_ref, True, "OK", {"echo": arguments})


class _SelfTestASR:
    def transcribe(self, audio: Any, **kwargs: Any) -> dict[str, Any]:
        return {"text": "ping", "language": "en", "duration_seconds": 0.1}


class _SelfTestTTS:
    def synthesize(self, text: str, output_path: str | Path) -> dict[str, str | int]:
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\x00\x00" * 160)
        return {"path": str(path), "bytes": path.stat().st_size}


class _SelfTestWakeWord:
    def detect(self, audio: Any) -> dict[str, float]:
        return {"hey_jarvis": 1.0}


class _SelfTestVAD:
    def is_speech(self, audio: Any) -> bool:
        return bool(audio)

    def reset(self) -> None:
        return


class _SelfTestPlayer:
    def __init__(self) -> None:
        self.is_playing = False

    def play(self, path: str | Path) -> None:
        self.is_playing = True

    def stop(self) -> None:
        self.is_playing = False


def _orchestrator(
    settings: Settings, *, planner: Any = None, bus: Any = None
) -> tuple[Orchestrator, AuditLog, KillSwitch]:
    settings.ensure_dirs()
    audit = AuditLog(settings.audit_db_path)
    kill_switch = KillSwitch(settings.state_dir / "kill_switch.sqlite")
    if bus is None:
        configured_values = (
            settings.mcp_registry_path,
            os.getenv("JARVIS_MCP_REGISTRY"),
            os.getenv("JARVIS_MCP_REGISTRY_PATH"),
        )
        configured = next(
            (
                str(value).strip()
                for value in configured_values
                if value is not None and str(value).strip()
            ),
            "",
        )
        registry_path = Path(configured) if configured else DEFAULT_REGISTRY_PATH
        registry = MCPRegistry.load(registry_path) if registry_path.is_file() else None
        selected_bus = MCPBus(settings, registry=registry)
        selected_bus.register_default_servers()
    else:
        selected_bus = bus
    kwargs: dict[str, Any] = {"planner": planner} if planner is not None else {}
    orchestrator = Orchestrator(
        audit=audit,
        kill_switch=kill_switch,
        bus=selected_bus,
        settings=settings,
        **kwargs,
    )
    return orchestrator, audit, kill_switch


async def _run_self_test() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="jarvis-self-test-") as directory:
        settings = Settings(data_dir=Path(directory) / "data")
        plan = ActionPlan(
            utterance="ping",
            session_id="self-test",
            steps=(ActionStep("system.ping", {"message": "hello"}),),
        )
        orchestrator, audit, kill_switch = _orchestrator(
            settings, planner=StaticPlanner(plan), bus=_SelfTestBus()
        )
        try:
            output = Path(directory) / "response.wav"
            pipeline = VoicePipeline(
                wakeword=_SelfTestWakeWord(),  # type: ignore[arg-type]
                asr=_SelfTestASR(),  # type: ignore[arg-type]
                tts=_SelfTestTTS(),  # type: ignore[arg-type]
                vad=_SelfTestVAD(),  # type: ignore[arg-type]
                player=_SelfTestPlayer(),  # type: ignore[arg-type]
                orchestrator=orchestrator,
            )
            result = await pipeline.handle_audio(
                b"local-test-audio",
                wake_word_required=True,
                output_path=output,
            )
            if not output.is_file():
                raise RuntimeError("self-test did not produce speech")
            return {
                "status": "ok",
                "mode": "local-doubles",
                "text": result["text"],
                "response": result["response"],
                "speech_bytes": result["speech"]["bytes"],
                "latency_ms": result["latency_ms"],
            }
        finally:
            orchestrator.close()
            audit.close()
            kill_switch.close()


def _summary(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": result.get("status"),
        "text": result.get("text"),
        "response": result.get("response"),
        "speech": result.get("speech"),
        "latency_ms": result.get("latency_ms", {}),
    }


async def _run_command(args: argparse.Namespace) -> dict[str, Any]:
    settings = get_settings()
    orchestrator, audit, kill_switch = _orchestrator(settings)
    pipeline: VoicePipeline | None = None
    try:
        pipeline = VoicePipeline(
            orchestrator=orchestrator,
            sample_rate=settings.audio_sample_rate,
            settings=settings,
        )
        if args.continuous:
            if not args.mic:
                raise ValueError("--continuous requires --mic")
            microphone = Microphone(
                sample_rate=settings.audio_sample_rate,
                channels=settings.audio_channels,
            )
            results = await pipeline.run_continuous(
                microphone,
                wake_word_required=args.wake_word,
                max_utterances=args.max_utterances,
                duration_seconds=args.seconds,
                session_id=args.session_id,
                output_path=args.output,
                language=args.language,
                wait_for_playback=args.play,
                play=args.play,
            )
            return {"status": "ok", "results": [_summary(item) for item in results]}
        audio_format = "wav"
        if args.mic:
            audio_format = "pcm"
            microphone = Microphone(
                sample_rate=settings.audio_sample_rate,
                channels=settings.audio_channels,
            )
            audio: Any = microphone.record(args.seconds)
        elif args.audio:
            audio = Path(args.audio)
        else:
            audio = None
        result = await pipeline.handle_audio(
            audio,
            text=args.text,
            session_id=args.session_id,
            push_to_talk=not args.wake_word,
            wake_word_required=args.wake_word,
            play=args.play,
            output_path=args.output,
            language=args.language,
            audio_format=audio_format,
        )
        if args.play and pipeline.player is not None and hasattr(pipeline.player, "wait"):
            await asyncio.to_thread(pipeline.player.wait)
        return _summary(result)
    finally:
        if pipeline is not None:
            pipeline.close()
        orchestrator.close()
        audit.close()
        kill_switch.close()


def _doctor() -> dict[str, Any]:
    settings = get_settings()
    packages = ("ollama", "faster_whisper", "openwakeword", "onnxruntime", "piper", "sounddevice")
    return {
        "ollama_base_url": settings.ollama_base_url,
        "ollama_models": list(settings.ollama_models),
        "cloud_enabled": settings.cloud_enabled,
        "embedding_provider": settings.embedding_provider,
        "embedding_model": settings.embedding_model,
        "vad_model_configured": bool(settings.vad_model_path),
        "piper_model_configured": bool(os.getenv("JARVIS_PIPER_MODEL")),
        "kokoro_model_configured": bool(settings.kokoro_model_path),
        "optional_packages": {
            package: importlib.util.find_spec(package) is not None for package in packages
        },
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jarvis-voice", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run", help="Run mic/file/text → ASR → LLM → local speech")
    source = run.add_mutually_exclusive_group()
    source.add_argument("--mic", action="store_true", help="Record one push-to-talk utterance")
    source.add_argument("--audio", help="Local audio file")
    source.add_argument("--text", help="Text input (skips ASR; useful for planner testing)")
    run.add_argument("--seconds", type=float, default=5.0)
    run.add_argument("--wake-word", action="store_true", help="Require wake-word detection")
    run.add_argument("--continuous", action="store_true", help="Continuous mic loop with barge-in")
    run.add_argument("--max-utterances", type=int, default=5)
    run.add_argument("--play", action="store_true", help="Play synthesized speech locally")
    run.add_argument("--output", default=str(Path(tempfile.gettempdir()) / "jarvis-response.wav"))
    run.add_argument("--language")
    run.add_argument("--session-id")
    run.add_argument("--json", action="store_true", dest="as_json")
    smoke = subparsers.add_parser("smoke", help="Run a deterministic local pipeline smoke test")
    smoke.add_argument(
        "--self-test", action="store_true", help="Use local test doubles; no model download"
    )
    doctor = subparsers.add_parser("doctor", help="Show local model/dependency configuration")
    doctor.add_argument("--json", action="store_true", dest="as_json")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "smoke":
            if not args.self_test:
                parser.error("smoke requires --self-test; use 'run' for real local models")
            result = asyncio.run(_run_self_test())
        elif args.command == "doctor":
            result = _doctor()
        else:
            if not (args.mic or args.audio or args.text):
                parser.error("run requires --mic, --audio, or --text")
            if args.wake_word and args.text:
                parser.error("--wake-word cannot be combined with --text")
            if args.continuous and (not args.mic or args.audio or args.text):
                parser.error(
                    "--continuous requires --mic and cannot be combined with --audio/--text"
                )
            result = asyncio.run(_run_command(args))
        print(json.dumps(result, indent=2, default=str))
        return 0
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        # Do not include configuration values or credentials in CLI errors.
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main"]
