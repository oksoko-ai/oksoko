"""Isolated read-only verification runner and auditor temp-dir pre-checks (TD-02).

Allows Oksoko to execute offline test commands against a read-only source tree
with a private 0700 writable temporary directory, producing a tamper-evident
JSON receipt without weakening any provider CLI sandbox.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from oksoko import __version__
from oksoko.git_utils import inspect_git
from oksoko.platform import PlatformUnsupportedError
from oksoko.runner import ProcessRunner
from oksoko.security import redact_secrets

_RECEIPT_TAIL_CHARS = 8000

# Provider CLI policies that independently block writing to temporary directories
# inside their built-in read-only modes (TD-02).
_PROVIDER_SANDBOX_POLICIES: dict[str, tuple[str, str]] = {
    "claude": (
        "blocked_by_provider_sandbox",
        "Claude CLI --permission-mode plan blocks Bash temporary-directory test writes; "
        "use `oksoko verify-readonly` to supply a verified receipt.",
    ),
    "codex": (
        "blocked_by_provider_sandbox",
        "Codex CLI -s read-only blocks writes to /tmp for tempfile-based tests; "
        "use `oksoko verify-readonly` to supply a verified receipt.",
    ),
}

_TEMPDIR_PROBE_CODE = (
    "import json, os, stat, tempfile; "
    "td = tempfile.mkdtemp(prefix='oksoko-probe-'); "
    "p = os.path.join(td, 'probe.txt'); "
    "open(p, 'w', encoding='utf-8').write('ok'); "
    "val = open(p, 'r', encoding='utf-8').read(); "
    "mode = oct(stat.S_IMODE(os.stat(os.path.dirname(td)).st_mode)); "
    "os.remove(p); os.rmdir(td); "
    "print(json.dumps({'ok': val == 'ok', 'tmp_parent_mode': mode}))"
)


def compute_source_tree_digest(root: Path) -> str:
    """Return a deterministic SHA-256 over all non-.git paths, modes, symlinks, and contents."""
    resolved = root.resolve(strict=True)
    digest = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(resolved, topdown=True, followlinks=False):
        rel_dir = os.path.relpath(dirpath, resolved).replace(os.sep, "/")
        digest.update(f"D\0{rel_dir}\0".encode("utf-8"))
        next_dirs: list[str] = []
        for d in sorted(dirnames):
            if d == ".git":
                continue
            full_dir = os.path.join(dirpath, d)
            st_dir = os.lstat(full_dir)
            if stat.S_ISLNK(st_dir.st_mode):
                rel_link = d if rel_dir == "." else f"{rel_dir}/{d}"
                mode = stat.S_IMODE(st_dir.st_mode)
                target = os.readlink(full_dir)
                digest.update(f"L\0{rel_link}\0{mode:o}\0{target}\0".encode("utf-8"))
            else:
                next_dirs.append(d)
        dirnames[:] = next_dirs
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            rel_file = name if rel_dir == "." else f"{rel_dir}/{name}"
            st = os.lstat(full)
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                target = os.readlink(full)
                digest.update(f"L\0{rel_file}\0{mode:o}\0{target}\0".encode("utf-8"))
            elif stat.S_ISREG(st.st_mode):
                digest.update(f"F\0{rel_file}\0{mode:o}\0{st.st_size}\0".encode("utf-8"))
                with open(full, "rb") as handle:
                    while chunk := handle.read(65536):
                        digest.update(chunk)
            else:
                digest.update(f"O\0{rel_file}\0{mode:o}\0".encode("utf-8"))
    return digest.hexdigest()


def _git_head_sha(repo_path: Path) -> str | None:
    try:
        snap = inspect_git(repo_path)
    except Exception:
        return None
    sha = snap.head_sha if snap.is_git_repo else None
    return sha if isinstance(sha, str) and len(sha) == 40 else None


def probe_provider_tempdir_policy(provider: str) -> dict[str, Any]:
    """Report known provider CLI read-only sandbox constraints for tempfile tests."""
    base = provider.strip().lower().split("-", 1)[0]
    status, detail = _PROVIDER_SANDBOX_POLICIES.get(
        base,
        (
            "runtime_dependent",
            "No known built-in provider block; run --check-tempdir to verify runtime behavior.",
        ),
    )
    return {
        "provider": provider,
        "provider_family": base,
        "direct_tempdir_tests": status,
        "recommended_mechanism": "oksoko verify-readonly" if status == "blocked_by_provider_sandbox" else "direct_or_verify_readonly",
        "detail": detail,
    }


def check_auditor_tempdir_capability(
    *,
    cwd: Path,
    logs_dir: Path,
    python_exe: str | None = None,
    prefer_os_sandbox: bool = True,
    allow_network: bool = False,
    timeout_seconds: float = 15.0,
    provider: str | None = None,
) -> dict[str, Any]:
    """Run a real tempfile.TemporaryDirectory() + file write probe in the isolated runner."""
    exe = python_exe or sys.executable
    receipt = run_readonly_verification(
        repo_path=cwd,
        argv=[exe, "-B", "-c", _TEMPDIR_PROBE_CODE],
        logs_dir=logs_dir,
        timeout_seconds=timeout_seconds,
        allow_network=allow_network,
        prefer_os_sandbox=prefer_os_sandbox,
    )
    probe_json: dict[str, Any] = {}
    for line in reversed(receipt["stdout_tail"].splitlines()):
        text = line.strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                probe_json = json.loads(text)
                break
            except json.JSONDecodeError:
                pass
    tempdir_ok = bool(receipt["ok"] and probe_json.get("ok") is True)
    result: dict[str, Any] = {
        "direct_tempdir_tests": "supported" if tempdir_ok else "blocked_by_sandbox",
        "ok": tempdir_ok,
        "isolation_mode": receipt["isolation_mode"],
        "network_isolated": receipt["network_isolated"],
        "source_integrity_ok": receipt["source_integrity_ok"],
        "tmp_parent_mode": probe_json.get("tmp_parent_mode"),
        "exit_code": receipt["exit_code"],
        "detail": (
            "Representative tempfile.TemporaryDirectory() + file write probe succeeded without mutating source tree."
            if tempdir_ok
            else (receipt["stderr_tail"].strip() or "Temp-dir write probe failed.")
        ),
    }
    if provider:
        result["provider_policy"] = probe_provider_tempdir_policy(provider)
    return result


def _canonical_receipt_digest(payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    encoded = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def run_readonly_verification(
    *,
    repo_path: Path,
    argv: list[str],
    logs_dir: Path,
    timeout_seconds: float = 600.0,
    allow_network: bool = False,
    prefer_os_sandbox: bool = True,
    receipt_path: Path | None = None,
    env_overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute an offline verification command read-only and emit a tamper-evident receipt."""
    if not argv:
        raise ValueError("argv must not be empty")
    resolved = repo_path.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"Repository path is not a directory: {resolved}")

    head_sha = _git_head_sha(resolved)
    pre_tree_sha256 = compute_source_tree_digest(resolved)

    use_bwrap = False
    if prefer_os_sandbox:
        try:
            ProcessRunner.verify_readonly_sandbox()
            use_bwrap = True
        except PlatformUnsupportedError:
            use_bwrap = False

    started = time.monotonic()
    overrides = dict(env_overrides or {})
    overrides["PYTHONDONTWRITEBYTECODE"] = "1"

    if use_bwrap:
        isolation_mode = "linux_bwrap_ro_tmpfs"
        readonly_enforcement = "kernel_ro_bind"
        network_isolated = not allow_network
        runner = ProcessRunner(
            logs_dir=logs_dir,
            os_readonly_sandbox=True,
            sandbox_writable_tmpfs=True,
            sandbox_unshare_net=network_isolated,
        )
        proc_result = runner.run(
            argv,
            cwd=resolved,
            timeout_seconds=timeout_seconds,
            read_only=True,
            env_overrides=overrides,
        )
    else:
        isolation_mode = "isolated_tmpdir_tree_hash"
        readonly_enforcement = "end_state_tree_hash_only"
        network_isolated = False
        with tempfile.TemporaryDirectory(prefix="oksoko-ro-verify-") as tmpdir:
            try:
                os.chmod(tmpdir, 0o700)
            except OSError:
                pass
            overrides["TMPDIR"] = tmpdir
            overrides["TEMP"] = tmpdir
            overrides["TMP"] = tmpdir
            runner = ProcessRunner(logs_dir=logs_dir, os_readonly_sandbox=False)
            proc_result = runner.run(
                argv,
                cwd=resolved,
                timeout_seconds=timeout_seconds,
                read_only=True,
                env_overrides=overrides,
            )

    duration_seconds = round(time.monotonic() - started, 3)
    post_tree_sha256 = compute_source_tree_digest(resolved)
    source_integrity_ok = pre_tree_sha256 == post_tree_sha256

    stdout_redacted = redact_secrets(proc_result.stdout or "")
    stderr_redacted = redact_secrets(proc_result.stderr or "")

    receipt: dict[str, Any] = {
        "schema_version": "1",
        "oksoko_version": __version__,
        "repo_path": str(resolved),
        "head_sha": head_sha,
        "command": [redact_secrets(str(arg)) for arg in argv],
        "isolation_mode": isolation_mode,
        "readonly_enforcement": readonly_enforcement,
        "network_isolated": network_isolated,
        "pre_tree_sha256": pre_tree_sha256,
        "post_tree_sha256": post_tree_sha256,
        "source_integrity_ok": source_integrity_ok,
        "exit_code": proc_result.returncode,
        "timed_out": bool(proc_result.timed_out),
        "duration_seconds": duration_seconds,
        "ok": bool(proc_result.returncode == 0 and not proc_result.timed_out and source_integrity_ok),
        "stdout_tail": stdout_redacted[-_RECEIPT_TAIL_CHARS:],
        "stderr_tail": stderr_redacted[-_RECEIPT_TAIL_CHARS:],
    }
    receipt["receipt_sha256"] = _canonical_receipt_digest(receipt)

    if receipt_path is not None:
        out = receipt_path.resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out.with_suffix(out.suffix + ".tmp")
        fd = os.open(tmp_out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(receipt, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp_out, out)

    return receipt
