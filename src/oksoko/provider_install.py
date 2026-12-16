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
from oksoko.platform import find_executable_on_path, get_platform
from oksoko.security import redact_secrets
from oksoko.setup_wizard import SetupError

# Official publisher packages only. Each installs per user without administrator rights.
WINGET_PACKAGES = {
    "claude": ("Anthropic.ClaudeCode", "Anthropic PBC"),
    "codex": ("OpenAI.Codex", "OpenAI, Inc."),
    "agy": ("Google.AntigravityCLI", "Google"),
    "ollama": ("Ollama.Ollama", "Ollama"),
    "opencode": ("Anomaly.OpenCode", "Anomaly"),
}
HOMEBREW_CASKS = {
    "claude": ("claude-code", "Anthropic PBC"),
    "codex": ("codex", "OpenAI, Inc."),
    "ollama": ("ollama", "Ollama"),
}
HOMEBREW_FORMULAS = {"opencode": ("opencode", "Anomaly")}
NPM_PACKAGES = {
    "opencode": ("opencode-ai", "Anomaly"),
    "gemini": ("@google/gemini-cli", "Google"),
    "qwen": ("@qwen-code/qwen-code", "Alibaba / Qwen"),
}
UV_TOOLS = {"aider": ("aider-chat", "Aider")}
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


@dataclass
class _InstallCommand:
    method: str
    package: str
    publisher: str
    argv: list[str]

    def executable(self) -> str | None:
        if self.method == "homebrew":
            return _brew_path()
        name = "winget.exe" if self.method == "winget" else self.argv[0]
        return shutil.which(name)


def _install_command(provider: str, host: str) -> _InstallCommand | None:
    if provider not in INSTALL_PAGES:
        raise ProviderInstallError(400, "error.rejected")
    if host == "win32" and provider in WINGET_PACKAGES:
        package, publisher = WINGET_PACKAGES[provider]
        return _InstallCommand("winget", package, publisher, winget_argv(provider, "winget"))
    if host == "darwin":
        if provider in HOMEBREW_CASKS:
            package, publisher = HOMEBREW_CASKS[provider]
            return _InstallCommand("homebrew", package, publisher, ["brew", "install", "--cask", package])
        if provider in HOMEBREW_FORMULAS:
            package, publisher = HOMEBREW_FORMULAS[provider]
            return _InstallCommand("homebrew", package, publisher, ["brew", "install", package])
    if provider in NPM_PACKAGES:
        package, publisher = NPM_PACKAGES[provider]
        npm = "npm.cmd" if host == "win32" else "npm"
        return _InstallCommand("npm", package, publisher, [npm, "install", "-g", package])
    if provider in UV_TOOLS:
        package, publisher = UV_TOOLS[provider]
        uv = "uv.exe" if host == "win32" else "uv"
        return _InstallCommand("uv", package, publisher, [uv, "tool", "install", "--force", package])
    return None


def _verify_provider_cli(provider: str) -> bool:
    executable = find_executable_on_path(provider)
    if executable is None:
        return False
    try:
        result = subprocess.run([executable, "--version"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=8, check=False, shell=False, env=strip_free_tier_credentials())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _describe_plan(provider: str, host: str, command: _InstallCommand | None) -> dict[str, Any]:
    if command is None:
        return {"provider": provider, "method": "manual", "url": INSTALL_PAGES[provider]}
    format_argv = subprocess.list2cmdline if host == "win32" else shlex.join
    return {"provider": provider, "method": command.method, "package": command.package,
            "publisher": command.publisher, "command": format_argv(command.argv), "url": INSTALL_PAGES[provider]}


def install_plan(provider: str, *, platform: str | None = None, winget_available: bool | None = None,
                 brew_available: bool | None = None, npm_available: bool | None = None,
                 uv_available: bool | None = None) -> dict[str, Any]:
    """Describe how the panel can install a provider CLI on this host, before any approval."""
    host = platform or sys.platform
    command = _install_command(provider, host)
    if command is not None:
        available = {"winget": winget_available, "homebrew": brew_available,
                     "npm": npm_available, "uv": uv_available}[command.method]
        if available is None:
            available = command.executable() is not None
        if not available:
            command = None
    return _describe_plan(provider, host, command)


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
    provider: str = ""
    state: str = "running"
    exit_code: int | None = None
    output: str = ""


class ProviderInstaller:
    """Runs at most one confirmed package installation at a time and reports its state."""

    def __init__(self, *, runner: Runner | None = None, winget: str | None = None, brew: str | None = None,
                 platform: str | None = None, npm: str | None = None, uv: str | None = None) -> None:
        self._runner = runner or _run
        self._executables = {"winget": winget, "homebrew": brew, "npm": npm, "uv": uv}
        self._platform = platform or sys.platform
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}

    def _manager_path(self, command: _InstallCommand) -> str | None:
        return self._executables[command.method] or command.executable()

    def plan(self, provider: str) -> dict[str, Any]:
        command = _install_command(provider, self._platform)
        if command is not None and self._manager_path(command) is None:
            command = None
        return _describe_plan(provider, self._platform, command)

    def status(self, provider: str) -> dict[str, Any]:
        plan = self.plan(provider)
        with self._lock:
            job = self._jobs.get(provider)
            state = {"state": "idle"} if job is None else {
                "state": job.state, "exit_code": job.exit_code, "output": job.output}
        return {**plan, **state}

    def recheck(self, provider: str) -> dict[str, Any]:
        if provider not in INSTALL_PAGES:
            raise ProviderInstallError(404, "error.page_missing")
        with self._lock:
            job = self._jobs.get(provider)
            if job is not None and job.state == "running":
                raise ProviderInstallError(409, "error.install_busy")
        detected = _verify_provider_cli(provider)
        with self._lock:
            if detected and job is not None and self._jobs.get(provider) is job:
                job.state, job.output = "succeeded", ""
        return {"detected": detected}

    def start(self, provider: str, *, confirmed: bool) -> dict[str, Any]:
        command = _install_command(provider, self._platform)
        executable = self._manager_path(command) if command is not None else None
        if command is None or executable is None:
            raise ProviderInstallError(409, "error.install_manual")
        if confirmed is not True:
            raise ProviderInstallError(400, "error.install_confirm")
        argv = [executable, *command.argv[1:]]
        with self._lock:
            if any(job.state == "running" for job in self._jobs.values()):
                raise ProviderInstallError(409, "error.install_busy")
            job = self._jobs[provider] = _Job(provider=provider)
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
        except Exception as exc:
            code, output = None, f"Installation could not start: {type(exc).__name__}"
        verified = code == 0 and _verify_provider_cli(job.provider)
        with self._lock:
            job.exit_code = code
            job.output = redact_secrets(output.strip())[-_OUTPUT_LIMIT:]
            # The install is complete only when the panel process can launch the CLI.
            job.state = "succeeded" if verified else "failed"
            if code == 0 and job.state == "failed":
                job.output = "The installer finished, but the CLI could not be started from this panel."
