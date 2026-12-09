"""Explicit Kimi Code dispatch with native account evidence and bounded output."""

import base64
import hashlib
import json
import math
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from oksoko.adapters._account_cli import AccountCLIAccess, AccountCLIAdapter, AccountCLIJsonObserver, _read_account_json
from oksoko.adapters.base import RunRequest, run_probe_cmd
from oksoko.billing import BillingEvidence
from oksoko.models import CapabilitySupport, PermissionScope
from oksoko.platform import PlatformUnsupportedError, get_platform
from oksoko.runner import ProcessRunner

_VERSION = re.compile(r"(?:(?:kimi(?:,? version)?|Kimi Code(?: CLI)?) )?v?([0-9][A-Za-z0-9.+-]{0,63})",
                      re.IGNORECASE)
_OAUTH_FILES = ("oauth_creds.json", "credentials.json", "credentials/kimi-code.json")
_MODERN_OAUTH_FILES = ("credentials/managed:kimi-code.json", "credentials/kimi-code.json")
_ENV_CREDENTIAL = re.compile(r"^kimi-code-env-[0-9a-f]{8,64}\.json$")
_DEVICE_ID = re.compile(r"[A-Za-z0-9._-]{8,128}")
_IMPLICIT_FILES = (".env", ".kimi", ".kimi-code", ".mcp.json")


def _safe_path(path: Path, *, directory: bool = False, private: bool = True) -> bool:
    platform = get_platform()
    info = platform.lstat(path)
    valid_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    return valid_type and platform.verify_private_path(path, info, 0, mode_mask=0o077 if private else 0o022)


def _env_credential_files(root: Path) -> tuple[str, ...]:
    """Deterministic ``credentials/kimi-code-env-<hex>.json`` names written by Kimi Code 2.9+ ``kimi login``."""
    try:
        names = os.listdir(root / "credentials")
    except (FileNotFoundError, NotADirectoryError):
        return ()
    return tuple(f"credentials/{name}" for name in sorted(names) if _ENV_CREDENTIAL.fullmatch(name))


def _read_device_id(root: Path) -> str | None:
    """Read the private, non-secret device identifier; any unsafe or malformed state yields no identity."""
    platform = get_platform()
    path = root / "device_id"
    try:
        fd = platform.open_nofollow(path, os.O_RDONLY, nonblocking=True, private=True)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.verify_private_path(path, info, 0, mode_mask=0o077)):
            return None
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(257)
    finally:
        os.close(fd)
    try:
        value = data.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    return value if len(data) <= 256 and _DEVICE_ID.fullmatch(value) else None


def _git_pointer(path: Path, prefix: str = "") -> Path:
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError
    with path.open("rb") as stream:
        data = stream.read(4097)
    value = data.decode("utf-8").strip()
    if len(data) > 4096 or not value.startswith(prefix) or not value[len(prefix):].strip():
        raise ValueError
    return (path.parent / value[len(prefix):].strip()).resolve(strict=True)


def _verify_worktree(root: Path, cwd: Path) -> None:
    try:
        marker = root / ".git"
        git_dir = _git_pointer(marker, "gitdir: ")
        common = _git_pointer(git_dir / "commondir")
        if (git_dir.parent != common / "worktrees" or common.is_relative_to(root)
                or _git_pointer(git_dir / "gitdir") != marker):
            raise ValueError
        current = cwd
        while current != root:
            if os.path.lexists(current / ".git"):
                raise ValueError
            current = current.parent
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Kimi Code writes require an isolated Git worktree") from None


class _KimiJsonObserver(AccountCLIJsonObserver):
    def _parse_output(self, raw: bytes) -> tuple[bool, str | None]:
        reply = None
        try:
            for line in raw.splitlines():
                if not line.strip():
                    continue
                event = self._decode_object(line)
                if event.get("error") is not None or event.get("type") == "error":
                    return False, None
                if event.get("role") != "assistant":
                    continue
                reply = None
                if event.get("tool_calls"):
                    continue
                content = event.get("content")
                if isinstance(content, list):
                    content = "".join(part["text"] for part in content if isinstance(part, dict)
                                      and part.get("type") == "text" and isinstance(part.get("text"), str))
                if isinstance(content, str) and content.strip():
                    reply = content
        except (ValueError, RecursionError):
            return False, None
        # Sessions live in an ephemeral sandbox, so only the final text leaves it.
        return self.complete(reply, {}) if reply is not None else (False, None)


def _kimi_account_identity(data: Mapping[str, Any]) -> str | None:
    """Extract a stable non-secret account identifier from Kimi credential JSON or JWT payload (identity only)."""
    for key in ("user_id", "account_id", "sub"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    token = data.get("access_token")
    if not isinstance(token, str) or len(token) > 16384:
        return None
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(claims, dict):
        return None
    for key in ("sub", "user_id", "account_id"):
        val = claims.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


class KimiCodeAdapter(AccountCLIAdapter):
    name = binary_name = provider_name = "kimi"
    display_name = "Kimi Code"
    adapter_version = "0.6.0"
    write_approval_mode = "write"

    def _find_binary(self) -> str | None:
        binary = super()._find_binary()
        if binary is not None:
            return binary
        executable = "kimi.exe" if os.name == "nt" else "kimi"
        for folder in (".kimi-code", ".kimi"):
            candidate = Path.home() / folder / "bin" / executable
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None

    def capabilities(self):
        return replace(super().capabilities(), readonly_sandbox=CapabilitySupport.SUPPORTED)

    @staticmethod
    def _probe_version(binary: str) -> str | None:
        with tempfile.TemporaryDirectory(prefix="oksoko-kimi-probe-") as neutral:
            code, output, _ = run_probe_cmd([binary, "--version"], timeout=5, cwd=Path(neutral), max_output_bytes=4096)
        match = _VERSION.fullmatch(output)
        return match[1] if code == 0 and match else None

    def _default_access_probe(self, binary: str, cwd: Path, env: Mapping[str, str]) -> AccountCLIAccess:
        version = self._probe_version(binary)
        unknown = AccountCLIAccess(version=version)
        home = Path(env.get("USERPROFILE" if os.name == "nt" else "HOME", ""))
        if not version or not home.is_absolute():
            return unknown
        found: list[tuple[Path, str, dict[str, Any]]] = []
        try:
            for root, files in ((home / ".kimi", _OAUTH_FILES), (home / ".kimi-code", _MODERN_OAUTH_FILES)):
                try:
                    if not _safe_path(root, directory=True, private=False):
                        return unknown
                except FileNotFoundError:
                    continue
                if root.name == ".kimi-code":
                    files = (*files, *_env_credential_files(root))
                for name in files:
                    if os.name == "nt" and ":" in name:
                        continue
                    path = root / name
                    try:
                        if path.parent != root and not _safe_path(path.parent, directory=True, private=False):
                            return unknown
                        data = _read_account_json(path, private=True)
                    except FileNotFoundError:
                        continue
                    expires = data.get("expires_at")
                    if expires is None and type(data.get("expiry_date")) is int:
                        expires = data["expiry_date"] / 1000
                    # Kimi Code issues ~15-minute access tokens next to a long-lived refresh token and refreshes
                    # them itself at launch, so an elapsed expiry is fine while both tokens are present.
                    if (type(expires) not in (int, float) or not math.isfinite(expires) or expires <= 0
                            or not all(isinstance(data.get(key), str) and data[key].strip()
                                       for key in ("access_token", "refresh_token"))):
                        return unknown
                    found.append((root, name, data))
        except (OSError, ValueError, OverflowError, RecursionError):
            return unknown
        if len(found) > 1:
            return unknown  # Ambiguous multi-credential state cannot be bound to one account.
        if len(found) == 1:
            root, name, data = found[0]
            # Private local OAuth state gives no evidence about server-side Extra Usage, so the billing
            # class stays unknown and an account-scoped confirmation is still required before launch.
            device = _read_device_id(root)
            identity = _kimi_account_identity(data)
            if identity:
                raw_id = f"{identity}\0{device or ''}"
                account = "kimi:" + hashlib.sha256(raw_id.encode("utf-8", errors="surrogatepass")).hexdigest()
            elif device:
                account = "kimi:" + hashlib.sha256(f"{device}\0{name}".encode("utf-8", errors="surrogatepass")).hexdigest()
            else:
                account = None
            return AccountCLIAccess(authenticated=True, account_id=account, version=version)
        # No credential files in any native location: signed out (fresh install).
        return AccountCLIAccess(authenticated=False, version=version)

    def _billing(self, status: AccountCLIAccess) -> BillingEvidence:
        if (status.authenticated is True and status.billing_mode == "unknown" and status.overage_enabled is None
                and status.account_id and status.version):
            account = hashlib.sha256(status.account_id.encode("utf-8", errors="surrogatepass")).hexdigest()
            return BillingEvidence(summary="Kimi Code requires a current account-scoped billing confirmation",
                                   provenance="Kimi Code account probe", account=account, account_evidence=account,
                                   profile_only=True)
        return super()._billing(status)

    def _accepts_billing(self, status: AccountCLIAccess, billing: BillingEvidence) -> bool:
        return (super()._accepts_billing(status, billing)
                or (status.authenticated is True and billing.profile_only and billing.account_evidence is not None))

    def _approval_mode(self, request: RunRequest) -> str:
        mode = super()._approval_mode(request)
        try:
            cwd = request.working_dir.resolve(strict=True)
            home = Path.home().resolve()
            if not cwd.is_dir():
                raise ValueError("Kimi Code working directory is unavailable")
            if mode == self.write_approval_mode:
                root = request.isolated_worktree.resolve(strict=True)
                _verify_worktree(root, cwd)
        except (OSError, RuntimeError):
            raise ValueError("Kimi Code working directory is unavailable") from None
        if any(os.path.lexists(path / name) for path in (cwd, *cwd.parents) for name in _IMPLICIT_FILES
               if path != home or name not in (".kimi", ".kimi-code")):
            raise ValueError("Kimi Code implicit project configuration is blocked")
        return mode

    def build_command(self, request: RunRequest) -> list[str]:
        self._approval_mode(request)
        return [
            request.binary_path or self._find_binary() or self.binary_name,
            "--output-format", "stream-json", f"--prompt={request.prompt}", "--skills-dir", "/dev/shm/skills",
        ]

    def _launch_command(self, request, discovery, env):
        argv = self.build_command(request)
        try:
            sandbox = ProcessRunner.verify_readonly_sandbox()
            home = Path(env.get("HOME", ""))
            if not home.is_absolute():
                raise ValueError
            mounts = []
            legacy = False
            for folder, env_key, files in (
                (".kimi", "KIMI_SHARE_DIR", _OAUTH_FILES),
                (".kimi-code", "KIMI_CODE_HOME", _MODERN_OAUTH_FILES),
            ):
                native = home / folder
                target = Path("/dev/shm") / folder
                mounts.extend(["--dir", str(target), "--setenv", env_key, str(target)])
                if not os.path.lexists(native):
                    continue
                if not _safe_path(native, directory=True, private=False):
                    raise ValueError
                if folder == ".kimi-code":
                    files = (*files, *_env_credential_files(native), "device_id")
                for name in ("config.toml", *files):
                    path = native / name
                    if not os.path.lexists(path):
                        continue
                    if ((path.parent != native and not _safe_path(path.parent, directory=True, private=False))
                            or not _safe_path(path, private=name != "config.toml")):
                        raise ValueError
                    mounts.extend(["--ro-bind", str(path), str(target / name)])
                    legacy |= folder == ".kimi" and name == "config.toml"
                    if folder == ".kimi-code" and name == "config.toml":
                        legacy = False
            if legacy:
                argv.insert(1, "--print")
        except (PlatformUnsupportedError, OSError, RuntimeError, ValueError):
            raise ValueError("Kimi Code requires a Linux OS sandbox and safe native account files") from None

        scope = request.permission_scope
        cwd = str(request.working_dir.resolve(strict=True))
        if scope == PermissionScope.WORKSPACE_WRITE:
            root = request.isolated_worktree.resolve(strict=True)
            git_file = str(root / ".git")
            mounts.extend(["--bind", str(root), str(root), "--ro-bind", git_file, git_file])
        elif scope == PermissionScope.CHAT_ONLY:
            cwd = "/dev/shm/skills"
        return [
            sandbox, "--die-with-parent", "--unshare-user", "--unshare-pid", "--cap-drop", "ALL",
            "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm",
            "--dir", "/dev/shm/skills", "--setenv", "TMPDIR", "/dev/shm",
            *mounts, "--chdir", cwd, "--", *argv,
        ]

    def stdout_observer(self) -> _KimiJsonObserver:
        return _KimiJsonObserver(self.name)

    def parse_output(self, proc):
        result = super().parse_output(proc)
        if not result.ok:
            return replace(result, error_message=f"Kimi Code failed ({result.error_kind.value})")
        return result
