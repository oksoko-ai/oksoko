"""Bind a source review to readings from its pinned managed attempt."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import shlex

from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES
from oksoko.council_decisions import object_pairs
from oksoko.context_bundle import read_context_file
from oksoko.git_utils import GitError, _run_git
from oksoko.platform import UnsafePathError
from oksoko.security import (
    SecurityError, contains_credential, contains_private_key_content, is_provider_config_path, is_sensitive_path,
    redact_data, redact_secrets,
)

MAX_SOURCE_BYTES = 64 * 1024
MAX_SOURCE_FILES = 24
SOURCE_OPTIONS = (
    "Choose smaller tracked text files or split the review into separate councils.",
    "Select reviewers that can provide full source-read receipts.",
    "For an ordinary review without verified source coverage, start a new council without the Source files line.",
)
SOURCE_PROMPT_VERSION = 2
# Version 2 proves the text that the model was shown. Older receipts have no version and prove only
# the output of the reading command.
SOURCE_EVIDENCE_VERSION = 2
# A reader that shows text to the model renders these formats instead of returning the file.
_RENDERED_SUFFIXES = (".ipynb", ".pdf")
_SOURCE_LABEL = re.compile(r"^\ufeff?[ \t]*Source[ \t]+files\b", re.IGNORECASE)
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
    if len(paths) > MAX_SOURCE_FILES:
        raise ValueError(f"K01 Source files limit is {MAX_SOURCE_FILES} files, {len(paths)} requested. "
                         + " ".join(SOURCE_OPTIONS))
    if len(lines) != 1 or not paths or len(paths) != len(set(paths)) or not all(map(_safe_relative, paths)):
        raise ValueError(f"Source files must list 1 to {MAX_SOURCE_FILES} distinct, non-sensitive "
                         "project-relative paths on one line.")
    # Saved review metadata uses paths as keys, where structured redaction also applies.
    metadata = dict.fromkeys(paths, "unverified")
    if redact_data(metadata) != metadata:
        raise ValueError("Source files must use paths that can be saved in review metadata.")
    return paths


def source_contract(version):
    """Return the Round 1 reading instructions. Saved councils keep the wording they started with."""
    if version is None:
        reading = "Use a separate tool call cat -- PATH for each file declared in Source files. "
    elif version != SOURCE_PROMPT_VERSION:
        raise ValueError("The council declares its sources in a way that this version of Oksoko does not know.")
    else:
        reading = (
            "Read every file declared in Source files completely, in a separate tool call for each file. "
            "If you have a Read tool, call it with only the file path; if the result is cut, continue with "
            "an offset until you have every line. Otherwise run cat -- PATH with no other command in that call, "
            "allow 10000 output tokens, and pass on the output text unchanged. "
            "A shortened, combined or summarized result does not count. "
            "Do this yourself, not through a subagent. "
        )
        reading += (
            "Your final answer must contain the SOURCE_REVIEW line of every declared source. Lines in earlier or "
            "interim messages are not saved. "
        )
    return reading + (
        "After a successful read, give one JSON line for that source with exactly these three keys: "
        'type, path, and observation. For example, {"type":"SOURCE_REVIEW","path":"PATH",'
        '"observation":"what the file establishes"}. Put counts and other details in the observation '
        "string. Do not add JSON keys. State any unavailable source honestly.\n"
    )


def source_preflight(paths, readers):
    """Describe the declared K01 contract without probing any provider."""
    limits = {name: min(MAX_SOURCE_BYTES, getattr(reader, "source_receipt_max_bytes", None) or MAX_SOURCE_BYTES)
              for name, reader in readers.items()}
    return {
        "contract": "K01", "declared_files": len(paths), "max_files": MAX_SOURCE_FILES,
        "max_source_bytes": MAX_SOURCE_BYTES, "reader_limits_bytes": limits,
        "effective_limit_bytes": min(limits.values(), default=MAX_SOURCE_BYTES),
        "missing_paths": [], "size_issues": [], "unavailable_reviewers": [], "options": list(SOURCE_OPTIONS),
    }


def pinned_sources(root, commit, paths, excludes, readers=(), *, preflight=None):
    """Read bounded, regular Git blobs, without relying on the mutable checkout.

    ``readers`` are the adapters whose reviewers must still read every source. A source that one of
    them can never show byte for byte stops the review before a provider is called. What a checkout does to the
    bytes is a separate question, which only a checkout can answer.
    """
    if len(paths) > MAX_SOURCE_FILES:
        raise ValueError(f"K01 Source files limit is {MAX_SOURCE_FILES} files. " + " ".join(SOURCE_OPTIONS))
    if not all(map(_safe_relative, paths)) or len(set(paths)) != len(paths):
        raise ValueError("Source files must list distinct, non-sensitive project-relative paths.")
    normalized_text = any(getattr(reader, "source_reads_normalize_text", False) for reader in readers)
    max_bytes = min((limit for reader in readers if (limit := getattr(reader, "source_receipt_max_bytes", None))),
                    default=None)
    sources = {}
    missing, size_issues = [], []
    limit = min(MAX_SOURCE_BYTES, max_bytes or MAX_SOURCE_BYTES)
    if preflight is not None:
        preflight.update(missing_paths=missing, size_issues=size_issues)
    for path in paths:
        parts = path.split("/")
        if any(is_sensitive_path("/".join(parts[:i]), excludes) for i in range(1, len(parts) + 1)):
            raise ValueError("A required source is excluded by the project security settings.")
        # The commit ID names the original objects, so a local replacement ref must not stand in for them.
        entry = _run_git(["--no-replace-objects", "ls-tree", "-z", commit, "--", f":(literal){path}"], root, text=False)
        mode, _, record = entry.stdout.partition(b"\t")
        fields = mode.split()
        if (entry.returncode or record != path.encode() + b"\0" or len(fields) != 3
                or fields[0] not in (b"100644", b"100755") or fields[1] != b"blob"):
            missing.append(path)
            continue
        oid = fields[2].decode("ascii")
        size = _run_git(["--no-replace-objects", "cat-file", "-s", oid], root)
        if size.returncode or not size.stdout.strip().isdigit():
            raise GitError("The pinned source size could not be verified.")
        if not 0 < int(size.stdout) <= limit:
            size_issues.append({"path": path, "bytes": int(size.stdout), "limit_bytes": limit})
            continue
        blob = _run_git(["--no-replace-objects", "cat-file", "blob", oid], root, text=False)
        if blob.returncode or len(blob.stdout) != int(size.stdout):
            raise GitError("The pinned source could not be verified.")
        if contains_private_key_content(blob.stdout):
            raise ValueError("A required source contains protected key material.")
        try:
            text = blob.stdout.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("A required source is not UTF-8 text.") from None
        if contains_credential(text):
            # The reviewers must receive the exact bytes, so nothing can be masked.
            raise ValueError("A required source contains what looks like a credential, for example an API token. "
                             "Remove it from the file or choose other sources.")
        if normalized_text and ("\r" in text or text.startswith("\ufeff")
                                or path.lower().endswith(_RENDERED_SUFFIXES)):
            raise ValueError("A selected reviewer cannot read a required source byte for byte: use UTF-8 text "
                             "with LF line endings and no byte order mark, or choose other reviewers.")
        sources[path] = sha256(blob.stdout).hexdigest()
    if missing or size_issues:
        issues = []
        if missing:
            issues.append("A required source is missing or not a regular tracked file at the pinned commit: "
                          + ", ".join(missing))
        for issue in size_issues:
            issues.append(f"{issue['path']} ({issue['bytes']} bytes) is outside the bounded required source "
                          f"range of 1 to {issue['limit_bytes']} bytes")
        raise ValueError("K01: " + ". ".join(issues) + ". " + " ".join(SOURCE_OPTIONS))
    return sources


def verify_checked_out_sources(directory, sources):
    """Compare the files that a reviewer will read with the pinned sources, before its CLI starts."""
    for path, digest in sources.items():
        try:
            data = read_context_file(directory, Path(path), MAX_SOURCE_BYTES)
        except (OSError, SecurityError, UnsafePathError):
            data = None
        if data is None or sha256(data).hexdigest() != digest:
            raise GitError(f"An isolated checkout does not hold the pinned bytes of required source {path!r}. Git attributes "
                           "or line-ending settings, a local replacement ref, or another file whose name differs only "
                           "in letter case can cause this.")


@dataclass(frozen=True)
class SourceRead:
    path_sha256: str
    content_sha256: str


def required_reads(sources):
    """Return the read that each pinned source needs, by path."""
    return {path: SourceRead(sha256(path.encode()).hexdigest(), digest) for path, digest in sources.items()}


def observed_source_read(command, output, status, exit_code):
    """Accept a narrow whole-file read only from a completed structured tool event."""
    if (status != "completed" or type(exit_code) is not int or exit_code != 0
            or not isinstance(command, str) or len(command) > 4096 or not isinstance(output, str)
            or not 0 < len(output) <= MAX_SOURCE_BYTES):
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
    if len(data) > MAX_SOURCE_BYTES:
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
    for path, read in required_reads(sources).items():
        state = "verified" if path in references else "read_without_report_reference"
        result[path] = state if read in proofs else "unverified"
    return dict(expected, sources=result, observed_read=bool(proofs), evidence_version=SOURCE_EVIDENCE_VERSION,
                status="verified" if all(state == "verified" for state in result.values()) else "unverified")
