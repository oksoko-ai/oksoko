#!/bin/bash
# Oksoko v0.1 physical Apple Silicon Mac check. Read-only for your real setup:
# everything happens under a fresh temporary directory; no model turns, no sign-ins,
# nothing is written to your real ~/.local/bin, ~/.claude or ~/.codex.
# Usage: bash scripts/mac_live_check.sh <bundle-file | git checkout dir | git URL>
#   from a GitHub clone of release/0.1:  bash scripts/mac_live_check.sh "$PWD"
set -u
SOURCE="${1:?usage: bash scripts/mac_live_check.sh <bundle-file | git checkout dir | git URL>}"
BUNDLE_SHA=a827c85616d7248200e1a27a6f4cad5b2297ed2c45d4655667da8d761b059f36
BASE_COMMIT=e73660f
REPORT="$HOME/oksoko-mac-report.txt"
W="$(mktemp -d "${TMPDIR:-/tmp}/oksoko-mac.XXXXXX")"
exec > >(tee "$REPORT") 2>&1
step() { printf '\n== %s\n' "$*"; }
step "host"
date -u; uname -a; uname -m; sw_vers 2>/dev/null; sysctl -n machdep.cpu.brand_string 2>/dev/null
git --version
PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null && "$c" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' 2>/dev/null; then PY="$(command -v "$c")"; break; fi
done
if [ -z "$PY" ]; then echo "NO PYTHON >= 3.11 FOUND (install from python.org or Homebrew, then rerun)"; exit 2; fi
echo "python: $PY $("$PY" --version 2>&1) arch=$("$PY" -c 'import platform; print(platform.machine())')"
for alt in python3.11 python3.12 python3.13; do command -v "$alt" >/dev/null && echo "available: $alt $("$alt" --version 2>&1)"; done

step "source"
if [ -f "$SOURCE" ]; then
  ACTUAL_SHA="$(shasum -a 256 "$SOURCE" | cut -d' ' -f1)"; echo "bundle sha256 $ACTUAL_SHA"
  [ "$ACTUAL_SHA" = "$BUNDLE_SHA" ] && echo "SHA OK" || { echo "SHA MISMATCH"; exit 3; }
fi
SRC="$W/src"
git clone -q --branch release/0.1 "$SOURCE" "$SRC" || exit 3
echo "HEAD $(git -C "$SRC" rev-parse --short HEAD) $(git -C "$SRC" log -1 --format=%s)"
if git -C "$SRC" merge-base --is-ancestor "$BASE_COMMIT" HEAD; then echo "contains $BASE_COMMIT: yes"; else echo "does not contain $BASE_COMMIT"; exit 3; fi

step "full offline test suite ($PY)"
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
failed=0
run_suite() {
  local interpreter="$1" log="$2" status
  (cd "$SRC" && TMPDIR="$W" PYTHONPATH=src "$interpreter" -B -W default -m unittest discover -s tests -v) > "$log" 2>&1
  status=$?
  echo "$interpreter suite exit=$status (log: $log)"
  grep -E "^(Ran|OK|FAILED)" "$log"
  if [ "$status" -ne 0 ]; then
    failed=1
    awk '/^(FAIL|ERROR): / {show=1} /^Ran [0-9]+ tests/ {show=0} show' "$log"
  fi
}
run_suite "$PY" "$W/tests.log"
for alt in python3.11 python3.12 python3.13; do
  if command -v "$alt" >/dev/null && [ "$(command -v "$alt")" != "$PY" ]; then
    run_suite "$alt" "$W/tests-$alt.log"
  fi
done

step "platform identity (real macOS calls)"
(cd "$SRC" && PYTHONPATH=src "$PY" -I -c '
import os, sys; sys.path.insert(0, "src")
from oksoko.platform import get_platform
p = get_platform(); print(type(p).__name__)
print("start_id_self:", bool(p.process_start_id(os.getpid())))
print("own_group_alive:", p.is_process_group_alive(os.getpgrp()))
print("own_group_guard_refuses:", p.terminate_process_group(os.getpgrp(), grace_seconds=0.1) is False)
')

step "install / offline check / update / uninstall in a throwaway HOME"
TH="$W/home dir/o'k"
mkdir -p "$TH" "$W/python-bin" && ln -s "$PY" "$W/python-bin/python3" || exit 4
run() { env -i HOME="$TH" PATH="$W/python-bin:/usr/bin:/bin" LANG=en_US.UTF-8 "$@"; }
run bash "$SRC/scripts/install.sh"; echo "install exit=$?"
OK="$TH/.local/bin/oksoko"
run "$OK" --version; run "$OK" paths | head -8
P="$W/check/pro'ject"; mkdir -p "$P"
run env OKSOKO_HOME="$W/check/state" "$OK" --project "$P" --json init --workspace-type general_chat --allow claude,codex --auto-failover off --auto-resume off | grep project_id
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"mac","version":"0"}}}' '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | run env OKSOKO_HOME="$W/check/state" "$OK" --project "$P" mcp-serve --read-only | grep -o '"name": *"oksoko_[a-z_]*"' | sort -u
SRC2="$W/src 'two'"
if git clone -q --branch release/0.1 "$SOURCE" "$SRC2" &&
   run bash "$SRC2/scripts/install.sh" &&
   run "$PY" -I -B -c '
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from oksoko.adapters.context import is_managed_mcp_wrapper
raise SystemExit(0 if is_managed_mcp_wrapper(Path(sys.argv[2])) else 1)
' "$SRC2/src" "$OK" &&
   run "$OK" --version; then
  echo "update exit=0 (wrapper points to the replacement checkout)"
else
  echo "update failed"
  failed=1
fi
run bash "$SRC2/scripts/uninstall.sh"; echo "uninstall exit=$?"; [ -e "$OK" ] && echo "WRAPPER STILL PRESENT" || echo "wrapper removed"
[ -f "$W/check/state/data/state.db" ] || [ -n "$(find "$W/check/state" -name state.db 2>/dev/null)" ] && echo "state retained"

step "wheel build + clean venv install"
if "$PY" -m venv "$W/buildenv" && "$W/buildenv/bin/pip" install -q build 2>/dev/null; then
  "$W/buildenv/bin/python" -m build -w -o "$W/dist" "$SRC" > "$W/build.log" 2>&1; echo "build exit=$?"; ls "$W/dist"
  shasum -a 256 "$W"/dist/*.whl
  "$PY" -m venv "$W/clean" && "$W/clean/bin/pip" install -q "$W"/dist/*.whl && env -i HOME="$TH" PATH=/usr/bin:/bin "$W/clean/bin/oksoko" --version
  "$W/clean/bin/pip" show oksoko | grep -E "^(Version|Requires|Requires-Python)"
else
  echo "wheel step BLOCKED: could not install 'build' (network/pip unavailable)"
fi

step "done"
echo "report: $REPORT  (temp dir kept for inspection: $W)"
exit "$failed"
