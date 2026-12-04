#!/bin/bash
# Oksoko physical Mac check for a reviewed local artifact. Read-only for your real setup:
# everything happens under a fresh temporary directory; no network, no model turns, no
# sign-ins, nothing is written to your real ~/.local/bin, ~/.claude, ~/.codex or Oksoko state.
#
# Usage:
#   bash scripts/mac_live_check.sh [--sha256 HEX] <oksoko-*.whl | local checkout dir>
#
#   <oksoko-*.whl>        a wheel you already built and reviewed; installed with
#                         pip --no-index --no-deps into a throwaway virtual environment.
#   <local checkout dir>  a reviewed source checkout; copied, tested offline, and installed
#                         with scripts/install.sh into a throwaway HOME.
#   --sha256 HEX          optional expected SHA-256 of the wheel (also OKSOKO_EXPECTED_SHA256).
#
# Nothing is cloned or downloaded. The report is written to $OKSOKO_MAC_REPORT
# (default: ~/oksoko-mac-report.txt).
set -u

usage() { echo "usage: bash scripts/mac_live_check.sh [--sha256 HEX] <oksoko-*.whl | local checkout dir>" >&2; exit 2; }
EXPECTED_SHA="${OKSOKO_EXPECTED_SHA256:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --sha256) [ $# -ge 2 ] || usage; EXPECTED_SHA="$2"; shift 2 ;;
    -h|--help) usage ;;
    --) shift; break ;;
    -*) usage ;;
    *) break ;;
  esac
done
[ $# -eq 1 ] || usage
ARTIFACT="$1"
case "$ARTIFACT" in
  *://*|*@*:*) echo "Supply a local artifact path; remote URLs are not fetched."; exit 2 ;;
esac
if [ -n "$EXPECTED_SHA" ] && ! printf '%s' "$EXPECTED_SHA" | grep -Eq '^[0-9a-f]{64}$'; then
  echo "--sha256 must be 64 lowercase hex characters"; exit 2
fi
if [ -f "$ARTIFACT" ]; then
  case "$ARTIFACT" in *.whl) KIND=wheel ;; *) echo "Unsupported artifact (expected a .whl file or a checkout directory)"; exit 2 ;; esac
elif [ -d "$ARTIFACT" ] && [ -f "$ARTIFACT/pyproject.toml" ] && [ -d "$ARTIFACT/src/oksoko" ]; then
  KIND=checkout
else
  echo "Artifact not found or not an Oksoko checkout: $ARTIFACT"; exit 2
fi
ARTIFACT="$(cd "$(dirname "$ARTIFACT")" && pwd)/$(basename "$ARTIFACT")"

REPORT="${OKSOKO_MAC_REPORT:-$HOME/oksoko-mac-report.txt}"
W="$(mktemp -d "${TMPDIR:-/tmp}/oksoko-mac.XXXXXX")"
exec > >(tee "$REPORT") 2>&1
step() { printf '\n== %s\n' "$*"; }
sha256() { if command -v shasum >/dev/null; then shasum -a 256 "$1" | cut -d' ' -f1; else sha256sum "$1" | cut -d' ' -f1; fi; }
failed=0

step "host"
date -u; uname -a; uname -m; sw_vers 2>/dev/null; sysctl -n machdep.cpu.brand_string 2>/dev/null
[ "$(uname -s)" = "Darwin" ] || echo "note: not macOS; results describe $(uname -s), not a Mac"
PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null && "$c" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' 2>/dev/null; then PY="$(command -v "$c")"; break; fi
done
if [ -z "$PY" ]; then echo "NO PYTHON >= 3.11 FOUND (install from python.org or Homebrew, then rerun)"; exit 2; fi
echo "python: $PY $("$PY" --version 2>&1) arch=$("$PY" -c 'import platform; print(platform.machine())')"
for alt in python3.11 python3.12 python3.13; do command -v "$alt" >/dev/null && echo "available: $alt $("$alt" --version 2>&1)"; done

step "artifact ($KIND)"
echo "path: $ARTIFACT"
if [ "$KIND" = wheel ]; then
  ACTUAL_SHA="$(sha256 "$ARTIFACT")"; echo "wheel sha256 $ACTUAL_SHA"
  if [ -n "$EXPECTED_SHA" ]; then
    [ "$ACTUAL_SHA" = "$EXPECTED_SHA" ] && echo "SHA OK" || { echo "SHA MISMATCH (expected $EXPECTED_SHA)"; exit 3; }
  else
    echo "no expected sha256 supplied; compare the value above with your review notes"
  fi
else
  [ -n "$EXPECTED_SHA" ] && echo "note: --sha256 applies to wheels only; ignored for a checkout"
  if git -C "$ARTIFACT" rev-parse --git-dir >/dev/null 2>&1; then
    echo "HEAD $(git -C "$ARTIFACT" rev-parse HEAD) $(git -C "$ARTIFACT" log -1 --format=%s)"
    if [ -n "$(git -C "$ARTIFACT" status --porcelain)" ]; then echo "working tree: DIRTY (uncommitted changes are included)"; else echo "working tree: clean"; fi
  else
    echo "not a git checkout; no revision recorded"
  fi
fi

export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
TH="$W/home dir/o'k"
mkdir -p "$TH" "$W/python-bin" && ln -s "$PY" "$W/python-bin/python3" || exit 4
run() { env -i HOME="$TH" PATH="$W/python-bin:/usr/bin:/bin" LANG=en_US.UTF-8 "$@"; }

if [ "$KIND" = checkout ]; then
  SRC="$W/src"
  mkdir -p "$SRC" && (cd "$ARTIFACT" && tar --exclude=./.git -cf - .) | (cd "$SRC" && tar -xf -) || exit 3

  step "full offline test suite"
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

  step "install / uninstall in a throwaway HOME"
  run bash "$SRC/scripts/install.sh"; echo "install exit=$?"
  OK="$TH/.local/bin/oksoko"
  IMPORT_PATH="$SRC/src"
else
  step "clean venv install (offline, no dependencies)"
  if "$PY" -m venv "$W/clean" && "$W/clean/bin/pip" install -q --no-index --no-deps "$ARTIFACT"; then
    echo "install exit=0"
    "$W/clean/bin/pip" show oksoko | grep -E "^(Name|Version|Requires|Requires-Python)"
  else
    echo "install FAILED"; failed=1
  fi
  OK="$W/clean/bin/oksoko"
  IMPORT_PATH=""
fi

step "offline checks"
if [ -x "$OK" ]; then
  S="$W/check/state"
  run "$OK" --version || failed=1
  run env OKSOKO_HOME="$S" "$OK" paths | head -8
  run env OKSOKO_HOME="$S" "$OK" setup check || failed=1
  P="$W/check/pro'ject"; mkdir -p "$P"
  run env OKSOKO_HOME="$S" "$OK" --project "$P" --json init --workspace-type general_chat --allow claude,codex \
    --auto-failover off --auto-resume off | grep project_id || failed=1
  printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"mac","version":"0"}}}' '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
    | run env OKSOKO_HOME="$S" "$OK" --project "$P" mcp-serve --read-only | grep -o '"name": *"oksoko_[a-z_]*"' | sort -u
  run env OKSOKO_HOME="$S" "$OK" --project "$P" --json integrate --dry-run > "$W/integrate.json" && echo "integrate dry-run: ok" || failed=1
  if run "$OK" web --help | grep -q -- "--remote-origin"; then echo "web --remote-origin: available"; else echo "web --remote-origin: MISSING"; failed=1; fi
  [ -n "$(find "$S" -name state.db 2>/dev/null)" ] && echo "throwaway state created under $S"
else
  echo "oksoko entry point missing at $OK"; failed=1
fi

step "platform identity (real host calls)"
PLATFORM_PY="$PY"; [ "$KIND" = wheel ] && PLATFORM_PY="$W/clean/bin/python"
run env PYTHONPATH="$IMPORT_PATH" "$PLATFORM_PY" -B -c '
import os
from oksoko.platform import get_platform
p = get_platform(); print(type(p).__name__)
print("start_id_self:", bool(p.process_start_id(os.getpid())))
print("own_group_alive:", p.is_process_group_alive(os.getpgrp()))
print("own_group_guard_refuses:", p.terminate_process_group(os.getpgrp(), grace_seconds=0.1) is False)
' || failed=1

if [ "$KIND" = checkout ]; then
  step "uninstall"
  run bash "$SRC/scripts/uninstall.sh"; echo "uninstall exit=$?"
  [ -e "$OK" ] && { echo "WRAPPER STILL PRESENT"; failed=1; } || echo "wrapper removed"

  step "wheel build (offline, optional)"
  if "$PY" -c 'import build, setuptools' 2>/dev/null; then
    "$PY" -m build -w --no-isolation -o "$W/dist" "$SRC" > "$W/build.log" 2>&1; echo "build exit=$?"
    for wheel in "$W"/dist/*.whl; do [ -f "$wheel" ] && echo "$(basename "$wheel") sha256 $(sha256 "$wheel")"; done
  else
    echo "skipped: 'build' and 'setuptools' are not installed for $PY (no network install attempted)"
  fi
fi

step "done"
echo "result: $([ "$failed" -eq 0 ] && echo PASS || echo FAIL)"
echo "report: $REPORT  (temp dir kept for inspection: $W)"
exit "$failed"
