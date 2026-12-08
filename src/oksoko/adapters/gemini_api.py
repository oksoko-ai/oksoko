"""Explicit Gemini Developer API access with verified billing admission."""

import re
import threading

from oksoko.adapters._verified_api import MAX_OUTPUT_TOKENS, VerifiedAPIAdapter, VerifiedAPIAccess
from oksoko.adapters.base import reported_usage_tokens

GeminiAPIAccess = VerifiedAPIAccess


class GeminiAPIAdapter(VerifiedAPIAdapter):
    name = provider_name = "gemini-api"
    display_name = "Gemini API"
    adapter_version = "0.6.0"
    billing_class = "free"
    default_model = "gemini-2.5-flash-lite"
    host = "generativelanguage.googleapis.com"
    dns_slot = threading.Lock()
    credential_env = "GEMINI_API_KEY"
    model_pattern = re.compile(r"gemini-[a-z0-9][a-z0-9.-]{0,95}")
    supports_free_tier = True

    def _completion_request(self, prompt, credential):
        return (
            f"https://{self.host}/v1beta/models/{self.default_model}:generateContent",
            {"x-goog-api-key": credential},
            {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
             "generationConfig": {"candidateCount": 1, "maxOutputTokens": MAX_OUTPUT_TOKENS}},
        )

    @staticmethod
    def _response_model(document):
        return document.get("modelVersion")

    @staticmethod
    def _parse_completion(document, body):
        candidates = document.get("candidates")
        if (document.get("error") is not None or not isinstance(candidates, list)
                or len(candidates) != 1 or not isinstance(candidates[0], dict)):
            raise ValueError
        candidate = candidates[0]
        content = candidate.get("content")
        if (candidate.get("finishReason") not in ("STOP", "MAX_TOKENS")
                or not isinstance(content, dict) or content.get("role") != "model"):
            raise ValueError
        parts = content.get("parts")
        if (not isinstance(parts, list) or not parts
                or any(not isinstance(part, dict) or part.keys() - {"text", "thought", "thoughtSignature"}
                       or not isinstance(part.get("text"), str) for part in parts)):
            raise ValueError
        output = "".join(part["text"] for part in parts if not part.get("thought"))
        if not output:
            raise ValueError
        output.encode("utf-8")
        usage = document.get("usageMetadata")
        tokens = reported_usage_tokens({
            "input_tokens": usage.get("promptTokenCount"),
            "output_tokens": usage.get("candidatesTokenCount"),
        }) if isinstance(usage, dict) else None
        total = usage.get("totalTokenCount") if isinstance(usage, dict) else None
        return output, total if type(total) is int and 0 <= total < 2**60 else tokens
