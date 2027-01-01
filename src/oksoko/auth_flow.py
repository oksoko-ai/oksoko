"""Bounded official CLI sign-in and account profile controls."""

from __future__ import annotations

import errno
import hmac
import math
import os
import posixpath
import re
import secrets
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from oksoko.auth_profiles import (
    DEFAULT_CONFIG_ROOT_NAMES, AuthProfileSpec, parse_auth_profile, validate_config_root, validate_profile_name,
)
from oksoko.billing import ACK_TTL
from oksoko.config import edit_auth_profiles, load_global_config, set_billing_ack
from oksoko.models import utc_now_iso
from oksoko.platform import find_executable_on_path, get_platform
from oksoko.security import redact_secrets

if TYPE_CHECKING:
    from oksoko.core import OksokoEngine

SIGN_IN = {
    "codex": (("codex", "login", "--device-auth"), r"auth\.openai\.com", "CODEX_HOME"),
    "claude": (("claude", "auth", "login"), r"(?:claude\.ai|console\.anthropic\.com)", "CLAUDE_CONFIG_DIR"),
    # Native device sign-in; never send a model prompt just to test authentication.
    "agy": (("agy", "login", "--no-browser"), r"accounts\.google\.com", "HOME"),
    # Device-code sign-in for the account CLIs. They have no isolated config-root variable here,
    # so they only sign in to the default account (no named or clean profiles).
    "grok": (("grok", "login", "--device-auth"), r"accounts\.x\.ai", None),
    "kimi": (("kimi", "login", "--region", "global"), r"(?:www\.)?kimi\.(?:ai|com)", None),
}
PROFILE_PROVIDERS = frozenset({"claude", "codex", "agy"})
FLOW_ID = re.compile(r"[0-9a-f]{32}")
_DEVICE_CODE = re.compile(r"[A-Z0-9]{4}-[A-Z0-9]{4,5}")
_INPUT_CODE = re.compile(r"[A-Za-z0-9._/+=-]{4,512}")
# Claude's browser callback page shows "code#state"; only Claude accepts one separator.
_CLAUDE_INPUT_CODE = re.compile(r"[A-Za-z0-9._/+=-]+#[A-Za-z0-9._/+=-]+")
_TOKEN_END = re.compile(rb"""[\s"'<>]""")
_OUTPUT_LIMIT = 65_536
_HISTORY_LIMIT = 64
_ENV_KEYS = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "TERM", "TMPDIR",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    "SYSTEMROOT", "WINDIR", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "PATHEXT",
})


class AuthFlowError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _control(engine: OksokoEngine) -> None:
    engine.require_control_context()
    if engine.store._read_only:
        raise AuthFlowError("Oksoko state is read-only", 403)


def _profile_root(engine: OksokoEngine, spec: AuthProfileSpec, profiles, home: Path) -> Path:
    return validate_config_root(
        spec, home=home,
        project_roots=[Path(project.canonical_path) for project in engine.store.list_projects()],
        state_roots=(*engine._expected_state_roots(), *(home / name for name in DEFAULT_CONFIG_ROOT_NAMES.values())),
        other_profiles=[AuthProfileSpec(profile_id=name, **data) for name, data in profiles.items()],
    )


def _private_directory(path: Path) -> None:
    platform = get_platform()
    if platform.os_family == "windows":
        platform.ensure_private_directory(path)
        return
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or not platform.verify_private_path(path, info, mode=0o700, mode_mask=0o777):
        raise AuthFlowError("The profile or sign-in directory is not private")


def create_clean_profile(
    engine: OksokoEngine, provider: str, *, name: str | None = None, label: str | None = None,
) -> dict[str, str]:
    _control(engine)
    if not isinstance(provider, str) or provider not in SIGN_IN:
        raise AuthFlowError("Unsupported sign-in provider")
    if provider not in PROFILE_PROVIDERS:
        raise AuthFlowError("Named profiles are not supported for this provider")
    if name is not None:
        validate_profile_name(name, provider)
    home = Path.home()
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        if not local.is_absolute():
            raise AuthFlowError("LOCALAPPDATA must be absolute")
        base = local / "oksoko-profiles"
    else:
        base = home / ".oksoko-profiles"

    created = None
    try:
        with edit_auth_profiles(engine.paths) as profiles:
            _private_directory(base)
            number = 1
            while True:
                candidate = name or (f"{provider}-oksoko" if number == 1 else f"{provider}-oksoko-{number}")
                root = base / candidate
                spec = parse_auth_profile(candidate, {
                    "provider": provider, "config_root": str(root), "label": "" if label is None else label,
                })
                try:
                    if candidate in profiles or engine.registry.get_profile(candidate) is not None:
                        raise FileExistsError
                    root.mkdir(mode=0o700)
                except FileExistsError:
                    if name is not None:
                        raise AuthFlowError("The profile name or directory already exists", 409) from None
                    number += 1
                    continue
                created = root
                _private_directory(root)
                resolved = _profile_root(engine, spec, profiles, home)
                if resolved != base.resolve(strict=True) / candidate:
                    raise AuthFlowError("The profile directory changed during creation")
                profile = AuthProfileSpec(candidate, provider, str(resolved), spec.label)
                profiles[candidate] = profile.to_dict()
                break
    except Exception:
        if created is not None:
            # An atomic configuration save can raise after replace (for example on fsync).
            # Preserve a directory if the new configuration already references it.
            if candidate not in load_global_config(engine.paths).auth_profiles:
                try:
                    created.rmdir()
                except OSError:
                    pass
        raise
    config = load_global_config(engine.paths)
    if config.auth_profiles.get(candidate) == profile.to_dict():
        engine._register_auth_profiles({candidate: profile.to_dict()}, read_only=False,
                                       registration_ids=config.auth_profile_registration_ids)
    return {"name": candidate, **profile.to_dict()}


def current_billing_binding(engine: OksokoEngine, profile: str) -> str | None:
    """Compute an opaque binding from a fresh, healthy native verification probe."""
    registered = engine.registry.get_profile(profile)
    if registered is None or registered.agent not in SIGN_IN:
        return None
    try:
        result = engine.discover_onboarding_billing(profile)
        if result is not None:
            discovery, context = result
            if context is not None:
                context.verify()
            if (discovery.installed and discovery.healthy and discovery.authenticated is True
                    and not discovery.project_context_blocked and discovery.billing.mode == "unknown"):
                return discovery.billing.binding(registered)
    except Exception:
        pass
    return None


def acknowledge_profile_billing(
    engine: OksokoEngine, profile: str, *, binding: str, confirmed: bool,
) -> dict[str, Any]:
    _control(engine)
    if confirmed is not True or not isinstance(binding, str) or not re.fullmatch(r"[0-9a-f]{64}", binding):
        raise AuthFlowError("Explicit confirmation and a current account binding are required")
    current = current_billing_binding(engine, profile)
    if current is None or not hmac.compare_digest(binding, current):
        raise AuthFlowError("Billing verification changed or cannot be acknowledged", 409)
    now = utc_now_iso()
    set_billing_ack(engine.paths, profile, {"binding": current, "confirmed_at": now})
    return {"profile": profile, "billing_ack": True, "billing_mode": "unknown",
            "expires_at": (datetime.fromisoformat(now) + ACK_TTL).isoformat()}


@dataclass
class _Flow:
    flow_id: str
    provider: str
    profile: str | None
    expires: float
    expires_at: str
    resources: ExitStack = field(default_factory=ExitStack)
    state: str = "pending"
    url: str | None = None
    code: str | None = None
    submitted: bool = False
    proc: Any = None
    input_fd: int | None = None
    output_fd: int | None = None
    worker: threading.Thread | None = None
    stop: threading.Event = field(default_factory=threading.Event)
    busy: bool = True
    verdict: dict[str, Any] | None = None

    def payload(self) -> dict[str, Any]:
        return {"flow_id": self.flow_id, "state": self.state, "url": self.url,
                "code": self.code, "expires_at": self.expires_at}


class _TerminalOutput:
    """Strip terminal escapes across reads and keep only a bounded incomplete token."""

    def __init__(self) -> None:
        self.escape = ""
        self.tail = b""
        self.discard = False

    def feed(self, chunk: bytes, *, eof: bool) -> bytes:
        clean = bytearray()
        for byte in chunk:
            if self.escape == "start":
                if byte == ord("["):
                    self.escape = "csi"
                elif byte in b"]PX^_":
                    self.escape = "string"
                elif not 0x20 <= byte <= 0x2F:
                    self.escape = ""
            elif self.escape == "csi":
                if 0x40 <= byte <= 0x7E:
                    self.escape = ""
            elif self.escape == "string":
                if byte == 0x07:
                    self.escape = ""
                elif byte == 0x1B:
                    self.escape = "string_end"
            elif self.escape == "string_end":
                self.escape = "" if byte == ord("\\") else "string"
            elif byte == 0x1B:
                self.escape = "start"
            else:
                clean.append(byte)
        data = self.tail + clean
        if self.discard:
            delimiter = _TOKEN_END.search(data)
            if delimiter is None:
                return b""
            data = data[delimiter.end():]
            self.discard = False

        end = 0
        for delimiter in _TOKEN_END.finditer(data):
            end = delimiter.end()
        if eof and not self.escape:
            end = len(data)
        self.tail = data[end:]
        if len(self.tail) > _OUTPUT_LIMIT - 4096:
            self.tail = b""
            self.discard = True
        return data[:end]


class AuthFlowService:
    """Own short-lived sign-in subprocesses. Hooks use Popen kwargs and (provider, profile)."""

    def __init__(self, engine: OksokoEngine | None = None, *, timeout: float = 300,
                 spawner=None, verifier=None) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Sign-in timeout must be positive and finite")
        self.engine = engine
        self.timeout = timeout
        self._spawn = spawner or subprocess.Popen
        self._verify = verifier or self._verify_native
        self._lock = threading.RLock()
        self._flows: dict[str, _Flow] = {}
        self._closed = False

    def _env(self, provider: str, profile: str | None) -> dict[str, str]:
        env = {key: value for key, value in os.environ.items() if key in _ENV_KEYS or key.startswith("LC_")}
        if profile is None:
            return env
        if provider not in PROFILE_PROVIDERS or SIGN_IN[provider][2] is None:
            raise AuthFlowError("Named profiles are not supported for this provider")
        validate_profile_name(profile, provider)
        if self.engine is None:
            raise AuthFlowError("Named profiles require Oksoko state")
        profiles = load_global_config(self.engine.paths).auth_profiles
        if profile not in profiles:
            raise AuthFlowError("Unknown sign-in profile", 404)
        spec = parse_auth_profile(profile, profiles[profile])
        root = _profile_root(self.engine, spec, profiles, Path.home())
        if provider == "agy":
            for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
                env.pop(key, None)
            if os.name == "nt":
                env.update(USERPROFILE=str(root), APPDATA=str(root / "AppData" / "Roaming"),
                           LOCALAPPDATA=str(root / "AppData" / "Local"))
                env.pop("HOMEDRIVE", None)
                env.pop("HOMEPATH", None)
        env[SIGN_IN[provider][2]] = str(root)
        return env

    def _verify_native(self, provider: str, profile: str | None) -> bool:
        if self.engine is None:
            return False
        if profile is not None:
            # Revalidate persistent configuration before verifying a named account.
            self._env(provider, profile)
            self.engine.refresh_config()
            if self.engine.registry.get_profile(profile) is None:
                config = load_global_config(self.engine.paths)
                self.engine._register_auth_profiles({profile: config.auth_profiles[profile]}, read_only=True,
                                                    registration_ids=config.auth_profile_registration_ids)
        result = self.engine.discover_onboarding_billing(profile or provider)
        if result is None:
            return False
        discovery, context = result
        if context is not None:
            context.verify()
        return (discovery.installed and discovery.healthy and discovery.authenticated is True
                and not discovery.project_context_blocked and discovery.billing.mode not in {"paid", "paid_api"})

    def _reserve(self, flow: _Flow) -> None:
        if self.engine is None:
            return
        base = self.engine.paths.locks_dir / "signin"
        platform = get_platform()
        _private_directory(base)
        profile_dir = base / f"profile-{flow.profile or flow.provider}"
        _private_directory(profile_dir)
        try:
            flow.resources.enter_context(platform.directory_lock(profile_dir))
        except BlockingIOError:
            raise AuthFlowError("This profile already has an active sign-in", 409) from None
        for index in range(2):
            slot = base / f"slot-{index}"
            _private_directory(slot)
            try:
                flow.resources.enter_context(platform.directory_lock(slot))
                return
            except BlockingIOError:
                continue
        raise AuthFlowError("The sign-in concurrency limit has been reached", 409)

    def start(self, provider: str, profile: str | None = None) -> dict[str, Any]:
        if not isinstance(provider, str) or provider not in SIGN_IN:
            raise AuthFlowError("Unsupported sign-in provider")
        if self.engine is not None:
            _control(self.engine)
        env = self._env(provider, profile)
        with self._lock:
            if self._closed:
                raise AuthFlowError("Sign-in service is closed", 503)
            active = [flow for flow in self._flows.values() if flow.busy]
            if len(active) >= 2 or any((flow.profile or flow.provider) == (profile or provider) for flow in active):
                raise AuthFlowError("The sign-in concurrency limit has been reached", 409)
            now = time.monotonic()
            for key, old in list(self._flows.items()):
                if not old.busy and (len(self._flows) >= _HISTORY_LIMIT or old.expires + 300 <= now):
                    del self._flows[key]
            flow = _Flow(secrets.token_hex(16), provider, profile, now + self.timeout,
                         (datetime.now(timezone.utc) + timedelta(seconds=self.timeout)).isoformat())
            try:
                self._reserve(flow)
                cwd = flow.resources.enter_context(tempfile.TemporaryDirectory(prefix="oksoko-signin-"))
                self._launch(flow, env, cwd)
            except AuthFlowError:
                self._cleanup(flow)
                raise
            except Exception:
                self._cleanup(flow)
                raise AuthFlowError("Could not start the official sign-in CLI", 503) from None
            self._flows[flow.flow_id] = flow
            flow.worker = threading.Thread(target=self._monitor, args=(flow,), daemon=True)
            try:
                flow.worker.start()
            except BaseException:
                self._flows.pop(flow.flow_id)
                flow.worker = None
                self._cleanup(flow)
                raise
            return flow.payload()

    def _resolve_binary(self, provider: str) -> str | None:
        """Find the sign-in CLI even when the service PATH (LaunchAgent/systemd) is minimal."""
        if self.engine is not None:
            adapter = self.engine.registry.get(provider)
            finder = getattr(adapter, "_find_binary", None)
            if callable(finder):
                found = finder()
                if isinstance(found, str) and found:
                    return found
        name = SIGN_IN[provider][0][0]
        found = find_executable_on_path(name)
        if found:
            return found
        platform = get_platform()
        if platform.os_family == "windows":
            extensions = [e.lower() for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
                          if re.fullmatch(r"\.[A-Za-z0-9]+", e)]
            names = [name] if Path(name).suffix.lower() in extensions else []
            names.extend(f"{name}{ext}" for ext in (".exe", *(e for e in extensions if e != ".exe")))
        else:
            names = [name]
        for directory in platform.candidate_bin_dirs(Path.home()):
            for candidate_name in names:
                candidate = directory / candidate_name
                if candidate.is_file() and (platform.os_family == "windows" or os.access(candidate, os.X_OK)):
                    return str(candidate)
        return None

    def _launch(self, flow: _Flow, env: dict[str, str], cwd: str) -> None:
        argv = list(SIGN_IN[flow.provider][0])
        resolved = self._resolve_binary(flow.provider)
        parts: list[str] = []
        if resolved:
            parts.append(str(Path(resolved).parent))
        parts.extend(str(d) for d in get_platform().candidate_bin_dirs(Path.home()) if Path(d).is_dir())
        parts.extend(p for p in env.get("PATH", "").split(os.pathsep) if p)
        env["PATH"] = os.pathsep.join(dict.fromkeys(parts))
        if resolved and self._spawn is subprocess.Popen:
            argv[0] = resolved
        options = dict(shell=False, env=env, cwd=cwd, bufsize=0, stderr=subprocess.STDOUT)
        if os.name == "posix":
            import pty
            import termios

            master, slave = pty.openpty()
            flow.resources.callback(os.close, master)
            try:
                attrs = termios.tcgetattr(slave)
                attrs[3] &= ~(termios.ECHO | termios.ECHONL)
                termios.tcsetattr(slave, termios.TCSANOW, attrs)
                os.set_blocking(master, False)
                flow.proc = self._spawn(argv, start_new_session=True, stdin=slave, stdout=slave, **options)
            finally:
                os.close(slave)
            flow.input_fd = flow.output_fd = master
            return

        platform = get_platform()
        if os.name == "nt" and self._spawn is subprocess.Popen:
            # Authorize the official CLI only after the startup gate joins the Windows Job.
            from oksoko.runner import _spawn_windows_gate

            with ExitStack() as pipes:
                gate_read, gate_write = os.pipe()
                pipes.callback(os.close, gate_read)
                pipes.callback(os.close, gate_write)
                ack_read, ack_write = os.pipe()
                pipes.callback(os.close, ack_read)
                pipes.callback(os.close, ack_write)
                flow.proc = _spawn_windows_gate(
                    platform, argv, gate_read, ack_write, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **options,
                )
                flow.resources.callback(platform.close_process_group, flow.proc.pid)
                flow.resources.callback(flow.proc.stdin.close)
                flow.resources.callback(flow.proc.stdout.close)
                # The gate sends its acknowledgement before it exits. Keep the read end
                # open even though sign-in does not need to wait for that acknowledgement.
                flow.resources.callback(os.close, os.dup(ack_read))
                os.write(gate_write, b"1")
        else:
            flow.proc = self._spawn(argv, start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   **options)
            flow.resources.callback(flow.proc.stdin.close)
            flow.resources.callback(flow.proc.stdout.close)
        flow.input_fd = flow.proc.stdin.fileno()
        flow.output_fd = flow.proc.stdout.fileno()

    def _read(self, flow: _Flow) -> bytes | None:
        if os.name == "nt":
            from oksoko._windows import pipe_readable

            if not pipe_readable(flow.output_fd):
                return None
        try:
            return os.read(flow.output_fd, 4096)
        except BlockingIOError:
            return None
        except OSError as exc:
            if os.name == "posix" and exc.errno == errno.EIO:  # PTY slave closed.
                return b""
            raise

    def _capture(self, flow: _Flow, output: bytes) -> None:
        if flow.state != "pending" or flow.submitted:
            return
        text = output.decode("utf-8", "replace")
        host = SIGN_IN[flow.provider][1]
        # Match the entire output token before applying the provider's allowlist.
        for token in re.finditer(r"(?<![^\s\"'<>])https://[^\s\"'<>]+", text):
            url = token[0]
            if (not url.isascii() or len(url) > 4096 or "\\" in url
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in url)
                    or not re.fullmatch(rf"https://{host}/[^\s\"'<>]+", url)
                    or redact_secrets(url) != url):
                continue
            path = urlsplit(url).path
            if flow.provider == "claude":
                # Encoded, case-varied, and normalized spellings of Console key paths are refused.
                for _ in range(4):
                    decoded = unquote(path)
                    if decoded == path:
                        break
                    path = decoded
                else:
                    continue
                path = path.casefold().replace("\\", "/")
                normalized = posixpath.normpath("/" + path.lstrip("/"))
                if (re.search(r"/(?:api(?:[/;_-]|$)|settings/keys(?:[/;]|$))", path)
                        or normalized == "/api" or normalized.startswith("/api/")):
                    continue
            if flow.url is None:
                flow.url = url
        if flow.code is None:
            match = re.search(r"(?<![^\s(\"'>])[A-Z0-9]{4}-[A-Z0-9]{4,5}(?=$|[\s)\"'<.,;])", text)
            if match and _DEVICE_CODE.fullmatch(match[0]):
                flow.code = match[0]

    def _finish(self, flow: _Flow, state: str) -> None:
        flow.state = state
        flow.url = flow.code = None

    @staticmethod
    def _stop_process(flow: _Flow) -> None:
        if flow.proc is None:
            return
        try:
            platform = get_platform()
            if flow.proc.poll() is None or platform.is_process_group_alive(flow.proc.pid):
                platform.terminate_process_group(flow.proc.pid, grace_seconds=0.25)
            flow.proc.wait(timeout=2)
        except Exception:
            pass

    def _cleanup(self, flow: _Flow) -> None:
        self._stop_process(flow)
        flow.resources.close()

    def _monitor(self, flow: _Flow) -> None:
        output = _TerminalOutput()
        eof = False
        exited = False
        verifier = None
        result: list[bool] = []

        def verify() -> None:
            try:
                result.append(self._verify(flow.provider, flow.profile))
            except Exception:
                result.append(False)

        try:
            while not flow.stop.is_set() and time.monotonic() < flow.expires:
                chunk = None if eof else self._read(flow)
                if chunk is not None:
                    eof = chunk == b""
                    clean = output.feed(chunk, eof=eof)
                    if clean:
                        with self._lock:
                            self._capture(flow, clean)
                if eof or chunk is None:
                    exit_code = flow.proc.poll()
                    if exit_code is not None:
                        if not eof:
                            # An empty nonblocking read can race with exit. After rechecking,
                            # a pipe that stays open may belong to a descendant.
                            if exited or exit_code != 0:
                                break
                            exited = True
                            continue
                        if exit_code != 0:
                            break
                        if verifier is None:
                            verifier = threading.Thread(target=verify, daemon=True)
                            verifier.start()
                        if not verifier.is_alive():
                            with self._lock:
                                if not flow.stop.is_set() and time.monotonic() < flow.expires:
                                    verdict = result[0] if result else False
                                    signed_in = (verdict.get("signed_in") is True if isinstance(verdict, dict)
                                                 else verdict is True)
                                    if isinstance(verdict, dict):
                                        flow.verdict = verdict
                                    self._finish(flow, "completed" if signed_in else "failed")
                            break
                    flow.stop.wait(0.025)
        except Exception:
            pass
        finally:
            with self._lock:
                if flow.state == "pending":
                    self._finish(flow, "canceled" if flow.stop.is_set() else
                                 "expired" if time.monotonic() >= flow.expires else "failed")
                flow.input_fd = None
            self._stop_process(flow)
            # Keep the slot occupied while a verification probe is still running.
            if verifier is not None:
                verifier.join()
            try:
                flow.resources.close()
            finally:
                with self._lock:
                    flow.busy = False

    def _get(self, flow_id: str) -> _Flow:
        if not isinstance(flow_id, str) or not FLOW_ID.fullmatch(flow_id) or flow_id not in self._flows:
            raise AuthFlowError("Unknown sign-in flow", 404)
        flow = self._flows[flow_id]
        if flow.state == "pending" and time.monotonic() >= flow.expires:
            self._finish(flow, "expired")
            flow.stop.set()
        return flow

    def status(self, flow_id: str) -> dict[str, Any]:
        with self._lock:
            return self._get(flow_id).payload()

    def result(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Add the bounded verification outcome for the panel without changing CLI flow payloads."""
        with self._lock:
            flow = self._get(payload.get("flow_id"))
            if flow.state == "pending":
                return {**payload, "signed_in": False, "admitted": False, "code": "pending"}
            verdict = flow.verdict or {}
            return {**payload, "signed_in": verdict.get("signed_in") is True,
                    "admitted": verdict.get("admitted") is True,
                    "code": verdict.get("code") or ("flow_expired" if flow.state == "expired"
                                                      else "signin_failed")}

    def submit_code(self, flow_id: str, code: str) -> dict[str, Any]:
        # Validate shape before touching flow state. Never include the submitted value in errors.
        if not isinstance(code, str) or not 4 <= len(code) <= 512:
            raise AuthFlowError("Invalid sign-in code")
        separated = _CLAUDE_INPUT_CODE.fullmatch(code) is not None
        if not separated and not _INPUT_CODE.fullmatch(code):
            raise AuthFlowError("Invalid sign-in code")
        with self._lock:
            flow = self._get(flow_id)
            if separated and flow.provider != "claude":
                raise AuthFlowError("Invalid sign-in code")
            if flow.state != "pending" or flow.submitted or flow.input_fd is None or flow.proc.poll() is not None:
                raise AuthFlowError("This flow cannot accept another code", 409)
            flow.submitted = True
            data = code.encode("ascii") + b"\n"
            try:
                if os.write(flow.input_fd, data) != len(data):
                    raise OSError
            except OSError:
                flow.stop.set()
                raise AuthFlowError("Could not submit the sign-in code", 409) from None
            return flow.payload()

    def cancel(self, flow_id: str) -> dict[str, Any]:
        with self._lock:
            flow = self._get(flow_id)
            if flow.state == "pending":
                self._finish(flow, "canceled")
                flow.stop.set()
            return flow.payload()

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            flows = list(self._flows.values())
            for flow in flows:
                if flow.state == "pending":
                    self._finish(flow, "canceled")
                flow.stop.set()
        deadline = time.monotonic() + 4
        for flow in flows:
            flow.worker.join(timeout=max(0, deadline - time.monotonic()))
