from __future__ import annotations

import os

import pytest

from jarvis.core.openapi import OpenAPIBridge, OpenAPISpec


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.getenv("JARVIS_RUN_LIVE_TESTS") != "1",
    reason="set JARVIS_RUN_LIVE_TESTS=1 to call the public GitHub demo API",
)
async def test_openapi_bridge_against_public_github_demo_api() -> None:
    document = {
        "openapi": "3.0.0",
        "paths": {
            "/users/{username}": {
                "get": {
                    "operationId": "getPublicUser",
                    "parameters": [
                        {
                            "name": "username",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "string"},
                        }
                    ],
                }
            }
        },
    }
    spec = await OpenAPISpec.from_source(
        document,
        base_url="https://api.github.com",
        allowed_domains=("api.github.com",),
    )
    bridge = OpenAPIBridge(
        spec,
        allowed_domains=("api.github.com",),
        allowed_operations=("getPublicUser",),
    )
    result = await bridge.execute("getPublicUser", {"username": "octocat"})
    assert result["status"] == 200
    assert result["body"]["login"] == "octocat"
