"""Verified outcomes for comparable work, independent of routing and auth accounts."""

from __future__ import annotations

import json
import re
import sqlite3
import stat
from collections.abc import Callable
from contextlib import AbstractContextManager, closing, contextmanager
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path

from oksoko.models import Mode, PermissionScope, Role
from oksoko.platform import WindowsPlatform, get_platform

_VERIFIER_PRIORITY = {None: 0, "independent_agent": 1, "fixed_tests": 2, "owner": 2}
_PRIORITY_SQL = "CASE verifier WHEN 'owner' THEN 2 WHEN 'fixed_tests' THEN 2 WHEN 'independent_agent' THEN 1 ELSE 0 END"


def normalized_request(text: str) -> str:
    """Fold Turkish dotted I and accept unaccented Turkish keyboard input."""
    return text.casefold().translate(str.maketrans("ıöüğşç", "iougsc")).replace("\u0307", "")


def outcome_category(text: str, mode: str = "analysis") -> str:
    """Classify the requested deliverable. This hint never grants permissions."""
    request = normalized_request(text)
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
    elif has(r"report|rapor|raporla(?:yin)?|bildir"):
        kind = "report"
    elif has(r"implement|develop|feature development|ozellik gelistir\w*|ozellik ekle"):
        kind = "feature"
    elif has(r"compare|comparison|contrast|versus|vs|karsilastir\w*|kiyasla\w*"):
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
      AND a.finished_at IS NOT NULL
"""


def completed_attempt(connection: sqlite3.Connection, project_id: str, task_id: str) -> str:
    row = connection.execute(
        "SELECT a.attempt_id " + _ATTEMPT + _COMPLETED +
        " AND t.project_id = ? AND t.task_id = ? ORDER BY a.rowid DESC LIMIT 1", (project_id, task_id),
    ).fetchone()
    if not row:
        raise ValueError("A completed, acknowledged attempt in this project is required")
    return row[0]


def owner_attempts(connection: sqlite3.Connection, category: str, role: str, scope: PermissionScope) -> list[dict]:
    """Rebuild samples from the launch ledger. Only the latest owner verdict counts."""
    rows = connection.execute(
        """SELECT t.task_id, COALESCE(t.parent_task_id, t.task_id) AS work_id, t.mode, t.permission_scope,
                  t.description, t.role, a.attempt_id, a.provider, a.model, a.effort, r.report,
                  a.finished_at AS created_at, e.payload_json,
                  (julianday(a.finished_at) - julianday(a.started_at)) * 86400 AS duration_seconds
           """ + _ATTEMPT + """
           JOIN events e ON e.project_id = t.project_id AND e.task_id = t.task_id
           """ + _COMPLETED + """
           AND e.event_type = 'routing.verdict' AND e.actor = 'oksoko.user' AND t.role = ?
           AND julianday(a.finished_at) >= julianday('now', '-60 days')
           ORDER BY e.event_id DESC""", (role,),
    )
    samples = {}
    for row in rows:
        try:
            verdict = json.loads(row["payload_json"])
            report = json.loads(row["report"] or "{}")
            actual = PermissionScope(row["permission_scope"])
            if role == Role.DIRECTOR.value:
                actual = director_scope(Mode(row["mode"]), actual)
        except (ValueError, TypeError, RecursionError):
            continue
        if (actual != scope or not isinstance(row["description"], str) or not row["description"].strip()
                or outcome_category(row["description"]) != category
                or not isinstance(verdict, dict) or verdict.get("attempt_id") != row["attempt_id"]
                or type(verdict.get("passed")) is not bool or not isinstance(report, dict)):
            continue
        if any(row[field] and report.get(key) not in (None, row[field])
               for field, key in (("model", "model"), ("effort", "reasoning_effort"))):
            continue
        samples.setdefault(
            row["attempt_id"], dict(row, category=category, verifier="owner", verification=verdict["passed"]),
        )
    return list(samples.values())


class OutcomeEvidence:
    def __init__(
        self,
        database: Callable[[], AbstractContextManager[sqlite3.Connection]],
        family_for: Callable[[str], str],
    ) -> None:
        self._database = database
        self.family_for = family_for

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

        return cls(database, family_for)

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
                WHERE attempt_id = ? AND (verification IS NULL OR ({_PRIORITY_SQL}) <= ?)""",
            (int(passed), verifier, attempt_id, _VERIFIER_PRIORITY[verifier]),
        )

    def verified_attempts(self, category: str, role: str) -> list[dict]:
        """Read planned tuples only when the adapter did not contradict them."""
        with self._database() as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(
                """SELECT work_id, task_id, attempt_id, provider, category, role, model, effort, verification,
                          verifier, duration_seconds, tokens, created_at FROM panel_work_metrics
                   WHERE category = ? AND role = ? AND verification IS NOT NULL
                   AND julianday(created_at) >= julianday('now', '-60 days')
                   AND (reported_model IS NULL OR model IS NULL OR reported_model = model)
                   AND (reported_effort IS NULL OR effort IS NULL OR reported_effort = effort)
                   ORDER BY provider, model, effort, attempt_id""", (category, role),
            )]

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
            rows = connection.execute(
                f"""WITH evidence AS (
                        SELECT {selection}, work_id, task_id, verification, duration_seconds, {priority} AS priority
                        FROM panel_work_metrics WHERE category = ? AND role = ? AND verification IS NOT NULL
                        AND julianday(created_at) >= julianday(?)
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
