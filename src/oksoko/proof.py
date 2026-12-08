"""Compare final-message claims with structured, recorded check results."""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from oksoko.acceptance import AcceptanceReport

_CLAIM = re.compile(
    r"\b(?P<kind>(?:(?:unit|integration|end-to-end) )?tests?|builds?|lint(?:ing)?)"
    r"(?:[ :]+)(?:(?:has|have|was|were|all) +)*"
    r"(?P<verdict>did not pass|did not succeed|passed|succeeded|successful|clean|failed)\b",
    re.IGNORECASE,
)
_TEST_RESULT = re.compile(r"^\s*(?:OKSOKO_TEST_RESULT=|Worker-reported tests \(unverified\):)"
                          r"\s*(passed|failed)\s*$", re.IGNORECASE | re.MULTILINE)
_KINDS = frozenset({"test", "build", "lint"})
_VERDICTS = frozenset({"passed", "failed"})
_MAX_COMMANDS = 32
_NON_CHECK_FLAGS = frozenset({
    "-h", "--help", "--version", "--collect-only", "--co", "--showConfig", "--listTests",
    "--dry-run", "--no-run", "--if-present", "--passWithNoTests",
})


def extract_claims(final_output: str) -> list[dict[str, str]]:
    """Keep recognized claims only, without persisting arbitrary output text."""
    plain = re.sub(r"[`*_]", "", final_output)
    claims = []
    for match in _CLAIM.finditer(plain):
        category = match["kind"].lower()
        kind = "lint" if category.startswith("lint") else "build" if category.startswith("build") else "test"
        verdict = match["verdict"].lower()
        claims.append((kind, "failed" if verdict == "failed" or verdict.startswith("did not") else "passed"))
    claims.extend(("test", match[1].lower()) for match in _TEST_RESULT.finditer(final_output))
    return [{"kind": kind, "claimed": claimed} for kind, claimed in dict.fromkeys(claims)]


def _command_kind(argv: Sequence[str]) -> str | None:
    if not argv:
        return None
    tool = argv[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe").lower()
    args = tuple(argv[1:])
    if _NON_CHECK_FLAGS.intersection(args):
        return None
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", tool):
        while args and args[0] in {"-B", "-E", "-I", "-s", "-S", "-u"}:
            args = args[1:]
        if args[:2] in (("-m", "pytest"), ("-m", "unittest")):
            return "test"
        if args[:2] == ("-m", "build"):
            return "build"
        if args[:3] == ("-m", "ruff", "check"):
            return "lint"
    if tool in {"pytest", "vitest", "jest"}:
        return "test"
    if tool in {"flake8", "pylint", "eslint"} or (tool == "ruff" and args[:1] == ("check",)):
        return "lint"
    if tool in {"npm", "pnpm", "yarn", "bun"}:
        operation = args[1:2] if args[:1] in (("run",), ("run-script",)) else args[:1]
        if operation and operation[0] in _KINDS:
            return operation[0]
    if tool in {"cargo", "go", "make", "dotnet"} and args[:1] in (("test",), ("build",), ("lint",)):
        return args[0]
    if (tool, args[:1]) in {("cargo", ("clippy",)), ("golangci-lint", ("run",))}:
        return "lint"
    return None


def recorded_command(command: object, exit_code: object) -> dict[str, Any] | None:
    """Summarize one observed, simple CLI command without retaining its text."""
    if (type(exit_code) is not int or not 0 <= exit_code <= 125
            or not isinstance(command, str) or len(command) > 4096 or command.lstrip().startswith("#")):
        return None
    try:
        argv = shlex.split(command)
        # Codex renders its shell invocation as a quoted command string.
        body = argv[2] if (len(argv) == 3 and argv[0].rsplit("/", 1)[-1] in {"bash", "sh", "zsh"}
                          and argv[1] in {"-c", "-lc"}) else command
        if re.search(r"[;&|<>`$()!~\\\r\n]", body):
            return None
        kind = _command_kind(shlex.split(body))
    except ValueError:
        return None
    if kind is None:
        return None
    return {"kind": kind, "exit_code": exit_code}


def delivery_evidence(
    claims: list[dict[str, str]], commands: object, attempt_id: str,
    acceptance: AcceptanceReport | None, manifest_sha256: str,
) -> dict[str, Any]:
    """Prepare bounded journal evidence for a specific captured delivery."""
    evidence = []
    if isinstance(commands, (list, tuple)):
        for index, command in enumerate(commands[:_MAX_COMMANDS], 1):
            if (isinstance(command, dict) and isinstance(command.get("kind"), str)
                    and command["kind"] in _KINDS and type(command.get("exit_code")) is int):
                evidence.append({
                    "kind": command["kind"], "exit_code": command["exit_code"],
                    "source": "attempt", "attempt_id": attempt_id, "check_index": index,
                })
    if acceptance and acceptance.bound_to == manifest_sha256:
        digest = acceptance.digest()
        for index, result in enumerate(acceptance.results, 1):
            kind = _command_kind(result.argv)
            if kind and ((result.status == "passed" and result.exit_code == 0)
                         or (result.status == "failed" and result.exit_code not in (None, 0))):
                evidence.append({
                    "kind": kind, "exit_code": result.exit_code, "source": "acceptance",
                    "report_sha256": digest, "check_index": index,
                })
    return {"claims": claims, "evidence": evidence}


def summarize_proof(
    claims: Iterable[Mapping[str, Any]], evidence: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Mixed or absent results leave a category-level claim unverified."""
    records = [record for record in evidence if isinstance(record, Mapping)
               and type(record.get("exit_code")) is int]
    summary: dict[str, Any] = {
        "claims": [], "counts": {"verified": 0, "contradicted": 0, "unverified": 0},
    }
    for claim in claims:
        if not isinstance(claim, Mapping):
            continue
        kind, claimed = claim.get("kind"), claim.get("claimed")
        if not (isinstance(kind, str) and kind in _KINDS and isinstance(claimed, str) and claimed in _VERDICTS):
            continue
        references = [dict(record) for record in records if record.get("kind") == kind]
        verdicts = {"passed" if record["exit_code"] == 0 else "failed" for record in references}
        status = "unverified"
        if len(verdicts) == 1:
            status = "verified" if claimed in verdicts else "contradicted"
        summary["claims"].append({"kind": kind, "claimed": claimed, "status": status, "evidence": references})
        summary["counts"][status] += 1
    return summary
