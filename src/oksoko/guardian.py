"""Opt-in, offline inspection of registered project state."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Any

from oksoko.adapters.context import ProviderContextError, inspect_provider_project_paths
from oksoko.git_utils import GitError, inspect_git
from oksoko.models import ProjectRecord, TaskStatus, parse_iso
from oksoko.security import redact_data
from oksoko.store import StateStore


_MANIFEST_NAMES = frozenset({"pyproject.toml", "package.json", "requirements.txt", "Cargo.toml", "go.mod"})
_SKIP_DIRECTORIES = frozenset({".git", ".venv", "node_modules"})


def _inventory(root: Path, findings: list[dict[str, Any]]) -> list[str]:
    manifests = []

    def unreadable(error: OSError) -> None:
        findings.append({"kind": "manifest_inventory_unavailable", "path": error.filename})

    for directory, subdirs, filenames in os.walk(root, onerror=unreadable):
        subdirs[:] = sorted(set(subdirs) - _SKIP_DIRECTORIES)
        for name in sorted(_MANIFEST_NAMES.intersection(filenames)):
            path = Path(directory) / name
            if not path.is_symlink() and path.is_file():
                manifests.append(path.relative_to(root).as_posix())
    return sorted(manifests)


def _checkout_findings(root: Path, store: StateStore, project_id: str) -> list[dict[str, Any]]:
    try:
        current = inspect_git(root, local_only=True)
    except (GitError, OSError, TimeoutExpired) as exc:
        return [{"kind": "git_status_unavailable", "reason": str(exc)}]
    if not current.is_git_repo:
        return []

    checkpoint = store.get_latest_checkpoint(project_id)
    baseline = checkpoint.git_snapshot if checkpoint and checkpoint.git_snapshot.get("is_git_repo") else None
    files = sorted(current.dirty_files)
    previous_files = sorted(baseline.get("dirty_files", [])) if baseline else []
    changed = None if baseline is None else (
        current.is_dirty != baseline.get("is_dirty", False) or files != previous_files
    )
    if not current.is_dirty and not changed:
        return []
    return [{
        "kind": "dirty_working_tree" if current.is_dirty else "working_tree_changed_since_checkpoint",
        "dirty_files": files,
        "checkpoint_id": checkpoint.checkpoint_id if baseline else None,
        "checkpoint_dirty_files": previous_files,
        "changed_since_checkpoint": changed,
    }]


def inspect_project(
    store: StateStore, project: ProjectRecord, *, now: datetime | None = None,
    auth_profiles: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Return a redacted report using local observations and a single UTC timestamp."""
    checked = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    report: dict[str, Any] = {
        "status": "disabled",
        "checked_at": checked.isoformat().replace("+00:00", "Z"),
        "findings": [],
        "manifests": [],
    }
    if not project.guardian_enabled:
        return report

    root = Path(project.canonical_path)
    findings = store.inspect_stale_leases(project.project_id)
    for task in store.inspect_project_queue(project.project_id):
        task_id = task["task_id"]
        if task["status"] == TaskStatus.PAUSED_QUOTA.value:
            since = parse_iso(task["updated_at"])
            findings.append({
                "kind": "paused_quota", "task_id": task_id,
                "age_seconds": max(0, int((checked - since).total_seconds())) if since else None,
                "next_retry_at": task["next_retry_at"],
            })
        if task["status"] == TaskStatus.NEEDS_REVIEW.value:
            findings.append({"kind": "needs_review", "task_id": task_id})
        if task["status"] == TaskStatus.BLOCKED.value:
            findings.append({"kind": "blocked", "task_id": task_id})
        if (task["worktree_path"] and task["status"] not in (TaskStatus.LEASED.value, TaskStatus.RUNNING.value)
                and Path(task["worktree_path"]).is_dir()):
            findings.append({
                "kind": "retained_worktree", "task_id": task_id, "path": task["worktree_path"],
            })
        if task["deliverable_path"] and not task["delivery_applied"]:
            findings.append({
                "kind": "unapplied_deliverable", "task_id": task_id, "path": task["deliverable_path"],
            })

    default_home = Path.home().resolve()
    profiles = auth_profiles or {}
    for name in sorted(set(project.allowed_providers)):
        profile = profiles.get(name)
        provider = profile["provider"] if profile else name
        if provider not in ("claude", "codex", "agy"):
            continue
        try:
            config_root = Path(profile["config_root"]).resolve() if profile else None
            home = config_root if provider == "agy" and config_root is not None else default_home
            inspect_provider_project_paths(
                provider, root, home=home, project_root=root, user_root=config_root,
                isolated_user_root=config_root is not None,
            )
        except (ProviderContextError, OSError, RuntimeError) as exc:
            findings.append({"kind": "provider_context_blocked", "provider": name, "reason": str(exc)})

    findings.extend(_checkout_findings(root, store, project.project_id))
    report["manifests"] = redact_data(_inventory(root, findings), text_limit=4096)
    report["findings"] = redact_data(findings, text_limit=4096)
    report["status"] = "findings" if findings else "ok"
    return report
