"""Verified outcomes for comparable work, independent of routing and auth accounts."""

from __future__ import annotations

import json
import operator
import re
import sqlite3
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path

from oksoko.client_evidence import attempt_model_comparison, model_matches, reported_models
from oksoko.models import Mode, PermissionScope, Role
from oksoko.platform import WindowsPlatform, get_platform
from oksoko.proof import matches_acceptance, summarize_proof
from oksoko.verification import is_empty_answer

_VERIFIER_PRIORITY = {None: 0, "independent_agent": 1, "fixed_tests": 2, "owner": 3}
_PRIORITY_SQL = "CASE verifier WHEN 'owner' THEN 3 WHEN 'fixed_tests' THEN 2 WHEN 'independent_agent' THEN 1 ELSE 0 END"

_ANSWER_FORMAT = (
    r"(?:(?:only (?:return|write|give|show)|(?:return|write|give|show) only) the (?:result|answer)"
    r"|(?:sadece|yaln[ıi]zca) (?:sonucu|cevab[ıi]|yan[ıi]t[ıi]) (?:yaz(?:[ıi]n)?|ver(?:in)?))"
)
_INTEGER = r"[+-]?[0-9]{1,12}"
_INFIX_OPERATIONS = {"plus": "+", "arti": "+", "minus": "-", "eksi": "-",
                     "times": "*", "carpi": "*"}
_INTEGER_OPERATIONS = {"+": operator.add, "-": operator.sub, "*": operator.mul}
_NAMED_OPERATIONS = (
    (re.compile(
        rf"(?:yalnizca |sadece )?(?P<left>{_INTEGER}) (?:ile|ve) (?P<right>{_INTEGER}) "
        r"(?:toplami(?:nin sonucunu|ni) (?:tek sayi olarak )?(?:yaz|ver)|toplami (?:nedir|kac))",
        re.I,
    ), "+"),
    (re.compile(rf"add (?P<left>{_INTEGER}) (?:and|to) (?P<right>{_INTEGER})", re.I), "+"),
    (re.compile(rf"subtract (?P<right>{_INTEGER}) from (?P<left>{_INTEGER})", re.I), "-"),
    (re.compile(rf"multiply (?P<left>{_INTEGER}) (?:by|and) (?P<right>{_INTEGER})", re.I), "*"),
    (re.compile(rf"(?P<left>{_INTEGER}) (?:ile|ve) (?P<right>{_INTEGER})(?:['’](?:y?[iu]))? topla", re.I), "+"),
)
_INFIX = re.compile(
    rf"(?:(?:what is|calculate|hesapla) )?({_INTEGER})"
    rf"(?:[ \t]*([+*−×-])[ \t]*| ({'|'.join(_INFIX_OPERATIONS)}) )"
    rf"({_INTEGER})(?: kac(?: eder)?| (?:isleminin )?sonucu (?:nedir|kac))?",
)
_LITERAL = re.compile(
    r'(?:say|repeat|return|write|söyle|soyle|tekrarla|yaz)(?: exactly| aynen)? "([^\W_][\w ,.!?-]{0,79})"'
    r'|"([^\W_][\w ,.!?-]{0,79})" (?:aynen )?(?:yaz|söyle|soyle|tekrarla)', re.I,
)


def normalized_request(text: str) -> str:
    """Fold Turkish dotted I and accept unaccented Turkish keyboard input."""
    return text.casefold().translate(str.maketrans("ıöüğşç", "iougsc")).replace("\u0307", "")


def request_action(text: str) -> str:
    """Separate a standalone result-only directive from the action it formats."""
    action = re.sub(rf"^{_ANSWER_FORMAT}(?:[.!?:,]|\n|$)\s*", "", text.strip(), flags=re.I)
    return re.sub(rf"(?:[.!?,]\s*|\n\s*){_ANSWER_FORMAT}[.!]?$", "", action, flags=re.I)


@dataclass(frozen=True)
class SingleAnswer:
    kind: str
    expected: str


def single_answer(action: str) -> SingleAnswer | None:
    """Recognize fully specified chat answers and compute a verification value."""
    if len(action) > 160 or "\n" in action or "\r" in action:
        return None
    # An exclamation mark directly after an operand may denote a factorial.
    if re.search(r"[0-9]![.?!]*$", action):
        return None
    task = re.sub(r"^(?:please|lütfen|lutfen) ", "", action, flags=re.I).rstrip(".?!")
    if match := _LITERAL.fullmatch(task):
        return SingleAnswer("literal", match[1] or match[2])
    normalized = normalized_request(task)
    if match := _INFIX.fullmatch(normalized):
        left, symbol, word, right = match.groups()
        op = _INFIX_OPERATIONS[word] if word else symbol.translate(str.maketrans("×−", "*-"))
        return SingleAnswer("arithmetic", str(_INTEGER_OPERATIONS[op](int(left), int(right))))
    for pattern, op in _NAMED_OPERATIONS:
        if match := pattern.fullmatch(normalized):
            return SingleAnswer("arithmetic", str(_INTEGER_OPERATIONS[op](int(match["left"]), int(match["right"]))))
    return None


def outcome_category(text: str, mode: str = "analysis") -> str:
    """Classify the requested deliverable. This hint never grants permissions."""
    action = request_action(text)
    if answer := single_answer(action):
        return f"{mode}:{answer.kind}"
    request = normalized_request(action)
    # Exclude prohibitions and references to fixes from imperative actions.
    action = re.sub(r"\b(review|analy[sz]e|explain|summari[sz]e|test|inspect) (?:the |a )?"
                    r"(?:(?:proposed|schema|database|login) ){0,3}(?:fix|change|patch|update|report)\b",
                    r"\1", request)
    action = re.sub(
        r"\b(?:do not|don't|never|without|no|avoid|how to|propose a|suggest a)"
        r"\s+(?:making\s+)?(?:fix(?:es|ing)?|changes?|changing|implement(?:ing)?|edit(?:ing)?|write|modify|update)\b",
        " ", action,
    )

    def has(pattern: str) -> bool:
        return bool(re.search(r"\b(?:" + pattern + r")\b", action))

    docs = has(r"readme(?:\.md)?|docs?|documentation|belge\w*|dokuman\w*|kilavuz\w*")
    schema = has(r"schema|sema(?:si\w*|yi|da|ya)?|migrations?|migrate|backfill|"
                 r"veri\w* (?:\w+ ){0,3}(?:tasi\w*|goc\w*)")
    change = has(r"add|create|write|update|change|alter|modify|implement|build|develop|remove|drop|rename|"
                 r"ekle(?:yin)?|olustur|yaz(?:in)?|guncelle|degistir|gelistir|kaldir|uygula")
    fix = has(r"fix|repair|resolve|correct|patch|duzelt(?:in|iniz)?|onar|gider(?:in)?|coz(?:un)?")
    review = has(r"review|inspect|audit|examine|check|denetle\w*|incele(?:me|yin)?|gozden gecir|kontrol et")
    analysis = has(r"analy[sz]e|analysis|investigate|diagnose|explain|analiz|arastir|acikla|neden")
    migration = has(r"migrate|backfill|tasi|schema change|sema degisikligi|veri tasima|data migration")
    comparison = has(r"compare|comparison|contrast|versus|vs|karsilastir\w*|kiyasla\w*")
    if schema and (change or (migration and not (review or analysis))):
        kind = "schema"
    elif (docs and (fix or change or has(r"edit|revise|rewrite|duzenle"))) or has(r"document|belgele"):
        kind = "documentation"
    elif fix:
        kind = "fix"
    elif has(r"tests?|testler\w*|testi|testini|specs?") and (
        has(r"write|add|create|generate|implement|cover|yaz(?:in|ma)?|ekle(?:yin)?|olustur|uret|test et")
        or re.match(r"^\s*(?:please )?test\b", action)
    ):
        kind = "test"
    elif not comparison and has(r"report|rapor|raporla(?:yin)?|bildir"):
        kind = "report"
    elif has(r"implement|develop|feature development|ozellik gelistir\w*|ozellik ekle"):
        kind = "feature"
    elif comparison:
        kind = "comparison"
    elif has(r"ozet\w*|summary|summari[sz]e"):
        kind = "summary"
    elif change:
        kind = "feature"
    elif review or (has("risks?") and not analysis):
        kind = "review"
    else:
        kind = "analysis"
    return f"{mode}:{kind}"


def director_scope(mode: Mode, scope: PermissionScope) -> PermissionScope:
    if mode == Mode.TEAM and scope == PermissionScope.WORKSPACE_WRITE:
        return PermissionScope.READ_ONLY
    return scope


_ATTEMPT = """
    FROM tasks t JOIN attempts a ON a.task_id = t.task_id
        AND a.session_id = t.session_id AND a.provider = t.assigned_provider
    JOIN attempt_attribution r ON r.attempt_id = a.attempt_id
"""
_COMPLETED = """
    WHERE t.status = 'succeeded' AND a.status = 'succeeded'
      AND a.launch_authorized = 1 AND a.launch_acknowledged = 1 AND a.completion_verified = 1
      AND a.finished_at IS NOT NULL AND a.error_kind = 'none'
      AND a.rowid = (SELECT MAX(last.rowid) FROM attempts last WHERE last.task_id = t.task_id)
"""

_LAUNCH = """
    (SELECT payload_json FROM events
     WHERE project_id = t.project_id AND task_id = t.task_id AND session_id = a.session_id
       AND event_type = 'attempt.started' ORDER BY event_id DESC LIMIT 1) AS launch
"""


def completed_attempt(connection: sqlite3.Connection, project_id: str, task_id: str) -> str:
    row = connection.execute(
        "SELECT a.attempt_id " + _ATTEMPT + _COMPLETED +
        " AND t.project_id = ? AND t.task_id = ? ORDER BY a.rowid DESC LIMIT 1", (project_id, task_id),
    ).fetchone()
    if not row:
        raise ValueError("A completed, acknowledged attempt in this project is required")
    return row[0]


def _object(raw: str | None) -> dict:
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _attribution(row: sqlite3.Row) -> dict | None:
    launch = _object(row["launch"])
    route = launch.get("routing", {})
    if launch.get("attempt_id") != row["attempt_id"] or not isinstance(route, dict):
        return None
    try:
        report = json.loads(row["report"] or "{}")
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(report, dict):
        return None
    for field in ("model", "reasoning_effort"):
        value = report.get(field)
        if value is not None and not isinstance(value, str):
            return None
        if value and value.lower() in {"unknown", "default", "auto"}:
            report[field] = None
    models = reported_models(report)
    _, warning = attempt_model_comparison(None, row["model"], report)
    return dict(reported_model=report.get("model"), reported_effort=report.get("reasoning_effort"),
                reported_models=json.dumps(models) if len(models) > 1 else None,
                model_warning=warning,
                registration=route.get("registration"))


def workflow_attempt(connection: sqlite3.Connection, task_id: str) -> dict | None:
    """Identify the exact completed launch and the dispatch that owns it, including after recovery."""
    row = connection.execute(
        """SELECT t.task_id, t.project_id, t.role, root.idempotency_key, a.attempt_id, a.provider,
                  COALESCE(a.output_summary, t.result_summary) AS answer,
                  a.model, a.effort, a.finished_at AS created_at, r.report,
                  (julianday(a.finished_at) - julianday(a.started_at)) * 86400 AS duration_seconds,
        """ + _LAUNCH + _ATTEMPT + """
        JOIN tasks root ON root.task_id = COALESCE(t.parent_task_id, t.task_id)
            AND root.project_id = t.project_id AND root.role = 'director' AND root.status = 'succeeded'
        """ + _COMPLETED + " AND t.task_id = ? AND t.permission_scope = 'chat_only'", (task_id,),
    ).fetchone()
    if row is None or is_empty_answer(row["answer"]) or (attribution := _attribution(row)) is None:
        return None
    return dict(row, **attribution)


def _fixed_tests(payload: dict, row: sqlite3.Row) -> bool | None:
    proof = payload.get("proof")
    digest = payload.get("manifest_sha256")
    if (payload.get("to") != "succeeded" or not isinstance(proof, dict)
            or not isinstance(proof.get("claims"), list) or not isinstance(proof.get("evidence"), list)):
        return None
    receipt, records = proof.get("acceptance"), proof["evidence"]
    if not matches_acceptance(receipt, records, row["task_id"], row["attempt_id"], digest):
        return None
    if any(r["trusted"] is not True for r in records if r["source"] == "acceptance" and r["kind"] == "test"):
        return None
    outcome = summarize_proof((), records, task_id=row["task_id"], attempt_id=row["attempt_id"],
                              manifest_sha256=digest)["fixed_test_outcome"]
    if outcome == "failed":
        return False
    # Earlier receipts only preserve evidence of an answer when a claim was extracted.
    answered = proof.get("answer_present", bool(proof["claims"]))
    return True if outcome == "passed" and receipt["passed"] and answered is True else None


def project_attempts(
    connection: sqlite3.Connection, project_id: str, category: str, role: str, scope: PermissionScope,
) -> list[dict]:
    """Read the latest owner decision or the completed delivery's bound fixed-test receipt."""
    reruns = {}
    for task_id, raw in connection.execute(
        """SELECT task_id, payload_json FROM events WHERE project_id = ?
           AND event_type = 'task.rerun_of' AND actor = 'oksoko.core'""", (project_id,),
    ):
        reruns[task_id] = _object(raw).get("original_task_id")
    rows = connection.execute(
        """SELECT t.task_id, COALESCE(t.parent_task_id, t.task_id) AS work_id, t.mode, t.permission_scope,
                  t.description, t.role, a.attempt_id, a.provider, a.model, a.effort, r.report,
                  a.finished_at AS created_at, e.payload_json, e.event_type,
                  (julianday(a.finished_at) - julianday(a.started_at)) * 86400 AS duration_seconds,
           """ + _LAUNCH + _ATTEMPT + """
           JOIN events e ON e.project_id = t.project_id AND e.task_id = t.task_id
           """ + _COMPLETED + """
           AND t.project_id = ? AND t.role = ?
           AND ((e.event_type = 'routing.verdict' AND e.actor = 'oksoko.user')
             OR (e.event_type = 'task.transitioned' AND e.session_id = a.session_id AND e.actor = a.provider
                 AND t.deliverable_path IS NOT NULL AND instr(e.payload_json, '"acceptance"') > 0))
           AND julianday(a.finished_at) >= julianday('now', '-60 days')
           ORDER BY (e.event_type = 'routing.verdict') DESC, e.event_id DESC""", (project_id, role),
    )
    samples = {}
    for row in rows:
        if row["attempt_id"] in samples:
            continue
        try:
            actual = PermissionScope(row["permission_scope"])
            if role == Role.DIRECTOR.value:
                actual = director_scope(Mode(row["mode"]), actual)
        except (ValueError, TypeError, RecursionError):
            continue
        if (actual != scope or not isinstance(row["description"], str) or not row["description"].strip()
                or outcome_category(row["description"]) != category or (attribution := _attribution(row)) is None):
            continue
        verdict = _object(row["payload_json"])
        if row["event_type"] == "routing.verdict":
            if verdict.get("attempt_id") != row["attempt_id"] or type(verdict.get("passed")) is not bool:
                continue
            verifier, passed = "owner", verdict["passed"]
        else:
            verifier, passed = "fixed_tests", _fixed_tests(verdict, row)
            if passed is None:
                continue
        work_id = row["work_id"]
        seen = set()
        while isinstance(work_id, str) and work_id in reruns and work_id not in seen:
            seen.add(work_id)
            work_id = reruns[work_id]
        if not isinstance(work_id, str) or work_id in seen:
            continue
        samples[row["attempt_id"]] = dict(row, category=category, work_id=work_id, verifier=verifier,
                                          verification=passed, **attribution)
    return list(samples.values())


@dataclass(frozen=True)
class WorkflowHistory:
    """Bind the claimed job to a synchronous routing lookup without changing the shared engine."""

    owner_scope: str | None
    project_id: str | None
    folder: dict | None

    @contextmanager
    def bind(self):
        token = _workflow_history.set(self)
        try:
            yield
        finally:
            _workflow_history.reset(token)


_workflow_history: ContextVar[WorkflowHistory | None] = ContextVar("workflow_history", default=None)


class OutcomeEvidence:
    def __init__(
        self,
        database: Callable[[], AbstractContextManager[sqlite3.Connection]],
        family_for: Callable[[str], str],
        *, include_legacy_local: bool = False,
    ) -> None:
        self._database = database
        self.family_for = family_for
        self._include_legacy_local = include_legacy_local

    @classmethod
    def read_only(cls, path: Path, family_for: Callable[[str], str]) -> OutcomeEvidence:
        @contextmanager
        def database():
            platform = get_platform()
            try:
                directory = platform.lstat(path.parent)
                info = platform.lstat(path)
                if (not stat.S_ISDIR(directory.st_mode)
                        or not platform.verify_private_path(path.parent, directory, 0o700)
                        or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or not platform.verify_private_path(path, info, 0o600)):
                    raise OSError("Unsafe outcome evidence database")
                if isinstance(platform, WindowsPlatform):
                    platform.verify_sqlite_sidecars(path)
            except ValueError as exc:
                raise OSError("Unsafe outcome evidence database") from exc
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
                connection.execute("PRAGMA query_only = ON")
                yield connection

        return cls(database, family_for, include_legacy_local=True)

    def record_verdict(
        self,
        connection: sqlite3.Connection,
        attempt_id: str,
        passed: bool,
        *,
        verifier: str | None = None,
        verifier_provider: str | None = None,
    ) -> None:
        """Record a verdict inside the caller's write transaction."""
        if type(passed) is not bool:
            raise ValueError("A verdict must be a boolean")
        if verifier not in _VERIFIER_PRIORITY:
            raise ValueError(f"Unknown outcome verifier: {verifier!r}")
        if verifier == "independent_agent":
            if not verifier_provider:
                raise ValueError("An independent verdict requires the verifier's provider")
        elif verifier_provider is not None:
            raise ValueError("An agent verifier requires an independent_agent verdict")

        row = connection.execute(
            "SELECT provider FROM panel_work_metrics WHERE attempt_id = ?", (attempt_id,),
        ).fetchone()
        if row is None:
            return
        if verifier_provider is not None and self.family_for(row[0]) == self.family_for(verifier_provider):
            raise ValueError("An agent family cannot verify its own output")
        connection.execute(
            f"""UPDATE panel_work_metrics SET verification = ?, verifier = ?
                WHERE attempt_id = ? AND (verification IS NULL OR ({_PRIORITY_SQL}) < ?
                    OR (verifier IS ? AND (verifier = 'owner' OR verification = 1)))""",
            (int(passed), verifier, attempt_id, _VERIFIER_PRIORITY[verifier], verifier),
        )

    def verified_attempts(
        self, category: str, role: str, *, project_id: str | None = None, folder: dict | None = None,
        owner_scope: str | None = None,
    ) -> list[dict]:
        """Match the workflow owner, project and complete folder identity before ranking."""
        workflow = _workflow_history.get()
        if workflow is not None:
            if (project_id != workflow.project_id or folder != workflow.folder
                    or (owner_scope is not None and owner_scope != workflow.owner_scope)):
                return []
            owner_scope = workflow.owner_scope
        if owner_scope is not None and (not owner_scope or not project_id or not folder):
            return []
        if folder is not None and (not folder or (folder.get("project_id") or None) != project_id):
            return []
        # Direct local launches can still use old verdicts that predate dispatch
        # tracking and have no workspace. Workflow lookups always match exactly.
        legacy = self._include_legacy_local and workflow is None and owner_scope is None and folder is None
        owner_project = project_id if owner_scope is not None else None
        workspace = project_id if owner_scope is None else None
        with self._database() as connection:
            connection.row_factory = sqlite3.Row
            connection.create_function("model_matches", 2, model_matches, deterministic=True)
            columns = {column[1] for column in connection.execute("PRAGMA table_info(panel_work_metrics)")}
            mixed = "AND m.reported_models IS NULL" if "reported_models" in columns else ""
            rows = connection.execute(
                f"""SELECT m.*, w.text AS description, w.folder
                   FROM panel_work_metrics m JOIN panel_work w ON w.id = m.work_id
                   LEFT JOIN panel_work_dispatches d ON d.work_id = m.work_id AND d.stage = m.stage
                   WHERE m.category = ? AND m.role = ? AND m.verification IS NOT NULL
                   AND (m.reported_model IS NULL OR m.model IS NULL OR model_matches(m.model, m.reported_model) = 1)
                   {mixed}
                   AND (m.reported_effort IS NULL OR m.effort IS NULL OR m.reported_effort = m.effort)
                   AND (d.work_id IS NULL OR (w.status IN ('succeeded', 'failed')
                        AND m.verifier IN ('owner', 'fixed_tests', 'independent_agent')))
                   AND julianday(m.created_at) >= julianday('now', '-60 days')
                   AND w.owner_scope IS ? AND w.owner_project_id IS ?
                   AND (w.folder IS NULL) = ?
                   AND (w.chat_workspace_id IS ? OR (w.chat_workspace_id IS NULL AND
                        (w.folder IS NOT NULL OR (? AND d.work_id IS NULL AND m.verifier IS NULL))))
                   ORDER BY m.provider, m.model, m.effort, m.attempt_id""",
                (category, role, owner_scope, owner_project, folder is None, workspace, legacy),
            )
            return [dict(row) for row in rows if folder is None or _object(row["folder"]) == folder]

    def lookup(
        self, category: str, role: str, *, by: tuple[str, ...] = ("agent", "model", "effort"),
        min_samples: int = 3, window_days: int = 60,
    ) -> dict[tuple[str | None, ...], tuple[float, float, int]]:
        """Return group keys mapped to (pass rate, mean seconds, distinct work count)."""
        if not by or len(set(by)) != len(by) or set(by) - {"agent", "model", "effort"}:
            raise ValueError("Group by distinct agent, model, or effort fields")
        if min_samples < 1 or window_days < 0:
            raise ValueError("min_samples must be positive and window_days must be nonnegative")
        since = datetime.now(timezone.utc) - timedelta(days=window_days)
        with self._database() as connection:
            connection.create_function("agent_family", 1, cache(self.family_for), deterministic=True)
            columns = {column[1] for column in connection.execute("PRAGMA table_info(panel_work_metrics)")}
            if not columns:
                return {}
            fields = {
                "agent": "agent_family(provider)",
                "model": "model" if "model" in columns else "NULL",
                "effort": "effort" if "effort" in columns else "NULL",
            }
            selection = ", ".join(f"{fields[field]} AS {field}" for field in by)
            groups = ", ".join(by)
            priority = _PRIORITY_SQL if "verifier" in columns else "0"
            connection.create_function("model_matches", 2, model_matches, deterministic=True)
            compatible = ""
            if {"model", "reported_model"} <= columns:
                compatible += " AND (reported_model IS NULL OR model IS NULL OR model_matches(model, reported_model) = 1)"
            if "reported_models" in columns:
                compatible += " AND reported_models IS NULL"
            if {"effort", "reported_effort"} <= columns:
                compatible += " AND (reported_effort IS NULL OR effort IS NULL OR reported_effort = effort)"
            rows = connection.execute(
                f"""WITH evidence AS (
                        SELECT {selection}, work_id, task_id, verification, duration_seconds, {priority} AS priority
                        FROM panel_work_metrics WHERE category = ? AND role = ? AND verification IS NOT NULL
                        AND work_id IN (SELECT id FROM panel_work WHERE owner_scope IS NULL
                            AND owner_project_id IS NULL AND chat_workspace_id IS NULL AND folder IS NULL)
                        AND julianday(created_at) BETWEEN julianday(?) AND julianday('now') {compatible}
                    ), ranked AS (
                        SELECT *, MAX(priority) OVER (PARTITION BY {groups}, work_id, task_id) AS strongest
                        FROM evidence
                    ), jobs AS (
                        SELECT {groups}, AVG(verification) AS success, AVG(duration_seconds) AS duration
                        FROM ranked WHERE priority = strongest GROUP BY {groups}, work_id
                    )
                    SELECT {groups}, AVG(success), AVG(duration), COUNT(*) FROM jobs
                    GROUP BY {groups} HAVING COUNT(*) >= ?""",
                (category, role, since.isoformat(), min_samples),
            )
            return {tuple(row[:-3]): (row[-3], row[-2], row[-1]) for row in rows}
