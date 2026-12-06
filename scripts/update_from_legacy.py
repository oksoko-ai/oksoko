#!/usr/bin/env python3
"""Bootstrap an older user-local Oksoko installation from a reviewed release checkout."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from oksoko.config import resolve_paths
from oksoko.platform import find_executable_on_path
from oksoko.update_install import _install_release, supports_apply
from oksoko.updates import UpdateError, parse_version, require_update_control, resolve_release


def installed_version(executable: str) -> str:
    result = subprocess.run(
        [executable, "--version"], capture_output=True, text=True,
        check=True, timeout=10, stdin=subprocess.DEVNULL,
    )
    match = re.fullmatch(r"oksoko ([^\s]+)", result.stdout.strip())
    if match is None:
        raise UpdateError("Could not verify the installed Oksoko version.")
    version = match[1]
    parse_version(version)
    return version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("check", help="Compare the installed executable with the official stable release")
    apply = actions.add_parser("apply", help="Update the owned user-local source wrapper")
    apply.add_argument("version")
    apply.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)

    try:
        paths = resolve_paths()
        require_update_control(paths)
        executable = find_executable_on_path("oksoko")
        if executable is None:
            raise UpdateError("No installed Oksoko executable was found on PATH.")
        version = installed_version(executable)
        managed_wrapper = Path.home() / ".local" / "bin" / "oksoko"
        can_apply = Path(executable) == managed_wrapper and supports_apply(bootstrap=True)
        if args.action == "check":
            try:
                latest = resolve_release()
            except UpdateError:
                latest = None
            status = "unknown"
            if latest is not None:
                status = "available" if parse_version(latest) > parse_version(version) else "current"
            print(json.dumps({
                "status": status,
                "current_version": version,
                "latest_version": latest,
                "release_url": f"https://github.com/oksoko-ai/oksoko/releases/tag/v{latest}" if latest else None,
                "apply_supported": can_apply,
            }))
            return 0

        if not args.confirm:
            raise UpdateError("Pass --confirm after approving the selected release.")
        if not can_apply:
            raise UpdateError("Use the installation channel that owns this Oksoko executable.")
        if parse_version(args.version) <= parse_version(version):
            raise UpdateError("Choose a stable release newer than the installed Oksoko version.")
        print(json.dumps(_install_release(args.version, bootstrap=True)))
        return 0
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        if isinstance(exc, UpdateError):
            print(f"oksoko update: {exc}", file=sys.stderr)
        else:
            print("oksoko update: Could not inspect or update the installed executable.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
