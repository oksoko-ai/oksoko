#!/usr/bin/env python3
"""Export a reviewed commit as a fresh single-commit repository for public release.

The private history contains local handover notes and machine paths, so the
public repository starts from one new commit instead of the old history.

    python3 scripts/export_public_tree.py --out ../oksoko-public \
        --deny-file ~/.config/oksoko/public-deny.txt \
        --author "Oksoko Maintainers <maintainers@example.invalid>"

The deny file lists one regular expression per line (for example your login
name, host names or chat IDs). Keep it outside the repository. The export stops
if any kept file matches a deny pattern or a built-in personal-data pattern.
Nothing is pushed: add a remote and push only after reviewing the result.
"""

from __future__ import annotations

import argparse
import io
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

# Internal release-candidate reports, audits of private builds and planning notes.
DEFAULT_EXCLUDES = (
    "devam.md",
    "devam.oksoko-checkpoint.md",
    "STRATEGY.md",
    "V0.1_AUDIT.md",
    "GEMINI_INTEGRATION_REPORT.md",
    "ARCHITECTURAL_STABILIZATION_REPORT.md",
    "REMEDIATION_REPORT.md",
    "SECOND_REMEDIATION_REPORT.md",
    "FIFTH_REMEDIATION_REPORT.md",
    "TEST_REPORT.md",
    "RC4_CONSOLIDATION_REPORT.md",
    "RC5_STABILIZATION_REPORT.md",
    "RC6_STABILIZATION_REPORT.md",
    "RC7_STABILIZATION_REPORT.md",
    "RC8_STABILIZATION_REPORT.md",
    "RC8_VERIFICATION.txt",
    "RC9_CHANGES.md",
    "RC9_STABILIZATION_REPORT.md",
    "RC9_VERIFICATION.txt",
    "RC11_CHANGES.md",
    "RC11_STABILIZATION_REPORT.md",
    "RC11_VERIFICATION.txt",
    "audits/",
)

BUILTIN_PATTERNS = (
    r"/home/(?!(?:me|user|runner|alice|bob)\b)[a-z_][a-z0-9_-]*",
    r"/Users/(?!(?:me|user|runner|alice|bob)\b)[A-Za-z_][A-Za-z0-9_-]*",
    r"[A-Za-z0-9._%+-]+@(?!example\.(?:com|org|invalid)\b|users\.noreply\.github\.com\b)"
    r"[A-Za-z0-9-]+\.(?:com|net|org|io|dev|ai|me)\b",
    r"\b[a-z0-9-]+\.tail(?!12345\b)[0-9a-f]{4,}\.ts\.net\b",
)


def _run(args: list[str], cwd: Path, env: dict[str, str] | None = None) -> bytes:
    return subprocess.run(args, cwd=cwd, env=env, check=True, capture_output=True).stdout


def _excluded(path: str, excludes: tuple[str, ...]) -> bool:
    name = Path(path).name.lower()
    if name in {"devam.md", "devam.oksoko-checkpoint.md"}:
        return name in excludes
    return any(path == item or path == item.rstrip("/") or (item.endswith("/") and path.startswith(item))
               for item in excludes)


def _scan(root: Path, patterns: list[re.Pattern[str]]) -> list[str]:
    hits = []
    for path in sorted(p for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts):
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            for pattern in patterns:
                if pattern.search(line):
                    hits.append(f"{path.relative_to(root)}:{number}: matches {pattern.pattern!r}")
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path, help="new directory for the exported repository")
    parser.add_argument("--ref", default="HEAD", help="reviewed commit to export (default: HEAD)")
    parser.add_argument("--deny-file", type=Path, help="private file with one regular expression per line")
    parser.add_argument("--author", required=True, help='commit identity, for example "Name <email>"')
    parser.add_argument("--message", default="Initial public release of Oksoko")
    parser.add_argument("--keep", action="append", default=[], help="keep a path from the default exclude list")
    parser.add_argument("--scan-only", action="store_true", help="export and scan, but do not create a commit")
    args = parser.parse_args(argv)

    match = re.fullmatch(r"\s*(.+?)\s*<([^<>\s]+)>\s*", args.author)
    if not match:
        parser.error("--author must look like 'Name <email>'")
    repo = Path(_run(["git", "rev-parse", "--show-toplevel"], Path.cwd()).decode().strip())
    out = args.out.resolve()
    if out.exists():
        parser.error(f"{out} already exists; choose a new directory")
    if out.is_relative_to(repo):
        parser.error("--out must be outside the source repository")

    patterns = [re.compile(p) for p in BUILTIN_PATTERNS]
    if args.deny_file:
        for line in args.deny_file.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                patterns.append(re.compile(line.strip()))

    excludes = tuple(item for item in DEFAULT_EXCLUDES if item not in args.keep)
    archive = _run(["git", "archive", "--format=tar", args.ref], repo)
    out.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        members = [m for m in tar.getmembers() if not _excluded(m.name, excludes)]
        tar.extractall(out, members=members, filter="data")

    hits = _scan(out, patterns)
    if hits:
        print("Personal data patterns found; nothing was committed:", file=sys.stderr)
        for hit in hits:
            print(f"  {hit}", file=sys.stderr)
        return 1
    if args.scan_only:
        print(f"Exported {args.ref} to {out}; scan clean (no commit created).")
        return 0

    name, email = match.groups()
    env = {**os.environ, "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
           "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
    _run(["git", "init", "-q", "-b", "main"], out)
    _run(["git", "add", "-A"], out)
    _run(["git", "commit", "-q", "-m", args.message], out, env)
    print(f"Created {out} with one commit from {args.ref}. Review it, then add a remote and push.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
