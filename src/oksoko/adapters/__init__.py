"""Oksoko Universal Agent Adapter SDK and built-in adapters."""

from oksoko.adapters._account_cli import AccountCLIAccess
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.aider import AiderAdapter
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
from oksoko.adapters.deepseek import DeepSeekAccess, DeepSeekAdapter
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.gemini_api import GeminiAPIAccess, GeminiAPIAdapter
from oksoko.adapters.gemini_cli import GeminiCLIAdapter
from oksoko.adapters.grok import GrokAccess, GrokAdapter
from oksoko.adapters.kimi import KimiCodeAdapter
from oksoko.adapters.opencode import OpenCodeAccess, OpenCodeAdapter
from oksoko.adapters.openai_compat import OpenAICompatLocalAdapter
from oksoko.adapters.openrouter import OpenRouterAccess, OpenRouterAdapter
from oksoko.adapters.qwen import QwenCodeAdapter
from oksoko.adapters.registry import AdapterContractError, AdapterRegistry, default_registry

__all__ = [
    "ADAPTER_CONTRACT_MAJOR",
    "ADAPTER_CONTRACT_VERSION",
    "AccountCLIAccess",
    "AdapterCapabilities",
    "AdapterContractError",
    "AdapterDiscovery",
    "AdapterManifest",
    "AdapterRegistry",
    "AgentAdapter",
    "AgyAdapter",
    "AiderAdapter",
    "BaseAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "DeepSeekAccess",
    "DeepSeekAdapter",
    "FakeAdapter",
    "FakeScriptStep",
    "GeminiAPIAccess",
    "GeminiAPIAdapter",
    "GeminiCLIAdapter",
    "GrokAccess",
    "GrokAdapter",
    "KimiCodeAdapter",
    "ModelOption",
    "OpenAICompatLocalAdapter",
    "OpenCodeAccess",
    "OpenCodeAdapter",
    "OpenRouterAccess",
    "OpenRouterAdapter",
    "QwenCodeAdapter",
    "RunRequest",
    "RunResult",
    "default_registry",
]
