"""Oksoko Universal Agent Adapter SDK and built-in adapters."""

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.base import (
    ADAPTER_CONTRACT_MAJOR,
    ADAPTER_CONTRACT_VERSION,
    AdapterCapabilities,
    AdapterDiscovery,
    AdapterManifest,
    AgentAdapter,
    BaseAdapter,
    ModelOption,
    RunRequest,
    RunResult,
)
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.grok import GrokAccess, GrokAdapter
from oksoko.adapters.opencode import OpenCodeAccess, OpenCodeAdapter
from oksoko.adapters.openai_compat import OpenAICompatLocalAdapter
from oksoko.adapters.registry import AdapterContractError, AdapterRegistry, default_registry

__all__ = [
    "ADAPTER_CONTRACT_MAJOR",
    "ADAPTER_CONTRACT_VERSION",
    "AdapterCapabilities",
    "AdapterContractError",
    "AdapterDiscovery",
    "AdapterManifest",
    "AdapterRegistry",
    "AgentAdapter",
    "AgyAdapter",
    "BaseAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "FakeAdapter",
    "FakeScriptStep",
    "GrokAccess",
    "GrokAdapter",
    "ModelOption",
    "OpenAICompatLocalAdapter",
    "OpenCodeAccess",
    "OpenCodeAdapter",
    "RunRequest",
    "RunResult",
    "default_registry",
]
