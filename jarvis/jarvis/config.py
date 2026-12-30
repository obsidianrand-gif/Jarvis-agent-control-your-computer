"""Runtime configuration.

All secrets are supplied via environment variables or the encrypted vault — never hardcoded.
See ``deploy/.env.example`` for the complete variable catalog.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

MCP_PROTOCOL_VERSION = "2026-07-28"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="JARVIS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @field_validator("ollama_models", "cloud_allowed_domains", "allowed_device_ids", mode="before")
    @classmethod
    def _comma_separated_models(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                try:
                    decoded = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError("model lists must be comma-separated or a JSON array") from exc
                if not isinstance(decoded, list):
                    raise ValueError("model list JSON must be an array")
                return tuple(decoded)
            return tuple(item.strip() for item in value.split(",") if item.strip())
        return value

    @field_validator("memory_path", "scheduler_db_path", "scheduler_encryption_key", mode="before")
    @classmethod
    def _empty_optional_paths_and_keys(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("ollama_models")
    @classmethod
    def _models_not_empty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not item.strip() for item in value):
            raise ValueError("ollama_models must contain at least one non-empty model")
        return value

    data_dir: Path = Field(default_factory=lambda: Path.home() / ".local" / "share" / "jarvis")
    timezone: str = "Asia/Kolkata"
    log_level: str = "INFO"

    # Local/remote model routing. Cloud is disabled by default and never receives
    # data classified as private.  Model names are operator configuration, not
    # values supplied by the language model.
    ollama_models: Annotated[tuple[str, ...], NoDecode] = ("qwen2.5:7b", "gemma3:4b")
    ollama_fast_model: str = "gemma3:4b"
    ollama_reasoning_model: str = "qwen2.5:7b"
    cloud_enabled: bool = False
    privacy_mode: bool = False
    cloud_provider: str | None = None
    cloud_model: str | None = None
    cloud_base_url: str | None = None
    cloud_api_key: str | None = Field(default=None, repr=False)
    cloud_api_key_vault_key: str | None = None
    cloud_allowed_domains: Annotated[tuple[str, ...], NoDecode] = ()
    cloud_timeout_seconds: float = Field(default=20.0, gt=0, le=120)
    allow_insecure_local: bool = False

    # Local memory embeddings.  Both providers are local-only; no embedding text
    # is sent to a cloud provider by the memory store.
    embedding_provider: str = "ollama"
    embedding_model: str = "nomic-embed-text"
    embedding_model_path: str | None = None
    memory_path: Path | None = None

    # Optional local voice models.  Missing files fail explicitly rather than
    # triggering an implicit model download.
    vad_model_path: str | None = None
    kokoro_model_path: str | None = None
    tts_provider: str = "piper"
    audio_sample_rate: int = Field(default=16000, ge=8000, le=48000)
    audio_channels: int = Field(default=1, ge=1, le=2)

    # Encrypted secrets vault (the production backend remains an operator choice).
    vault_path: Path = Field(
        default_factory=lambda: Path.home() / ".local" / "share" / "jarvis" / "vault.age"
    )
    vault_encryption_key: str | None = Field(default=None, repr=False)
    mcp_registry_path: str | None = None

    # Local model runtime
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:7b"
    whisper_model: str = "small"
    piper_voice: str = "en_US-lessac-medium"

    # Policy & Consent Gate
    confirmation_timeout_seconds: int = 120
    default_kill_switch: bool = False
    # Vault-backed PIN verifier. Biometric verification is injected by the app/OS
    # integration; neither setting contains a plaintext PIN.
    pin_hash: str | None = Field(default=None, repr=False)
    pin_salt: str | None = Field(default=None, repr=False)

    # Authenticated companion WebSocket. No token is accepted when these are unset.
    device_api_token: str | None = Field(default=None, repr=False)
    device_token_vault_key: str | None = None
    allowed_device_ids: Annotated[tuple[str, ...], NoDecode] = ()
    default_device_id: str | None = None

    # Bounded agent execution
    agent_max_steps: int = Field(default=8, ge=1, le=100)
    agent_tool_timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    agent_max_retries: int = Field(default=2, ge=0, le=5)
    agent_retry_backoff_seconds: float = Field(default=0.25, ge=0, le=60)
    agent_retry_jitter_seconds: float = Field(default=0.0, ge=0, le=10)
    max_voice_bytes: int = Field(default=10 * 1024 * 1024, ge=1)

    # Postgres/pgvector (optional; SQLite is used by default for local-first)
    postgres_dsn: str | None = None

    # Durable scheduler.  An explicit key or vault is preferred in production; the
    # app can create an owner-only local key file for the SQLite MVP.
    scheduler_db_path: Path | None = None
    scheduler_encryption_key: str | None = Field(default=None, repr=False)
    scheduler_enabled: bool = True
    scheduler_poll_seconds: float = Field(default=1.0, gt=0, le=60)

    # MCP Tool Bus allowlist (canonical server IDs)
    allowed_mcp_servers: tuple[str, ...] = (
        "system",
        "files",
        "home_assistant",
        "openapi_bridge",
        "jarvis.notification_hub",
        "android",
        "windows_agent",
    )

    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def audit_db_path(self) -> Path:
        return self.state_dir / "audit.sqlite"

    @property
    def outbox_db_path(self) -> Path:
        return self.state_dir / "outbox.sqlite"

    @property
    def memory_db_path(self) -> Path:
        return self.memory_path or (self.data_dir / "memory.sqlite")

    def ensure_dirs(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    return Settings()


def get_authenticator(settings: Settings):
    """Build the configured PIN verifier, or a fail-closed unconfigured verifier."""
    from jarvis.core.auth import PINAuthenticator, UnconfiguredAuthenticator

    if settings.pin_hash and settings.pin_salt:
        return PINAuthenticator(pin_hash=settings.pin_hash, salt=settings.pin_salt)
    return UnconfiguredAuthenticator()
