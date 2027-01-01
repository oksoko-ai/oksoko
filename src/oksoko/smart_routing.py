"""Select a model and effort from comparable verified work and quota admission."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from statistics import mean
from sys import float_info
from typing import TYPE_CHECKING, Any, Literal

from oksoko.models import QuotaSnapshot, RoutingDecision, parse_iso
from oksoko.outcomes import _VERIFIER_PRIORITY, normalized_request, outcome_category, request_action, single_answer
from oksoko.security import sanitize_persisted_text

if TYPE_CHECKING:
    from oksoko.quota import QuotaRouter

_ATTRIBUTION_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]{0,239}")


def attribution_label(value: Any) -> str | None:
    if isinstance(value, str) and _ATTRIBUTION_VALUE.fullmatch(value) and sanitize_persisted_text(value) == value:
        return value
    return None


def selection_line(policy: str, provider: str, model: str | None, effort: str | None, reason: str,
                   reported_model: str | None = None, reported_effort: str | None = None,
                   *, reported_models: list[str] | None = None) -> str:
    def value(planned, reported):
        text = attribution_label(planned) or "provider default"
        from oksoko.client_evidence import model_label

        actual = attribution_label(reported) or model_label(reported)
        if actual and actual.lower() not in {"unknown", "auto", "default"} and actual != planned:
            text += f" (reported {actual})"
        return text

    model_text = value(model, reported_model)
    if reported_models and len(reported_models) > 1:
        model_text += f" (client reported mixed models: {', '.join(reported_models)})"
    return (f"{policy} · {attribution_label(provider) or 'unknown'} · model {model_text} · "
            f"effort {value(effort, reported_effort)} · {reason}")


@dataclass(frozen=True)
class Difficulty:
    intent: str
    level: str
    factors: tuple[str, ...]
    recommended_effort: str | None

    @property
    def reason(self) -> str:
        return f"{self.intent} {self.level} difficulty, " + ", ".join(self.factors)


def estimate_difficulty(text: str, category: str | None = None) -> Difficulty:
    """Local routing hints only. Neither prompt length nor delimiters grant capabilities."""
    action = request_action(text)
    request = normalized_request(action)
    intent = (category or outcome_category(text)).rsplit(":", 1)[-1]
    answer = single_answer(action)
    if answer and answer.kind == intent:
        return Difficulty(intent, "low", ("one verifiable answer",), None)
    factors = []
    if re.search(r"\b(?:unclear|unknown|intermittent|sporadic|belirsiz|bazen|ara sira|bilinmeyen)\b", request):
        factors.append("uncertainty")
    if re.search(r"\b(?:across|multiple|all files|project wide|repo wide|tum|birden fazla|genelinde)\b", request):
        factors.append("wide scope")
    if re.search(r"\b(?:depend\w*|integration\w*|upstream|downstream|bagimli\w*|entegrasyon\w*)\b", request):
        factors.append("dependencies")
    areas = (r"api|backend|server|sunucu", r"ui|frontend|client|arayuz", r"database|db|sql|veritabani",
             r"auth\w*|login|giris", r"payment\w*|odeme\w*")
    if sum(bool(re.search(r"\b(?:" + area + r")\b", request)) for area in areas) > 1:
        factors.append("multiple areas")
    if intent == "schema" or re.search(
        r"\b(?:data loss|production data|veri kaybi|canli veri\w*|drop table|backfill|rollback)\b", request,
    ):
        factors.append("data risk")
    if "data risk" in factors or len(factors) >= 2:
        level = "high"
    elif factors or intent in {"fix", "feature", "test"}:
        level = "medium"
    else:
        level = "low"
    # Leave ordinary read requests at the provider default.
    effort = level if level != "low" or intent == "documentation" else None
    return Difficulty(intent, level, tuple(factors or ["local change" if effort else "limited scope"]), effort)


ModelEffort = tuple[str, str | None, str | None]


@dataclass(frozen=True)
class CandidateEvidence:
    candidate: ModelEffort
    status: Literal["comparable", "insufficient_samples", "stale_evidence", "not_admitted", "not_preferred"]
    fresh_samples: int = 0
    stale_samples: int = 0
    pass_rate: float | None = None
    mean_latency_ms: float | None = None
    mean_reported_tokens: float | None = None
    token_samples: int = 0
    latest_outcome_at: str | None = None
    difficulty: Difficulty | None = None


@dataclass(frozen=True)
class SmartRoutingDecision:
    selected: ModelEffort | None
    source: Literal["evidence", "quota_fallback", "unavailable"]
    reason: str
    category: str
    role: str
    min_samples: int
    window_days: int
    candidates: tuple[CandidateEvidence, ...]
    quota_decision: RoutingDecision
    compared_reported_tokens: bool = False


@dataclass(frozen=True)
class _Sample:
    passed: int
    latency_ms: float
    tokens: int | None
    observed: datetime
    verifier_priority: int


def _read_sample(row: Mapping[str, Any]) -> _Sample | None:
    verdict = row.get("verification")
    verifier = row.get("verifier")
    if type(verdict) not in (bool, int) or verdict not in (0, 1):
        return None
    if verifier is not None and (not isinstance(verifier, str) or verifier not in _VERIFIER_PRIORITY):
        return None
    observed = parse_iso(row.get("created_at"))
    latency = row.get("latency_ms") if "latency_ms" in row else row.get("duration_seconds")
    if observed is None or type(latency) not in (float, int) or not 0 <= latency <= float_info.max:
        return None
    latency_ms = float(latency) if "latency_ms" in row else latency * 1000.0
    if not math.isfinite(latency_ms):
        return None
    tokens = row.get("tokens")
    if type(tokens) is not int or not 0 <= tokens < 2**62:
        tokens = None
    return _Sample(int(verdict), latency_ms, tokens, observed, _VERIFIER_PRIORITY[verifier])


def _summarize(
    candidate: ModelEffort, work: Mapping[str, Mapping[str, list[_Sample]]], stale: set[str], min_samples: int,
) -> CandidateEvidence:
    # Match OutcomeEvidence's strongest-verdict precedence and count each work item once.
    jobs = []
    for tasks in work.values():
        samples = []
        for attempts in tasks.values():
            strongest = max(sample.verifier_priority for sample in attempts)
            samples.extend(sample for sample in attempts if sample.verifier_priority == strongest)
        jobs.append(samples)
    token_means = [mean(reports) for samples in jobs if (reports := [s.tokens for s in samples if s.tokens is not None])]
    latest = max((s.observed for samples in jobs for s in samples), default=None)
    count = len(jobs)
    status: Literal["comparable", "insufficient_samples", "stale_evidence"] = "comparable"
    if count < min_samples:
        status = "stale_evidence" if len(stale | work.keys()) >= min_samples else "insufficient_samples"
    return CandidateEvidence(
        candidate=candidate,
        status=status,
        fresh_samples=count,
        stale_samples=len(stale - work.keys()),
        pass_rate=mean(mean(s.passed for s in samples) for samples in jobs) if jobs else None,
        mean_latency_ms=mean(mean(s.latency_ms for s in samples) for samples in jobs) if jobs else None,
        mean_reported_tokens=mean(token_means) if token_means else None,
        token_samples=len(token_means),
        latest_outcome_at=latest.isoformat() if latest is not None else None,
    )


def comparable_evidence(
    choices: Iterable[ModelEffort], outcomes: Iterable[Mapping[str, Any]], category: str, role: str,
    *, min_samples: int = 3, window_days: int = 60, now: datetime | None = None,
) -> dict[ModelEffort, CandidateEvidence]:
    """Summarize observed tuples without treating untried catalog entries as failures."""
    ref = now or datetime.now(timezone.utc)
    comparable = set(choices)
    work = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    stale = defaultdict(set)
    attempts = {}
    for index, row in enumerate(outcomes if comparable else ()):
        if row.get("category") != category or row.get("role") != role:
            continue
        choice = (row.get("provider"), row.get("model"), row.get("effort"))
        if any(value is not None and not isinstance(value, str) for value in choice) or choice not in comparable:
            continue
        if any(row.get("reported_" + key) not in (None, row.get(key))
               for key in ("model", "effort") if row.get(key) is not None):
            continue
        work_id, task_id = row.get("work_id"), row.get("task_id")
        if not all(isinstance(value, str) and value for value in (work_id, task_id)):
            continue
        sample = _read_sample(row)
        if sample is None or sample.observed > ref:
            continue
        attempt_id = row.get("attempt_id")
        key = attempt_id if isinstance(attempt_id, str) and attempt_id else index
        prior = attempts.get(key)
        # A replay may put a weak positive ahead of the authoritative failure.
        if prior and (prior[-1].verifier_priority, -prior[-1].passed) >= (sample.verifier_priority, -sample.passed):
            continue
        attempts[key] = choice, work_id, task_id, sample
    for choice, work_id, task_id, sample in attempts.values():
        if (ref - sample.observed).total_seconds() > window_days * 86400:
            stale[choice].add(work_id)
        else:
            work[choice][work_id][task_id].append(sample)

    return {choice: _summarize(choice, work[choice], stale[choice], min_samples) for choice in comparable}


def best_evidence(compared: list[CandidateEvidence]) -> tuple[CandidateEvidence, bool]:
    """Break ties consistently for admitted profiles and their compatible model choices."""
    best_rate = max(report.pass_rate for report in compared)
    tied = [report for report in compared if report.pass_rate == best_rate]
    fastest = min(report.mean_latency_ms for report in tied)
    tied = [report for report in tied if report.mean_latency_ms == fastest]
    compare_tokens = len(tied) > 1 and all(report.token_samples for report in tied)
    if compare_tokens:
        lowest_tokens = min(report.mean_reported_tokens for report in tied)
        tied = [report for report in tied if report.mean_reported_tokens == lowest_tokens]
    winner = max(tied, key=lambda report: report.latest_outcome_at)
    return winner, compare_tokens


def select_model_and_effort(
    router: QuotaRouter,
    *,
    candidates: Iterable[ModelEffort],
    outcomes: Iterable[Mapping[str, Any]],
    category: str,
    role: str,
    allowed_providers: Iterable[str],
    available_adapters: set[str],
    snapshots: dict[str, QuotaSnapshot],
    min_samples: int = 3,
    window_days: int = 60,
    now: datetime | None = None,
    **quota_options: Any,
) -> SmartRoutingDecision:
    """Rank compatible tuples in the requested category and role.

    Supply model/effort-compatible tuples in preference order, with each provider's
    default tuple first. Outcome mappings use the recorded panel_work_metrics fields
    including work_id, task_id, verification, and duration_seconds (or latency_ms).
    Missing model and effort values represent recorded defaults. Optional routing
    arguments are forwarded to QuotaRouter, with performance comparisons disabled.

    Every admitted tuple in the comparison needs min_samples distinct fresh work
    items. Rank by pass rate, then mean latency. Use reported token usage to break
    ties when every tied tuple has reports, then use the newest outcome and caller
    preference. Quota fallback uses the winning provider's first tuple.
    """
    if type(min_samples) is not int or min_samples < 1:
        raise ValueError("min_samples must be a positive integer")
    if type(window_days) is not int or window_days < 0:
        raise ValueError("window_days must be a nonnegative integer")
    ref = now or datetime.now(timezone.utc)
    if ref.utcoffset() is None:
        raise ValueError("now must include a timezone")
    choices = tuple(dict.fromkeys(candidates))
    providers = {provider for provider, _, _ in choices}
    quota_options.pop("performance", None)
    quota = router.select_provider(
        allowed_providers=[name for name in allowed_providers if name in providers],
        available_adapters=available_adapters, snapshots=snapshots, now=ref, **quota_options,
    )
    admitted = {entry["provider"] for entry in quota.candidates if entry["eligible"]}
    preferred = admitted & (quota_options.get("preferred_providers") or set())
    pool = preferred or admitted
    fresh = {entry["provider"] for entry in quota.candidates if entry["status"] == "known_fresh"}
    pool = pool & fresh or pool
    if not preferred and quota.selected_provider == quota_options.get("saved_agent") and quota.selected_provider:
        pool = {quota.selected_provider}
    comparable = {choice for choice in choices if choice[0] in pool}

    evidence = comparable_evidence(comparable, outcomes, category, role, min_samples=min_samples,
                                   window_days=window_days, now=ref)
    reports = tuple(
        evidence[choice] if choice in comparable else
        CandidateEvidence(choice, "not_preferred" if choice[0] in admitted else "not_admitted")
        for choice in choices
    )
    fallback = next((choice for choice in choices if choice[0] == quota.selected_provider), None)
    decision = SmartRoutingDecision(
        fallback, "quota_fallback", "Insufficient fresh comparable evidence; " + quota.reason,
        category, role, min_samples, window_days, reports, quota,
    )
    if fallback is None:
        return replace(decision, source="unavailable", reason=quota.reason)
    compared = [report for report in reports if report.candidate in comparable]
    if any(report.status != "comparable" for report in compared):
        return decision

    winner, compare_tokens = best_evidence(compared)
    return replace(
        decision, selected=winner.candidate, source="evidence", compared_reported_tokens=compare_tokens,
        reason=f"Selected using {winner.fresh_samples} fresh verified work items "
               f"({winner.pass_rate:.0%} passed, mean latency {winner.mean_latency_ms:g} ms).",
    )
