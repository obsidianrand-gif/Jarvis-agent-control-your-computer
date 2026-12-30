"""Core agent, policy, audit, and MCP transport APIs.

Imports are lazy so importing a submodule never creates a package-import cycle.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

_EXPORTS = {
    "AgentConfig": "jarvis.core.agent",
    "AgentLoop": "jarvis.core.agent",
    "EventBroker": "jarvis.core.events",
    "PolicyGate": "jarvis.core.policy",
    "Orchestrator": "jarvis.core.orchestrator",
    "MCPBus": "jarvis.core.mcp_bus",
    "MCPClientManager": "jarvis.core.mcp_client",
    "ServerSpec": "jarvis.core.mcp_client",
    "ToolSchema": "jarvis.core.mcp_client",
    "MCPRegistry": "jarvis.core.mcp_registry",
    "ServerConfig": "jarvis.core.mcp_registry",
    "AuthConfig": "jarvis.core.mcp_registry",
    "RateLimitConfig": "jarvis.core.mcp_registry",
    "OpenAPIBridge": "jarvis.core.openapi",
    "OpenAPISpec": "jarvis.core.openapi",
    "ModelRoute": "jarvis.core.model_router",
    "ModelRouter": "jarvis.core.model_router",
    "LocalMemory": "jarvis.core.memory",
    "LocalMemoryStore": "jarvis.core.memory",
    "MemoryStore": "jarvis.core.memory",
    "MemoryManager": "jarvis.core.memory",
    "LongTermMemory": "jarvis.core.memory",
    "SessionMemory": "jarvis.core.memory",
    "PostgresMemory": "jarvis.core.memory",
    "OllamaEmbeddings": "jarvis.core.memory",
    "SentenceTransformerEmbeddings": "jarvis.core.memory",
    "EmbeddingError": "jarvis.core.memory",
}

__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module(_EXPORTS[name]), name)
    globals()[name] = value
    return value
