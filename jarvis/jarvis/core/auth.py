"""Server-side credential verification for HIGH-risk confirmations.

Credentials are verified here, never trusted from a device-supplied ``auth_verified``
flag. Implementations must not log or persist the supplied credential.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Awaitable, Callable
from typing import Protocol

from jarvis.core.models import AuthMethod


class Authenticator(Protocol):
    """Verify a PIN or biometric proof supplied for one confirmation."""

    async def verify(self, method: AuthMethod, credential: str) -> bool:
        """Return true only when the proof is valid; never raise on bad credentials."""


class UnconfiguredAuthenticator:
    """Fail-closed authenticator used until a vault-backed verifier is configured."""

    configured = False

    async def verify(self, method: AuthMethod, credential: str) -> bool:
        return False


AuthCallback = Callable[[AuthMethod, str], bool | Awaitable[bool]]


class CallbackAuthenticator:
    """Adapt an application/hardware callback to the Authenticator protocol."""

    configured = True

    def __init__(self, callback: AuthCallback) -> None:
        self._callback = callback

    async def verify(self, method: AuthMethod, credential: str) -> bool:
        result = self._callback(method, credential)
        if hasattr(result, "__await__"):
            result = await result  # type: ignore[assignment]
        return bool(result)


class BiometricAuthenticator(CallbackAuthenticator):
    """Callback adapter for an OS biometric prompt or a trusted local verifier."""

    async def verify(self, method: AuthMethod, credential: str) -> bool:
        if method != AuthMethod.BIOMETRIC:
            return False
        return await super().verify(method, credential)


class PINAuthenticator:
    """Verify a PIN against a salted PBKDF2 hash loaded from the encrypted vault.

    The PIN itself is never stored. ``pin_hash`` is the lowercase hex digest and
    ``salt`` is a random, non-secret salt supplied by the vault integration.
    """

    configured = True

    def __init__(self, *, pin_hash: str, salt: str, iterations: int = 200_000) -> None:
        if iterations < 100_000:
            raise ValueError("PIN hash iterations must be at least 100000")
        self._expected = bytes.fromhex(pin_hash)
        if len(self._expected) != hashlib.sha256().digest_size:
            raise ValueError("PIN hash must be a SHA-256-sized hex digest")
        self._salt = salt.encode("utf-8")
        self._iterations = iterations

    async def verify(self, method: AuthMethod, credential: str) -> bool:
        if method != AuthMethod.PIN or not credential:
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256",
            credential.encode("utf-8"),
            self._salt,
            self._iterations,
            dklen=hashlib.sha256().digest_size,
        )
        return hmac.compare_digest(candidate, self._expected)
