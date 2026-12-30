"""Read user notes and render separately persisted checkpoints."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Callable

from oksoko.models import CheckpointRecord
from oksoko.platform import WindowsPlatform, get_platform
from oksoko.security import SecurityError, ensure_secure_dir, redact_secrets

STATE_START = "<!-- OKSOKO:STATE_START -->"
STATE_END = "<!-- OKSOKO:STATE_END -->"
USER_START = "<!-- OKSOKO:USER_NOTES_START -->"
USER_END = "<!-- OKSOKO:USER_NOTES_END -->"

INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")


class MemoryConflictError(Exception):
    """Raised when a compare-and-swap update detects concurrent modification."""


def read_project_instructions(project_root: Path, max_chars_each: int = 8000) -> dict[str, str]:
    """Read existing project instruction files without modifying them."""
    found: dict[str, str] = {}
    for name in INSTRUCTION_FILES:
        try:
            raw = _read_literal_file(project_root, name, max_chars_each * 4)
            if raw is not None:
                found[name] = raw.decode("utf-8", errors="replace")[:max_chars_each]
        except (OSError, SecurityError):
            continue
    return found


def _read_literal_file(root: Path, name: str, byte_limit: int) -> bytes | None:
    platform = get_platform()
    with ExitStack() as directories:
        try:
            if isinstance(platform, WindowsPlatform):
                directories.enter_context(platform.pin_directory(root, private=False))
                path, root_fd = root / name, None
            else:
                root_fd = platform.open_directory(root)
                directories.callback(os.close, root_fd)
                path = name
        except (OSError, ValueError) as exc:
            raise SecurityError("Cannot open the project directory safely") from exc
        try:
            fd = platform.open_nofollow(path, os.O_RDONLY, dir_fd=root_fd, nonblocking=True, private=False)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise SecurityError("Cannot open the project file safely") from exc
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise SecurityError("Project file must be a regular, unaliased file")
            return source.read(byte_limit)


def render_checkpoint_markdown(cp: CheckpointRecord) -> str:
    """Render a structured, secret-redacted checkpoint block for `devam.md`."""
    def fmt_list(items: list[str], empty_label: str = "None") -> str:
        if not items:
            return f"- {empty_label}"
        return "\n".join(f"- {redact_secrets(str(item))}" for item in items)

    workers_str = ", ".join(cp.workers) if cp.workers else "none"
    git_branch = redact_secrets(cp.git_snapshot.get("branch") or "n/a")
    git_head = (cp.git_snapshot.get("head_sha") or "n/a")[:12]
    git_dirty = "yes" if cp.git_snapshot.get("is_dirty") else "no"
    dirty_files = cp.git_snapshot.get("dirty_files") or []
    dirty_line = f"{git_dirty} ({len(dirty_files)} file(s))" if dirty_files else git_dirty

    lines = [
        STATE_START,
        "## Latest Checkpoint (Managed by Oksoko)",
        "",
        f"- **Date (UTC):** {cp.created_at}",
        f"- **Checkpoint ID:** `{cp.checkpoint_id}`",
        f"- **Session ID:** `{cp.session_id}`",
        f"- **Director:** `{cp.director_provider}`",
        f"- **Workers:** {workers_str}",
        f"- **Git:** branch `{git_branch}`, HEAD `{git_head}`, dirty: {dirty_line}",
        "",
        "### Summary",
        redact_secrets(cp.summary),
        "",
        "### Completed",
        fmt_list(cp.completed_items),
        "",
        "### Pending",
        fmt_list(cp.pending_items),
        "",
        "### Decisions & Rationale",
        fmt_list(cp.decisions),
        "",
        "### Verification & Test Evidence",
        fmt_list(cp.test_evidence),
        "",
        "### Failed Attempts",
        fmt_list(cp.failed_attempts),
        "",
        "### Open Issues",
        fmt_list(cp.open_issues),
        "",
        "### Next Step",
        redact_secrets(cp.next_step),
        STATE_END,
    ]
    return "\n".join(lines)


def without_managed_blocks(notes: str) -> str:
    """Drop legacy checkpoint copies, including an incomplete trailing block."""
    if STATE_START not in notes:
        return notes
    kept = []
    managed = False
    for line in notes.splitlines(keepends=True):
        marker = line.strip(" \t\r\n")
        if marker == STATE_START:
            managed = True
        elif managed and marker == STATE_END:
            managed = False
            kept.append("\n")
        elif not managed:
            kept.append(line)
    return "".join(kept)


class DevamMemoryManager:
    """Combine literal project notes and a checkpoint without editing user files."""

    def __init__(
        self, locks_dir: Path,
        checkpoint_lookup: Callable[[Path], CheckpointRecord | None] | None = None,
        *, create: bool = True,
    ) -> None:
        self.locks_dir = locks_dir
        if create:
            self._ensure_locks_dir()
        self.checkpoint_lookup = checkpoint_lookup

    def _ensure_locks_dir(self) -> None:
        platform = get_platform()
        if isinstance(platform, WindowsPlatform):
            platform.ensure_private_directory(self.locks_dir, parents=True)
        else:
            ensure_secure_dir(self.locks_dir, 0o700)

    def _state_path(self, project_root: Path) -> Path:
        digest = hashlib.sha256(os.fsencode(project_root.resolve())).hexdigest()[:16]
        return self.locks_dir / f"devam-{digest}.md"

    MAX_NOTES_BYTES = 262_144

    @staticmethod
    def read_notes(project_root: Path) -> str:
        maximum = DevamMemoryManager.MAX_NOTES_BYTES
        raw = _read_literal_file(project_root, "devam.md", maximum + 1) or b""
        decoded = raw[:maximum].decode("utf-8", errors="replace")
        return decoded + "\n...[devam.md truncated by Oksoko]" if len(raw) > maximum else decoded

    def read_human_notes(self, project_root: Path) -> str:
        """Read notes for a prompt without replaying legacy managed checkpoint blocks."""
        notes = self.read_notes(project_root)
        return without_managed_blocks(notes).strip()

    @classmethod
    def merge_committed(cls, raw_notes: str, checkpoint: CheckpointRecord | None) -> tuple[str, str]:
        """Merge only the selected committed checkpoint into already-read notes."""
        notes = raw_notes
        if checkpoint is None or notes.count(STATE_START) != 1 or notes.count(STATE_END) != 1:
            notes = without_managed_blocks(notes)
        if checkpoint is not None:
            notes = cls._merge_preserving_user_content(notes, render_checkpoint_markdown(checkpoint))
        return notes, hashlib.sha256(notes.encode("utf-8")).hexdigest()

    def read_committed(self, project_root: Path, checkpoint: CheckpointRecord | None) -> tuple[str, str]:
        """Merge only the selected committed checkpoint, never a stale embedded copy."""
        return self.merge_committed(self.read_notes(project_root), checkpoint)

    def read(self, project_root: Path, *, checkpoint: CheckpointRecord | None = None) -> tuple[str, str]:
        if checkpoint is not None or self.checkpoint_lookup is not None:
            if checkpoint is None:
                checkpoint = self.checkpoint_lookup(project_root)
            return self.read_committed(project_root, checkpoint)
        notes = self.read_notes(project_root)
        state = self._state_path(project_root)
        if isinstance(platform := get_platform(), WindowsPlatform):
            try:
                fd = platform.open_nofollow(state, os.O_RDONLY)
            except FileNotFoundError:
                rendered = ""
            else:
                with os.fdopen(fd, encoding="utf-8") as source:
                    rendered = source.read().strip()
        else:
            rendered = state.read_text(encoding="utf-8").strip() if state.exists() else ""
        content = self._merge_preserving_user_content(notes, rendered) if rendered else notes
        return content, hashlib.sha256(content.encode("utf-8")).hexdigest()

    def write_checkpoint(
        self,
        project_root: Path,
        checkpoint: CheckpointRecord,
        *,
        expected_sha256: str | None = None,
        _pre_replace_hook=None,
    ) -> Path:
        """Persist the standalone manager's projection in private state."""
        if self.checkpoint_lookup is not None:
            raise RuntimeError("Managed checkpoints must be committed through the state store")
        self._ensure_locks_dir()
        target = self._state_path(project_root)
        lock_path = target.with_suffix(".lock")
        platform = get_platform()
        with ExitStack() as resources:
            if isinstance(platform, WindowsPlatform):
                resources.enter_context(platform.pin_directory(target.parent))
            fd = platform.open_nofollow(lock_path, os.O_CREAT | os.O_RDWR, nonblocking=True)
            lock = resources.enter_context(os.fdopen(fd, "r+b", buffering=0))
            info = os.fstat(lock.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not platform.verify_owned_path(lock_path, info)):
                raise SecurityError("Unsafe checkpoint lock")
            platform.lock_file(lock)
            try:
                _, current_hash = self.read(project_root)
                if expected_sha256 is not None and current_hash != expected_sha256:
                    raise MemoryConflictError("Project memory changed since it was read")
                fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".checkpoint-")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as output:
                        output.write(render_checkpoint_markdown(checkpoint) + "\n")
                        output.flush()
                        os.fsync(output.fileno())
                    if _pre_replace_hook is not None:
                        _pre_replace_hook()
                    if isinstance(platform, WindowsPlatform):
                        current = platform.lstat(Path(temporary))
                        if not platform.verify_owned_path(Path(temporary), current):
                            raise SecurityError("Unsafe checkpoint file")
                    os.replace(temporary, target)
                    if not isinstance(platform, WindowsPlatform):
                        directory = platform.open_directory(target.parent)
                        try:
                            os.fsync(directory)
                        finally:
                            os.close(directory)
                finally:
                    Path(temporary).unlink(missing_ok=True)
            finally:
                platform.unlock_file(lock)
        return target

    @staticmethod
    def _merge_preserving_user_content(existing: str, rendered_state: str) -> str:
        if not existing.strip():
            return (
                "# Project Memory (`devam.md`)\n\n"
                f"{USER_START}\n"
                "## User Notes\n\n"
                "_Manual notes here are always preserved by Oksoko._\n"
                f"{USER_END}\n\n"
                f"{rendered_state}\n"
            )

        start_idx = existing.find(STATE_START)
        end_idx = existing.find(STATE_END)
        if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
            before = existing[:start_idx].rstrip()
            after = existing[end_idx + len(STATE_END) :].lstrip("\n")
            parts = []
            if before:
                parts.append(before)
            parts.append(rendered_state)
            if after.strip():
                parts.append(after.rstrip())
            return "\n\n".join(parts) + "\n"

        # Existing free-form human devam.md without Oksoko markers: preserve 100% verbatim at top.
        return existing.rstrip() + "\n\n" + rendered_state + "\n"
