"""Approval-gated installation of official provider CLIs from the panel."""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Any, Callable

from oksoko.security import redact_secrets
from oksoko.setup_wizard import SetupError

# Official publisher packages only. Each installs per user without administrator rights.
WINGET_PACKAGES = {
    "claude": ("Anthropic.ClaudeCode", "Anthropic PBC"),
    "codex": ("OpenAI.Codex", "OpenAI, Inc."),
    "agy": ("Google.AntigravityCLI", "Google"),
}
INSTALL_PAGES = {
    "claude": "https://code.claude.com/docs/en/setup",
    "codex": "https://developers.openai.com/codex/cli/",
    "agy": "https://antigravity.google/download#antigravity-cli",
}
INSTALL_TIMEOUT_SECONDS = 15 * 60
_OUTPUT_LIMIT = 2000

Runner = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]


class ProviderInstallError(SetupError):
    """A refused install request, reported through the panel's setup error catalog."""


def winget_argv(provider: str, winget: str = "winget.exe") -> list[str]:
    package, _ = WINGET_PACKAGES[provider]
    return [winget, "install", "--id", package, "--exact", "--source", "winget", "--scope", "user",
            "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]


def install_plan(provider: str, *, platform: str | None = None, winget_available: bool | None = None) -> dict[str, Any]:
    """Describe how the panel can install a provider CLI on this host, before any approval."""
    if provider not in INSTALL_PAGES:
        raise ProviderInstallError(400, "error.rejected")
    host = platform or sys.platform
    if winget_available is None:
        winget_available = host == "win32" and shutil.which("winget.exe") is not None
    if host == "win32" and winget_available:
        package, publisher = WINGET_PACKAGES[provider]
        return {"provider": provider, "method": "winget", "package": package, "publisher": publisher,
                "command": subprocess.list2cmdline(winget_argv(provider, "winget")), "url": INSTALL_PAGES[provider]}
    return {"provider": provider, "method": "manual", "url": INSTALL_PAGES[provider]}


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, shell=False, stdin=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@dataclass
class _Job:
    state: str = "running"
    exit_code: int | None = None
    output: str = ""


class ProviderInstaller:
    """Runs at most one confirmed WinGet installation at a time and reports its state."""

    def __init__(self, *, runner: Runner | None = None, winget: str | None = None,
                 platform: str | None = None) -> None:
        self._runner = runner or _run
        self._winget = winget
        self._platform = platform or sys.platform
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}

    def _winget_path(self) -> str | None:
        return self._winget or shutil.which("winget.exe")

    def plan(self, provider: str) -> dict[str, Any]:
        return install_plan(provider, platform=self._platform, winget_available=self._winget_path() is not None)

    def status(self, provider: str) -> dict[str, Any]:
        plan = self.plan(provider)
        with self._lock:
            job = self._jobs.get(provider)
            state = {"state": "idle"} if job is None else {
                "state": job.state, "exit_code": job.exit_code, "output": job.output}
        return {**plan, **state}

    def start(self, provider: str, *, confirmed: bool) -> dict[str, Any]:
        plan = self.plan(provider)
        if plan["method"] != "winget":
            raise ProviderInstallError(409, "error.install_manual")
        if confirmed is not True:
            raise ProviderInstallError(400, "error.install_confirm")
        winget = self._winget_path()
        if winget is None:
            raise ProviderInstallError(409, "error.install_manual")
        with self._lock:
            if any(job.state == "running" for job in self._jobs.values()):
                raise ProviderInstallError(409, "error.install_busy")
            job = self._jobs[provider] = _Job()
        threading.Thread(target=self._install, args=(job, winget_argv(provider, winget)),
                         name=f"oksoko-install-{provider}", daemon=True).start()
        return self.status(provider)

    def _install(self, job: _Job, argv: list[str]) -> None:
        try:
            result = self._runner(argv, INSTALL_TIMEOUT_SECONDS)
            code, output = result.returncode, (result.stdout or "") + (result.stderr or "")
        except subprocess.TimeoutExpired:
            code, output = None, "Installation timed out."
        except OSError as exc:
            code, output = None, f"Installation could not start: {type(exc).__name__}"
        with self._lock:
            job.exit_code = code
            job.output = redact_secrets(output.strip()[-_OUTPUT_LIMIT:])
            job.state = "succeeded" if code == 0 else "failed"
