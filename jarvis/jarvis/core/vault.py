"""Secret vault adapters used by MCP server configuration.

A registry entry contains a vault *key*, never a token.  The default adapter uses an
encrypted JSON vault when ``JARVIS_VAULT_ENCRYPTION_KEY`` is configured.  The environment
adapter is an explicit local-development fallback; production deployments should inject
an encrypted vault or an OS keyring-backed implementation.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet, InvalidToken


class VaultError(RuntimeError):
    """A secret could not be loaded or decrypted."""


class SecretVault(Protocol):
    def get(self, key: str) -> str | None:
        """Return a secret, or ``None`` when the key is not present."""

    def require(self, key: str) -> str:
        """Return a secret or raise :class:`VaultError` without exposing its value."""


class EnvironmentVault:
    """Local adapter for environment-backed secret references.

    ``some.api_key`` resolves to ``JARVIS_VAULT_SOME_API_KEY`` by default.  Keys that
    already start with ``JARVIS_`` are used verbatim.  No registry value is interpreted
    as a secret by this class.
    """

    def __init__(self, prefix: str = "JARVIS_VAULT_") -> None:
        self.prefix = prefix

    @staticmethod
    def _environment_key(key: str, prefix: str) -> str:
        if key.startswith("JARVIS_"):
            return key
        normalized = "".join(char if char.isalnum() else "_" for char in key).upper()
        return f"{prefix}{normalized}"

    def get(self, key: str) -> str | None:
        return os.getenv(self._environment_key(key, self.prefix))

    def require(self, key: str) -> str:
        value = self.get(key)
        if not value:
            raise VaultError(f"vault key is not configured: {key}")
        return value


class EncryptedVault:
    """Small Fernet-encrypted JSON vault with atomic, owner-only writes.

    The file contains a JSON object mapping vault keys to Fernet tokens.  The encryption
    key is supplied separately through the environment; it is never written to the vault
    file or registry.  This is intentionally a compact adapter, not a replacement for an
    OS keyring or a hardened age/sops deployment.
    """

    def __init__(self, path: str | Path, encryption_key: str) -> None:
        self.path = Path(path).expanduser()
        try:
            self._fernet = Fernet(encryption_key.encode("ascii"))
        except (ValueError, TypeError) as exc:
            raise VaultError("JARVIS_VAULT_ENCRYPTION_KEY must be a valid Fernet key") from exc
        self._values: dict[str, str] | None = None

    def _load(self) -> dict[str, str]:
        if self._values is not None:
            return self._values
        if not self.path.exists():
            self._values = {}
            return self._values
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise VaultError("vault file is unreadable or invalid") from exc
        if not isinstance(document, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in document.items()
        ):
            raise VaultError("vault file must contain a string-to-string JSON object")
        self._values = document
        return self._values

    def get(self, key: str) -> str | None:
        token = self._load().get(key)
        if token is None:
            return None
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError, ValueError) as exc:
            raise VaultError(f"vault key could not be decrypted: {key}") from exc

    def require(self, key: str) -> str:
        value = self.get(key)
        if value is None:
            raise VaultError(f"vault key is not configured: {key}")
        return value

    def set(self, key: str, value: str) -> None:
        """Encrypt and atomically store a value (operator/vault provisioning only)."""
        values = dict(self._load())
        values[key] = self._fernet.encrypt(value.encode("utf-8")).decode("ascii")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent, delete=False
            ) as handle:
                temporary = Path(handle.name)
                json.dump(values, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            if "temporary" in locals():
                temporary.unlink(missing_ok=True)
        self._values = values


def default_vault(path: str | Path, encryption_key: str | None = None) -> SecretVault:
    """Select encrypted storage when configured, otherwise the explicit env adapter."""
    key = encryption_key or os.getenv("JARVIS_VAULT_ENCRYPTION_KEY")
    if key:
        return EncryptedVault(path, key)
    return EnvironmentVault()


def vault_value(vault: SecretVault, key: str) -> str:
    """Resolve a vault key through either protocol implementation."""
    if not key:
        raise VaultError("a vault key is required")
    require = getattr(vault, "require", None)
    if callable(require):
        try:
            return require(key)
        except VaultError:
            raise
        except Exception as exc:
            raise VaultError(f"vault key could not be read: {key}") from exc
    try:
        value = vault.get(key)
    except VaultError:
        raise
    except Exception as exc:
        raise VaultError(f"vault key could not be read: {key}") from exc
    if value is None:
        raise VaultError(f"vault key is not configured: {key}")
    return value
