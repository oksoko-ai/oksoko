"""Explicitly dispatched Gemini CLI adapter using verified native account access."""

import os
from dataclasses import replace
from pathlib import Path

from oksoko.adapters._account_cli import AccountCLIAdapter, AccountCLIJsonObserver
from oksoko.models import AgentProfile
from oksoko.platform import get_platform


class _GeminiJsonObserver(AccountCLIJsonObserver):
    def _parse_output(self, raw: bytes) -> tuple[bool, str | None]:
        try:
            result = self._decode_object(raw)
        except (ValueError, RecursionError):
            return False, None
        if result.get("error") is not None:
            return self.failure(result["error"])
        response = result.get("response")
        if not isinstance(response, str):
            return False, None
        return self.complete(response, result)


class GeminiCLIAdapter(AccountCLIAdapter):
    oauth_type = "oauth-personal"
    name = "gemini"
    binary_name = "gemini"
    provider_name = "google"
    display_name = "Gemini CLI"
    write_approval_mode = "auto_edit"

    def _oauth_settings_safe(self, settings: dict) -> bool:
        if settings.get("billing", {}).get("overageStrategy") != "never":
            return False
        system_dir = {
            "windows": Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "gemini-cli",
            "macos": Path("/Library/Application Support/GeminiCli"),
        }.get(get_platform().os_family, Path("/etc/gemini-cli"))
        for filename in ("settings.json", "system-defaults.json"):
            try:
                (system_dir / filename).lstat()
            except FileNotFoundError:
                continue
            return False
        return True

    def _launch_command(self, request, discovery, env):
        argv = self.build_command(request)
        # Untrusted folders otherwise silently downgrade "--approval-mode plan" to "default".
        argv.insert(1, "--skip-trust")
        return argv

    def default_profile(self) -> AgentProfile:
        return replace(super().default_profile(), quota_pool="gemini:default")

    def stdout_observer(self) -> _GeminiJsonObserver:
        return _GeminiJsonObserver(self.name)
