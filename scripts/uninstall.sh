#!/usr/bin/env bash
# Safe uninstaller for Oksoko on Linux and macOS. Never modifies user projects, other AI CLI configs, or foreign binaries.
set -euo pipefail

if ! python3 -I -B -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  echo "Oksoko requires Python 3.11+ (found: $(python3 --version 2>&1 || echo 'none'))" >&2
  exit 1
fi

REPO_ROOT="$(CDPATH="" cd -- "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET="${HOME}/.local/bin/oksoko"
MARKER="# OKSOKO-MANAGED-WRAPPER"
PURGE=0
DRY_RUN=0

for arg in "$@"; do
  case "$arg" in
    --purge-state) PURGE=1 ;;
    --dry-run) DRY_RUN=1 ;;
    *) echo "Unknown option: $arg" >&2; exit 1 ;;
  esac
done

if [ "${DRY_RUN}" -eq 1 ] && [ "${PURGE}" -ne 1 ]; then
  echo "--dry-run requires --purge-state" >&2
  exit 1
fi

if [ -e "${TARGET}" ] || [ -L "${TARGET}" ]; then
  # P2-11: Verify Oksoko owns TARGET before deleting!
  if [ -L "${TARGET}" ] || [ ! -f "${TARGET}" ] || [ "$(sed -n "2p" "${TARGET}" 2>/dev/null)" != "${MARKER}" ]; then
    echo "Refusing to remove non-Oksoko file at ${TARGET}" >&2
    exit 1
  fi
fi

if [ "${PURGE}" -eq 1 ]; then
  python3 -I -B -c '
import sys
sys.path.insert(0, sys.argv[1])
from oksoko.config import resolve_paths
from oksoko.state_ownership import purge_state
dry_run = sys.argv[2] == "1"
try:
    removed = purge_state(resolve_paths(), dry_run=dry_run)
except (OSError, ValueError) as exc:
    raise SystemExit(f"Oksoko state purge refused: {exc}")
action = "Would remove" if dry_run else "Removed"
for path in removed:
    print(f"{action} {path}")
if not removed:
    print("No Oksoko state to remove.")
' "${REPO_ROOT}/src" "${DRY_RUN}"
  if [ "${DRY_RUN}" -eq 1 ]; then
    printf 'Wrapper unchanged during dry-run: %s\n' "${TARGET}"
    exit 0
  fi
fi

if [ -f "${TARGET}" ]; then
  rm -f "${TARGET}"
  echo "Removed ${TARGET}"
else
  echo "${TARGET} was not present (nothing to remove)."
fi
