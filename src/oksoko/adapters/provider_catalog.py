"""Offline inventory of documented provider access paths."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from oksoko.models import PermissionScope
from oksoko.platform import find_executable_on_path


class AccessTier(StrEnum):
    LOCAL = "local"
    FREE = "free"
    SUBSCRIPTION = "subscription"
    PAID_API = "paid_api"


@dataclass(frozen=True)
class ProviderAccessPath:
    """Documented access path. The tier applies only under the stated conditions."""

    tier: AccessTier
    credential_requirement: str
    condition: str
    official_docs: str


@dataclass(frozen=True)
class ProviderDescriptor:
    provider_id: str
    display_name: str
    access_paths: tuple[ProviderAccessPath, ...]
    executable: str | None = None
    managed_adapter: str | None = None
    permission_ceiling: PermissionScope = field(default=PermissionScope.READ_ONLY, init=False)
    requires_zero_overage: bool = field(default=True, init=False)
    allow_paid_api_fallback: bool = field(default=False, init=False)


@dataclass(frozen=True)
class ProviderDiscovery:
    """A PATH observation with no authority to attest access or admit execution."""

    descriptor: ProviderDescriptor
    binary_path: str | None = None
    verified_access_tier: AccessTier | None = field(default=None, init=False)
    zero_overage_verified: bool = field(default=False, init=False)
    execution_allowed: bool = field(default=False, init=False)
    automatic_routing: bool = field(default=False, init=False)


_KIMI_DOCS = "https://www.kimi.com/code/docs/en/kimi-code/faq.html"
_QWEN_DOCS = "https://qwenlm.github.io/qwen-code-docs/en/users/configuration/auth/"
_GEMINI_CLI_DOCS = "https://geminicli.com/docs/resources/quota-and-pricing/"
_OPENCODE_DOCS = "https://opencode.ai/docs/providers/"

_PROVIDERS = {
    "kimi-code": ProviderDescriptor("kimi-code", "Kimi Code", (
        ProviderAccessPath(AccessTier.SUBSCRIPTION, "Kimi Code account via the CLI's /login flow",
                           "Kimi Code membership quota with Extra Usage disabled", _KIMI_DOCS),
        ProviderAccessPath(AccessTier.PAID_API, "Moonshot AI Open Platform API key",
                           "Metered Open Platform API access", _KIMI_DOCS),
    ), executable="kimi", managed_adapter="kimi"),
    "deepseek": ProviderDescriptor("deepseek", "DeepSeek", (
        ProviderAccessPath(AccessTier.PAID_API, "DeepSeek Platform API key",
                           "Metered access to the official DeepSeek API",
                           "https://api-docs.deepseek.com/api/deepseek-api/"),
    ), executable="dsh", managed_adapter="deepseek"),
    "qwen-code": ProviderDescriptor("qwen-code", "Qwen Code", (
        ProviderAccessPath(AccessTier.LOCAL, "Custom provider setup; endpoint credentials if required",
                           "Local-only model and compatible endpoint", _QWEN_DOCS),
        ProviderAccessPath(AccessTier.SUBSCRIPTION, "Qwen account via OAuth or a supported plan API key",
                           "Active Qwen Plus/Pro or an included QwenCloud or Alibaba Coding Plan quota", _QWEN_DOCS),
        ProviderAccessPath(AccessTier.PAID_API, "API key from the selected provider",
                           "Pay-as-you-go API configuration", _QWEN_DOCS),
    ), executable="qwen", managed_adapter="qwen"),
    "gemini-cli": ProviderDescriptor("gemini-cli", "Gemini CLI", (
        ProviderAccessPath(AccessTier.FREE, "Eligible Google account or Gemini API key from Google AI Studio",
                           "Code Assist for individuals or a Gemini API project on the Free tier", _GEMINI_CLI_DOCS),
        ProviderAccessPath(AccessTier.SUBSCRIPTION, "Google sign-in with a qualifying license",
                           "Included Google AI or Gemini Code Assist subscription quota", _GEMINI_CLI_DOCS),
        ProviderAccessPath(AccessTier.PAID_API, "Paid Gemini API key or Vertex AI credentials",
                           "Metered Gemini API or Vertex AI access", _GEMINI_CLI_DOCS),
    ), executable="gemini", managed_adapter="gemini"),
    "aider": ProviderDescriptor("aider", "Aider", (
        ProviderAccessPath(AccessTier.LOCAL, "No Aider account for local inference; endpoint credentials if required",
                           "Local-only model and endpoint, such as local Ollama", "https://aider.chat/docs/llms/ollama.html"),
        ProviderAccessPath(AccessTier.FREE, "API key issued by the selected backend",
                           "Explicitly selected free model on a free access path", "https://aider.chat/docs/llms/"),
        ProviderAccessPath(AccessTier.PAID_API, "API key issued by the selected backend",
                           "Backend with usage-based billing", "https://aider.chat/docs/config/api-keys.html"),
    ), executable="aider", managed_adapter="aider"),
    "opencode": ProviderDescriptor("opencode", "OpenCode", (
        ProviderAccessPath(AccessTier.LOCAL, "No OpenCode account for local inference; endpoint credentials if required",
                           "Local-only model and endpoint, such as local Ollama", _OPENCODE_DOCS),
        ProviderAccessPath(AccessTier.FREE, "OpenCode CLI with no blocked API-key environment variables",
                           "Stock adapter pins an opencode/*-free model listed by opencode models", _OPENCODE_DOCS),
        ProviderAccessPath(AccessTier.SUBSCRIPTION, "OpenCode Go account or an officially supported provider sign-in",
                           "Included subscription quota", _OPENCODE_DOCS),
        ProviderAccessPath(AccessTier.PAID_API, "API key issued by OpenCode Console or the selected backend",
                           "Backend with usage-based billing", _OPENCODE_DOCS),
    ), executable="opencode", managed_adapter="opencode"),
    "openrouter": ProviderDescriptor("openrouter", "OpenRouter", (
        ProviderAccessPath(AccessTier.FREE, "OpenRouter account and API key",
                           "Free model variant within its quota, with paid models and fallback excluded",
                           "https://openrouter.ai/collections/free-models/"),
        ProviderAccessPath(AccessTier.PAID_API, "OpenRouter account and API key",
                           "Explicit paid opt-in with a capped OpenRouter key", "https://openrouter.ai/pricing"),
    ), managed_adapter="openrouter"),
    "gemini-api-free-tier": ProviderDescriptor("gemini-api-free-tier", "Gemini API free tier", (
        ProviderAccessPath(AccessTier.FREE, "Gemini API key from Google AI Studio",
                           "A project on the Free tier with billing disabled, using a free-tier model and features",
                           "https://ai.google.dev/gemini-api/docs/billing"),
    ), managed_adapter="gemini-api"),
}


def discover_provider(provider_id: str) -> ProviderDiscovery:
    """Look up one catalog entry by ID. Inspect only executable metadata on PATH."""
    descriptor = _PROVIDERS[provider_id]
    binary_path = None
    if descriptor.executable is not None:
        try:
            binary_path = find_executable_on_path(descriptor.executable)
        except OSError:
            # Filesystem failures cannot establish executable presence.
            pass
    return ProviderDiscovery(descriptor, binary_path)


def discover_providers() -> tuple[ProviderDiscovery, ...]:
    """Report all catalog entries, including CLI misses and API-only entries."""
    return tuple(discover_provider(provider_id) for provider_id in _PROVIDERS)
