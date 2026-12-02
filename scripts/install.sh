#!/usr/bin/env bash
# Safe, idempotent user-local installer for Oksoko on Linux and macOS (Apple Silicon & Intel).
# Requires no sudo and never modifies existing AI CLI configs, OS services, or foreign binaries.
set -euo pipefail

if ! PYTHON_BIN="$(python3 -I -B -c '
import os, sys
if sys.version_info < (3, 11) or not sys.executable:
    raise SystemExit(1)
print(os.path.realpath(sys.executable))
' 2>/dev/null)" || [ ! -x "${PYTHON_BIN}" ]; then
  echo "Oksoko requires an executable Python 3.11 or newer" >&2
  exit 1
fi

REPO_ROOT="$(CDPATH="" cd -- "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="${HOME}/.local/bin"
TARGET="${BIN_DIR}/oksoko"
MARKER="# OKSOKO-MANAGED-WRAPPER"

# P2-11: Refuse to overwrite an existing target that was NOT created by Oksoko!
if [ -e "${TARGET}" ] || [ -L "${TARGET}" ]; then
  if [ -L "${TARGET}" ] || [ ! -f "${TARGET}" ] || [ "$(sed -n "2p" "${TARGET}" 2>/dev/null)" != "${MARKER}" ]; then
    echo "Refusing to overwrite existing non-Oksoko executable at ${TARGET}" >&2
    exit 1
  fi
fi

# Create OS-appropriate directories via PlatformAdapter using isolated Python (-I)
"${PYTHON_BIN}" -I -B -c '
import sys
sys.path.insert(0, sys.argv[1])
from oksoko.config import resolve_paths
from oksoko.state_ownership import preflight
try:
    paths = resolve_paths()
    paths.ensure_all()
    for root in preflight(paths):
        if root.classification == "mixed" or root.foreign_count:
            print(f"Oksoko state retains mixed contents at {root.path}", file=sys.stderr)
except (OSError, ValueError) as exc:
    raise SystemExit(f"Oksoko install refused: {exc}")
' "${REPO_ROOT}/src"

mkdir -p "${BIN_DIR}"
TMP_FILE="$(mktemp "${BIN_DIR}/.oksoko.XXXXXX")"
trap 'rm -f "${TMP_FILE}"' EXIT

"${PYTHON_BIN}" -I -B - "${TMP_FILE}" "${PYTHON_BIN}" "${REPO_ROOT}/src" <<'PY_WRAPPER'
import shlex
import sys
from pathlib import Path

file, interpreter, source = sys.argv[1:]
binary = shlex.quote(interpreter)
launcher = (
    "import sys; "
    "sys.version_info >= (3, 11) or sys.exit('Pinned Python is unsupported. Run install.sh again.'); "
    "sys.path.insert(0, sys.argv.pop(1)); sys.argv[0] = sys.argv.pop(1); "
    "from oksoko.cli import main; raise SystemExit(main())"
)
lines = [
    "#!/bin/sh",
    "# OKSOKO-MANAGED-WRAPPER",
    f"if [ ! -x {binary} ]; then",
    "  printf '%s\\n' 'Pinned Python is unavailable. Run install.sh again.' >&2",
    "  exit 127",
    "fi",
    f'exec {binary} -I -B -c {shlex.quote(launcher)} {shlex.quote(source)} "$0" "$@"',
]
Path(file).write_text("\n".join(lines) + "\n")
PY_WRAPPER
chmod 755 "${TMP_FILE}"
mv -f "${TMP_FILE}" "${TARGET}"
trap - EXIT

echo "Installed oksoko wrapper -> ${TARGET}"
printf 'Verify with "%s" --version and "%s" paths.\n' "${TARGET}" "${TARGET}"
