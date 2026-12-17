"""Durable per-attempt output spool and verified exit receipt helpers (TD-05)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from oksoko.platform import WindowsPlatform, get_platform
from oksoko.security import redact_secrets

DEFAULT_MAX_SPOOL_BYTES = 16 * 1024 * 1024
MAX_RECEIPT_BYTES = 64 * 1024
_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SPOOLS_DIRNAME = "attempts"
_TRUNCATION_MARKER = "\n...[output truncated by Oksoko]..."


@dataclass(frozen=True)
class SpoolConfig:
    """Configuration passed to ProcessRunner and the startup gate for one attempt."""

    spool_dir: Path
    attempt_id: str
    task_id: str
    fencing_token: int | None
    max_spool_bytes: int = DEFAULT_MAX_SPOOL_BYTES

    def to_gate_payload(self, env_mode: str) -> dict[str, Any]:
        return {
            "env": env_mode,
            "spool_dir": str(self.spool_dir),
            "attempt_id": self.attempt_id,
            "task_id": self.task_id,
            "fencing_token": self.fencing_token,
            "max_spool_bytes": self.max_spool_bytes,
        }


@dataclass(frozen=True)
class RecoveredSpool:
    """Verified, secret-redacted output recovered from an orphaned attempt spool."""

    attempt_id: str
    returncode: int
    finished_at: str | None
    redacted_stdout: str
    redacted_stderr: str
    receipt_sha256: str
    stdout_bytes: int
    stderr_bytes: int

    @property
    def interrupted_by_signal(self) -> bool:
        # The POSIX gate maps a signal exit to 128 + signum in the receipt.
        return self.returncode in (137, 143)


@dataclass(frozen=True)
class SpoolInspection:
    """Result of inspecting an orphaned attempt spool during reconciliation."""

    status: str  # "recovered" | "missing" | "oversized" | "invalid"
    recovered: RecoveredSpool | None = None
    reason: str | None = None


def valid_attempt_id(attempt_id: str) -> bool:
    return isinstance(attempt_id, str) and _ATTEMPT_ID_RE.fullmatch(attempt_id) is not None


def _verify_private_dir(path: Path) -> None:
    plat = get_platform()
    info = plat.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Unsafe spool directory: {path}")
    if isinstance(plat, WindowsPlatform):
        plat.verified_acl(path)
    else:
        if not plat.is_owned_by_current_user(info) or (info.st_mode & 0o077):
            raise ValueError(f"Spool directory must be owner-only (0700): {path}")


def prepare_attempt_spool(
    base_dir: Path,
    attempt_id: str,
    task_id: str,
    fencing_token: int | None,
    *,
    max_spool_bytes: int = DEFAULT_MAX_SPOOL_BYTES,
) -> SpoolConfig:
    """Create and verify a private owner-only spool directory for one attempt."""
    if not valid_attempt_id(attempt_id):
        raise ValueError(f"Invalid attempt_id for spool: {attempt_id!r}")
    if max_spool_bytes <= 0:
        raise ValueError("max_spool_bytes must be positive")
    root = base_dir / _SPOOLS_DIRNAME
    if not root.exists():
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Verify non-symlink directory BEFORE any chmod (never chmod a symlink).
    info = get_platform().lstat(root)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Unsafe spool root: {root}")
    if os.name != "nt" and (info.st_mode & 0o077):
        os.chmod(root, 0o700)
    _verify_private_dir(root)

    spool_dir = root / attempt_id
    if not spool_dir.exists():
        spool_dir.mkdir(mode=0o700, exist_ok=True)
    sinfo = get_platform().lstat(spool_dir)
    if not stat.S_ISDIR(sinfo.st_mode) or stat.S_ISLNK(sinfo.st_mode):
        raise ValueError(f"Unsafe spool directory: {spool_dir}")
    if os.name != "nt" and (sinfo.st_mode & 0o077):
        os.chmod(spool_dir, 0o700)
    _verify_private_dir(spool_dir)
    return SpoolConfig(
        spool_dir=spool_dir,
        attempt_id=attempt_id,
        task_id=task_id,
        fencing_token=fencing_token,
        max_spool_bytes=max_spool_bytes,
    )


def _read_private_bounded(path: Path, max_bytes: int) -> tuple[bytes | None, str | None]:
    """Read a regular owner-only non-symlink file enforcing a hard byte cap before hashing."""
    plat = get_platform()
    if isinstance(plat, WindowsPlatform):
        try:
            linfo = plat.lstat(path)
        except FileNotFoundError:
            return None, "missing"
        except OSError:
            return None, "invalid"
        if not stat.S_ISREG(linfo.st_mode) or stat.S_ISLNK(linfo.st_mode):
            return None, "invalid"
        try:
            plat.verified_acl(path)
        except Exception:
            return None, "invalid"
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "invalid"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None, "invalid"
        if not isinstance(plat, WindowsPlatform):
            if not plat.is_owned_by_current_user(info) or (info.st_mode & 0o077):
                return None, "invalid"
        if info.st_size > max_bytes:
            return None, "oversized"
        chunks: list[bytes] = []
        total = 0
        with os.fdopen(fd, "rb", closefd=True) as stream:
            fd = -1
            while True:
                chunk = stream.read(65_536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return None, "oversized"
                chunks.append(chunk)
        return b"".join(chunks), None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _bound_text(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore") + _TRUNCATION_MARKER


def inspect_attempt_spool(
    base_dir: Path,
    attempt_id: str,
    *,
    expected_task_id: str,
    expected_fencing_token: int | None,
    expected_pgid: int | None,
    expected_process_start_id: str | None = None,
    max_spool_bytes: int = DEFAULT_MAX_SPOOL_BYTES,
    max_output_bytes: int = 256 * 1024,
) -> SpoolInspection:
    """Verify an orphaned attempt's spool directory, exit receipt, and digests (fail-closed)."""
    if not valid_attempt_id(attempt_id):
        return SpoolInspection("invalid", reason="invalid_attempt_id")
    root = base_dir / _SPOOLS_DIRNAME
    if not root.exists():
        return SpoolInspection("missing", reason="spool_root_missing")
    try:
        _verify_private_dir(root)
    except (OSError, ValueError):
        return SpoolInspection("invalid", reason="unsafe_spool_root")

    spool_dir = root / attempt_id
    if not spool_dir.exists():
        return SpoolInspection("missing", reason="spool_dir_missing")
    try:
        _verify_private_dir(spool_dir)
    except (OSError, ValueError):
        return SpoolInspection("invalid", reason="unsafe_spool_dir")

    receipt_raw, err = _read_private_bounded(spool_dir / "exit.json", MAX_RECEIPT_BYTES)
    if err is not None or receipt_raw is None:
        return SpoolInspection(err or "invalid", reason=f"exit_receipt_{err or 'invalid'}")

    try:
        receipt = json.loads(receipt_raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return SpoolInspection("invalid", reason="exit_receipt_malformed_json")
    if not isinstance(receipt, dict):
        return SpoolInspection("invalid", reason="exit_receipt_not_object")

    if "write_failed" in receipt and receipt.get("write_failed") is not False:
        return SpoolInspection("invalid", reason="spool_write_failed")
    oversized_flags = ("oversized", "stdout_oversized", "stderr_oversized")
    if any(flag in receipt and type(receipt[flag]) is not bool for flag in oversized_flags):
        return SpoolInspection("invalid", reason="invalid_oversized_flag")
    oversized = receipt.get("oversized")
    stream_oversized = receipt.get("stdout_oversized") is True or receipt.get("stderr_oversized") is True
    if oversized is False and stream_oversized:
        return SpoolInspection("invalid", reason="contradictory_oversized_flags")
    if oversized is True or stream_oversized:
        return SpoolInspection("oversized", reason="spool_marked_oversized")
    if receipt.get("attempt_id") != attempt_id:
        return SpoolInspection("invalid", reason="attempt_id_mismatch")
    if receipt.get("task_id") != expected_task_id:
        return SpoolInspection("invalid", reason="task_id_mismatch")
    if expected_fencing_token is not None and (
        type(receipt.get("fencing_token")) is not int or receipt["fencing_token"] != expected_fencing_token
    ):
        return SpoolInspection("invalid", reason="fencing_token_mismatch")
    if expected_pgid is not None and (type(receipt.get("pgid")) is not int or receipt["pgid"] != expected_pgid):
        return SpoolInspection("invalid", reason="pgid_mismatch")
    rc = receipt.get("returncode")
    if type(rc) is not int:
        return SpoolInspection("invalid", reason="invalid_returncode")
    rec_start = receipt.get("process_start_id")
    if expected_process_start_id:
        if not isinstance(rec_start, str) or rec_start != expected_process_start_id:
            return SpoolInspection("invalid", reason="process_start_id_mismatch")

    expected_stdout_sha = receipt.get("stdout_sha256")
    expected_stderr_sha = receipt.get("stderr_sha256")
    if not isinstance(expected_stdout_sha, str) or not _SHA256_RE.fullmatch(expected_stdout_sha):
        return SpoolInspection("invalid", reason="invalid_stdout_sha256")
    if not isinstance(expected_stderr_sha, str) or not _SHA256_RE.fullmatch(expected_stderr_sha):
        return SpoolInspection("invalid", reason="invalid_stderr_sha256")

    stdout_bytes, out_err = _read_private_bounded(spool_dir / "stdout.log", max_spool_bytes)
    if out_err is not None or stdout_bytes is None:
        return SpoolInspection(out_err or "invalid", reason=f"stdout_{out_err or 'invalid'}")
    stderr_bytes, err_err = _read_private_bounded(spool_dir / "stderr.log", max_spool_bytes)
    if err_err is not None or stderr_bytes is None:
        return SpoolInspection(err_err or "invalid", reason=f"stderr_{err_err or 'invalid'}")

    if hashlib.sha256(stdout_bytes).hexdigest() != expected_stdout_sha:
        return SpoolInspection("invalid", reason="stdout_sha256_mismatch")
    if hashlib.sha256(stderr_bytes).hexdigest() != expected_stderr_sha:
        return SpoolInspection("invalid", reason="stderr_sha256_mismatch")

    # Redact full text before bounding output size (ARCHITECTURAL_INVARIANTS.md).
    redacted_out = _bound_text(redact_secrets(stdout_bytes.decode("utf-8", errors="replace")), max_output_bytes)
    redacted_err = _bound_text(redact_secrets(stderr_bytes.decode("utf-8", errors="replace")), max_output_bytes)
    finished_at = receipt.get("finished_at") if isinstance(receipt.get("finished_at"), str) else None
    receipt_sha = hashlib.sha256(receipt_raw).hexdigest()
    return SpoolInspection(
        "recovered",
        recovered=RecoveredSpool(
            attempt_id=attempt_id,
            returncode=rc,
            finished_at=finished_at,
            redacted_stdout=redacted_out,
            redacted_stderr=redacted_err,
            receipt_sha256=receipt_sha,
            stdout_bytes=len(stdout_bytes),
            stderr_bytes=len(stderr_bytes),
        ),
    )


def cleanup_attempt_spool(spool_dir: Path) -> None:
    """Remove spool files and directory after all reader handles have been closed."""
    for name in ("stdout.log", "stderr.log", "exit.json"):
        try:
            (spool_dir / name).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
    try:
        for extra in spool_dir.iterdir():
            if extra.name.startswith("exit.json.tmp."):
                try:
                    extra.unlink()
                except OSError:
                    pass
    except OSError:
        pass
    try:
        spool_dir.rmdir()
    except OSError:
        pass
