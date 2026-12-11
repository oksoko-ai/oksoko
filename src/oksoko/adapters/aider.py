"""Explicit Aider dispatch with verified backend access and bounded plain-text output."""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

from oksoko.adapters._account_cli import (
    AccountCLIAccess, AccountCLIAdapter, AccountCLIJsonObserver, _bounded_text, _has_paid_credentials,
)
from oksoko.adapters.base import (
    AdapterCapabilities, AdapterDiscovery, RunRequest, RunResult, TerminalDiagnostic, run_probe_cmd,
)
from oksoko.adapters.local_openai import discover_ollama_models, ollama_origin
from oksoko.billing import BillingEvidence
from oksoko.models import CapabilitySupport, PermissionScope
from oksoko.platform import PlatformUnsupportedError
from oksoko.runner import DEFAULT_MAX_OUTPUT_BYTES, JsonTerminalOutput, ProcessResult, ProcessRunner

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_VERSION = re.compile(r"(?:aider )?v?([0-9][A-Za-z0-9.+-]{0,63})", re.IGNORECASE)
_CONFIG_FILES = (".env", ".aider.conf.yml", ".aider.model.settings.yml", ".aider.model.metadata.json")


def _git_root(cwd: Path) -> Path | None:
    return next((parent for parent in (cwd, *cwd.parents) if os.path.lexists(parent / ".git")), None)


class _AiderOutput(AccountCLIJsonObserver):
    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__("aider")
        self._secrets = secrets

    def _parse_output(self, raw: bytes) -> tuple[bool, str | None]:
        self._output = JsonTerminalOutput(raw.decode("utf-8", errors="replace"), None, {})
        return True, None

    def output_summary(self, max_bytes: int) -> JsonTerminalOutput | None:
        if self._output is None:
            return None
        return replace(self._output, text=_bounded_text(
            self._output.text, min(max_bytes, DEFAULT_MAX_OUTPUT_BYTES), secrets=self._secrets,
        ))


class AiderAdapter(AccountCLIAdapter):
    name = binary_name = provider_name = "aider"
    display_name = "Aider"
    write_approval_mode = "write"

    def __init__(
        self, *, model: str = "default",
        access_probe: Callable[[str, Path, Mapping[str, str]], AccountCLIAccess | None] | None = None,
        credential_env_keys: tuple[str, ...] = (), allow_paid_api: bool = False,
    ) -> None:
        super().__init__(access_probe=access_probe)
        if not isinstance(model, str) or not _MODEL.fullmatch(model):
            raise ValueError("Invalid Aider model identifier")
        if type(allow_paid_api) is not bool or any(
            not isinstance(key, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", key)
            or not _has_paid_credentials({key: ""}) for key in credential_env_keys
        ):
            raise ValueError("Invalid Aider credential policy")
        self.default_model = model
        self._credential_env_keys = frozenset(credential_env_keys)
        self._allow_paid_api = allow_paid_api

    def _default_access_probe(self, binary: str, cwd: Path, env: Mapping[str, str]) -> AccountCLIAccess:
        version = self._probe_version(binary)
        unknown = AccountCLIAccess(version=version)
        base = env.get("OLLAMA_API_BASE", "")
        if version is None or _has_paid_credentials(env) or _has_paid_credentials(os.environ) or not base:
            return unknown
        origin = ollama_origin(base)
        if not origin.startswith("http://127.0.0.1:"):
            return unknown
        models = {item.name for item in discover_ollama_models(origin)}
        compatible = base.rstrip("/").endswith("/v1")
        if self.default_model == "default":
            if len(models) != 1:
                return unknown
            model = ("openai/" if compatible else "ollama_chat/") + next(iter(models))
        else:
            model = self.default_model
        provider, _, name = model.partition("/")
        providers = {"openai"} if compatible else {"ollama", "ollama_chat"}
        if provider not in providers or name not in models:
            return unknown
        return AccountCLIAccess(True, "local", False, version=version, model=model)

    def capabilities(self) -> AdapterCapabilities:
        return replace(super().capabilities(), structured_json=CapabilitySupport.UNSUPPORTED)

    def _credentials_blocked(self, env: Mapping[str, str]) -> bool:
        return _has_paid_credentials({key: "" for key in env.keys() - self._credential_env_keys})

    def _launch_env(self, overrides: dict[str, str]) -> dict[str, str]:
        env = super()._launch_env(overrides)
        for key in self._credential_env_keys | {"OLLAMA_API_BASE"}:
            if key in os.environ:
                env[key] = os.environ[key]
        if self._access_probe == self._default_access_probe and "OLLAMA_API_BASE" in env:
            base = env["OLLAMA_API_BASE"]
            try:
                origin = ollama_origin(base)
            except ValueError:
                env.pop("OLLAMA_API_BASE")
            else:
                env["OLLAMA_API_BASE"] = origin + ("/v1" if base.rstrip("/").endswith("/v1") else "")
                env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
        # Avoid Aider's automatic identity writes to the shared repository config.
        env.update(GIT_CONFIG_COUNT="2", GIT_CONFIG_KEY_0="user.name", GIT_CONFIG_VALUE_0="Oksoko",
                   GIT_CONFIG_KEY_1="user.email", GIT_CONFIG_VALUE_1="oksoko@localhost")
        return env

    def _discover(self, cwd: Path, env: dict[str, str]) -> AdapterDiscovery:
        if not (self._credentials_blocked(os.environ) or self._credentials_blocked(env)):
            # Aider loads these files even when explicit --env-file or model settings
            # options are given. Refuse implicit billing and executable configuration.
            cwd = cwd.resolve()
            git_root = _git_root(cwd) or cwd
            home = Path.home()
            paths = [root / filename for root in {home, cwd, git_root} for filename in _CONFIG_FILES]
            paths.append(home / ".aider" / "oauth-keys.env")
            for path in paths:
                try:
                    path.lstat()
                except FileNotFoundError:
                    continue
                except OSError:
                    pass
                binary = self._find_binary()
                return AdapterDiscovery(self.name, bool(binary), binary, None, None, None, self.capabilities(),
                                        healthy=False, notes="Aider implicit credential or config file is blocked")
        discovery = super()._discover(cwd, env)
        if (discovery.healthy and self.default_model == "default"
                and (discovery.profile is None or self._access_probe != self._default_access_probe)):
            return replace(discovery, healthy=False, billing=BillingEvidence(),
                           notes="Aider requires an explicitly configured and verified backend model")
        return discovery

    @staticmethod
    def _probe_version(binary: str) -> str | None:
        try:
            with tempfile.TemporaryDirectory(prefix="oksoko-aider-probe-") as neutral:
                code, output, _ = run_probe_cmd(
                    [binary, "--config", os.devnull, "--version"], timeout=5,
                    cwd=Path(neutral), max_output_bytes=4096,
                )
        except OSError:
            return None
        version = _VERSION.fullmatch(output)
        return version[1] if code == 0 and version else None

    def _billing(self, status: AccountCLIAccess) -> BillingEvidence:
        if status.billing_mode == "local" and status.overage_enabled is False:
            status = replace(status, billing_mode="free")
        evidence = super()._billing(status)
        if self._paid_authorized(status):
            return BillingEvidence("paid_api", "Aider paid backend explicitly authorized", "Aider backend probe")
        if evidence.mode == "subscription":
            return BillingEvidence(summary="Aider requires verified local or free access")
        return evidence

    def _paid_authorized(self, status: AccountCLIAccess) -> bool:
        return (status.authenticated is True and status.billing_mode == "paid_api"
                and self._allow_paid_api and bool(self._credential_env_keys))

    def _accepts_billing(self, status: AccountCLIAccess, billing: BillingEvidence) -> bool:
        return billing.mode == "free" or self._paid_authorized(status)

    def validate_model_selection(self, model: str | None, effort: str | None) -> None:
        if effort is not None or model not in (None, "default", self.default_model):
            raise ValueError("Aider requires the configured backend model")

    def _approval_mode(self, request: RunRequest) -> str:
        self.validate_model_selection(request.model, request.effort)
        mode = super()._approval_mode(replace(request, model=None))
        if mode == self.write_approval_mode:
            root = _git_root(request.working_dir.resolve())
            if root != request.isolated_worktree.resolve() or not (root / ".git").is_file():
                raise ValueError("Aider writes require an isolated Git worktree")
        return mode

    def build_command(self, request: RunRequest) -> list[str]:
        write = self._approval_mode(request) == self.write_approval_mode
        model = self.default_model
        # Pin auxiliary models as well. Aider can otherwise choose a different
        # weak model for summaries or an editor model for architect mode.
        return [
            request.binary_path or self._find_binary() or self.binary_name,
            "--config", os.devnull, "--no-auto-commits", "--no-dirty-commits",
            "--no-gitignore", "--no-auto-lint", "--no-auto-test", "--no-suggest-shell-commands",
            "--no-detect-urls", "--no-check-update", "--no-show-release-notes", "--no-analytics",
            "--no-stream", "--no-pretty",
            "--input-history-file", os.devnull, "--chat-history-file", os.devnull, "--subtree-only",
            *(["--no-git"] if _git_root(request.working_dir.resolve()) is None else []),
            *([] if model == "default" else ["--model", model, "--weak-model", model, "--editor-model", model]),
            *(["--yes-always"] if write else ["--dry-run", "--chat-mode", "ask", "--map-tokens", "0"]),
            f"--message={request.prompt}",
        ]

    def _launch_command(self, request: RunRequest, discovery: AdapterDiscovery, env: Mapping[str, str]) -> list[str]:
        argv = self.build_command(request)
        if discovery.profile and self._access_probe == self._default_access_probe:
            model = discovery.profile.model
            if self.default_model == "default":
                argv[1:1] = ["--model", model, "--weak-model", model, "--editor-model", model]
            if model.startswith("openai/"):
                argv[1:1] = ["--openai-api-base", env["OLLAMA_API_BASE"],
                             "--openai-api-key", "local-placeholder"]
        if request.permission_scope != PermissionScope.WORKSPACE_WRITE:
            return argv
        try:
            sandbox = ProcessRunner.verify_readonly_sandbox()
            root = request.isolated_worktree.resolve(strict=True)
            cwd = request.working_dir.resolve(strict=True)
        except (PlatformUnsupportedError, OSError, RuntimeError):
            raise ValueError("Aider workspace writes require an available OS sandbox and isolated worktree") from None
        if not cwd.is_relative_to(root) or (request.project_root is not None and root == request.project_root.resolve()):
            raise ValueError("Aider writes require an isolated worktree")
        # Aider can accept edits to paths outside its Git root. Limit host
        # writes to the worktree even when --yes-always approves a model edit.
        return [
            sandbox, "--die-with-parent", "--unshare-user", "--unshare-pid", "--cap-drop", "ALL",
            "--ro-bind", "/", "/", "--bind", str(root), str(root), "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/dev/shm", "--setenv", "TMPDIR", "/dev/shm", "--chdir", str(cwd), "--", *argv,
        ]

    def stdout_observer(self) -> _AiderOutput:
        return self._launch_observer(os.environ)

    def _launch_observer(self, env: Mapping[str, str]) -> _AiderOutput:
        return _AiderOutput(self._redaction_secrets(env))

    def _redaction_secrets(self, env: Mapping[str, str]) -> tuple[str, ...]:
        return (*[env.get(key, "") for key in sorted(self._credential_env_keys)],
                os.environ.get("OPENROUTER_API_KEY", ""))

    def parse_output(self, proc: ProcessResult, *, stderr_diagnostic: TerminalDiagnostic | None = None) -> RunResult:
        result = super().parse_output(proc, stderr_diagnostic=stderr_diagnostic)
        if not result.ok:
            # Native diagnostic text can contain credentials and request payloads.
            return replace(result, error_message=f"Aider failed ({result.error_kind.value})")
        return result
