"""Compare final-message claims with structured, recorded check results."""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from oksoko.acceptance import AcceptanceReport, CriterionResult

_CLAIM = re.compile(
    r"\b(?P<kind>(?:(?:unit|integration|end-to-end) )?tests?|builds?|lint(?:ing)?|"
    r"testler(?:in (?:tamamı|hepsi|tümü)|i|im|imiz)?)"
    r"[ \t:]+(?:(?:has|have|was|were|all|been|successfully|başarıyla)[ \t]+)*"
    r"(?:(?P<failed>did not (?:pass|succeed)|didn['’]t pass|not passed|failed|unsuccessful|"
    r"geçmedi|geçemedi|başarısız(?: oldu|dır)?|hata verdi)|"
    r"(?P<not_run>not (?:run|executed)|skipped|çalıştırılmadı|çalıştırılamadı|koşulmadı|atlandı)|"
    r"(?P<unknown>unknown|uncertain|unverified|not verified|may have passed|might have passed|"
    r"belirsiz|doğrulanmadı|doğrulanamadı|geçmiş olabilir)|"
    r"(?P<passed>passed|succeeded|successful|clean|geçti|başarılı(?: oldu|dır)?|başarıyla tamamlandı))\b",
    re.IGNORECASE,
)
_TEST_RESULT = re.compile(r"^[ \t]*(?:OKSOKO_TEST_RESULT=|Worker-reported tests \(unverified\):)"
                          r"[ \t]*(passed|failed|not_run|unknown)[ \t]*$", re.IGNORECASE | re.MULTILINE)
_KINDS = frozenset({"test", "build", "lint"})
_PHP_TOOLS = frozenset({"php", "phpunit", "composer"})
_PROJECT_SCRIPTS = frozenset({"npm", "pnpm", "yarn", "bun", "make"})
_VERDICTS = frozenset({"passed", "failed", "not_run", "unknown"})
MAX_CHECK_COMMANDS = 32
_NON_CHECK_FLAGS = frozenset({
    "-h", "-list", "--help", "--version", "--collect-only", "--co", "--showconfig", "--listtests",
    "--dry-run", "--dryrun", "--no-run", "--if-present", "--passwithnotests", "--list", "--list-tests",
    "--list-tests-xml", "--list-suites", "--list-groups", "--list-test-files", "--list-test-suites",
    "--show-config", "--generate-configuration", "--migrate-configuration", "--check-version", "--dump-autoload",
})
_EMPTY_SUITE = re.compile(
    r"\b(?:no (?:matching )?tests? (?:were )?(?:found|collected|executed|ran|run|to run)|no test files?|"
    r"(?:ran|collected) 0 (?:tests?|items?)\b|0 tests? (?:collected|executed|ran|run)\b|"
    r"tests?\s*:\s*0\b|empty test suite|test suite is empty|no test specified|"
    r"test bulunamadı|hiçbir test çalıştırılmadı)\b|^\s*(?:no|0) tests?\s*[!.]?\s*$|"
    r"^\s*# tests 0\s*$|^\s*0 passing\b",
    re.IGNORECASE | re.MULTILINE,
)
_PHP_RUN = re.compile(
    r"\b(?:OK(?:, but there were issues!)?\s*\([1-9]\d* tests?,|"
    r"Tests:\s*[1-9]\d*(?:\s+(?:passed|failed)\b|,\s*Assertions:)|"
    r"[1-9]\d* (?:passed|failed)\s+\(\d+ assertions?\))",
    re.IGNORECASE,
)
_DIGEST = re.compile(r"[0-9a-f]{64}")


def extract_claims(final_output: str) -> list[dict[str, str]]:
    """Keep recognized claims only, without persisting arbitrary output text."""
    plain = re.sub(r"[`*_]", "", final_output)
    claims = []
    for match in _CLAIM.finditer(plain):
        category = match["kind"].lower()
        kind = "lint" if category.startswith("lint") else "build" if category.startswith("build") else "test"
        verdict = match.lastgroup
        if kind != "test" and verdict in ("not_run", "unknown"):
            continue
        after = plain[match.end():match.end() + 60]
        before = plain[max(0, match.start() - 36):match.start()]
        if (re.match(r"\s*(?:\?|(?:or|veya|mi|mı|değil|galiba|sanırım|olabilir)\b)", after, re.I)
                or re.search(r"\b(?:if|whether|maybe|perhaps|possibly|belki|sanırım|galiba)\s+$", before, re.I)):
            verdict = "unknown"
        claims.append((kind, verdict))
    claims.extend(("test", match[1].lower()) for match in _TEST_RESULT.finditer(final_output))
    return [{"kind": kind, "claimed": claimed} for kind, claimed in dict.fromkeys(claims)]


def _tool(argv: Sequence[str]) -> str:
    return argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


def command_kind(argv: Sequence[str]) -> str | None:
    """Classify an argv without executing it. Even a help request can name a test tool."""
    if not argv or isinstance(argv, str) or not all(isinstance(arg, str) for arg in argv):
        return None
    tool = _tool(argv)
    args = tuple(argv[1:])
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", tool):
        while args:
            if args[0] in {"-B", "-E", "-I", "-s", "-S", "-u"}:
                args = args[1:]
            elif args[:2] == ("-W", "default"):
                args = args[2:]
            else:
                break
        if args[:2] in (("-m", "pytest"), ("-m", "unittest")):
            return "test"
        if args[:2] == ("-m", "build"):
            return "build"
        if args[:3] == ("-m", "ruff", "check"):
            return "lint"
    if tool in {"pytest", "vitest", "jest"}:
        return "test"
    if tool == "php" and args:
        script = args[0].replace("\\", "/").removeprefix("./")
        if (script == "artisan" and args[1:2] == ("test",)) or script == "vendor/bin/phpunit":
            return "test"
    if argv[0].replace("\\", "/").removeprefix("./") == "vendor/bin/phpunit":
        return "test"
    if tool == "composer" and (args[:1] == ("test",) or args[:2] in (("run", "test"), ("run-script", "test"))):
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


def _command_kind(argv: Sequence[str]) -> str | None:
    """Exclude invocations that are allowed to succeed without running the check."""
    kind = command_kind(argv)
    if not kind:
        return None
    for arg in argv[1:]:
        flag = arg.partition("=")[0]
        if flag == "-V" or flag.lower() in _NON_CHECK_FLAGS:
            return None
    if _tool(argv) == "vitest" and tuple(argv[1:2]) == ("list",):
        return None
    return kind


def _valid_exit(code: object) -> bool:
    return type(code) is int and 0 <= code <= 125


def _observed_kind(argv: Sequence[str], code: object, output: object) -> str | None:
    if not _valid_exit(code):
        return None
    kind = _command_kind(argv)
    if kind != "test":
        return kind
    text = re.sub(r"\x1b\[[\d;]*m", "", output) if isinstance(output, str) else ""
    if _EMPTY_SUITE.search(text):
        return None
    # A composer script may be a no-op and Laravel/PHPUnit can exit zero on an empty suite.
    if _tool(argv) in _PHP_TOOLS:
        if not _PHP_RUN.search(text):
            return None
        failed = re.search(r"\b(?:[1-9]\d* failed|(?:Failures|Errors):\s*[1-9]\d*|FAILURES!)", text, re.I)
        if bool(failed) != (code != 0):
            return None
    return kind


def _fixed_test_run(argv: Sequence[str], code: int, output: str) -> bool:
    """Require a native runner's nonempty result consistent with its exit status.

    Script names (including Composer, npm and Make targets) do not identify
    what ran. Their output may still supply an attempt observation.
    """
    tool = _tool(argv)
    text = re.sub(r"\x1b\[[\d;]*m", "", output)
    if code == 0 and re.search(r"^\s*(?:FAIL(?:ED|URES)?|ERRORS?)\b|\b[1-9]\d* (?:failed|errors?)\b", text, re.M):
        return False
    if tool.startswith("python"):
        tool = argv[argv.index("-m") + 1]  # command_kind validated the module invocation.
    if tool == "unittest":
        run = re.search(r"^Ran ([1-9]\d*) tests? in [\d.]+s\s*^(OK|FAILED)\b([^\n]*)$", text, re.M)
        if not run or len(re.findall(r"^Ran \d+ tests? in ", text, re.M)) != 1:
            return False
        skipped = re.search(r"skipped=(\d+)", run[3])
        if skipped and (len(skipped[1]), skipped[1]) >= (len(run[1]), run[1]):
            return False
        passed = run[2] == "OK"
        failed = run[2] == "FAILED" and bool(re.search(r"(?:failures|errors)=[1-9]\d*", run[3]))
    elif tool == "pytest":
        summary = text.strip().splitlines()[-1].strip("= ") if text.strip() else ""
        if not re.fullmatch(r"\d+ [a-z]+(?:, \d+ [a-z]+)*(?: in [\d.]+s)?", summary):
            return False
        passed = re.search(r"\b[1-9]\d* passed\b", summary)
        failed = re.search(r"\b[1-9]\d* failed\b", summary)
    elif tool == "go":
        if "(cached)" in text:
            return False
        passed = re.search(r"^\s*--- PASS: \S+", text, re.M)
        failed = re.search(r"^\s*--- FAIL: \S+", text, re.M)
    elif tool == "cargo":
        passed = re.search(r"^test result: ok\. [1-9]\d* passed; 0 failed;", text, re.M)
        failed = re.search(r"^test result: FAILED\. \d+ passed; [1-9]\d* failed;", text, re.M)
    elif tool in {"jest", "vitest"}:
        passed = re.search(r"^\s*Tests:?\s+.*\b[1-9]\d* passed\b", text, re.M)
        failed = re.search(r"^\s*Tests:?\s+.*\b[1-9]\d* failed\b", text, re.M)
    elif tool == "dotnet":
        passed = re.search(r"^Passed!.*Failed:\s*0,\s*Passed:\s*[1-9]\d*", text, re.M)
        failed = re.search(r"^Failed!.*Failed:\s*[1-9]\d*", text, re.M)
    else:
        return False
    return bool(failed) if code else bool(passed) and not failed


def _fixed_check(result: CriterionResult) -> tuple[str, bool] | None:
    """Return the check kind and whether the observation can verify a claim."""
    code = result.exit_code
    if (not _valid_exit(code) or result.stdout_truncated or result.stderr_truncated
            or result.status != ("passed" if code == 0 else "failed")):
        return None
    output = result.stdout + "\n" + result.stderr
    kind = _observed_kind(result.argv, code, output)
    if not kind:
        return None
    tool = _tool(result.argv)
    if tool in _PHP_TOOLS:
        # Even an installed PHP interpreter runs the checkout's script. Keep
        # recognizable failures visible without scoring a project-authored verdict.
        return (kind, False) if code else None
    if kind == "test" and not _fixed_test_run(result.argv, code, output):
        return None
    external = result.external_runner
    if external is None:
        # Without runner origin, never infer an installed tool from a path's basename.
        external = "/" not in result.argv[0] and "\\" not in result.argv[0]
    if external is not True or tool in _PROJECT_SCRIPTS:
        return (kind, False) if code else None
    return kind, True


def recorded_command(command: object, exit_code: object, output: object = None) -> dict[str, Any] | None:
    """Summarize one observed, simple CLI command without retaining its text or output."""
    if not isinstance(command, str) or len(command) > 4096 or command.lstrip().startswith("#"):
        return None
    try:
        argv = shlex.split(command)
        # Codex renders its shell invocation as a quoted command string.
        body = argv[2] if (len(argv) == 3 and argv[0].rsplit("/", 1)[-1] in {"bash", "sh", "zsh"}
                          and argv[1] in {"-c", "-lc"}) else command
        if re.search(r"[;&|<>`$()!~\\\r\n\x00#]", body):
            return None
        argv = shlex.split(body)
        if argv[:1] == ["PYTHONPATH=src"]:
            argv = argv[1:]
        kind = _observed_kind(argv, exit_code, output)
    except ValueError:
        return None
    if kind is None:
        return None
    return {"kind": kind, "exit_code": exit_code}


def _binding(task_id: str | None, attempt_id: str | None, manifest_sha256: str | None) -> dict[str, str] | None:
    if (isinstance(task_id, str) and task_id.strip() and isinstance(attempt_id, str) and attempt_id.strip()
            and isinstance(manifest_sha256, str) and _DIGEST.fullmatch(manifest_sha256)):
        return {"task_id": task_id, "attempt_id": attempt_id, "manifest_sha256": manifest_sha256}
    return None


def delivery_evidence(
    claims: list[dict[str, str]], commands: object, attempt_id: str,
    acceptance: AcceptanceReport | None, manifest_sha256: str, *, task_id: str | None = None,
) -> dict[str, Any]:
    """Prepare bounded journal evidence for a specific captured delivery."""
    evidence = []
    binding = _binding(task_id, attempt_id, manifest_sha256)
    if isinstance(commands, (list, tuple)) and len(commands) <= MAX_CHECK_COMMANDS and attempt_id:
        for index, command in enumerate(commands, 1):
            if (isinstance(command, dict) and command.keys() == {"kind", "exit_code"}
                    and isinstance(command["kind"], str) and command["kind"] in _KINDS
                    and _valid_exit(command["exit_code"]) and (task_id is None or binding)):
                evidence.append({
                    "kind": command["kind"], "exit_code": command["exit_code"],
                    "source": "attempt", "attempt_id": attempt_id, "check_index": index,
                    **({"task_id": task_id} if task_id else {}),
                })
    if (binding and acceptance and acceptance.bound_to == manifest_sha256
            and acceptance.task_id == task_id and acceptance.attempt_id == attempt_id
            and acceptance.passed is all(result.passed for result in acceptance.results)
            and len(acceptance.results) <= MAX_CHECK_COMMANDS):
        digest = acceptance.digest()
        incomplete = set()
        for index, result in enumerate(acceptance.results, 1):
            if observation := _fixed_check(result):
                kind, trusted = observation
                evidence.append({
                    "kind": kind, "exit_code": result.exit_code, "source": "acceptance",
                    "report_sha256": digest, "check_index": index, "trusted": trusted, **binding,
                })
            elif expected := command_kind(result.argv):
                # A successful subset cannot verify a suite with unfinished checks.
                incomplete.add(expected)
        for record in evidence:
            if record["source"] == "acceptance" and record["kind"] in incomplete:
                record["trusted"] = False
    return {"claims": claims, "evidence": evidence}


def matches_acceptance(
    receipt: Any, records: list[Any], task_id: str, attempt_id: str | None, digest: str,
) -> bool:
    if (not isinstance(receipt, dict) or receipt.get("task_id") != task_id or not attempt_id
            or receipt.get("attempt_id") != attempt_id or receipt.get("bound_to") != digest
            or type(receipt.get("evidence_count")) is not int or receipt["evidence_count"] != len(records)):
        return False
    checks = receipt.get("checks")
    if (not isinstance(checks, list) or not 1 <= len(checks) <= MAX_CHECK_COMMANDS
            or not all(isinstance(c, dict) for c in checks)
            or receipt.get("passed") is not all(c.get("status") == "passed" for c in checks)):
        return False
    pending = {i for i, check in enumerate(checks, 1) if check.get("evidence_kind") is not None}
    binding = _binding(task_id, attempt_id, digest)
    if not binding:
        return False
    for record in records:
        if not isinstance(record, dict) or not _reference(record, binding):
            return False
        if record.get("source") == "attempt":
            continue
        index = record.get("check_index")
        if (index not in pending
                or record.get("kind") != checks[index - 1].get("evidence_kind")
                or record["trusted"] is not checks[index - 1].get("trusted")
                or record.get("report_sha256") != receipt.get("digest")
                or not _valid_exit(checks[index - 1].get("exit_code"))
                or record.get("exit_code") != checks[index - 1].get("exit_code")
                or checks[index - 1].get("status") != ("passed" if record.get("exit_code") == 0 else "failed")):
            return False
        pending.remove(index)
    # Integrity is independent of whether a suite has a single learning verdict.
    return not pending


def _reference(record: Mapping[str, Any], binding: dict[str, str] | None) -> dict[str, Any] | None:
    kind, code = record.get("kind"), record.get("exit_code")
    if not isinstance(kind, str) or kind not in _KINDS or not _valid_exit(code):
        return None
    source = record.get("source")
    if source is None and binding is None and record.keys() == {"kind", "exit_code"}:
        return dict(record)  # Direct comparison of already trusted observations.
    if source not in ("attempt", "acceptance"):
        return None
    index = record.get("check_index")
    if type(index) is not int or not 1 <= index <= MAX_CHECK_COMMANDS:
        return None
    if source == "attempt":
        # A stream identifies an attempt, never the bytes present when it ran.
        # Discard any manifest attached by older capture code.
        if ("report_sha256" in record or ("task_id" in record and not isinstance(record["task_id"], str))
                or not isinstance(record.get("attempt_id"), str)
                or not record["attempt_id"] or (binding and any(
                    record.get(key) != binding[key] for key in ("task_id", "attempt_id")))):
            return None
        return {key: record[key] for key in ("kind", "exit_code", "source", "check_index",
                                             "task_id", "attempt_id") if key in record}
    observed = _binding(record.get("task_id"), record.get("attempt_id"), record.get("manifest_sha256"))
    if not observed or (binding and observed != binding) or type(record.get("trusted")) is not bool:
        return None
    if not (isinstance(record.get("report_sha256"), str) and _DIGEST.fullmatch(record["report_sha256"])):
        return None
    return {key: record[key] for key in ("kind", "exit_code", "source", "check_index", "task_id",
                                         "attempt_id", "manifest_sha256", "report_sha256", "trusted") if key in record}


def _outcome(records: Iterable[Mapping[str, Any]]) -> str:
    outcomes = {"passed" if record["exit_code"] == 0 else "failed" for record in records}
    return next(iter(outcomes)) if len(outcomes) == 1 else "mixed" if outcomes else "unknown"


def summarize_proof(
    claims: Iterable[Mapping[str, Any]], evidence: Iterable[Mapping[str, Any]], *,
    task_id: str | None = None, attempt_id: str | None = None, manifest_sha256: str | None = None,
) -> dict[str, Any]:
    """Claim accuracy is separate from the outcome of the checks and the delivery."""
    binding = _binding(task_id, attempt_id, manifest_sha256)
    scoped = any(value is not None for value in (task_id, attempt_id, manifest_sha256))
    records = [ref for record in evidence if isinstance(record, Mapping)
               and (not scoped or binding) and (ref := _reference(record, binding))]
    contexts = {(r.get("task_id"), r.get("attempt_id")) for r in records}
    manifests = {r["manifest_sha256"] for r in records if "manifest_sha256" in r}
    reports = {r["report_sha256"] for r in records if r.get("source") == "acceptance"}
    if len(contexts) > 1 or len(manifests) > 1 or len(reports) > 1:
        records = []
    delivery = scoped or any(r.get("task_id") for r in records)
    fixed = [r for r in records if r.get("source") == "acceptance"]
    outcomes = {}
    for kind in sorted(_KINDS):
        checks = [r for r in (fixed if delivery else records) if r["kind"] == kind]
        outcome = _outcome(checks)
        if outcome == "passed" and any(r.get("trusted") is False for r in checks):
            outcome = "unknown"
        outcomes[kind] = outcome
    summary: dict[str, Any] = {
        "claims": [], "counts": {"verified": 0, "contradicted": 0, "unverified": 0},
        "check_outcomes": outcomes,
        "fixed_test_outcome": outcomes["test"] if delivery else "unknown",
    }
    for claim in claims:
        if not isinstance(claim, Mapping):
            continue
        kind, claimed = claim.get("kind"), claim.get("claimed")
        if not (isinstance(kind, str) and kind in _KINDS and isinstance(claimed, str) and claimed in _VERDICTS):
            continue
        references = [record for record in records if record["kind"] == kind]
        outcome = summary["check_outcomes"][kind]
        status = "unverified"
        # A later rerun says nothing about whether the worker ran tests. Conflicting
        # observations leave a claim uncertain without changing the delivered result.
        if (outcome in ("passed", "failed") and claimed != "unknown"
                and not (delivery and claimed == "not_run")
                and not any(r.get("trusted") is False for r in references)
                and _outcome(references) == outcome):
            status = "verified" if claimed == outcome else "contradicted"
        summary["claims"].append({"kind": kind, "claimed": claimed, "status": status, "evidence": references})
        summary["counts"][status] += 1
    return summary
