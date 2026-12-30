"""Home Assistant MCP server using the official REST API over TLS."""

from __future__ import annotations

import os
import ssl
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from mcp.server.mcpserver import MCPServer

server = MCPServer(
    name="home_assistant",
    version="0.1.0",
    instructions="Home Assistant lights, switches, scenes, and climate over the official REST API.",
)

_ALLOWED_SERVICES = {
    "light/turn_on",
    "light/turn_off",
    "switch/turn_on",
    "switch/turn_off",
    "scene/turn_on",
    "climate/set_temperature",
    "climate/set_hvac_mode",
}
_HVAC_MODES = {"off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"}


def _config() -> tuple[str, str]:
    base_url = os.getenv("JARVIS_HOMEASSISTANT_URL", "").rstrip("/")
    token = os.getenv("JARVIS_HOMEASSISTANT_TOKEN", "")
    if not token:
        # MCPClientManager injects this header for vault-backed stdio auth.  Keep
        # the complete value when it is a custom API-key header, not just a bearer.
        auth_value = os.getenv(
            "JARVIS_HOMEASSISTANT_AUTH_VALUE", os.getenv("JARVIS_MCP_AUTH_VALUE", "")
        )
        if auth_value:
            token = auth_value.removeprefix("Bearer ")
    vault_key = os.getenv("JARVIS_HOMEASSISTANT_VAULT_KEY", "")
    if not token and vault_key:
        from jarvis.core.vault import default_vault, vault_value

        token = vault_value(
            default_vault(Path(os.getenv("JARVIS_VAULT_PATH", "~/.local/share/jarvis/vault.age"))),
            vault_key,
        )
    if not base_url or not token:
        raise RuntimeError(
            "Set JARVIS_HOMEASSISTANT_URL and JARVIS_HOMEASSISTANT_TOKEN, or configure "
            "JARVIS_HOMEASSISTANT_VAULT_KEY"
        )
    parsed = urlsplit(base_url)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("JARVIS_HOMEASSISTANT_URL must be a clean absolute URL")
    is_loopback = parsed.hostname.lower() in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and is_loopback and os.getenv("JARVIS_ALLOW_INSECURE_LOCAL") == "1"
    ):
        raise ValueError(
            "JARVIS_HOMEASSISTANT_URL must use HTTPS (loopback HTTP requires explicit opt-in)"
        )
    allowed = os.getenv("JARVIS_HOMEASSISTANT_ALLOWED_DOMAINS", "")
    if allowed:
        hostname = parsed.hostname.lower()
        domains = {item.strip().lower() for item in allowed.split(",") if item.strip()}
        allowed_host = (
            "*" in domains
            or hostname in domains
            or any(
                pattern.startswith("*.") and hostname.endswith(pattern[1:]) for pattern in domains
            )
        )
        if not allowed_host:
            raise PermissionError("Home Assistant host is not in allowed_domains")
    return base_url, token


def _entities(entity_ids: list[str], prefix: str) -> list[str]:
    if (
        not entity_ids
        or len(entity_ids) > 100
        or any(
            not isinstance(item, str) or not item.startswith(prefix) or len(item) > 200
            for item in entity_ids
        )
    ):
        raise ValueError(f"entity IDs must be a bounded list using the {prefix} domain")
    return list(dict.fromkeys(entity_ids))


def _entity_id(entity_id: str, prefix: str) -> str:
    _entities([entity_id], prefix)
    return entity_id


def _tls_context() -> ssl.SSLContext | bool:
    bundle = os.getenv("JARVIS_HTTP_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
    return ssl.create_default_context(cafile=bundle) if bundle else True


def _new_client(base_url: str, token: str) -> httpx.AsyncClient:
    header = os.getenv("JARVIS_HOMEASSISTANT_AUTH_HEADER", "")
    value = os.getenv("JARVIS_HOMEASSISTANT_AUTH_VALUE", "")
    if header and value:
        headers = {header: value}
    elif os.getenv("JARVIS_HOMEASSISTANT_TOKEN", ""):
        headers = {"Authorization": f"Bearer {token}"}
    else:
        header = os.getenv("JARVIS_MCP_AUTH_HEADER", "")
        value = os.getenv("JARVIS_MCP_AUTH_VALUE", "")
        headers = {header: value} if header and value else {"Authorization": f"Bearer {token}"}
    return httpx.AsyncClient(
        base_url=base_url,
        headers=headers,
        timeout=15,
        trust_env=False,
        follow_redirects=False,
        verify=_tls_context(),
    )


async def _service(service: str, payload: dict) -> dict[str, str | int | bool]:
    if service not in _ALLOWED_SERVICES:
        raise PermissionError(f"Home Assistant service is not allowed: {service}")
    base_url, token = _config()
    async with _new_client(base_url, token) as client:
        response = await client.post(f"/api/services/{service}", json=payload)
        response.raise_for_status()
    return {"ok": True, "status": response.status_code}


@server.tool()
async def light_turn_on(entity_ids: list[str], brightness: int | None = None) -> dict:
    """Turn on Home Assistant lights; brightness uses HA's 0–255 scale."""
    payload: dict = {"entity_id": _entities(entity_ids, "light.")}
    if brightness is not None:
        if not 0 <= brightness <= 255:
            raise ValueError("brightness must be between 0 and 255")
        payload["brightness"] = brightness
    return await _service("light/turn_on", payload)


@server.tool()
async def light_turn_off(entity_ids: list[str]) -> dict:
    """Turn off the specified Home Assistant lights."""
    return await _service("light/turn_off", {"entity_id": _entities(entity_ids, "light.")})


@server.tool()
async def switch_turn_on(entity_ids: list[str]) -> dict:
    """Turn on the specified Home Assistant switches."""
    return await _service("switch/turn_on", {"entity_id": _entities(entity_ids, "switch.")})


@server.tool()
async def switch_turn_off(entity_ids: list[str]) -> dict:
    """Turn off the specified Home Assistant switches."""
    return await _service("switch/turn_off", {"entity_id": _entities(entity_ids, "switch.")})


@server.tool()
async def scene_apply(scene: str) -> dict:
    """Apply a Home Assistant scene by its scene.* entity ID."""
    _entity_id(scene, "scene.")
    return await _service("scene/turn_on", {"scene": scene})


@server.tool()
async def climate_set_temperature(entity_id: str, temperature: float, unit: str = "C") -> dict:
    """Set a climate entity temperature with an explicit Celsius/Fahrenheit unit."""
    _entity_id(entity_id, "climate.")
    if not -100 <= temperature <= 100 or unit not in {"C", "F"}:
        raise ValueError("temperature must be between -100 and 100 and unit C or F")
    return await _service(
        "climate/set_temperature",
        {"entity_id": entity_id, "temperature": temperature, "unit": unit},
    )


@server.tool()
async def climate_set_hvac_mode(entity_id: str, hvac_mode: str) -> dict:
    """Set a climate entity HVAC mode from Home Assistant's standard modes."""
    _entity_id(entity_id, "climate.")
    if hvac_mode not in _HVAC_MODES:
        raise ValueError("unsupported HVAC mode")
    return await _service("climate/set_hvac_mode", {"entity_id": entity_id, "hvac_mode": hvac_mode})


@server.tool()
async def get_entity_state(entity_id: str) -> dict:
    """Read one Home Assistant entity state through the official REST API."""
    if (
        not entity_id
        or len(entity_id) > 200
        or not entity_id.replace(".", "").replace("_", "").isalnum()
    ):
        raise ValueError("invalid entity ID")
    base_url, token = _config()
    async with _new_client(base_url, token) as client:
        response = await client.get(f"/api/states/{quote(entity_id, safe='')}")
        response.raise_for_status()
        return response.json()


if __name__ == "__main__":
    server.run(transport="stdio")
