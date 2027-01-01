"""Zero-overage OpenCode CLI adapter (`opencode`)."""

from __future__ import annotations

from contextlib import ExitStack
import hashlib
import io
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from oksoko.client_evidence import action_labels
from oksoko.adapters import opencode_macos
from oksoko.adapters.base import (
    MANAGED_WORKER_ENV_KEYS,
    AdapterCapabilities,
    AdapterDiscovery,
    AdapterManifest,
    BaseAdapter,
    BoundedJsonObserver,
    RunRequest,
    RunResult,
    TerminalDiagnostic,
    parse_json_terminal,
    prelaunch_denial_metadata,
    reported_usage_tokens,
    run_bounded_json,
    run_probe_cmd,
)
from oksoko.adapters.context import NativeContext, ProviderContextError, _stamp
from oksoko.billing import BillingEvidence
from oksoko.models import Availability, CapabilitySupport, ErrorKind, PermissionScope, QuotaModelType, QuotaSnapshot
from oksoko.opencode_models import is_free_model, rank_free_models
from oksoko.platform import configured_xdg_path, get_platform
from oksoko.proof import MAX_CHECK_COMMANDS, recorded_command
from oksoko.runner import JsonTerminalOutput, ProcessResult, ProcessRunner, build_sanitized_env
from oksoko.security import redact_secrets, validate_option_operand


_API_KEY_ENV = re.compile(
    r"^(?:OPENCODE|OPENAI|ANTHROPIC|GEMINI|GOOGLE|OPENROUTER|DEEPSEEK|XAI|GROK|MOONSHOT|KIMI|QWEN)(?:_.*)?_API_?KEY(?:_.*)?$",
    re.IGNORECASE,
)
_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_MODEL_UNAVAILABLE = re.compile(
    r"ProviderModelNotFoundError|ModelNotFoundError|ProviderAuthError|\bmodel\b[^\n]{0,160}"
    r"(?:not found|unavailable|no longer free|requires payment|is a paid model)|\bpayment[ _]required\b",
    re.IGNORECASE,
)
_MODEL_FAILURES = {ErrorKind.QUOTA_EXHAUSTED, ErrorKind.AUTH_REQUIRED, ErrorKind.PAID_API}
_SESSION_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MODELS_PROBE_TIMEOUT_SECONDS = 30
_CONFIG_FILES = ("opencode.json", "opencode.jsonc")
_CAPABILITY_PROBE_TIMEOUT_SECONDS = 10
_VERSION_PROBE_TIMEOUT_SECONDS = 5
_CAPABILITY_HELP_MAX_BYTES = 65_536
_CAPABILITY_CACHE_TTL_SECONDS = 300
_CAPABILITY_CACHE_LIMIT = 8
_CAPABILITY_VERSION = re.compile(r"(?<![\w.])v?([0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:[-+][0-9A-Za-z.-]{1,32})?)(?![\w.])")
# The usage line yargs prints first for `opencode run --help`, e.g. "opencode run [message..]".
_RUN_HELP_HEADER = re.compile(r"opencode(?:\.exe)? run(?: \[message\.\.\])?")
# A yargs option row inside the "Options:" section, e.g. "  -m, --model  ..." or "      --pure  ...".
# The long option must be a whole token that ends at whitespace or the end of the line, so
# "--pure_value", "--pure=x" or "--pure," are never read as "--pure".
_HELP_OPTION = re.compile(r"[ \t]+(?:-[A-Za-z0-9],[ \t]*)?(--[a-z][a-z0-9-]{0,63})(?:[ \t]+\S.*)?")
# Every launch argument besides the isolation flag must also be advertised by `run --help`.
_REQUIRED_RUN_OPTIONS = frozenset({"--agent", "--format", "--model"})
_ISOLATION_OPTION = "--pure"
_VERIFIED_PURE_RELEASE = "1.19.6"
# Discovery, cache checks and launch share the same monotonic clock.
_monotonic = time.monotonic


def _is_model_failure(kind: ErrorKind, message: str) -> bool:
    return kind in _MODEL_FAILURES or (
        kind == ErrorKind.PROCESS_ERROR and _MODEL_UNAVAILABLE.search(message) is not None
    )


def opencode_user_paths(env: Mapping[str, str]) -> tuple[Path, ...]:
    """Resolve user settings and credential paths without opening them."""
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    config = (configured_xdg_path(env, "XDG_CONFIG_HOME") or home / ".config") / "opencode"
    data = (configured_xdg_path(env, "XDG_DATA_HOME") or home / ".local/share") / "opencode"
    return (config / "config.json", data / "auth.json", *(config / name for name in _CONFIG_FILES))


def _launch_evidence(binary: str, cwd: Path, env: Mapping[str, str]) -> tuple:
    """Pin local paths that can change how the catalog and launch resolve a model."""
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    system = {
        "linux": Path("/etc/opencode"),
        "macos": Path("/Library/Application Support/opencode"),
        "windows": Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "opencode",
    }.get(get_platform().os_family)
    working_dir = cwd.resolve(strict=True)
    ancestors = (working_dir, *working_dir.parents, home)
    directories = tuple(parent / ".opencode" for parent in ancestors)
    if system is not None:
        directories += (system,)
    settings = tuple(directory / name for directory in (*ancestors, *directories) for name in _CONFIG_FILES)
    paths = (Path(binary), *opencode_user_paths(env), *settings)
    # Metadata is sufficient for change detection. Never open credential files.
    resolved = tuple(path.resolve() for path in paths)
    return (
        working_dir, _stamp(working_dir, identity_only=True),
        tuple((target, _stamp(target)) for target in resolved),
    )


class OpenCodeStreamObserver(BoundedJsonObserver):
    """Read OpenCode's JSONL stream or a standalone result within the JSON capture limit."""

    def __init__(self) -> None:
        super().__init__("opencode")

    def _parse_output(self, raw: bytes) -> tuple[bool, str | None]:
        try:
            event = self._decode_object(raw)
        except (ValueError, RecursionError):
            try:
                return self._read_events(self._decode_object(line) for line in io.BytesIO(raw) if line.strip())
            except (ValueError, RecursionError):
                return False, None
        return self._read_events((event,))

    @staticmethod
    def _shell_check(part, state, session_id):
        inputs, details = state.get("input"), state.get("metadata")
        if (not session_id or session_id != part.get("sessionID", session_id)
                or part.get("tool") != "bash" or state.get("status") != "completed"
                or not isinstance(inputs, dict) or not isinstance(details, dict)
                or details.get("truncated") is True):
            return None
        return recorded_command(inputs.get("command"), details.get("exit"), state.get("output"))

    def _read_events(self, events: Iterable[dict[str, Any]]) -> tuple[bool, str | None]:
        text_parts: list[str] = []
        final_text = None
        completed = False
        step_text_start = 0
        session_id = None
        work_started = False
        terminal_error = None
        structured_model_failure = False
        metadata: dict[str, Any] = {}
        checks = []
        mixed_sessions = False
        for event in events:
            kind = event.get("type")
            part = event.get("part")
            candidate = event.get("sessionID") or event.get("session_id")
            if isinstance(candidate, str) and _SESSION_PATTERN.fullmatch(candidate):
                mixed_sessions |= session_id is not None and candidate != session_id
                session_id = candidate if redact_secrets(candidate) == candidate else None
            if candidate is not None and candidate != session_id:
                mixed_sessions = True
            subtype = event.get("subtype", "success")
            if (kind == "error" or event.get("is_error") is True
                    or (isinstance(subtype, str) and (subtype == "error" or subtype.startswith("error_")))):
                if terminal_error is None:
                    terminal_error = self._event_error(event)
                    structured_model_failure = _is_model_failure(
                        TerminalDiagnostic.classify(terminal_error).kind, terminal_error,
                    )
                    if not terminal_error:
                        fallback = event.get("result") or event.get("text")
                        if isinstance(fallback, str):
                            terminal_error = redact_secrets(fallback)[:4096]
                continue

            if kind == "result" or (kind is None and isinstance(event.get("result"), str)):
                if subtype not in ("success", "completed", "ok") or event.get("is_error", False) is not False:
                    return False, None
                value = event.get("result")
                if not isinstance(value, str):
                    value = event.get("text")
                final_text = value if isinstance(value, str) and value.strip() else None
                completed = final_text is not None
                metadata.pop("usage_tokens", None)
                if (tokens := reported_usage_tokens(event.get("usage"))) is not None:
                    metadata["usage_tokens"] = tokens
            elif kind == "step_finish":
                final_text = (
                    "".join(text_parts[step_text_start:])
                    if isinstance(part, dict) and part.get("type") == "step-finish" and part.get("reason") == "stop"
                    else None
                )
                completed = bool(final_text and final_text.strip())
            elif kind == "step_start":
                completed = False
                final_text = None
                step_text_start = len(text_parts)
            elif kind == "tool_use" or (isinstance(part, dict) and part.get("type") == "tool"):
                if kind == "tool_use" and isinstance(part, dict) and part.get("type") == "tool":
                    state = part.get("state")
                    if isinstance(state, dict):
                        if state.get("status") in ("denied", "rejected"):
                            metadata["tool_denied"] = True
                            metadata["denied_action_names"] = action_labels([
                                *metadata.get("denied_action_names", []), part.get("tool"),
                            ])
                        if len(checks) <= MAX_CHECK_COMMANDS and (check := self._shell_check(part, state, candidate)):
                            checks.append(check)
                work_started = True
                completed = False
                final_text = None
                step_text_start = len(text_parts)
                metadata.pop("usage_tokens", None)
            elif kind in ("text", "part"):
                if isinstance(part, dict) and part.get("type") == "text":
                    value = part.get("text")
                else:
                    value = event.get("text") if kind == "text" and part is None else None
                if isinstance(value, str) and value:
                    work_started = True
                    completed = False
                    final_text = None
                    text_parts.append(value)
            if completed and self._output is None:
                # Preserve evidence even if a later event fails the run.
                self._output = JsonTerminalOutput("", None, {"result_produced": True})

        if terminal_error is not None:
            if structured_model_failure and not work_started and self._output is None:
                self._output = JsonTerminalOutput("", None, {"opencode_early_model_failure": True})
            return False, terminal_error
        if not completed or final_text is None:
            return False, None
        if 0 < len(checks) <= MAX_CHECK_COMMANDS and not mixed_sessions:
            metadata["check_commands"] = checks
        self._output = JsonTerminalOutput(redact_secrets(final_text), session_id, metadata)
        return True, None

    @staticmethod
    def _event_error(event: dict[str, Any]) -> str:
        error = event.get("error")
        details = error.get("data") if isinstance(error, dict) else None
        errors = event.get("errors")
        values = [event.get("message"), details, error, *(errors[:8] if isinstance(errors, list) else [errors])]
        messages = []
        for value in values:
            if isinstance(value, str):
                messages.append(value)
            elif isinstance(value, dict):
                if type(value.get("statusCode")) is int:
                    messages.append(f"HTTP {value['statusCode']}")
                messages.extend(str(value[key]) for key in ("name", "code", "message", "type")
                                if type(value.get(key)) in (int, str))
        return redact_secrets(" ".join(messages).strip())[:4096]


@dataclass(frozen=True)
class OpenCodeAccess:
    """Normalized status from a trusted host probe for the exact OpenCode CLI session being launched."""

    authenticated: bool | None = None
    billing_mode: str = "unknown"
    overage_enabled: bool | None = None
    account_id: str | None = None
    version: str | None = None
    active_model: str | None = None


@dataclass(frozen=True)
class OpenCodeModelSelection:
    pin: str = "default"
    history: tuple[Mapping[str, Any], ...] = ()
    category: str = "analysis:analysis"
    role: str = "director"
    previous_model: str | None = None


@dataclass(frozen=True)
class _OpenCodeDiscovery(AdapterDiscovery):
    free_models: tuple[str, ...] = ()
    run_capabilities: OpenCodeRunCapabilities | None = None


@dataclass(frozen=True)
class OpenCodeRunCapabilities:
    """Result of the neutral-directory `opencode --version` and `opencode run --help` preflight.

    Compatibility requires either native --pure or a verified platform sandbox.
    A private server alone does not isolate plugins or settings.
    ``incompatible`` is a definitive answer from readable help. ``unverified`` covers
    timeouts, launch errors, failed exits, and output that is not recognizable `run` help.
    Similar options such as ``--standalone`` are recorded but never treated as ``--pure``.
    """

    status: str = "unverified"
    version: str | None = None
    reason: str = "OpenCode run isolation support could not be verified"
    standalone_listed: bool = False
    sandboxed_v2: bool = False

    @property
    def compatible(self) -> bool:
        return self.status == "compatible"


def _version_label(version: str | None) -> str:
    return f"OpenCode {version}" if version else "This OpenCode version"


def _run_help_options(help_text: str) -> frozenset[str] | None:
    """Return the long options listed in the "Options:" section of `opencode run` help.

    The first non-blank line must be the `opencode run` usage header, so help for another command
    such as `attach` is never evidence. Only option rows of the first "Options:" section count;
    descriptions, examples, epilogues and other sections are ignored. ``None`` means unrecognized.
    """
    lines = [line.rstrip() for line in help_text.splitlines()]
    first = next((line.strip() for line in lines if line.strip()), "")
    # OpenCode 2.5 separates command flags from global flags.
    if first == "DESCRIPTION" and "USAGE" in lines and "FLAGS" in lines:
        usage = lines.index("USAGE") + 1
        flags = lines.index("FLAGS")
        if usage >= flags or lines[usage].strip() != "opencode run [flags] [<message...>]":
            return None
        names = set()
        for line in lines[flags + 1:]:
            if line and not line[0].isspace():
                break
            option = re.fullmatch(r"  (--[a-z][a-z0-9-]*)(?:, -[a-zA-Z0-9])?(?: +.*)?", line)
            if option:
                names.add(option[1])
        if "GLOBAL FLAGS" in lines[flags + 1:]:
            for line in lines[lines.index("GLOBAL FLAGS", flags + 1) + 1:]:
                if line and not line[0].isspace():
                    break
                if re.fullmatch(r"  --standalone +Run with a private server instead of the background service", line):
                    names.add("global:standalone")
        return None if _ISOLATION_OPTION in names else frozenset(names)
    if _RUN_HELP_HEADER.fullmatch(first) is None or "Options:" not in lines:
        return None
    options: set[str] = set()
    for line in lines[lines.index("Options:") + 1:]:
        if line and not line[0].isspace():
            break  # The next section (e.g. "Examples:") or an epilogue ends the options section.
        if (match := _HELP_OPTION.fullmatch(line)) is not None:
            options.add(match[1])
    return frozenset(options)


def _capabilities_from_help(version: str | None, code: int, help_text: str,
                            *, seatbelt: bool = False) -> OpenCodeRunCapabilities:
    if code != 0:
        return OpenCodeRunCapabilities(
            version=version, reason="OpenCode run isolation support could not be verified: `run --help` failed",
        )
    options = _run_help_options(help_text)
    if options is None:
        return OpenCodeRunCapabilities(
            version=version,
            reason="OpenCode run isolation support could not be verified: the output is not `opencode run` help",
        )
    standalone = "--standalone" in options or "global:standalone" in options
    if (version and version.startswith("2.") and _ISOLATION_OPTION not in options
            and get_platform().os_family == "macos"):
        if (seatbelt and version in ("2.4.6", "2.5.1") and _REQUIRED_RUN_OPTIONS <= options
                and "global:standalone" in options and "--standalone" not in options):
            return OpenCodeRunCapabilities("compatible", version,
                                           f"OpenCode {version} with Seatbelt and a private server", True, True)
        return OpenCodeRunCapabilities(
            "incompatible", version,
            f"OpenCode {version} lacks verified `opencode run --pure` isolation. macOS requires a "
            "native ARM64 2.4.6 or 2.5.1 executable with verified Seatbelt support. Linux Bubblewrap "
            "is unavailable. Set opencode_binary to a separate CLI with --pure (verified: 1.19.6). "
            "--standalone is not treated as an equivalent isolation option.", standalone,
        )
    if not _REQUIRED_RUN_OPTIONS <= options:
        return OpenCodeRunCapabilities(
            version=version, standalone_listed=standalone,
            reason="OpenCode run isolation support could not be verified: `run --help` did not list the launch options",
        )
    if (version == "2.5.1" and help_text.lstrip().startswith("DESCRIPTION")
            and "global:standalone" in options and "--standalone" not in options):
        try:
            ProcessRunner.verify_readonly_sandbox()
        except ValueError:
            return OpenCodeRunCapabilities("incompatible", version,
                                           "OpenCode 2.5.1 requires trusted Linux Bubblewrap", True)
        return OpenCodeRunCapabilities("compatible", version,
                                       "OpenCode 2.5.1 with Linux Bubblewrap and a private server", True, True)
    if _ISOLATION_OPTION not in options:
        reason = (
            f"{_version_label(version)} does not support `opencode run --pure`, so Oksoko cannot verify plugin "
            f"and config isolation and will not launch it. Install an OpenCode release whose `run --help` lists "
            f"--pure (verified: {_VERIFIED_PURE_RELEASE})."
        )
        if standalone:
            reason += " --standalone is not treated as an equivalent isolation option."
        return OpenCodeRunCapabilities("incompatible", version, reason, standalone)
    return OpenCodeRunCapabilities(
        "compatible", version, f"{_version_label(version)} supports `opencode run --pure`", standalone,
    )


def probe_run_capabilities(
    binary: str, *, timeout: float = _CAPABILITY_PROBE_TIMEOUT_SECONDS, deadline: float | None = None,
) -> OpenCodeRunCapabilities:
    """Ask the CLI which `run` options it supports, without a prompt, from an empty temporary directory.

    The probe never passes a message or model, uses the sanitized probe environment, bounds output,
    and shares one deadline between both commands. Any doubt yields ``unverified``.
    """
    limit = _monotonic() + max(0.0, timeout)
    deadline = limit if deadline is None else min(deadline, limit)
    version = None
    try:
        with tempfile.TemporaryDirectory(prefix="oksoko-opencode-caps-") as neutral_dir:
            neutral = Path(neutral_dir)
            # Keep CLI startup, logs and first-run initialization out of the operator profile.
            env = build_sanitized_env()
            for key in list(env):
                if key.startswith(("XDG_", "OPENCODE_")):
                    del env[key]
            env.update(HOME=neutral_dir, USERPROFILE=neutral_dir, APPDATA=neutral_dir,
                       LOCALAPPDATA=neutral_dir, OPENCODE_CONFIG_PROJECT_DISABLE="1",
                       OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_CLAUDE_CODE="1")
            target = Path(binary).resolve()
            binary = str(target)
            context = NativeContext(neutral, binary, env, {target: _stamp(target)}, {}, "opencode-probe")
            seatbelt = get_platform().os_family == "macos" and opencode_macos.native_arm64(target)

            def probe_argv(*args: str) -> list[str]:
                if seatbelt:
                    return opencode_macos.command(binary, list(args), neutral)
                return [binary, *args]

            budget = min(_VERSION_PROBE_TIMEOUT_SECONDS, deadline - _monotonic())
            if budget <= 0:
                raise TimeoutError
            code, output, _ = run_probe_cmd(
                probe_argv("--version"), timeout=budget, cwd=neutral, context=context,
                max_output_bytes=4096, raise_on_timeout=True,
            )
            lines = output.strip().splitlines()
            if code == 0 and len(lines) == 1 and (match := _CAPABILITY_VERSION.search(lines[0])):
                version = match[1]
            budget = deadline - _monotonic()
            if budget <= 0:
                raise TimeoutError
            code, output, errors = run_probe_cmd(
                probe_argv("run", "--help"), timeout=budget, cwd=neutral, context=context,
                max_output_bytes=_CAPABILITY_HELP_MAX_BYTES, raise_on_timeout=True,
            )
    except TimeoutError:
        return OpenCodeRunCapabilities(
            version=version, reason="OpenCode run isolation support could not be verified: the probe timed out",
        )
    except (OSError, RuntimeError, ValueError, ProviderContextError):
        return OpenCodeRunCapabilities(version=version)
    # yargs prints requested help on stdout. Stderr is read only when stdout is empty, so warnings on
    # one stream are never mixed into the help text of the other.
    return _capabilities_from_help(version, code, output if output.strip() else errors, seatbelt=seatbelt)


def _sandbox_v2(binary: str, args: list[str], *, cwd: Path | None = None,
                worktree: Path | None = None, write: bool = False) -> list[str]:
    """Use a fresh private filesystem for both the 2.5.1 catalog and each worker."""
    command = [ProcessRunner.verify_readonly_sandbox(), "--die-with-parent", "--unshare-user",
               "--unshare-pid", "--cap-drop", "ALL", "--clearenv"]
    for path in ("/usr", "/bin", "/lib", "/lib64", "/etc/ssl", "/etc/resolv.conf", "/etc/hosts",
                 "/etc/ca-certificates", "/etc/pki"):
        if Path(path).exists():
            command.extend(["--ro-bind", path, path])
    command.extend(["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--dir", "/tmp/home",
                    "--ro-bind", str(Path(binary).resolve(strict=True)), "/cli/opencode"])
    # Project config includes local plugin, MCP and provider overrides. Do not inherit
    # the coordinator's home, background service, XDG roots or provider environment.
    for key, value in {
        "HOME": "/tmp/home", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
        "OPENCODE_CONFIG_PROJECT_DISABLE": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }.items():
        command.extend(["--setenv", key, value])
    destination = "/tmp/home"
    if cwd is not None:
        root = (worktree or cwd).resolve(strict=True)
        relative = cwd.resolve(strict=True).relative_to(root)
        destination = "/work" if not relative.parts else "/work/" + relative.as_posix()
        if root == root.parent:
            raise ValueError("OpenCode cannot mount the filesystem root as a workspace")
        command.extend(["--bind" if write else "--ro-bind", str(root), "/work"])
    command.extend(["--chdir", destination, "--", "/cli/opencode", *args])
    return command


class _LaunchDenied(Exception):
    pass


class _LaunchDeadlineExpired(Exception):
    pass


class OpenCodeAdapter(BaseAdapter):
    name = "opencode"
    binary_name = "opencode"
    provider_name = "opencode"
    adapter_version = "0.5.9"
    quota_model = QuotaModelType.UNKNOWN

    def __init__(
        self,
        *,
        access_probe: Callable[[str, Path, Mapping[str, str]], OpenCodeAccess | None] | None = None,
    ) -> None:
        self._access_probe = access_probe
        self.binary_override: str | None = None
        self._capability_cache: dict[tuple, tuple[float, OpenCodeRunCapabilities]] = {}
        self._capability_lock = threading.Lock()

    @staticmethod
    def _binary_identity(binary: str) -> tuple | None:
        try:
            target = Path(binary).resolve(strict=True)
            stamp = _stamp(target)
        except (OSError, RuntimeError):
            return None
        return (str(target), stamp) if stamp is not None else None

    def run_capabilities(
        self, binary: str, *, timeout: float = _CAPABILITY_PROBE_TIMEOUT_SECONDS,
        deadline: float | None = None,
    ) -> OpenCodeRunCapabilities:
        """Return the `run` isolation preflight for this exact executable.

        Definitive answers are cached per resolved path and file stamp for a bounded time, so an
        upgrade or replacement of the executable always triggers a fresh probe.
        """
        limit = _monotonic() + max(0.0, timeout)
        deadline = limit if deadline is None else min(deadline, limit)
        key = self._binary_identity(binary)
        if key is None:
            return OpenCodeRunCapabilities(reason="OpenCode executable could not be verified")
        budget = deadline - _monotonic()
        if budget <= 0 or not self._capability_lock.acquire(timeout=budget):
            return OpenCodeRunCapabilities(reason="OpenCode capability check timed out")
        try:
            now = _monotonic()
            cached = self._capability_cache.get(key)
            if cached is not None and now < deadline and now - cached[0] < _CAPABILITY_CACHE_TTL_SECONDS:
                return cached[1]
        finally:
            self._capability_lock.release()
        budget = deadline - _monotonic()
        if budget <= 0:
            return OpenCodeRunCapabilities(reason="OpenCode capability check timed out")
        result = probe_run_capabilities(key[0], timeout=budget, deadline=deadline)
        if not isinstance(result, OpenCodeRunCapabilities):
            return OpenCodeRunCapabilities()
        if self._binary_identity(binary) != key:
            return OpenCodeRunCapabilities(reason="OpenCode executable changed during preflight")
        if result.status in ("compatible", "incompatible"):
            if self._capability_lock.acquire(blocking=False):
                try:
                    now = _monotonic()
                    if now < deadline:
                        self._capability_cache[key] = (now, result)
                        while len(self._capability_cache) > _CAPABILITY_CACHE_LIMIT:
                            self._capability_cache.pop(next(iter(self._capability_cache)))
                finally:
                    self._capability_lock.release()
        if _monotonic() >= deadline:
            return OpenCodeRunCapabilities(reason="OpenCode capability check timed out")
        return result

    @property
    def explicit_dispatch_only(self) -> bool:
        return not self.uses_free_model_catalog

    @property
    def uses_free_model_catalog(self) -> bool:
        return self._access_probe is None

    def _find_binary(self) -> str | None:
        pinned = self.binary_override
        if pinned is not None:
            candidate = Path(pinned)
            return pinned if candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK) else None
        found = super()._find_binary()
        if found:
            return found
        name = "opencode.exe" if get_platform().os_family == "windows" else "opencode"
        candidate = Path.home() / ".opencode" / "bin" / name
        return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None

    def is_installed(self) -> bool:
        return self._find_binary() is not None

    def executable_identity(self) -> tuple | None:
        """Resolved path and file stamp of the OpenCode executable, or ``None`` if none is found."""
        if any(_API_KEY_ENV.fullmatch(key) for key in os.environ):
            return None
        binary = self._find_binary()
        return self._binary_identity(binary) if binary else None

    def verified_free_models(
        self, *, timeout: float = _MODELS_PROBE_TIMEOUT_SECONDS,
    ) -> tuple[tuple | None, tuple[str, ...]]:
        """List free models only from an executable that passed the `run` isolation preflight.

        Returns the identity of the verified executable with its free models. The identity is
        ``None`` and the list empty when no executable is found, the API-key environment is set,
        the preflight is not ``compatible``, or the executable changed during the catalog read.
        Preflight and catalog read share one deadline.
        """
        deadline = _monotonic() + max(0.0, timeout)
        binary = self._find_binary()
        if not binary or any(_API_KEY_ENV.fullmatch(key) for key in os.environ) or _monotonic() >= deadline:
            return None, ()
        identity = self._binary_identity(binary)
        if identity is None:
            return None, ()
        caps = self.run_capabilities(identity[0], timeout=min(_CAPABILITY_PROBE_TIMEOUT_SECONDS, timeout),
                                     deadline=deadline)
        if not caps.compatible or self._binary_identity(binary) != identity:
            return None, ()
        budget = deadline - _monotonic()
        if budget <= 0:
            return None, ()
        models = self._free_models(identity[0], timeout=budget, deadline=deadline, sandboxed_v2=caps.sandboxed_v2)
        if self._binary_identity(binary) != identity or _monotonic() >= deadline:
            return None, ()
        return identity, models

    def discover_free_models(self, *, timeout: float = _MODELS_PROBE_TIMEOUT_SECONDS) -> tuple[str, ...]:
        # Every live catalog read is gated on the same isolation preflight as managed execution.
        return self.verified_free_models(timeout=timeout)[1]

    @staticmethod
    def _free_models(binary: str, *, timeout: float = _MODELS_PROBE_TIMEOUT_SECONDS,
                     deadline: float | None = None, sandboxed_v2: bool = False) -> tuple[str, ...]:
        if any(_API_KEY_ENV.fullmatch(key) for key in os.environ):
            return ()
        try:
            with tempfile.TemporaryDirectory(prefix="oksoko-opencode-") as neutral_dir:
                if deadline is not None:
                    timeout = min(timeout, deadline - _monotonic())
                    if timeout <= 0:
                        return ()
                argv = [binary, "models"]
                if sandboxed_v2:
                    args = ["models", "--standalone"]
                    if get_platform().os_family == "macos":
                        argv = opencode_macos.command(binary, args, Path(neutral_dir))
                    else:
                        argv = _sandbox_v2(binary, args)
                code, output, _ = run_probe_cmd(argv, timeout=timeout, cwd=Path(neutral_dir))
        except (OSError, RuntimeError, ValueError):
            return ()
        if code != 0:
            return ()
        lines = output.splitlines()
        return tuple(sorted({line for line in lines if is_free_model(line)}))

    def validate_model_selection(self, model: str | None, effort: str | None, *, probe: bool = True) -> None:
        if model in (None, "default") or self._access_probe is not None or effort is not None:
            return super().validate_model_selection(model, effort, probe=probe)
        if not probe or model not in self.discover_free_models():
            raise ValueError("OpenCode requires a listed free model")

    def validate_passive_model_selection(self, model: str | None, effort: str | None) -> None:
        self.validate_model_selection(model, effort, probe=False)

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            headless_exec=CapabilitySupport.SUPPORTED,
            structured_json=CapabilitySupport.SUPPORTED,
            file_editing=CapabilitySupport.SUPPORTED,
            workspace_isolation=CapabilitySupport.SUPPORTED,
            worker_capable=CapabilitySupport.SUPPORTED,
            director_capable=(CapabilitySupport.SUPPORTED if self.uses_free_model_catalog
                              else CapabilitySupport.UNSUPPORTED),
            readonly_sandbox=CapabilitySupport.PARTIAL,
        )

    def manifest(self) -> AdapterManifest:
        return replace(super().manifest(), declared_permissions=("subprocess", "workspace_read", "workspace_write", "network"))

    def discover(self) -> AdapterDiscovery:
        return self.discover_for(Path.home())

    def discover_for(
        self,
        cwd: Path,
        *,
        project_root: Path | None = None,
        expected_state_roots: tuple[Path, Path, Path] | None = None,
    ) -> AdapterDiscovery:
        deadline = _monotonic() + _MODELS_PROBE_TIMEOUT_SECONDS
        return self._discover(self._find_binary(), cwd, build_sanitized_env(), attempt_deadline=deadline)

    def _discover(
        self, binary: str | None, cwd: Path, env: dict[str, str], *, require_free: bool = False,
        free_models: tuple[str, ...] | None = None, probe_timeout: float = _MODELS_PROBE_TIMEOUT_SECONDS,
        attempt_deadline: float | None = None,
    ) -> _OpenCodeDiscovery:
        discovery = _OpenCodeDiscovery(
            self.name,
            bool(binary),
            binary,
            None,
            None,
            None,
            self.capabilities(),
            healthy=False,
            notes="OpenCode CLI binary not found",
        )
        if any(_API_KEY_ENV.fullmatch(key) for key in os.environ):
            return replace(
                discovery,
                notes="OpenCode API-key environment is blocked",
                billing=BillingEvidence("paid_api", "OpenCode API-key environment is blocked", "environment"),
            )
        if binary is None:
            return discovery
        deadline = _monotonic() + max(0.0, probe_timeout)
        if attempt_deadline is not None:
            deadline = min(deadline, attempt_deadline)
        identity = self._binary_identity(binary)
        if identity is None:
            return replace(discovery, notes="OpenCode executable could not be verified",
                           run_capabilities=OpenCodeRunCapabilities(),
                           prelaunch_diagnostic=("version_probe", "metadata_probe_failed"))
        verified_binary = identity[0]
        capabilities = self.run_capabilities(verified_binary, timeout=min(_CAPABILITY_PROBE_TIMEOUT_SECONDS, probe_timeout),
                                             deadline=deadline)
        if self._binary_identity(binary) != identity:
            capabilities = OpenCodeRunCapabilities(reason="OpenCode executable changed during preflight")
        if not capabilities.compatible:
            # Never list models or probe the session for a CLI whose isolation cannot be verified.
            diagnostic = (("isolation", "isolation_required") if capabilities.status == "incompatible"
                          else ("version_probe", "metadata_probe_failed"))
            return replace(discovery, version=capabilities.version, notes=capabilities.reason,
                           run_capabilities=capabilities, prelaunch_diagnostic=diagnostic)
        if capabilities.sandboxed_v2 and self._access_probe is not None:
            return replace(discovery, notes="Sandboxed OpenCode supports only the isolated free catalog")
        discovery = replace(discovery, binary_path=verified_binary, run_capabilities=capabilities)
        if self._access_probe is None or require_free:
            remaining = deadline - _monotonic()
            if remaining <= 0:
                return replace(discovery, notes="OpenCode discovery deadline expired")
            models = (self._free_models(verified_binary, timeout=remaining, deadline=deadline,
                                        sandboxed_v2=capabilities.sandboxed_v2)
                      if free_models is None else free_models)
            if self._binary_identity(binary) != identity:
                return replace(discovery, notes="OpenCode executable changed during catalog discovery")
            if _monotonic() >= deadline:
                return replace(discovery, notes="OpenCode discovery deadline expired")
            if not models:
                return replace(discovery, notes="OpenCode did not list a verified free model")
            discovery = replace(discovery, free_models=models)
            if self._access_probe is None:
                evidence = BillingEvidence("free", "OpenCode lists an explicitly free model", "opencode models")
                return replace(discovery, healthy=True, authenticated=True, auth_method="free_model",
                               billing=evidence, notes=evidence.summary)
        status = self._access_probe(verified_binary, cwd, dict(env))
        if _monotonic() >= deadline:
            return replace(discovery, free_models=(), notes="OpenCode discovery deadline expired")
        if not isinstance(status, OpenCodeAccess):
            return replace(discovery, notes="OpenCode session and disabled overage could not be verified")
        version = (
            status.version
            if isinstance(status.version, str) and re.fullmatch(r"[0-9][A-Za-z0-9.+-]{0,63}", status.version)
            else None
        )
        billing = self._billing(replace(status, version=version))
        healthy = status.authenticated is True and (
            billing.mode in ("free", "subscription") or billing.account_evidence is not None
        )
        authenticated = status.authenticated if type(status.authenticated) is bool else None
        return replace(
            discovery,
            version=version,
            authenticated=authenticated,
            auth_method="account" if healthy else None,
            healthy=healthy,
            billing=billing,
            notes=billing.summary,
        )

    @staticmethod
    def _billing(status: OpenCodeAccess) -> BillingEvidence:
        provenance = "OpenCode session probe"
        mode = status.billing_mode
        if mode in ("paid", "paid_api", "api_key", "overage", "payg") or status.overage_enabled is True:
            return BillingEvidence("paid_api", "OpenCode API billing or paid overage is blocked", provenance)
        if status.authenticated is not True or status.overage_enabled is not False:
            return BillingEvidence(
                summary="OpenCode requires an authenticated session with verified disabled overage",
                provenance=provenance,
            )
        account = None
        if isinstance(status.account_id, str) and status.account_id:
            account = hashlib.sha256(status.account_id.encode("utf-8")).hexdigest()
        if mode in ("free", "subscription", "local"):
            normalized = "free" if mode == "local" else mode
            return BillingEvidence(
                normalized,
                "OpenCode session reports included, free, or local access with overage disabled",
                provenance,
                account=account,
                account_evidence=account,
            )
        if mode == "unknown" and account and status.version:
            return BillingEvidence(
                summary="OpenCode requires a current account-scoped billing confirmation",
                provenance=provenance,
                account=account,
                account_evidence=account,
                profile_only=True,
            )
        return BillingEvidence(summary="OpenCode billing class is unverified", provenance=provenance)

    def probe_quota(self) -> QuotaSnapshot:
        availability = Availability.UNKNOWN if self._find_binary() else Availability.OFFLINE
        return QuotaSnapshot(
            self.name,
            availability,
            source="opencode_no_verified_quota",
            confidence="unknown",
            quota_model=self.quota_model,
            quota_pool=self.default_profile().effective_quota_pool,
        )

    def build_command(self, request: RunRequest, *, sandboxed_v2: bool = False,
                      private_home: Path | None = None) -> list[str]:
        write = request.permission_scope == PermissionScope.WORKSPACE_WRITE
        if write:
            if (request.isolated_worktree is None
                    or not request.working_dir.resolve().is_relative_to(request.isolated_worktree.resolve())
                    or (request.project_root and request.isolated_worktree.resolve() == request.project_root.resolve())):
                raise ValueError("OpenCode writes require an isolated worktree")
            if not is_free_model(request.model):
                raise ValueError("OpenCode writes require an explicitly free model")
        if (
            request.permission_scope not in (PermissionScope.READ_ONLY, PermissionScope.CHAT_ONLY, PermissionScope.WORKSPACE_WRITE)
            or request.allow_paid_api_fallback
            or request.resume_session_id is not None
            or request.input_image is not None
            or request.effort is not None
            or not isinstance(request.prompt, str)
            or not request.prompt.strip()
            or "\x00" in request.prompt
        ):
            raise ValueError("Unsupported OpenCode request")
        binary = request.binary_path or self._find_binary()
        if not binary and self.binary_override is not None:
            raise ValueError("Configured OpenCode executable is unavailable")
        argv = [
            binary or self.binary_name,
            "run",
            *([] if write else ["--agent", "plan"]),
            "--standalone" if sandboxed_v2 else "--pure",
            "--format",
            "json",
        ]
        if request.model not in (None, "default"):
            validate_option_operand(request.model, "model")
            if (not isinstance(request.model, str) or not _MODEL_PATTERN.fullmatch(request.model)
                    or self.uses_free_model_catalog and not is_free_model(request.model)):
                raise ValueError("Invalid OpenCode model identifier")
            argv.extend(["--model", request.model])
        argv.extend(["--", request.prompt])
        if sandboxed_v2:
            if not is_free_model(request.model) or not request.binary_path:
                raise ValueError("Sandboxed OpenCode requires a verified binary and a listed free model")
            if get_platform().os_family == "macos":
                root = (request.isolated_worktree or request.working_dir).resolve(strict=True)
                if private_home is None or not request.working_dir.resolve(strict=True).is_relative_to(root):
                    raise ValueError("Missing private OpenCode home or invalid workspace")
                return opencode_macos.command(argv[0], argv[1:], private_home, root, write)
            return _sandbox_v2(argv[0], argv[1:], cwd=request.working_dir,
                               worktree=request.isolated_worktree, write=write)
        return argv

    def stdout_observer(self) -> OpenCodeStreamObserver:
        return OpenCodeStreamObserver()

    def parse_output(self, proc: ProcessResult, *, stderr_diagnostic: TerminalDiagnostic | None = None) -> RunResult:
        result = parse_json_terminal(
            proc, self.name, observer_factory=self.stdout_observer, stderr_diagnostic=stderr_diagnostic,
        )
        if not result.ok:
            produced = result.raw_metadata.get("result_produced") is True or bool(result.output_text.strip())
            metadata = {"result_produced": True} if produced else {}
            metadata.update({key: result.raw_metadata[key] for key in ("tool_denied", "denied_action_names")
                             if key in result.raw_metadata})
            if (result.raw_metadata.get("opencode_early_model_failure") is True
                    and not (proc.output_incomplete or proc.canceled or proc.timed_out or produced)
                    and _is_model_failure(result.error_kind, result.error_message or "")):
                metadata["opencode_retryable_model_error"] = True
            return replace(result, output_text="", provider_session_id=None, raw_metadata=metadata)
        return replace(
            result,
            output_text=redact_secrets(result.output_text),
            raw_metadata={key: value for key, value in result.raw_metadata.items()
                          if key in ("usage_tokens", "check_commands", "tool_denied", "denied_action_names")},
        )

    def execute(
        self,
        request: RunRequest,
        runner,
        *,
        on_start=None,
        cancel_event=None,
        is_canceled_fn=None,
        on_output_chunk=None,
        model_selection: OpenCodeModelSelection | None = None,
    ) -> RunResult:
        def deny(kind: ErrorKind, reason: str, phase: str | None = "billing", code: str = "billing_denied") -> RunResult:
            return RunResult(
                self.name,
                False,
                "",
                kind,
                reason,
                returncode=-1,
                raw_metadata=prelaunch_denial_metadata(phase, code) if phase else {"admission_denied": True},
            )

        overrides = request.env_overrides or {}
        if any(_API_KEY_ENV.fullmatch(key) for key in overrides) or request.allow_paid_api_fallback:
            return deny(ErrorKind.PAID_API, "OpenCode API-key environment and paid fallback are blocked")
        if overrides.keys() - MANAGED_WORKER_ENV_KEYS or request.binary_path is not None:
            return deny(
                ErrorKind.AUTH_REQUIRED,
                "OpenCode executable and auth environment cannot be overridden",
                "provider_context",
                "provider_context_invalid",
            )
        deadline = _monotonic() + request.timeout_seconds
        env = build_sanitized_env(env_overrides=overrides)
        binary = self._find_binary()

        def remaining_time() -> float:
            remaining = deadline - _monotonic()
            if remaining <= 0:
                raise _LaunchDeadlineExpired("OpenCode launch deadline expired")
            return remaining

        def current_evidence() -> tuple | None:
            try:
                return _launch_evidence(binary, request.working_dir, env) if binary else None
            except (OSError, RuntimeError, ValueError):
                raise _LaunchDenied("OpenCode executable or configuration could not be verified") from None

        def check_billing(discovery: AdapterDiscovery) -> None:
            if not discovery.healthy:
                raise _LaunchDenied(discovery.notes)
            if request.billing_check:
                if reason := request.billing_check(discovery):
                    raise _LaunchDenied(redact_secrets(reason))
            elif discovery.billing.mode not in ("free", "subscription"):
                raise _LaunchDenied(discovery.billing.summary)

        write = request.permission_scope == PermissionScope.WORKSPACE_WRITE
        try:
            evidence = current_evidence()
            # Discovery runs the `run` isolation preflight before the catalog probe. The executable
            # identity is pinned by `evidence` and rechecked right before launch.
            discovery = self._discover(
                binary, request.working_dir, env, require_free=write,
                probe_timeout=min(_MODELS_PROBE_TIMEOUT_SECONDS, remaining_time()), attempt_deadline=deadline,
            )
            remaining_time()
        except _LaunchDeadlineExpired as exc:
            return deny(ErrorKind.TIMEOUT, str(exc), phase=None)
        except _LaunchDenied as exc:
            return deny(ErrorKind.AUTH_REQUIRED, str(exc), "launch_verification", "provider_context_changed")
        capabilities = discovery.run_capabilities
        if capabilities is not None and not capabilities.compatible and discovery.prelaunch_diagnostic:
            return deny(ErrorKind.PROCESS_ERROR, capabilities.reason, *discovery.prelaunch_diagnostic)
        try:
            check_billing(discovery)
        except _LaunchDenied as exc:
            kind = ErrorKind.PAID_API if discovery.billing.mode == "paid_api" else ErrorKind.AUTH_REQUIRED
            return deny(kind, str(exc))
        selection = model_selection or OpenCodeModelSelection()
        explicit = request.model not in (None, "default")
        fallback_from = None
        if discovery.free_models:
            if explicit:
                model = request.model
                if not is_free_model(model) or model not in discovery.free_models:
                    return deny(ErrorKind.PAID_API, "OpenCode requires a listed free model")
            else:
                ranked = rank_free_models(discovery.free_models, selection.history, selection.category, selection.role)
                ranked = tuple(model for model in ranked if model != selection.previous_model)
                if not ranked:
                    return deny(ErrorKind.AUTH_REQUIRED, "OpenCode has no eligible alternate free model")
                model = selection.pin if selection.pin in ranked else ranked[0]
                fallback_from = selection.previous_model or (selection.pin if selection.pin not in ("default", model)
                                                             else None)
            request = replace(request, model=model)
        with ExitStack() as resources:
            try:
                sandboxed = bool(capabilities and capabilities.sandboxed_v2)
                private_home = None
                if sandboxed and get_platform().os_family == "macos":
                    private_home = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="oksoko-oc-")))
                argv = self.build_command(replace(request, binary_path=discovery.binary_path),
                                          sandboxed_v2=sandboxed, private_home=private_home)
            except (OSError, RuntimeError):
                return deny(ErrorKind.PROCESS_ERROR, "OpenCode sandbox paths unavailable", "isolation", "isolation_required")
            except ValueError as exc:
                return deny(ErrorKind.PROCESS_ERROR, str(exc), phase=None)
            if request.quota_check:
                request.quota_check(self.probe_quota())

            def verify_context() -> None:
                remaining_time()
                if (
                    any(_API_KEY_ENV.fullmatch(key) for key in os.environ)
                    or self._find_binary() != binary
                    or build_sanitized_env(env_overrides=overrides) != env
                    or current_evidence() != evidence
                ):
                    raise _LaunchDenied("OpenCode executable, configuration, or billing evidence changed before launch")
                remaining_time()

            def verify_launch() -> None:
                if self._access_probe is not None:
                    verify_context()
                    current = self._discover(binary, request.working_dir, env, require_free=write,
                                             free_models=discovery.free_models, attempt_deadline=deadline,
                                             probe_timeout=min(_MODELS_PROBE_TIMEOUT_SECONDS, remaining_time()))
                    remaining_time()
                    if current != discovery:
                        raise _LaunchDenied("OpenCode billing evidence changed before launch")
                check_billing(discovery)
                verify_context()

            try:
                proc, stderr = run_bounded_json(
                    runner, argv,
                    cwd=request.working_dir,
                    timeout_seconds=remaining_time(),
                    read_only=not write,
                    prepared_env=env,
                    on_start=on_start,
                    cancel_event=cancel_event,
                    is_canceled_fn=is_canceled_fn,
                    log_name=request.log_name,
                    stdout_observer=self.stdout_observer(),
                    launch_check=verify_launch,
                    pre_commit_check=verify_context,
                )
            except _LaunchDeadlineExpired as exc:
                return deny(ErrorKind.TIMEOUT, str(exc), phase=None)
            except _LaunchDenied as exc:
                return deny(ErrorKind.AUTH_REQUIRED, str(exc), "launch_billing")
        result = self.parse_output(proc, stderr_diagnostic=stderr)
        if discovery.free_models:
            metadata = {**result.raw_metadata, "opencode_model": request.model}
            if fallback_from is not None:
                metadata["opencode_fallback_from"] = fallback_from
            if explicit or selection.previous_model is not None or len(discovery.free_models) < 2:
                metadata.pop("opencode_retryable_model_error", None)
            result = replace(result, raw_metadata=metadata)
        if result.ok and on_output_chunk is not None and result.output_text:
            on_output_chunk("stdout", result.output_text)
        return result
