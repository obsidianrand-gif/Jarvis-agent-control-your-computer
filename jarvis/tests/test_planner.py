from __future__ import annotations

import hashlib

import pytest

from jarvis.config import Settings
from jarvis.core.auth import PINAuthenticator
from jarvis.core.models import AuthMethod
from jarvis.core.planner import OllamaPlanner, PlannerUnavailable


class FakeOllama:
    def __init__(self, content: str) -> None:
        self.content = content
        self.kwargs = None

    async def chat(self, **kwargs):
        self.kwargs = kwargs
        return {"message": {"content": self.content}}


@pytest.mark.asyncio
async def test_ollama_planner_validates_structured_output() -> None:
    client = FakeOllama('{"steps":[{"tool_ref":"system.ping","arguments":{"message":"hello"}}]}')
    planner = OllamaPlanner(Settings(), client=client)
    plan = await planner.plan({"text": "ping"}, session_id="planner-test")
    assert plan.session_id == "planner-test"
    assert plan.steps[0].tool_ref == "system.ping"
    assert client.kwargs["format"]["type"] == "object"


@pytest.mark.asyncio
async def test_ollama_planner_rejects_invalid_output() -> None:
    planner = OllamaPlanner(Settings(), client=FakeOllama("not json"))
    with pytest.raises(PlannerUnavailable):
        await planner.plan({"text": "ping"}, session_id="planner-test")


@pytest.mark.asyncio
async def test_pin_authenticator_verifies_without_storing_plaintext() -> None:
    salt = "test-salt"
    iterations = 100_000
    digest = hashlib.pbkdf2_hmac("sha256", b"1234", salt.encode(), iterations, dklen=32).hex()
    authenticator = PINAuthenticator(pin_hash=digest, salt=salt, iterations=iterations)
    assert await authenticator.verify(AuthMethod.PIN, "1234") is True
    assert await authenticator.verify(AuthMethod.PIN, "wrong") is False
    assert await authenticator.verify(AuthMethod.BIOMETRIC, "1234") is False
