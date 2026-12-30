"""Shared outbound HTTP TLS configuration."""

from __future__ import annotations

import os
import ssl


def tls_verify() -> ssl.SSLContext | bool:
    """Return an operator-configured CA bundle, or HTTPX's secure default.

    Some sandboxes/proxies use a private CA installed in the system bundle rather
    than HTTPX's certifi bundle.  Setting this option is an explicit trust decision;
    certificate verification is never disabled.
    """
    bundle = os.getenv("JARVIS_HTTP_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
    return ssl.create_default_context(cafile=bundle) if bundle else True


__all__ = ["tls_verify"]
