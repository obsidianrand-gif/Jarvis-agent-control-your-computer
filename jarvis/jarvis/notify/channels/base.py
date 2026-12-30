"""Channel contracts and shared safe HTTP/logging helpers."""

from __future__ import annotations

import inspect
import logging
import os
import re
from abc import ABC, abstractmethod
from typing import Any
from urllib.parse import urlsplit

from jarvis.notify.models import Notification


class ChannelError(RuntimeError):
    """A provider/channel failure with a safe, loggable message."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


class ChannelConfigurationError(ChannelError):
    """Required provider configuration is missing or unsafe."""


class ChannelRateLimitError(ChannelError):
    """A provider or per-recipient rate limit requires backoff."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float = 6.0,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code, retry_after=retry_after)


class BaseChannel(ABC):
    name: str = ""
    # Generic/test channels can use a local self recipient. Official adapters
    # override this to None and require an explicit provider destination.
    default_recipient: str | None = "self"

    def validate(self, notification: Notification) -> None:
        if notification.channel != self.name:
            raise ValueError(f"channel mismatch: {notification.channel} != {self.name}")
        if not notification.recipient or not notification.body:
            raise ValueError("recipient and body are required")
        if any(char in notification.recipient for char in "\r\n\x00"):
            raise ValueError("recipient contains invalid control characters")

    @abstractmethod
    async def send(self, notification: Notification) -> str:
        """Deliver through the provider's official API and return its message ID."""


async def maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def resolve_secret(value: str | None, env_name: str, vault: Any = None) -> str | None:
    """Resolve a provider secret from explicit config, env, then an injected vault.

    Vault keys support the existing environment convention (``VAULT_NAME``) and
    dotted encrypted-vault names (``provider.name``).  Errors are deliberately
    generic so a vault/backend exception cannot leak a secret or key value.
    """
    if value:
        return value
    environment_value = os.getenv(env_name)
    if environment_value:
        return environment_value
    if vault is None:
        return None
    short_name = env_name.removeprefix("JARVIS_")
    lowered = short_name.lower()
    first_prefix, first_separator, first_secret = lowered.partition("_")
    last_prefix, last_separator, last_secret = lowered.rpartition("_")
    first_dotted = f"{first_prefix}.{first_secret}" if first_separator else lowered
    last_dotted = f"{last_prefix}.{last_secret}" if last_separator else lowered
    candidates = (
        env_name,
        short_name,
        first_dotted,
        last_dotted,
        lowered.replace("_", "."),
        lowered,
    )
    for key in dict.fromkeys(candidates):
        try:
            getter = getattr(vault, "get", None)
            resolved = getter(key) if callable(getter) else vault.require(key)
        except Exception as exc:
            raise ChannelConfigurationError("provider secret could not be loaded") from exc
        if resolved:
            return str(resolved)
    return None


def debug_log(logger: logging.Logger, debug: bool, event: str, **metadata: Any) -> None:
    """Log small non-sensitive metadata, and only in explicit debug mode."""
    if not debug:
        return
    allowed = {
        "channel",
        "status",
        "provider_message_id",
        "attempt",
        "retry_after",
        "event",
        "status_code",
    }
    safe = {
        key: value
        for key, value in metadata.items()
        if key in allowed and isinstance(value, (str, int, float, bool))
    }
    logger.debug("notification %s %s", event, safe)


def _redact_text(text: str) -> str:
    """Redact credentials and URL userinfo without retaining request bodies."""
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]", text)
    text = re.sub(
        r"(?i)(api[_-]?key|token|secret|password|authkey)=\S+",
        r"\1=[redacted]",
        text,
    )
    text = re.sub(r"https?://[^\s/@]+:[^\s/@]+@", "https://[redacted]@", text)
    # Telegram tokens occur in the URL path.  Do not include URLs in errors at
    # all unless a caller explicitly supplied an already-safe ChannelError.
    text = re.sub(r"https?://\S+", "[redacted-url]", text)
    return text[:500]


def safe_error_message(exc: BaseException, *, debug: bool = False) -> str:
    """Return an error without credentials, URLs, or message bodies by default."""
    if not debug:
        if isinstance(exc, ChannelError):
            return _redact_text(str(exc))
        return f"{type(exc).__name__}: delivery failed"
    # Debug mode may add provider context, but credentials remain redacted and
    # arbitrary request/response bodies are never interpolated here.
    return _redact_text(str(exc) or type(exc).__name__)


def validate_https_url(
    url: str,
    *,
    allowed_hosts: set[str] | None = None,
    allow_loopback: bool = False,
    allow_insecure_local: bool = False,
) -> None:
    """Require an absolute HTTPS URL and reject embedded credentials."""
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username or parsed.password:
        raise ChannelConfigurationError("provider URL must be absolute without userinfo")
    hostname = parsed.hostname.lower().rstrip(".")
    if allowed_hosts is not None and hostname not in {item.lower() for item in allowed_hosts}:
        raise ChannelConfigurationError("provider URL host is not allowlisted")
    local = hostname in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme == "http":
        if local and (allow_loopback or allow_insecure_local):
            return
        raise ChannelConfigurationError("provider URL must use HTTPS")
    if parsed.scheme != "https":
        raise ChannelConfigurationError("provider URL must use HTTPS")
    if local and not (allow_loopback or allow_insecure_local):
        raise ChannelConfigurationError("loopback provider URLs require explicit opt-in")


class HTTPChannel(BaseChannel):
    """Base for JSON/HTTP adapters with injectable, non-redirecting clients."""

    allowed_hosts: set[str] | None = None

    def __init__(
        self,
        *,
        client: Any = None,
        debug: bool = False,
        timeout: float = 15.0,
        allow_loopback: bool = False,
        allow_insecure_local: bool = False,
        vault: Any = None,
    ) -> None:
        self._client = client
        self.vault = vault
        self.debug = debug
        self.timeout = timeout
        self.allow_loopback = allow_loopback
        self.allow_insecure_local = allow_insecure_local

    async def request(self, method: str, url: str, **kwargs: Any) -> Any:
        validate_https_url(
            url,
            allowed_hosts=self.allowed_hosts,
            allow_loopback=self.allow_loopback,
            allow_insecure_local=self.allow_insecure_local,
        )
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("follow_redirects", False)
        try:
            if self._client is not None:
                target = getattr(self._client, method.lower(), None)
                if target is None:
                    target = self._client.request
                    response = await maybe_await(target(method, url, **kwargs))
                else:
                    response = await maybe_await(target(url, **kwargs))
            else:
                import httpx

                async with httpx.AsyncClient(
                    timeout=self.timeout,
                    trust_env=False,
                    follow_redirects=False,
                ) as client:
                    response = await client.request(method, url, **kwargs)
        except ChannelError:
            raise
        except Exception as exc:
            # Network exception strings often contain the complete URL, including
            # provider credentials.  Keep only a safe category at this boundary.
            raise ChannelError("provider request failed") from exc
        status = int(getattr(response, "status_code", getattr(response, "status", 200)))
        if status >= 300:
            headers = getattr(response, "headers", {}) or {}
            retry_after = headers.get("Retry-After") or headers.get("retry-after")
            parsed_retry = (
                float(retry_after) if retry_after and str(retry_after).isdigit() else None
            )
            error_type = ChannelRateLimitError if status == 429 else ChannelError
            if error_type is ChannelRateLimitError:
                raise error_type(
                    f"provider rate limit returned HTTP {status}",
                    retry_after=parsed_retry if parsed_retry is not None else 6.0,
                    status_code=status,
                )
            raise ChannelError(
                f"provider returned HTTP {status}",
                status_code=status,
                retry_after=parsed_retry,
            )
        return response

    @staticmethod
    async def response_json(response: Any) -> dict[str, Any]:
        try:
            payload = response.json()
            payload = await maybe_await(payload)
        except Exception as exc:
            # Empty 204 responses are valid for webhook-style providers.
            if int(getattr(response, "status_code", 200)) in {204, 205}:
                return {}
            raise ChannelError("provider returned invalid JSON") from exc
        if payload is None:
            return {}
        if not isinstance(payload, dict):
            raise ChannelError("provider returned a non-object JSON response")
        return payload


__all__ = [
    "BaseChannel",
    "ChannelConfigurationError",
    "ChannelError",
    "ChannelRateLimitError",
    "HTTPChannel",
    "debug_log",
    "maybe_await",
    "resolve_secret",
    "safe_error_message",
    "validate_https_url",
]
