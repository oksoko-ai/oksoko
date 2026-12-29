"""Repeatable anonymous Arena runs against an identically evaluated single-agent control."""

from __future__ import annotations

import html
import json
import random
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any, cast

from oksoko.acceptance import AcceptanceReport
from oksoko.models import PermissionScope
from oksoko.modes_advanced import AgentDispatcher, AgentRequest, WorkflowError, _budget, _clean, _dispatch
from oksoko.modes_advanced import _never_canceled, _prompt, _providers, _read_scope, _scope
from oksoko.security import redact_data
from oksoko.work_execution import (
    ANONYMOUS_CANDIDATE_INSTRUCTIONS, MAX_TOURNAMENT_CANDIDATES, MIN_TOURNAMENT_CANDIDATES,
    TOURNAMENT_LABELS, tournament_answer_limit, tournament_leaders,
)


@dataclass(frozen=True)
class BenchmarkTask:
    """A task with a fixed acceptance evaluator that sees only the answer.

    The evaluator is caller-controlled and must be deterministic and independent
    of provider identity and previous attempts. Supply the same criteria to every
    agent through the task prompt.
    """

    task_id: str
    prompt: str = field(repr=False)
    evaluate: Callable[[str], bool | AcceptanceReport] = field(repr=False)


@dataclass(frozen=True)
class BenchmarkOutcome:
    label: str
    passed: bool
    duration_seconds: float
    acceptance: dict[str, Any] | None
    status: str


@dataclass(frozen=True)
class BenchmarkTaskResult:
    task_id: str
    candidates: tuple[BenchmarkOutcome, ...]
    baseline: BenchmarkOutcome
    winner: str | None
    leaders: tuple[str, ...]


@dataclass(frozen=True)
class HeadToHead:
    label: str
    wins: int
    losses: int
    ties: int
    candidate_passes: int
    baseline_passes: int


@dataclass(frozen=True)
class ArenaBenchmarkReport:
    seed: int
    tasks: tuple[BenchmarkTaskResult, ...]
    head_to_head: tuple[HeadToHead, ...]
    provider_by_label: dict[str, str] = field(repr=False)

    def to_dict(self, *, include_timing: bool = True) -> dict[str, Any]:
        """Return a public report with anonymous identities and optional timing."""
        tasks = [asdict(task) for task in self.tasks]
        if not include_timing:
            for task in tasks:
                for outcome in (*task["candidates"], task["baseline"]):
                    del outcome["duration_seconds"]
        return cast(dict[str, Any], redact_data({
            "schema": "oksoko.arena_benchmark/1",
            "seed": self.seed,
            "tasks": tasks,
            "head_to_head": [asdict(item) for item in self.head_to_head],
        }))

    def to_json(self, *, include_timing: bool = True) -> str:
        return json.dumps(self.to_dict(include_timing=include_timing), indent=2, ensure_ascii=False, allow_nan=False)

    def to_markdown(self, *, include_timing: bool = True) -> str:
        report = self.to_dict(include_timing=include_timing)

        def cell(value: Any) -> str:
            escaped = html.escape(" ".join(str(value).split()))
            return re.sub(r"([\\|`*_\[\]~])", r"\\\1", escaped)

        def row(*values: Any) -> str:
            return "| " + " | ".join(cell(value) for value in values) + " |"

        lines = [
            "# Arena benchmark", "", f"Seed: {self.seed}", "", "## Head-to-head vs baseline", "",
            "| Candidate | Wins | Losses | Ties | Candidate passes | Baseline passes |",
            "| --- | ---: | ---: | ---: | ---: | ---: |",
        ]
        for item in report["head_to_head"]:
            lines.append(row(item["label"], item["wins"], item["losses"], item["ties"],
                             item["candidate_passes"], item["baseline_passes"]))
        for index, task in enumerate(report["tasks"], 1):
            winner = task["winner"] or (", ".join(task["leaders"]) + " (tie)" if task["leaders"] else "None")
            columns = ("Entry", "Result", "Acceptance", "Criterion results")
            if include_timing:
                columns += ("Duration (s)",)
            lines.extend(["", f"## Task {index}", "", f"**ID** {cell(task['task_id'])}",
                          f"**Winner** {cell(winner)}", "", row(*columns), row(*("---" for _ in columns))])
            for outcome in (*task["candidates"], task["baseline"]):
                label = outcome["label"]
                if outcome is task["baseline"]:
                    label += " (baseline)"
                acceptance = outcome["acceptance"]
                verdict = "Passed" if outcome["passed"] else "Failed"
                details = ", ".join(f"{result['criterion_id']} ({result['status']})"
                                    for result in acceptance["results"]) if acceptance else ""
                values = (label, verdict if outcome["status"] == "evaluated" else outcome["status"],
                          verdict if acceptance else "Unavailable", details or "—")
                if include_timing:
                    values += (f"{outcome['duration_seconds']:.3f}",)
                lines.append(row(*values))
        return "\n".join(lines) + "\n"


def _acceptance_details(result: bool | AcceptanceReport) -> dict[str, Any]:
    if type(result) is bool:
        return {"passed": result, "results": []}
    if not isinstance(result, AcceptanceReport):
        raise ValueError("Benchmark evaluator must return a bool or AcceptanceReport")
    if type(result.passed) is not bool:
        raise ValueError("Benchmark acceptance report must have a boolean verdict")
    return cast(dict[str, Any], redact_data({
        "passed": result.passed,
        "results": [
            {"criterion_id": item.criterion_id, "status": item.status, "detail": item.detail}
            for item in result.results
        ],
    }))


def _run_attempt(
    dispatch: AgentDispatcher, task: BenchmarkTask, label: str, provider: str, prompt: str,
    permission_scope: PermissionScope, timeout_seconds: float, answer_limit: int,
    clock: Callable[[], float],
) -> BenchmarkOutcome:
    budget = _budget(timeout_seconds, _never_canceled, clock)
    started = clock()
    acceptance = None
    try:
        response = _dispatch(dispatch, AgentRequest(provider, "candidate", prompt, permission_scope, budget))
        if response.next_permission_scope is not None:
            _scope(permission_scope, response.next_permission_scope)
    except PermissionError:
        status = "permission_denied"
    except TimeoutError:
        status = "timeout"
    except InterruptedError:
        status = "canceled"
    except WorkflowError:
        status = "dispatch_failed"
    else:
        try:
            answer = _clean(response.output)[:answer_limit]
            acceptance = _acceptance_details(task.evaluate(answer))
            status = "evaluated"
        except Exception:
            status = "evaluation_failed"
    return BenchmarkOutcome(label, bool(acceptance and acceptance["passed"]),
                            round(max(0.0, clock() - started), 6), acceptance, status)


def run_arena_benchmark(
    seed: int, tasks: Sequence[BenchmarkTask], candidates: Sequence[str], baseline: str,
    dispatch: AgentDispatcher, *, permission_scope: PermissionScope = PermissionScope.READ_ONLY,
    timeout_seconds: float = 120, clock: Callable[[], float] = time.monotonic,
    allow_single_candidate: bool = False,
) -> ArenaBenchmarkReport:
    """Run one fresh attempt per task and provider, including the single-agent control.

    Candidate labels are fixed within a run. The seed controls labels, task order,
    and attempt order. A baseline may reuse a candidate provider as a separate
    control attempt. Public reports omit the operator-only provider mapping.
    """
    if type(seed) is not int:
        raise ValueError("seed must be an integer")
    minimum = 1 if allow_single_candidate else MIN_TOURNAMENT_CANDIDATES
    providers = _providers(candidates, minimum, MAX_TOURNAMENT_CANDIDATES)
    _providers((baseline,), 1, 1)
    scope = _read_scope(permission_scope, None)
    ordered_tasks = list(tasks)
    if not ordered_tasks or any(
        not isinstance(task, BenchmarkTask) or not isinstance(task.task_id, str) or not task.task_id.strip()
        or not isinstance(task.prompt, str) or not task.prompt.strip() or not callable(task.evaluate)
        for task in ordered_tasks
    ):
        raise ValueError("Supply benchmark tasks with IDs, prompts, and acceptance evaluators")
    if len({task.task_id for task in ordered_tasks}) != len(ordered_tasks):
        raise ValueError("Benchmark task IDs must be unique")

    rng = random.Random(seed)
    labels = [*TOURNAMENT_LABELS[:len(providers)], "E"]
    rng.shuffle(labels)
    provider_by_label = dict(zip(labels, (*providers, baseline), strict=True))
    baseline_label = labels[-1]
    candidate_labels = sorted(labels[:-1])
    rng.shuffle(ordered_tasks)
    answer_limit = tournament_answer_limit(len(providers))
    results = []
    for task in ordered_tasks:
        prompt = _prompt(ANONYMOUS_CANDIDATE_INSTRUCTIONS, task=task.prompt)
        attempt_order = sorted(labels)
        rng.shuffle(attempt_order)
        outcomes = {}
        for label in attempt_order:
            outcomes[label] = _run_attempt(
                dispatch, task, label, provider_by_label[label], prompt, scope, timeout_seconds, answer_limit, clock,
            )
        candidate_outcomes = tuple(outcomes[label] for label in candidate_labels)
        # Fixed acceptance is the qualification gate and score for this Arena.
        leaders = tournament_leaders({outcome.label: 1 for outcome in candidate_outcomes if outcome.passed})
        winner = leaders[0] if len(leaders) == 1 else None
        results.append(BenchmarkTaskResult(_clean(task.task_id), candidate_outcomes,
                                           outcomes[baseline_label], winner, leaders))

    summary = []
    for index, label in enumerate(candidate_labels):
        pairs = [(task.candidates[index].passed, task.baseline.passed) for task in results]
        wins = sum(candidate and not control for candidate, control in pairs)
        losses = sum(control and not candidate for candidate, control in pairs)
        summary.append(HeadToHead(label, wins, losses, len(pairs) - wins - losses,
                                  sum(candidate for candidate, _ in pairs), sum(control for _, control in pairs)))
    safe_providers = {label: _clean(provider) for label, provider in provider_by_label.items()}
    return ArenaBenchmarkReport(seed, tuple(results), tuple(summary), safe_providers)
