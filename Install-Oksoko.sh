#!/bin/bash
# Run from a Linux file manager to install Oksoko for this user and open the panel.
set -euo pipefail

pause_on_error() {
  local status=$?
  if [ "${status}" -ne 0 ] && [ -t 0 ]; then
    printf '\nRead the message above, then press Return to close.\n'
    read -r || true
  fi
}
trap pause_on_error EXIT

SOURCE="$(CDPATH="" cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
"${SOURCE}/scripts/install.sh" --linux-panel
"${HOME}/.local/bin/oksoko" web open
