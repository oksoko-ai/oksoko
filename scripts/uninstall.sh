#!/usr/bin/env bash
# Safe uninstaller for Oksoko on Linux and macOS. Never modifies user projects, other AI CLI configs, or foreign binaries.
set -euo pipefail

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

if [ "${PURGE}" -eq 1 ] &&
    ! python3 -I -B -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  echo "Oksoko state purge requires Python 3.11+ (found: $(python3 --version 2>&1 || echo 'none'))" >&2
  exit 1
fi

HOST="$(uname -s 2>/dev/null || /usr/bin/uname -s)"
if [ "${DRY_RUN}" -eq 0 ] && [ "${HOST}" = Darwin ]; then
  LABEL=io.oksoko.panel
  PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
  if [ -e "${PLIST}" ] || [ -L "${PLIST}" ]; then
    JOB="gui/$(id -u)/${LABEL}"
    if ! launchctl bootout "${JOB}" 2>/dev/null &&
        ! launchctl unload "${PLIST}" 2>/dev/null &&
        launchctl print "${JOB}" >/dev/null 2>&1; then
      echo "Could not unload the Oksoko panel LaunchAgent." >&2
      exit 1
    fi
    rm -f "${PLIST}"
    echo "Removed ${PLIST}"
  fi
fi

if [ "${DRY_RUN}" -eq 0 ] && [ "${HOST}" = Linux ]; then
  CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
  DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
  [[ "${CONFIG_HOME}" = /* ]] || CONFIG_HOME="${HOME}/.config"
  [[ "${DATA_HOME}" = /* ]] || DATA_HOME="${HOME}/.local/share"
  UNIT="${CONFIG_HOME}/systemd/user/oksoko-panel.service"
  DESKTOP="${DATA_HOME}/applications/oksoko.desktop"

  is_panel_entry() {
    [ ! -L "$1" ] && [ -f "$1" ] &&
      [ "$(sed -n '1p' "$1")" = '# OKSOKO-MANAGED-PANEL' ]
  }

  if is_panel_entry "${UNIT}"; then
    MANAGER=0
    if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
      MANAGER=1
      if ! systemctl --user stop oksoko-panel.service; then
        echo "Could not stop the Oksoko background panel." >&2
        exit 1
      fi
    fi
    if command -v systemctl >/dev/null; then
      systemctl --user --no-reload disable oksoko-panel.service 2>/dev/null || true
    fi
    # Also remove our enablement link when the user manager is offline.
    LINK="${CONFIG_HOME}/systemd/user/default.target.wants/oksoko-panel.service"
    if [ -L "${LINK}" ] && [ "${LINK}" -ef "${UNIT}" ]; then
      rm -f "${LINK}"
    fi
    rm -f "${UNIT}"
    if [ "${MANAGER}" -eq 1 ]; then
      systemctl --user daemon-reload
    fi
    echo "Removed ${UNIT}"
  fi
  if is_panel_entry "${DESKTOP}"; then
    rm -f "${DESKTOP}"
    echo "Removed ${DESKTOP}"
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
