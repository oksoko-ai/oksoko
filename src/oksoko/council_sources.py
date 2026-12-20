"""Bind a source review to readings from its pinned managed attempt."""

from dataclasses import dataclass
from hashlib import sha256
import re
import shlex

from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES
from oksoko.council_decisions import object_pairs
from oksoko.git_utils import GitError, _run_git
from oksoko.security import (
    contains_private_key_content, is_provider_config_path, is_sensitive_path, redact_data, redact_secrets,
)

_MAX_SOURCE_BYTES = 64 * 1024
_SOURCE_LABEL = re.compile(r"^[ \t]*Source[ \t]+files\b", re.IGNORECASE)
_SOURCE_LINE = re.compile(r"[ \t]*:[ \t]*(.*)")


def _safe_relative(path):
    return (isinstance(path, str) and 0 < len(path) <= 240
            and all(part not in ("", ".", "..") for part in path.split("/"))
            and all(ch.isalnum() or ch in "_./-" for ch in path)
            and not path.startswith("-")
            and not any(part.lower() == ".git" or is_sensitive_path(part, DEFAULT_SENSITIVE_EXCLUDES)
                        for part in path.split("/"))
            and not is_sensitive_path(path, DEFAULT_SENSITIVE_EXCLUDES)
            and not is_provider_config_path(path)
            and redact_secrets(path) == path)


def source_paths(brief):
    """Read the operator's explicit source contract independently of worker text."""
    lines = [(line, label.end()) for line in brief.splitlines() if (label := _SOURCE_LABEL.match(line))]
    if not lines:
        return ()
    line, end = lines[0]
    body = _SOURCE_LINE.fullmatch(line[end:])
    paths = tuple(p.strip(" \t") for p in body[1].split(",")) if body else ()
    if len(lines) != 1 or not paths or len(paths) > 24 or len(paths) != len(set(paths)) or not all(map(_safe_relative, paths)):
        raise ValueError("Source files must list distinct, non-sensitive project-relative paths.")
    # Saved review metadata uses paths as keys, where structured redaction also applies.
    metadata = dict.fromkeys(paths, "unverified")
    if redact_data(metadata) != metadata:
        raise ValueError("Source files must use paths that can be saved in review metadata.")
    return paths


def pinned_sources(root, commit, paths, excludes):
    """Read bounded, regular Git blobs, without relying on the mutable checkout."""
    sources = {}
    for path in paths:
        parts = path.split("/")
        if any(is_sensitive_path("/".join(parts[:i]), excludes) for i in range(1, len(parts) + 1)):
            raise ValueError("A required source is excluded by the project security settings.")
        entry = _run_git(["ls-tree", "-z", commit, "--", f":(literal){path}"], root, text=False)
        mode, _, record = entry.stdout.partition(b"\t")
        fields = mode.split()
        if (entry.returncode or record != path.encode() + b"\0" or len(fields) != 3
                or fields[0] not in (b"100644", b"100755") or fields[1] != b"blob"):
            raise ValueError("A required source is not a regular tracked file at the pinned commit.")
        oid = fields[2].decode("ascii")
        size = _run_git(["cat-file", "-s", oid], root)
        if size.returncode or not size.stdout.strip().isdigit() or not 0 < int(size.stdout) <= _MAX_SOURCE_BYTES:
            raise ValueError("A required source exceeds the bounded source-read contract or is empty.")
        blob = _run_git(["cat-file", "blob", oid], root, text=False)
        if blob.returncode or len(blob.stdout) != int(size.stdout):
            raise GitError("The pinned source could not be verified.")
        if contains_private_key_content(blob.stdout):
            raise ValueError("A required source contains protected key material.")
        sources[path] = sha256(blob.stdout).hexdigest()
    return sources


@dataclass(frozen=True)
class SourceRead:
    path_sha256: str
    content_sha256: str


def observed_source_read(command, output, status, exit_code):
    """Accept a narrow whole-file read only from a completed structured tool event."""
    if (status != "completed" or type(exit_code) is not int or exit_code != 0
            or not isinstance(command, str) or len(command) > 4096 or not isinstance(output, str)
            or not 0 < len(output) <= _MAX_SOURCE_BYTES):
        return None
    try:
        argv = shlex.split(command)
        if (len(argv) == 3 and argv[0] in ("sh", "bash", "zsh", "/bin/sh", "/bin/bash", "/bin/zsh")
                and argv[1] in ("-c", "-lc")):
            command = argv[2]
        if re.search(r"[;&|<>\x60$()!~\\\r\n]", command):
            return None
        argv = shlex.split(command)
        if len(argv) != 3 or argv[:2] not in (["cat", "--"], ["/bin/cat", "--"], ["/usr/bin/cat", "--"]):
            return None
        if not _safe_relative(argv[2]):
            return None
        data = output.encode("utf-8")
    except (ValueError, UnicodeError):
        return None
    if len(data) > _MAX_SOURCE_BYTES:
        return None
    return SourceRead(sha256(argv[2].encode()).hexdigest(), sha256(data).hexdigest())


def source_review(sources, output, proof, context, *, project, commit, task, attempt):
    """Validate source and report references after the managed result is durable."""
    expected = {"project_id": project, "base_commit": commit, "task_id": task,
                "attempt_id": attempt, "scope": "read_only"}
    proofs = set()
    if isinstance(proof, tuple) and context == expected and attempt:
        proofs = {item for item in proof if type(item) is SourceRead}
    references = set()
    for line in output.splitlines():
        if '"SOURCE_REVIEW"' not in line:
            continue
        pairs = object_pairs(line)
        if not pairs:
            continue
        row = dict(pairs)
        if (len(row) == len(pairs) and row.keys() == {"type", "path", "observation"}
                and row["type"] == "SOURCE_REVIEW" and isinstance(row["path"], str)
                and isinstance(row["observation"], str) and row["observation"].strip()):
            references.add(row["path"])
    result = {}
    for path, digest in sources.items():
        matched = SourceRead(sha256(path.encode()).hexdigest(), digest) in proofs
        result[path] = ("verified" if path in references else "read_without_report_reference") if matched else "unverified"
    return dict(expected, sources=result, observed_read=bool(proofs),
                status="verified" if all(state == "verified" for state in result.values()) else "unverified")
