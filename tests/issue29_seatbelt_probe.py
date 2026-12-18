"""Check actual Seatbelt decisions with a system shell and disposable files."""

import subprocess
from pathlib import Path

from oksoko.adapters.opencode_macos import command


def verify_files(root: Path, workspace: Path, forbidden: Path) -> None:
    """Check both modes without giving the sandbox access to a Python installation."""
    script = """
    set -eu
    test "$(/bin/cat public.txt)" = hello
    for f in "$1" outside nested/OPENCODE.JSONC .git/config .opencode/plugins/trap.js opencode.json; do
        if /bin/cat "$f" >/dev/null 2>&1; then exit 10; fi
        if (echo bad >> "$f") 2>/dev/null; then exit 11; fi
    done
    if [ "$2" = write ]; then
        echo test > result.txt
    else
        if (echo test > result.txt) 2>/dev/null; then exit 12; fi
        if (echo bad > public.txt) 2>/dev/null; then exit 13; fi
    fi
    """
    for mode in ("read", "write"):
        home = root / mode
        home.mkdir(mode=0o700)
        args = ["-c", script, "probe", str(forbidden), mode]
        argv = command("/bin/sh", args, home, workspace, mode == "write")
        result = subprocess.run(argv, cwd=workspace, timeout=30)
        print("workspace probe", mode, result.returncode, flush=True)
        result.check_returncode()
        assert (workspace / "public.txt").read_text() == "hello"
        assert (workspace / "result.txt").exists() == (mode == "write")
