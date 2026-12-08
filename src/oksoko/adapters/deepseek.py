"""Explicit, budget-capped access to the official DeepSeek API."""

import re
import threading

from oksoko.adapters._verified_api import MAX_OUTPUT_TOKENS, VerifiedAPIAdapter, VerifiedAPIAccess
from oksoko.adapters.base import reported_usage_tokens
from oksoko.adapters.openai_compat import _completion_text

DeepSeekAccess = VerifiedAPIAccess


class DeepSeekAdapter(VerifiedAPIAdapter):
    name = provider_name = "deepseek"
    display_name = "DeepSeek"
    adapter_version = "0.6.0"
    billing_class = "paid_api"
    default_model = "deepseek-flash"
    host = "api.deepseek.com"
    dns_slot = threading.Lock()
    credential_env = "DEEPSEEK_API_KEY"
    model_pattern = re.compile(r"deepseek-[a-z0-9][a-z0-9-]{0,63}")

    def _completion_request(self, prompt, credential):
        return (
            f"https://{self.host}/chat/completions",
            {"Authorization": f"Bearer {credential}"},
            {"model": self.default_model, "messages": [{"role": "user", "content": prompt}],
             "stream": False, "max_tokens": MAX_OUTPUT_TOKENS, "thinking": {"type": "disabled"}},
        )

    @staticmethod
    def _response_model(document):
        return document.get("model")

    @staticmethod
    def _parse_completion(document, body):
        usage = document.get("usage")
        tokens = reported_usage_tokens({
            "input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
        }) if isinstance(usage, dict) else None
        return _completion_text(body), tokens
