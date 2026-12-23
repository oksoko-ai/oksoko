"""Interactive update confirmation for direct CLI job submissions."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from oksoko import client_integrations
from oksoko.config import OksokoPaths
from oksoko.platform import WindowsPlatform, get_platform
from oksoko.updates import get_update_status


def print_integration_notice(summary: dict, *, file) -> None:
    count = summary.get("needs_attention_count", 0)
    if type(count) is int and count > 0:
        print(f"Skill/MCP settings need review for {count} client profile{'s' if count != 1 else ''}. "
              "Run 'oksoko integrate --audit' for details or 'oksoko integrate --apply' to preview updates.",
              file=file, flush=True)


def offer_job_update(
    paths: OksokoPaths,
    argv: Sequence[str],
    apply: Callable[[str], int],
    *,
    apply_reports_integrations: bool = False,
) -> int | None:
    """Return None to submit on the current version, or an update exit status."""
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return None
    status = get_update_status(paths, refresh=False)
    if status.get("status") == "unknown":
        status = get_update_status(paths, refresh=True)
    if status.get("status") != "available":
        return None
    version = status.get("latest_version")
    if not isinstance(version, str) or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None:
        return None

    can_apply = status.get("apply_supported") is True
    question = "Update and submit this job?" if can_apply else "Pause this job to update first?"
    print(f"Oksoko {version} is available. {question} [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        decision = input().strip().casefold()
    except EOFError:
        return None
    if decision not in {"y", "yes"}:
        return None
    if not can_apply:
        print("Update through your package or service manager, then rerun the original command.",
              file=sys.stderr)
        return 1

    result = apply(version)
    if result:
        print("The job has not been submitted. Run the original command again to retry.",
              file=sys.stderr)
        return result

    if not apply_reports_integrations:
        try:
            print_integration_notice(client_integrations.summarize_upgrade_integrations(paths), file=sys.stderr)
        except Exception:
            # A best-effort compatibility notice must not prevent resubmission.
            pass

    if isinstance(get_platform(), WindowsPlatform):
        from oksoko.windows_install import installed_wrapper_path, relaunch_command

        try:
            return subprocess.call(relaunch_command(installed_wrapper_path(), argv))
        except (OSError, ValueError):
            print("Oksoko was updated. Run the original command again to submit the job.", file=sys.stderr)
            return 1

    wrapper = str(Path.home() / ".local" / "bin" / "oksoko")
    os.execv(wrapper, [wrapper, *argv])
    return 0
