"""Approval-gated installation of official provider CLIs from the panel."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Any, Callable

from oksoko.free_tier import strip_free_tier_credentials
from oksoko.platform import get_platform
from oksoko.security import redact_secrets
from oksoko.setup_wizard import SetupError

# Official publisher packages only. Each installs per user without administrator rights.
WINGET_PACKAGES = {
    "claude": ("Anthropic.ClaudeCode", "Anthropic PBC"),
    "codex": ("OpenAI.Codex", "OpenAI, Inc."),
    "agy": ("Google.AntigravityCLI", "Google"),
    "ollama": ("Ollama.Ollama", "Ollama"),
}
HOMEBREW_CASKS = {
    "claude": ("claude-code", "Anthropic PBC"),
    "codex": ("codex", "OpenAI, Inc."),
    "ollama": ("ollama", "Ollama"),
}
_HOMEBREW_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")
INSTALL_PAGES = {
    "claude": "https://code.claude.com/docs/en/setup",
    "codex": "https://developers.openai.com/codex/cli/",
    "agy": "https://antigravity.google/download#antigravity-cli",
    "ollama": "https://ollama.com/download",
    "opencode": "https://opencode.ai/download",
    "gemini": "https://github.com/google-gemini/gemini-cli",
    "qwen": "https://github.com/QwenLM/qwen-code",
    "aider": "https://aider.chat/docs/install.html",
    "kimi": "https://www.kimi.com/coding",
    "grok": "https://x.ai/",
}
INSTALL_TIMEOUT_SECONDS = 15 * 60
_OUTPUT_LIMIT = 2000
_CAPTURE_LIMIT = 64 * 1024

Runner = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]


class ProviderInstallError(SetupError):
    """A refused install request, reported through the panel's setup error catalog."""


def winget_argv(provider: str, winget: str = "winget.exe") -> list[str]:
    package, _ = WINGET_PACKAGES[provider]
    return [winget, "install", "--id", package, "--exact", "--source", "winget", "--scope", "user",
            "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]


def _brew_path() -> str | None:
    return shutil.which("brew") or shutil.which("brew", path=os.pathsep.join(_HOMEBREW_BIN_DIRS))


def _brew_argv(provider: str, brew: str) -> list[str]:
    package, _ = HOMEBREW_CASKS[provider]
    return [brew, "install", "--cask", package]


def install_plan(provider: str, *, platform: str | None = None, winget_available: bool | None = None,
                 brew_available: bool | None = None) -> dict[str, Any]:
    """Describe how the panel can install a provider CLI on this host, before any approval."""
    if provider not in INSTALL_PAGES:
        raise ProviderInstallError(400, "error.rejected")
    host = platform or sys.platform
    if winget_available is None:
        winget_available = host == "win32" and shutil.which("winget.exe") is not None
    if host == "win32" and winget_available and provider in WINGET_PACKAGES:
        package, publisher = WINGET_PACKAGES[provider]
        return {"provider": provider, "method": "winget", "package": package, "publisher": publisher,
                "command": subprocess.list2cmdline(winget_argv(provider, "winget")), "url": INSTALL_PAGES[provider]}
    if host == "darwin" and provider in HOMEBREW_CASKS:
        if brew_available is None:
            brew_available = _brew_path() is not None
        if brew_available:
            package, publisher = HOMEBREW_CASKS[provider]
            return {"provider": provider, "method": "homebrew", "package": package, "publisher": publisher,
                    "command": shlex.join(_brew_argv(provider, "brew")), "url": INSTALL_PAGES[provider]}
    return {"provider": provider, "method": "manual", "url": INSTALL_PAGES[provider]}


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    capture = bytearray()
    truncated = False
    posix = os.name == "posix"
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            shell=False, start_new_session=posix, env=strip_free_tier_credentials(),
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    stream = proc.stdout
    assert stream is not None

    def drain() -> None:
        nonlocal truncated
        with stream:
            try:
                while chunk := stream.read(8192):
                    if len(capture) + len(chunk) <= _CAPTURE_LIMIT:
                        capture.extend(chunk)
                    else:
                        truncated = True
            except OSError:
                truncated = True

    reader = threading.Thread(target=drain, name="oksoko-install-output", daemon=True)
    try:
        reader.start()
        code = proc.wait(timeout=timeout)
    except BaseException:
        if posix:
            get_platform().terminate_process_group(proc.pid, grace_seconds=0.2)
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if reader.ident is None:
            stream.close()
        else:
            reader.join(timeout=1)
        raise
    reader.join(timeout=1)
    # Discard incomplete captures so redaction never sees a cut-off credential.
    output = ("Installation output exceeded the capture limit." if truncated or reader.is_alive()
              else capture.decode("utf-8", errors="replace"))
    return subprocess.CompletedProcess(argv, code, output, "")


@dataclass
class _Job:
    state: str = "running"
    exit_code: int | None = None
    output: str = ""


class ProviderInstaller:
    """Runs at most one confirmed package installation at a time and reports its state."""

    def __init__(self, *, runner: Runner | None = None, winget: str | None = None, brew: str | None = None,
                 platform: str | None = None) -> None:
        self._runner = runner or _run
        self._winget = winget
        self._brew = brew
        self._platform = platform or sys.platform
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}

    def _manager_path(self) -> str | None:
        if self._platform == "win32":
            return self._winget or shutil.which("winget.exe")
        if self._platform == "darwin":
            return self._brew or _brew_path()
        return None

    def _plan(self, provider: str, executable: str | None) -> dict[str, Any]:
        return install_plan(provider, platform=self._platform, winget_available=executable is not None,
                            brew_available=executable is not None)

    def plan(self, provider: str) -> dict[str, Any]:
        return self._plan(provider, self._manager_path())

    def status(self, provider: str) -> dict[str, Any]:
        plan = self.plan(provider)
        with self._lock:
            job = self._jobs.get(provider)
            state = {"state": "idle"} if job is None else {
                "state": job.state, "exit_code": job.exit_code, "output": job.output}
        return {**plan, **state}

    def start(self, provider: str, *, confirmed: bool) -> dict[str, Any]:
        executable = self._manager_path()
        method = self._plan(provider, executable)["method"]
        if method == "manual" or executable is None:
            raise ProviderInstallError(409, "error.install_manual")
        if confirmed is not True:
            raise ProviderInstallError(400, "error.install_confirm")
        argv = winget_argv(provider, executable) if method == "winget" else _brew_argv(provider, executable)
        with self._lock:
            if any(job.state == "running" for job in self._jobs.values()):
                raise ProviderInstallError(409, "error.install_busy")
            job = self._jobs[provider] = _Job()
            try:
                threading.Thread(target=self._install, args=(job, argv),
                                 name=f"oksoko-install-{provider}", daemon=True).start()
            except RuntimeError:
                job.state = "failed"
                job.output = "Installation could not start."
        return self.status(provider)

    def _install(self, job: _Job, argv: list[str]) -> None:
        try:
            result = self._runner(argv, INSTALL_TIMEOUT_SECONDS)
            code = result.returncode
            output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        except subprocess.TimeoutExpired:
            code, output = None, "Installation timed out."
        except (OSError, RuntimeError) as exc:
            code, output = None, f"Installation could not start: {type(exc).__name__}"
        with self._lock:
            job.exit_code = code
            job.output = redact_secrets(output.strip())[-_OUTPUT_LIMIT:]
            job.state = "succeeded" if code == 0 else "failed"
