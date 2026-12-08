"""Local free-tier catalog validation and child credential filtering."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from threading import Lock
from urllib.parse import urlsplit

from oksoko.security import redact_secrets

_CREDENTIAL_NAMES: set[str] = set()
_CREDENTIAL_LOCK = Lock()


_RESERVED_ENV_NAMES = frozenset({
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
    "PYTHONPATH", "PYTHONHOME", "TMP", "TEMP", "TMPDIR", "SHELL", "USER",
    "USERNAME", "APPDATA", "LOCALAPPDATA", "LANG", "LC_ALL", "PWD",
    "OKSOKO_HOME", "OKSOKO_MANAGED_ROLE", "OKSOKO_WEB_PROJECT_ROOT",
    "OKSOKO_TASK_ID", "OKSOKO_ATTEMPT_ID",
})
_RESERVED_ENV_PREFIXES = ("XDG_", "LD_", "DYLD_")


def validate_credential_env(name: str) -> None:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name):
        raise ValueError("Expected a free-tier credential environment variable name")
    upper = name.upper()
    if upper in _RESERVED_ENV_NAMES or upper.startswith(_RESERVED_ENV_PREFIXES):
        raise ValueError("Reserved system environment variable cannot be used as a credential name")


def protect_credential_env(name: str) -> None:
    validate_credential_env(name)
    with _CREDENTIAL_LOCK:
        _CREDENTIAL_NAMES.add(name)


def strip_free_tier_credentials(env: Mapping[str, str] = os.environ) -> dict[str, str]:
    with _CREDENTIAL_LOCK:
        return {name: value for name, value in env.items() if name not in _CREDENTIAL_NAMES}


def free_tier_endpoint(base_url: str) -> tuple[str, int, str]:
    if not isinstance(base_url, str) or not re.fullmatch(r"[!-~]{1,2048}", base_url):
        raise ValueError("Invalid free-tier endpoint URL")
    try:
        url = urlsplit(base_url)
        port = url.port
    except ValueError:
        raise ValueError("Invalid free-tier endpoint URL") from None
    if (
        url.scheme != "https" or not url.hostname or port == 0
        or not re.fullmatch(r"(?:\[[0-9a-fA-F:.]+\]|[a-zA-Z0-9.-]+)(?::[0-9]+)?", url.netloc)
        or any(char in base_url for char in "?#")
        or not re.fullmatch(r"[a-zA-Z0-9._~/-]*", url.path)
        or "//" in url.path or {".", ".."} & set(url.path.split("/"))
        or redact_secrets(base_url) != base_url
    ):
        raise ValueError("Free-tier endpoints require HTTPS without credentials, query, or fragment")
    return url.hostname, port or 443, url.path.rstrip("/") + "/chat/completions"
