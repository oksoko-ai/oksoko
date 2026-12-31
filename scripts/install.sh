#!/usr/bin/env bash
# Safe, idempotent user-local installer for Oksoko on Linux and macOS (Apple Silicon & Intel).
# The desktop launchers opt in to registering the user panel service.
set -euo pipefail
# The updater refuses directories that a group or other accounts can write to. Existing ones are only named below.
umask g-w,o-w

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

# Tell whether the target is free (0) or an Oksoko wrapper (1).
# P2-11: Refuse to overwrite an existing target that was NOT created by Oksoko!
target_is_free() {
  if [ ! -e "${TARGET}" ] && [ ! -L "${TARGET}" ]; then
    return 0
  fi
  if [ -L "${TARGET}" ] || [ ! -f "${TARGET}" ] || [ "$(sed -n "2p" "${TARGET}" 2>/dev/null)" != "${MARKER}" ]; then
    echo "Refusing to overwrite existing non-Oksoko executable at ${TARGET}" >&2
    exit 1
  fi
  return 1
}

TARGET_WAS_FREE=0
if target_is_free; then
  TARGET_WAS_FREE=1
fi

SYSTEMD=0
if [ "${LINUX_PANEL}" -eq 1 ] && command -v systemctl >/dev/null &&
    systemctl --user show-environment >/dev/null 2>&1; then
  SYSTEMD=1
fi

# Check the Panel entries and resolve the effective state before replacing the wrapper.
PANEL_STATE=$("${PYTHON_BIN}" -I -B - "${REPO_ROOT}/src" "${TARGET}" "${LINUX_PANEL}" "${SYSTEMD}" "${MACOS_PANEL}" <<'PY_INSTALL'
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

source, wrapper, linux_panel, systemd, macos_panel = sys.argv[1:]
sys.path.insert(0, source)
from oksoko.config import resolve_paths
from oksoko.state_ownership import preflight
from oksoko.update_install import permission_hint

marker = "# OKSOKO-MANAGED-PANEL\n"
state_keys = ("OKSOKO_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")


def read_entry(path):
    if path.is_symlink() or (path.exists() and
            (not path.is_file() or path.stat().st_uid != os.getuid())):
        raise ValueError(f"Refusing to replace an existing non-Oksoko entry at {path}")
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    if not content.startswith(marker):
        raise ValueError(f"Refusing to replace an existing non-Oksoko entry at {path}")
    return content


def make_directory(path):
    """Create a directory that only its owner can write to. The mode also limits a default ACL, unlike the umask."""
    if not path.is_dir():
        make_directory(path.parent)
        path.mkdir(mode=0o755, exist_ok=True)


def write_entry(path, previous, content):
    content = marker + content
    if previous == content:
        return
    make_directory(path.parent)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        pending = Path(file.name)
        try:
            file.write(content)
            file.close()
            if read_entry(path) != previous:
                raise ValueError(f"Panel entry changed during installation at {path}")
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def panel_entries(explicit):
    home = Path.home()
    relative_unit = Path("systemd/user/oksoko-panel.service")
    default_unit = home / ".config" / relative_unit
    unit = Path(explicit.get("XDG_CONFIG_HOME", home / ".config")) / relative_unit
    candidates = dict.fromkeys((unit, default_unit))
    entries = {path: content for path in candidates if (content := read_entry(path)) is not None}
    if not entries and Path(wrapper).exists() and systemd == "1":
        # The original XDG_CONFIG_HOME may exist only in the user manager's unit path.
        result = subprocess.run(
            ["systemctl", "--user", "show", "--property=FragmentPath", "--value", relative_unit.name],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0 and (fragment := result.stdout.rstrip("\n")):
            registered = Path(fragment)
            if (not registered.is_absolute() or tuple(registered.parts[-3:]) != relative_unit.parts
                    or (content := read_entry(registered)) is None):
                raise ValueError("Could not verify the registered Oksoko Panel unit")
            entries[registered] = content
    if len(entries) > 1:
        raise ValueError("Conflicting Oksoko Panel units: " + ", ".join(map(str, entries)))
    if entries:
        previous_unit, previous = next(iter(entries.items()))
        if "XDG_CONFIG_HOME" in explicit and previous_unit.resolve() != unit.resolve():
            raise ValueError(f"Oksoko Panel is already installed at {previous_unit}; "
                             "remove that registration before changing XDG_CONFIG_HOME")
        unit = previous_unit
    else:
        previous = None

    state = _unit_panel_state(previous) if previous is not None else {}
    if previous is None:
        installed = _panel_desktop_path(home)
        prior = read_entry(installed)
        if prior is not None:
            state = _desktop_panel_state(prior)
        if state and "XDG_DATA_HOME" in explicit:
            target = Path(explicit["XDG_DATA_HOME"]) / "applications/oksoko.desktop"
            if installed.resolve() != target.resolve():
                raise ValueError(f"Oksoko Panel is already installed at {installed}. "
                                 "Remove that registration before changing XDG_DATA_HOME.")
    state.update(explicit)
    desktop = Path(state.get("XDG_DATA_HOME", home / ".local/share")) / "applications/oksoko.desktop"
    previous_desktop = read_entry(desktop)
    if previous is None and desktop != installed and previous_desktop is not None:
        state = _desktop_panel_state(previous_desktop)
        state.update(explicit)
    return unit, previous, desktop, previous_desktop, state


try:
    state = {}
    if linux_panel == "1" or macos_panel == "1":
        from oksoko.web import (_checked_panel_state, _desktop_panel_state, _launch_agent_state,
                                _panel_desktop_path, _unit_panel_state)

        explicit = _checked_panel_state({key: value for key in state_keys
                                         if Path(value := os.environ.get(key, "")).is_absolute()})
        if linux_panel == "1":
            unit, previous, desktop, previous_desktop, state = panel_entries(explicit)
        else:
            plist = Path.home() / "Library/LaunchAgents/io.oksoko.panel.plist"
            if os.path.lexists(plist):
                state = _launch_agent_state(plist)
            state.update(explicit)
        os.environ.update(state)
    paths = resolve_paths()
    preflight(paths)  # A refused installation creates nothing.
    for directory in (Path(wrapper), paths.config_dir, paths.data_dir, paths.state_dir):
        make_directory(directory.parent)
    paths.ensure_all()
    for root in preflight(paths):
        if root.classification == "mixed" or root.foreign_count:
            print(f"Oksoko state retains mixed contents at {root.path}", file=sys.stderr)
    if hint := permission_hint():
        print(f"Warning:{hint}", file=sys.stderr)

    if linux_panel == "1":
        # Keep the same web open entry point used by the double-click installer.
        command = r'Exec=/bin/sh -c "exec \\"\\$HOME/.local/bin/oksoko\\" web open"'
        comment = ""
        if systemd == "1" or previous is not None:
            home = Path.home()
            bin_dirs = [str(home / ".local/bin"), str(home / "bin")]
            bin_dirs.extend(path for path in os.get_exec_path() if os.path.isabs(path))
            environment = {"PATH": os.pathsep.join(dict.fromkeys(bin_dirs)), **state}
            unit_text = (
                '[Unit]\nDescription=Oksoko Local Panel\n\n[Service]\n'
                'ExecStart="%h/.local/bin/oksoko" web --port 8765\n'
                'WorkingDirectory=%h\nRestart=on-failure\nRestartSec=2\n'
            )
            for key, value in environment.items():
                value = value.replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n').replace('\r', '\\r')
                unit_text += f'Environment="{key}={value.replace("%", "%%")}"\n'
            write_entry(unit, previous, unit_text + '\n[Install]\nWantedBy=default.target\n')
        elif state:
            comment = "# OKSOKO-STATE-ENV=" + json.dumps(state, separators=(",", ":")) + "\n"
            assignments = shlex.join(f"{key}={value}" for key, value in state.items())
            script = f'exec env {assignments} "$HOME/.local/bin/oksoko" web open'
            # Escape the Exec argument first, then the desktop file's string layer.
            quoted = "".join("\\" + c if c in '\\"$`' else c for c in script)
            quoted = quoted.replace("\\", "\\\\").replace("%", "%%")
            command = f'Exec=/bin/sh -c "{quoted}"'
        write_entry(desktop, previous_desktop, comment + '[Desktop Entry]\nType=Application\nName=Oksoko\n'
                    f'{command}\nTerminal=false\nCategories=Utility;\n')
    # Pass preflight results to the writers without exporting state to the caller.
    if macos_panel == "1":
        print(json.dumps(state))
    elif linux_panel == "1" and comment and "XDG_DATA_HOME" in state:
        print(json.dumps(state["XDG_DATA_HOME"]))
except (OSError, ValueError) as exc:
    raise SystemExit(f"Oksoko install refused: {exc}")
PY_INSTALL
)

mkdir -p "${BIN_DIR}"
TMP_FILE="$(mktemp "${BIN_DIR}/.oksoko.XXXXXX")"
trap 'rm -f "${TMP_FILE}"' EXIT

"${PYTHON_BIN}" -I -B - "${TMP_FILE}" "${PYTHON_BIN}" "${REPO_ROOT}/src" "${PANEL_STATE}" <<'PY_WRAPPER'
import shlex
import sys
from pathlib import Path

file, interpreter, source, desktop_data = sys.argv[1:]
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
if desktop_data.startswith('"'):
    lines.insert(2, "# OKSOKO-DESKTOP-DATA=" + desktop_data)
Path(file).write_text("\n".join(lines) + "\n")
PY_WRAPPER
chmod 755 "${TMP_FILE}"
# Another program can take the name while the installer runs. Only an Oksoko wrapper is replaced.
if [ "${TARGET_WAS_FREE}" -eq 0 ] && ! target_is_free; then
  mv -f "${TMP_FILE}" "${TARGET}"
else
  # One rename that replaces nothing. The wrapper never has two names, and it does not go into a directory.
  status=0
  "${PYTHON_BIN}" -I -B - "${REPO_ROOT}/src" "${TMP_FILE}" "${TARGET}" <<'PY_PUBLISH' || status=$?
import errno
import os
import sys
from pathlib import Path

source, pending, target = sys.argv[1:]
sys.path.insert(0, source)
from oksoko.git_utils import GitError, _restore_move

directory = Path(os.path.realpath(Path(target).parent))  # The bin directory can be a link.
try:
    _restore_move(directory, directory / Path(pending).name, directory / Path(target).name)
except FileExistsError:
    raise SystemExit(4)
except (GitError, OSError) as exc:
    if not os.path.lexists(pending):
        raise SystemExit(0)  # Only the flush after the rename failed.
    if isinstance(exc, GitError) or exc.errno in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP):
        raise SystemExit(3)
    raise SystemExit(f"Oksoko install refused: {exc}")
PY_PUBLISH
  case "${status}" in
    0) ;;
    3)
      # This system or file system has no such rename. Only a check directly before the move is left.
      if ! target_is_free; then
        echo "Refusing to overwrite the Oksoko wrapper that another installation put at ${TARGET}" >&2
        exit 1
      fi
      mv -f "${TMP_FILE}" "${TARGET}"
      ;;
    4)
      target_is_free || true  # It stops for another program.
      echo "Refusing to overwrite the Oksoko wrapper that another installation put at ${TARGET}" >&2
      exit 1
      ;;
    *) exit 1 ;;
  esac
fi
trap - EXIT

echo "Installed oksoko wrapper -> ${TARGET}"
if [ "${LINUX_PANEL}" -eq 0 ]; then
  printf 'Verify with "%s" --version and "%s" paths.\n' "${TARGET}" "${TARGET}"
fi

if [ "${SYSTEMD}" -eq 1 ]; then
  if systemctl --user daemon-reload && systemctl --user enable oksoko-panel.service; then
    systemctl --user restart oksoko-panel.service ||
      echo 'Could not restart the Oksoko background panel. Trying to open it now.' >&2
  else
    echo 'Could not register the Oksoko background panel. Trying to open the local panel now.' >&2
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
  "${PYTHON_BIN}" -I -B - "${PLIST}" "${TARGET}" "${LABEL}" "${BREW}" "${PANEL_STATE}" <<'PY_PLIST'
import json
import os
import plistlib
import sys
import tempfile
from pathlib import Path

plist, target, label, brew, state = sys.argv[1:]
home = Path.home()
bin_dirs = [str(home / ".local/bin"), str(home / "bin")]
if brew:
    bin_dirs.append(str(Path(brew).absolute().parent))
bin_dirs.extend(("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"))
environment = {"PATH": os.pathsep.join(dict.fromkeys(bin_dirs))}
environment.update(json.loads(state))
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

# Only the count leaves this read-only check. An unavailable audit is non-fatal.
if "${TARGET}" integrate --audit --json 2>/dev/null | "${PYTHON_BIN}" -I -B -c '
import json, sys
count = json.load(sys.stdin).get("needs_attention_count")
sys.exit(0 if type(count) is int and count > 0 else 1)
' 2>/dev/null; then
  printf "Run '%s integrate --audit' to review client Skill/MCP entries and decide whether to update them.\n" '"$HOME"/.local/bin/oksoko'
fi
