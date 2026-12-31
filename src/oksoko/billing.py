"""Fail-closed billing classification and account-scoped operator acknowledgements."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from oksoko.models import AgentProfile, parse_iso


ACK_TTL = timedelta(hours=24)
_CLAUDE_PAID_TOKENS = frozenset({
    "console", "api", "apikey", "bedrock", "vertex", "vertexai", "foundry", "azure", "payg",
})
_CLAUDE_PAID_PHRASES = ("api key", "pay as you go", "usage billing")
_CLAUDE_FIRST_PARTY_PROVIDERS = frozenset({
    "", "firstparty", "first_party", "first-party", "first party", "anthropic", "claude.ai",
})
_CLAUDE_SUBSCRIPTION_BILLING = frozenset({"", "subscription", "claude.ai"})
_CLAUDE_PAID_BOOL_FLAGS = (
    "useBedrock", "useVertex", "useFoundry",
    "use_bedrock", "use_vertex", "use_foundry",
)
_CODEX_PAID = ("logged in using an api key", "logged in using api key", "logged in using console")
_CODEX_PAID_TOKENS = frozenset({"api", "apikey", "console", "bedrock", "vertex", "vertexai", "foundry", "azure", "payg"})
_CODEX_CLOUD_TOKENS = frozenset({"bedrock", "vertex", "vertexai", "foundry", "azure", "payg"})
_CODEX_SUBSCRIPTION = "logged in using chatgpt"
_IDENTITY = re.compile(r"[A-Za-z0-9_@.:+-]{3,200}\Z")
_AMBIGUOUS_IDENTITIES = frozenset({"default", "unknown", "none", "null"})
_ACRONYM_BOUNDARY = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN_SPLIT = re.compile(r"[\s_./:(),-]+")
_FALSEY_STRINGS = frozenset({"", "0", "false", "no", "none", "off"})


@dataclass(frozen=True)
class BillingEvidence:
    mode: str = "unknown"
    summary: str = "Provider did not establish the billing mode"
    provenance: str = "unavailable"
    account: str | None = None
    account_evidence: str | None = None
    profile_only: bool = False
    transient: bool = False

    def for_executable(self, binary_path: str | None, version: str | None) -> BillingEvidence:
        if not self.account_evidence or not binary_path or not version:
            return self
        return replace(self, account_evidence=_digest((self.account_evidence, binary_path, version)))

    def for_context(self, context: str) -> BillingEvidence:
        if self.account_evidence is None:
            return self
        return replace(self, account_evidence=_digest((self.account_evidence, context)))

    def binding(self, profile: AgentProfile | None) -> str | None:
        if not (self.account or self.profile_only) or not self.account_evidence or profile is None:
            return None
        values = (profile.provider, profile.profile_id, profile.auth_profile, profile.model, profile.effective_quota_pool,
                  self.mode, self.provenance, self.account, self.account_evidence)
        return _digest(values)

    def verified_account_binding(self, profile: AgentProfile | None) -> str | None:
        if (self.profile_only or self.transient
                or not isinstance(self.account, str) or not self.account
                or not isinstance(self.account_evidence, str) or not self.account_evidence
                or profile is None):
            return None
        return self.binding(profile)


def _digest(values: tuple[Any, ...]) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _has_prefix(text: str, prefix: str) -> bool:
    return text == prefix or text.startswith((prefix + " ", prefix + ":", prefix + "."))


def _normalized_tokens(text: str) -> tuple[str, set[str]]:
    spaced = _ACRONYM_BOUNDARY.sub(r"\1 \2", text.strip())
    spaced = _CAMEL_BOUNDARY.sub(r"\1 \2", spaced)
    parts = [part for part in _TOKEN_SPLIT.split(spaced.lower()) if part]
    return " ".join(parts), set(parts)


def _is_truthy_flag(value: Any) -> bool:
    if value is None or value is False:
        return False
    if value is True:
        return True
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in _FALSEY_STRINGS
    return bool(value)


def _has_claude_paid_indicator(value: Any, *, depth: int = 0) -> bool:
    if depth > 4 or value is None or isinstance(value, bool):
        return False
    if isinstance(value, str):
        normalized, tokens = _normalized_tokens(value)
        return bool(tokens & _CLAUDE_PAID_TOKENS) or any(phrase in normalized for phrase in _CLAUDE_PAID_PHRASES)
    if isinstance(value, dict):
        for k, v in value.items():
            if _is_truthy_flag(v) and isinstance(k, str) and _has_claude_paid_indicator(k, depth=depth + 1):
                return True
            if _has_claude_paid_indicator(v, depth=depth + 1):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_has_claude_paid_indicator(v, depth=depth + 1) for v in value)
    return False


_CODEX_KV_BILLING_KEYS = frozenset({
    "auth", "auth method", "authentication", "authentication method",
    "billing", "billing mode", "billing method", "billing type", "billing provider",
    "provider", "api provider", "mode", "plan", "plan type", "account type", "login method",
})
_CODEX_KV_API_KEY_KEYS = frozenset({"api key", "apikey", "api key source"})
_CODEX_NEGATED_API_KEY_VALUES = frozenset({
    "", "0", "false", "no", "none", "off", "disabled", "unset", "not set", "not configured", "n a",
})
_CODEX_KV_SPLIT = re.compile(r"[:=]")


def codex_billing(status: str, authenticated: bool) -> BillingEvidence:
    raw_lines = [" ".join(line.split()) for line in status.splitlines()]
    low_lines = [line.lower() for line in raw_lines]
    provenance = "codex login status"
    for raw_line, line in zip(raw_lines, low_lines, strict=True):
        if any(_has_prefix(line, prefix) for prefix in _CODEX_PAID):
            return BillingEvidence("paid_api", "Codex reports an API or Console session", provenance)
        normalized, tokens = _normalized_tokens(raw_line)
        if tokens & _CODEX_CLOUD_TOKENS:
            return BillingEvidence("paid_api", "Codex reports an API or Console session", provenance)
        if "pay as you go" in normalized or "usage billing" in normalized:
            return BillingEvidence("paid_api", "Codex reports an API or Console session", provenance)
        kv_match = _CODEX_KV_SPLIT.search(raw_line)
        if kv_match is not None:
            kv_key_norm, _ = _normalized_tokens(raw_line[:kv_match.start()])
            kv_val_norm, kv_val_tokens = _normalized_tokens(raw_line[kv_match.end():])
            if kv_key_norm in _CODEX_KV_API_KEY_KEYS:
                if kv_val_norm not in _CODEX_NEGATED_API_KEY_VALUES:
                    return BillingEvidence("paid_api", "Codex reports an API or Console session", provenance)
                continue
            if kv_key_norm in _CODEX_KV_BILLING_KEYS:
                if (kv_val_tokens & _CODEX_PAID_TOKENS) or "api key" in kv_val_norm:
                    return BillingEvidence("paid_api", "Codex reports an API or Console session", provenance)
        if "api key" in normalized and not any(
            neg in normalized
            for neg in ("no api key", "without api key", "no an api key", "not using an api key", "not using api key")
        ):
            return BillingEvidence("paid_api", "Codex reports an API or Console session", provenance)
        if line.startswith("logged in using ") and (tokens & _CODEX_PAID_TOKENS):
            return BillingEvidence("paid_api", "Codex reports an API or Console session", provenance)
    if authenticated and any(_has_prefix(line, _CODEX_SUBSCRIPTION) for line in low_lines):
        return BillingEvidence("subscription", "Codex reports a ChatGPT session", provenance)
    return BillingEvidence(provenance=provenance)


def _claude_identities(status: dict[str, Any]) -> tuple[tuple[str, str], ...] | None:
    identities: list[tuple[str, str]] = []
    for key in ("accountId", "userId"):
        if key not in status or status[key] is None:
            continue
        value = status[key]
        if not isinstance(value, str) or not _IDENTITY.fullmatch(value) or value.casefold() in _AMBIGUOUS_IDENTITIES:
            return None
        identities.append((key, value))
    return tuple(identities) if identities else None


def claude_billing(status: dict[str, Any]) -> BillingEvidence:
    provenance = "claude auth status"
    if not isinstance(status, dict):
        return BillingEvidence(provenance=provenance)
    billing_fields = ("authMethod", "billingMethod", "billingType", "billingMode", "billing")
    provider_fields = ("apiProvider", "provider", "billingProvider")
    tier_fields = ("planTier", "subscriptionType")

    raw_billing = tuple(status.get(name) for name in billing_fields)
    raw_providers = tuple(status.get(name) for name in provider_fields)
    raw_tiers = tuple(status.get(name) for name in tier_fields)
    api_key_source = status.get("apiKeySource")

    # Known paid API, Console, or cloud provider indicators always override subscription markers and user acks.
    if (
        any(_is_truthy_flag(status.get(flag)) for flag in _CLAUDE_PAID_BOOL_FLAGS)
        or (isinstance(api_key_source, str) and api_key_source.strip().lower() not in ("", "none"))
        or (api_key_source not in (None, False) and not isinstance(api_key_source, str))
        or any(_has_claude_paid_indicator(val) for val in (*raw_billing, *raw_providers, *raw_tiers))
    ):
        return BillingEvidence("paid_api", "Claude reports a Console, cloud, or API-billed session", provenance)

    if status.get("loggedIn") is not True:
        return BillingEvidence(provenance=provenance)

    billing_valid_types = all(val is None or isinstance(val, str) for val in raw_billing)
    provider_valid_types = all(val is None or isinstance(val, str) for val in raw_providers)
    modes = tuple(val.strip().lower() if isinstance(val, str) else None for val in raw_billing)
    providers = tuple(val.strip().lower() if isinstance(val, str) else None for val in raw_providers)

    # Non-string / malformed billing or provider structures cannot establish subscription or bind an ack.
    if not billing_valid_types or not provider_valid_types:
        return BillingEvidence(provenance=provenance)

    is_subscription = (
        modes[0] == "claude.ai"
        and all((m or "") in _CLAUDE_SUBSCRIPTION_BILLING for m in modes[1:])
        and all((p or "") in _CLAUDE_FIRST_PARTY_PROVIDERS for p in providers)
    )

    identities = _claude_identities(status)
    account: str | None = None
    evidence: str | None = None
    if identities:
        # Bind to actual account identifiers and the non-secret structure of the provider evidence.
        tier = status.get("planTier") or status.get("subscriptionType")
        account = _digest(identities)
        evidence = _digest((
            *modes,
            *providers,
            tier if isinstance(tier, str) else None,
        ))

    if is_subscription:
        return BillingEvidence(
            "subscription",
            "Claude reports a Claude.ai session",
            provenance,
            account=account,
            account_evidence=evidence,
        )

    if not identities:
        return BillingEvidence(provenance=provenance)
    return BillingEvidence(provenance=provenance, account=account, account_evidence=evidence)


def valid_ack(evidence: BillingEvidence, profile: AgentProfile | None, ack: dict[str, str] | None,
              now: datetime | None = None) -> bool:
    binding = evidence.binding(profile)
    if evidence.transient or evidence.mode != "unknown" or not binding or not ack or ack.get("binding") != binding:
        return False
    try:
        issued = parse_iso(ack["confirmed_at"])
    except (KeyError, TypeError, ValueError):
        return False
    current = now or datetime.now(timezone.utc)
    return issued is not None and issued <= current < issued + ACK_TTL
