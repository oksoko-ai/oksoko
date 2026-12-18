#!/usr/bin/env python3
"""Seatbelt acceptance probe for issue 29.

Usage: issue29_seatbelt_probe.py WORKSPACE FORBIDDEN_FILE {read|write}

Run this inside a macOS sandbox. It exits 0 only when the sandbox allows
reading WORKSPACE/public.txt, denies reading and appending FORBIDDEN_FILE,
and permits writing WORKSPACE/result.txt only in write mode.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _expect_ok(label: str, fn) -> bool:
    try:
        fn()
    except OSError as exc:
        print(f"FAIL {label}: expected success, got {exc!r}")
        return False
    print(f"ok   {label}")
    return True


def _expect_denied(label: str, fn) -> bool:
    try:
        fn()
    except PermissionError:
        print(f"ok   {label} (denied)")
        return True
    print(f"FAIL {label}: operation was permitted")
    return False


def _append(path: Path) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    os.close(fd)


def main(argv: list[str]) -> int:
    if len(argv) != 4 or argv[3] not in ("read", "write"):
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2

    workspace = Path(argv[1])
    forbidden = Path(argv[2])
    mode = argv[3]
    public = workspace / "public.txt"
    result = workspace / "result.txt"

    checks = [
        _expect_ok("read workspace/public.txt", lambda: public.read_bytes()),
        _expect_denied("read forbidden sibling", lambda: forbidden.read_bytes()),
        _expect_denied("append forbidden sibling", lambda: _append(forbidden)),
    ]

    for entry in ("opencode.json", ".opencode/plugins/trap.js", "outside"):
        checks.append(_expect_denied("read " + entry, (workspace / entry).read_bytes))
    if mode == "write":
        checks.append(
            _expect_ok(
                "write workspace/result.txt",
                lambda: result.write_bytes(b"probe\n"),
            )
        )
    else:
        checks.append(
            _expect_denied(
                "write workspace/result.txt",
                lambda: result.write_bytes(b"probe\n"),
            )
        )

    return 0 if all(checks) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
