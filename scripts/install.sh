#!/usr/bin/env bash
# Safe, idempotent user-local installer for Oksoko on Linux and macOS (Apple Silicon & Intel).
# The desktop launchers opt in to registering the user panel service.
set -euo pipefail

MACOS_PANEL=0
LINUX_PANEL=0
HOST="$(uname -s 2>/dev/null || /usr/bin/uname -s)"
case "${1:-}" in
  "") ;;
  --macos-panel)
    if [ "${HOST}" != Darwin ]; then
      echo "The Oksoko double-click installer requires macOS." >&2
      exit 1
    fi
    MACOS_PANEL=1
    ;;
  --linux-panel)
    if [ "${HOST}" != Linux ]; then
      echo "The Oksoko Linux installer requires Linux." >&2
      exit 1
    fi
    LINUX_PANEL=1
    ;;
  *) echo "Unknown option: $1" >&2; exit 1 ;;
esac

PYTHON_BIN=""
python_diagnostic="No usable Python interpreter was found on PATH."
if [ "${MACOS_PANEL}" -eq 1 ] || [ "${LINUX_PANEL}" -eq 1 ]; then
  python_diagnostic="No usable Python interpreter was found."
fi

python_candidates() {
  # Include PATH matches shadowed by an older Python.
  type -aP python3 python3.14 python3.13 python3.12 python3.11 2>/dev/null || true
  if [ "${MACOS_PANEL}" -eq 1 ]; then
    printf '%s\n' /opt/homebrew/bin/python3 /usr/local/bin/python3 \
      /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 \
      /Library/Frameworks/Python.framework/Versions/3.*/bin/python3
  elif [ "${LINUX_PANEL}" -eq 1 ]; then
    printf '%s\n' "${HOME}/.local/bin/"python3{,.13,.12,.11}
  fi
}

check_python() {
  local candidate="$1" resolved_python
  [ -f "${candidate}" ] && [ -x "${candidate}" ] || return 1
  if resolved_python="$("${candidate}" -I -B -c '
import os, sys
if sys.version_info < (3, 11):
    raise SystemExit(42)
if not sys.executable:
    raise SystemExit(1)
print(os.path.realpath(sys.executable))
' 2>/dev/null)"; then
    if [[ "${resolved_python}" = /* && -f "${resolved_python}" && -x "${resolved_python}" ]]; then
      PYTHON_BIN="${resolved_python}"
      return 0
    fi
  elif [ "$?" -eq 42 ]; then
    python_diagnostic="A Python interpreter reported a version below 3.11."
  fi
  return 1
}

while IFS= read -r candidate; do
  if check_python "${candidate}"; then break; fi
done < <(python_candidates)

BREW=""
if [ "${MACOS_PANEL}" -eq 1 ]; then
  for candidate in "$(type -P brew || true)" /opt/homebrew/bin/brew /usr/local/bin/brew; do
    if [ -f "${candidate}" ] && [ -x "${candidate}" ]; then
      BREW="${candidate}"
      break
    fi
  done
  if [ -z "${PYTHON_BIN}" ] && [ -n "${BREW}" ]; then
    printf '%s' 'Oksoko requires Python 3.11 or newer. Install Python 3.12 with Homebrew? [y/N] '
    if read -r answer && [[ "${answer}" = [yY] || "${answer}" = [yY][eE][sS] ]]; then
      if "${BREW}" install python@3.12 && prefix="$("${BREW}" --prefix python@3.12)"; then
        check_python "${prefix}/bin/python3.12" || true
      fi
    fi
  fi
fi

if [ -z "${PYTHON_BIN}" ]; then
  echo "Oksoko requires an executable Python 3.11 or newer" >&2
  echo "${python_diagnostic}" >&2
  if [ "${HOST}" = Darwin ]; then
    echo 'Download Python for macOS at https://www.python.org/downloads/macos/ and run the Oksoko installer again.' >&2
  elif [ "${HOST}" = Linux ]; then
    echo 'Install Python 3.11 or newer through your Linux software center, then run the Oksoko installer again.' >&2
    echo 'On a restricted machine, ask your administrator for an approved Python or use a Python installed just for you. Put its Python executable in your personal bin folder (~/.local/bin) or add its folder to PATH, then rerun the installer. A personal install needs no sudo.' >&2
  fi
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
if [ "${LINUX_PANEL}" -eq 0 ]; then
  printf 'Verify with "%s" --version and "%s" paths.\n' "${TARGET}" "${TARGET}"
fi

if [ "${LINUX_PANEL}" -eq 1 ]; then
  CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
  DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
  [[ "${CONFIG_HOME}" = /* ]] || CONFIG_HOME="${HOME}/.config"
  [[ "${DATA_HOME}" = /* ]] || DATA_HOME="${HOME}/.local/share"
  UNIT="${CONFIG_HOME}/systemd/user/oksoko-panel.service"
  DESKTOP="${DATA_HOME}/applications/oksoko.desktop"
  SYSTEMD=0
  if command -v systemctl >/dev/null && systemctl --user show-environment >/dev/null 2>&1; then
    SYSTEMD=1
  fi
  "${PYTHON_BIN}" -I -B - "${DESKTOP}" "${UNIT}" "${SYSTEMD}" <<'PY_LINUX'
import os
import sys
import tempfile
from pathlib import Path

desktop, unit, systemd = sys.argv[1:]
marker = "# OKSOKO-MANAGED-PANEL\n"


def write_entry(path, content):
    path = Path(path)
    if path.is_symlink() or (path.exists() and (
        not path.is_file() or not path.read_text(encoding="utf-8").startswith(marker)
    )):
        raise SystemExit(f"Refusing to replace an existing non-Oksoko entry at {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        pending = Path(file.name)
        try:
            file.write(marker + content)
            file.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


# Expand HOME in a fixed, quoted command so desktop field codes cannot reinterpret it.
command = r'Exec=/bin/sh -c "exec \\"\\$HOME/.local/bin/oksoko\\" web open"'
write_entry(desktop, '[Desktop Entry]\nType=Application\nName=Oksoko\n'
            f'{command}\nTerminal=false\nCategories=Utility;\n')

if systemd == "1":
    # A graphical login's manager may have a shorter PATH than the installer.
    bin_dirs = [str(Path.home() / ".local/bin"), str(Path.home() / "bin")]
    bin_dirs.extend(path for path in os.get_exec_path() if os.path.isabs(path))
    environment = {"PATH": os.pathsep.join(dict.fromkeys(bin_dirs))}
    for key in ("OKSOKO_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        if value := os.environ.get(key):
            environment[key] = value
    unit_text = (
        '[Unit]\nDescription=Oksoko Local Panel\n\n[Service]\n'
        'ExecStart="%h/.local/bin/oksoko" web --port 8765\n'
        'WorkingDirectory=%h\nRestart=on-failure\nRestartSec=2\n'
    )
    for key, value in environment.items():
        value = value.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r')
        unit_text += f'Environment="{key}={value.replace("%", "%%")}"\n'
    write_entry(unit, unit_text + '\n[Install]\nWantedBy=default.target\n')
PY_LINUX
  if [ "${SYSTEMD}" -eq 1 ]; then
    if systemctl --user daemon-reload && systemctl --user enable oksoko-panel.service; then
      systemctl --user restart oksoko-panel.service ||
        echo 'Could not restart the Oksoko background panel. Trying to open it now.' >&2
    else
      echo 'Could not register the Oksoko background panel. Trying to open the local panel now.' >&2
    fi
  fi
fi

if [ "${MACOS_PANEL}" -eq 1 ]; then
  LABEL=io.oksoko.panel
  PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
  DOMAIN="gui/$(id -u)"
  mkdir -p "$(dirname "${PLIST}")"
  # Unregister the previous copy before replacing its configuration.
  if ! launchctl bootout "${DOMAIN}/${LABEL}" 2>/dev/null &&
      { [ ! -f "${PLIST}" ] || ! launchctl unload "${PLIST}" 2>/dev/null; } &&
      launchctl print "${DOMAIN}/${LABEL}" >/dev/null 2>&1; then
    echo "Could not unload the existing Oksoko panel LaunchAgent." >&2
    exit 1
  fi
  "${PYTHON_BIN}" -I -B - "${PLIST}" "${TARGET}" "${LABEL}" "${BREW}" <<'PY_PLIST'
import os
import plistlib
import sys
import tempfile
from pathlib import Path

plist, target, label, brew = sys.argv[1:]
home = Path.home()
bin_dirs = [str(home / ".local/bin"), str(home / "bin")]
if brew:
    bin_dirs.append(str(Path(brew).absolute().parent))
bin_dirs.extend(("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"))
environment = {"PATH": os.pathsep.join(dict.fromkeys(bin_dirs))}
for key in ("OKSOKO_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
    if value := os.environ.get(key):
        environment[key] = value
with tempfile.NamedTemporaryFile(dir=Path(plist).parent, prefix=".oksoko-panel-", delete=False) as file:
    pending = Path(file.name)
    try:
        plistlib.dump({
            "Label": label,
            "ProgramArguments": [target, "web", "--port", "8765"],
            "RunAtLoad": True,
            "KeepAlive": True,
            "EnvironmentVariables": environment,
            "WorkingDirectory": str(home),
        }, file)
        file.close()
        pending.replace(plist)
    finally:
        pending.unlink(missing_ok=True)
PY_PLIST
  if ! launchctl bootstrap "${DOMAIN}" "${PLIST}" && ! launchctl load "${PLIST}"; then
    echo "Could not start the Oksoko panel LaunchAgent." >&2
    exit 1
  fi
  printf 'Installed Oksoko panel LaunchAgent at %s\n' "${PLIST}"
fi
