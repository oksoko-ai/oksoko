#!/bin/bash
# Double-click in Finder to install Oksoko for this user and open its panel.
set -euo pipefail

pause_on_error() {
  local status=$?
  if [ "${status}" -ne 0 ]; then
    printf '\nOksoko installation did not finish. Read the message above, then press Return to close.\n'
    read -r || true
  fi
}
trap pause_on_error EXIT

SOURCE="$(CDPATH="" cd -- "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
"${SOURCE}/scripts/install.sh" --macos-panel
"${HOME}/.local/bin/oksoko" web open
