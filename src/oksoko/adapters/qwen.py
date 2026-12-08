"""Explicitly dispatched Qwen Code adapter using verified native account access."""

import json

from oksoko.adapters._account_cli import AccountCLIAdapter, AccountCLIJsonObserver


class _QwenJsonObserver(AccountCLIJsonObserver):
    def _parse_output(self, raw: bytes) -> tuple[bool, str | None]:
        try:
            events = json.loads(raw.decode("utf-8"), parse_constant=self._reject_constant,
                                object_pairs_hook=self._unique_object)
        except (ValueError, RecursionError):
            return False, None
        if not isinstance(events, list) or not events or not all(isinstance(event, dict) for event in events):
            return False, None
        if any(event.get("type") == "result" for event in events[:-1]):
            return False, None
        result = events[-1]
        if result.get("type") != "result":
            return False, None
        subtype = result.get("subtype")
        text = result.get("result")
        if subtype != "success" or result.get("is_error") is not False or result.get("error") is not None:
            return self.failure(result.get("error"), result.get("errors"), text)
        if not isinstance(text, str):
            return False, None
        return self.complete(text, result)


class QwenCodeAdapter(AccountCLIAdapter):
    oauth_type = "qwen-oauth"
    name = "qwen"
    binary_name = "qwen"
    provider_name = "qwen"
    display_name = "Qwen Code"
    write_approval_mode = "auto-edit"

    def _launch_command(self, request, discovery, env) -> list[str]:
        argv = self.build_command(request)
        if self._access_probe == self._default_access_probe:
            argv[1:1] = ["--auth-type", self.oauth_type]
        return argv

    def stdout_observer(self) -> _QwenJsonObserver:
        return _QwenJsonObserver(self.name)
