"""Explicit, owner-invoked Arena, Warm Codex and offline metering commands."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import secrets
from contextlib import contextmanager
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from oksoko.acceptance import AcceptanceReport, CriterionResult
from oksoko.adapters.codex import CodexAdapter
from oksoko.arena_benchmark import BenchmarkTask, run_arena_benchmark
from oksoko.core import OksokoEngine, PolicyViolationError, SubtaskSpec
from oksoko.fleets import FleetMember, parse_fleet_members
from oksoko.models import Mode, PermissionScope, TaskStatus, normalize_read_limit, validate_task_timeout
from oksoko.modes_advanced import AgentRequest, AgentResponse, WorkflowError
from oksoko.runner import MAX_RECORD_BYTES
from oksoko.verification import is_denial_answer, is_empty_answer, is_truncated_answer
from oksoko.spend_ledger import SpendCaps, SpendLedger
from oksoko.store import ContinuityState
from oksoko.warm_codex import ManagedWarmTurn, WarmCodexError, WarmCodexPool
from oksoko.work_execution import MAX_TOURNAMENT_CANDIDATES

COMMANDS = ("arena", "warm-codex", "spend")


def _decimal(text: str) -> Decimal:
    try:
        return Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("Expected a decimal amount") from None


def add_parsers(commands, *, json_errors: bool) -> None:
    arena = commands.add_parser("arena", help="Compare managed options once each with blinded scoring")
    arena.add_argument("prompt")
    arena.add_argument("--candidate", action="append", required=True, metavar="OPTION",
                       help="Repeat for 1–4 options using profile, profile@model or profile@model:effort")
    arena.add_argument("--baseline", required=True, metavar="OPTION", help="Distinct single-agent control")
    arena.add_argument("--require", action="append", required=True, metavar="TEXT",
                       help="Every answer must contain each exact, case-sensitive string")
    arena.add_argument("--seed", type=int, help="Reproduce label and dispatch order (default random)")
    warm = commands.add_parser("warm-codex", help="Send two sequential requests to one read-only Codex session")
    warm.add_argument("first")
    warm.add_argument("second")
    warm.add_argument("--profile", default="codex", help="Allowed Codex profile (default codex)")
    warm.add_argument("--idempotency-key", required=True, help="Unique identifier for this pair of turns")
    warm.add_argument("--idle-ttl", type=float, default=60, metavar="SECONDS", help="Maximum idle time between turns")
    for parser in (arena, warm):
        parser.add_argument("--scope", choices=("chat_only", "read_only"), default="chat_only")
        parser.add_argument("--read-limit", choices=("project",), default=None,
                            help="Refuse to start unless reading is technically limited to the project")
        parser.add_argument("--timeout", type=int, default=120, help="Per-request timeout in seconds")
        parser.add_argument("--confirm", action="store_true", help="Authorize these requests and their quota use")
    spend = commands.add_parser("spend", help="Run offline metering simulations only")
    simulate = spend.add_subparsers(dest="action", required=True).add_parser(
        "simulate", help="Reserve for UTF-8 bytes and simulate a charge per Unicode character",
    )
    simulate.add_argument("text")
    simulate.add_argument("--task", required=True)
    simulate.add_argument("--idempotency-key", required=True)
    simulate.add_argument("--unit-price", type=_decimal, required=True)
    for scope in ("task", "day", "project"):
        simulate.add_argument(f"--{scope}-cap", type=_decimal, default=Decimal(0),
                              help=f"Simulated {scope} limit (default zero)")
    for parser in (arena, warm, spend, simulate):
        parser.allow_abbrev = False
        parser.json_failure = json_errors


@contextmanager
def _managed_requests(engine, project, directory, args, members):
    """Use the same pinned, one-attempt worker admission as a council clarification."""
    root = Path(project.canonical_path)
    scope = PermissionScope(args.scope)
    read_limit = normalize_read_limit(getattr(args, "read_limit", None))
    registrations = {}
    selections = set()
    for member in members:
        name = member.profile
        adapter = engine.registry.get(name)
        if (name not in project.allowed_providers or adapter is None or not engine.registry.is_enabled(name)
                or engine.registry.managed_execution_block(name)):
            raise PolicyViolationError("Each option must be an enabled, allowed managed profile")
        engine._require_read_limit(read_limit, scope, provider=name)
        model = engine._resolve_attempt_model(name, member.model) or adapter.default_model
        selection = (name, model, member.effort)
        if selection in selections:
            raise ValueError("Each Arena option must select a distinct profile, model or effort")
        selections.add(selection)
        if member.model is not None or member.effort is not None:
            adapter.validate_passive_model_selection(member.model, member.effort)
        registrations[name] = engine.registration_binding(name)

    session = engine.store.create_director_session(
        project.project_id, args.command, Mode.TEAM, permission_scope=scope, directory_identity=directory,
    )

    def run(member: FleetMember, prompt: str, *, warm_turn=None, budget=None):
        def guard():
            if budget and not budget.remaining_seconds():
                return "Arena attempt timed out before launch"
            if engine.store.get_project_by_path(root) != project:
                return "Project approval changed during the workflow"
            return None

        return engine.delegate_subtask(
            project_path=root, parent_session_id=session.session_id, parent_fencing_token=session.fencing_token,
            parent_task_id=None,
            spec=SubtaskSpec(
                prompt, provider=member.profile, permission_scope=scope, timeout_seconds=args.timeout,
                read_limit=read_limit,
            ),
            _council_stage=True, _council_attempt_limit=1, _council_selection=member,
            _council_registration=registrations[member.profile], _council_guard=guard, _warm_turn=warm_turn,
        )

    status = "failed"
    try:
        yield run
        status = "completed"
    finally:
        engine._release_session(session.session_id, status)


def _arena(engine, project, directory, args):
    options = [*args.candidate, args.baseline]
    members = parse_fleet_members(options)
    if len(args.candidate) > MAX_TOURNAMENT_CANDIDATES:
        raise ValueError("Arena accepts one to four candidates")
    if not args.prompt.strip() or any(not term.strip() for term in args.require):
        raise ValueError("Supply a nonempty task and nonempty criteria")
    by_option = dict(zip(options, members, strict=True))
    prompt = (args.prompt + "\nAcceptance requires all of these literal, case-sensitive strings in the answer: "
              + json.dumps(args.require, ensure_ascii=False))
    def evaluate(answer: str) -> AcceptanceReport:
        checks = tuple(
            CriterionResult(f"require-{index}", "passed" if term in answer else "failed",
                            (), None, "", "", False, False, 0)
            for index, term in enumerate(args.require, 1)
        )
        return AcceptanceReport(all(check.passed for check in checks), checks, "", "")

    task = BenchmarkTask("comparison", prompt, evaluate)
    usage = {}
    with _managed_requests(engine, project, directory, args, members) as run:
        def dispatch(request: AgentRequest) -> AgentResponse:
            member = by_option[request.provider]
            try:
                result = run(member, request.prompt, budget=request.budget)
            except PolicyViolationError:
                raise PermissionError from None
            tokens = result.get("usage_tokens")
            if type(tokens) is int and 0 <= tokens < 2**61:
                usage[request.provider] = tokens
            if result["status"] in ("blocked", "paused_quota"):
                raise PermissionError
            if result["status"] == "canceled":
                raise InterruptedError
            if result.get("error_kind") == "timeout":
                raise TimeoutError
            output = result.get("final_message") or result.get("output") or ""
            if (result["status"] != TaskStatus.SUCCEEDED.value or result["provider"] != member.profile
                    or result.get("failovers") or is_empty_answer(output)
                    or is_denial_answer(output, request_text=args.prompt)
                    or is_truncated_answer(output, joined=result.get("output"))):
                raise WorkflowError("No complete answer from the requested option")
            return AgentResponse(output, completed=True)

        report = run_arena_benchmark(
            secrets.randbits(32) if args.seed is None else args.seed, [task], args.candidate, args.baseline, dispatch,
            permission_scope=PermissionScope(args.scope), timeout_seconds=args.timeout, allow_single_candidate=True,
        )
    # Merge only numeric counters into the anonymous report. Never publish the
    # lookup table, task IDs, answers, provider diagnostics or echoed prompt.
    data = report.to_dict()
    row = data["tasks"][0]
    outcomes = [*row["candidates"], row["baseline"]]
    for entry in outcomes:
        entry["usage_tokens"] = usage.get(report.provider_by_label[entry["label"]])
    complete = all(entry["status"] == "evaluated" for entry in outcomes)
    data["status"] = "completed" if complete else "incomplete"
    data["access_scope"] = engine.describe_launch_access(PermissionScope(args.scope))
    return data, 0 if complete else 1


def _warm(engine, project, directory, args):
    if type(engine.registry.get(args.profile)) is not CodexAdapter:
        raise PolicyViolationError("Warm Codex requires a registered native Codex profile")
    if engine.config.os_readonly_sandbox:
        raise PolicyViolationError("Warm Codex cannot provide the required OS read-only sandbox")
    if not math.isfinite(args.idle_ttl) or not 0 < args.idle_ttl <= 3600:
        raise ValueError("Idle TTL must be positive and at most 3600 seconds")
    prompts = (args.first, args.second)
    if any(not text.strip() or len(json.dumps(text)) > MAX_RECORD_BYTES // 2 - 512 for text in prompts):
        raise ValueError("Supply two nonempty bounded prompts")
    if not args.idempotency_key.strip() or len(args.idempotency_key) > 512:
        raise ValueError("Supply a nonempty idempotency key of at most 512 characters")
    # Some runtimes support nonblocking sockets but not anonymous pipes.
    # Reject them before admission, provider probes or creating a turn receipt.
    try:
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(write_fd, False)
        finally:
            os.close(write_fd)
            os.close(read_fd)
    except (AttributeError, OSError, ValueError) as exc:
        raise PolicyViolationError("Warm Codex requires nonblocking pipe support") from exc
    digest = hashlib.sha256(args.idempotency_key.encode()).hexdigest()
    keys = [f"warm-cli:{digest}:{index}" for index in (1, 2)]
    member = FleetMember(args.profile)
    turns = []
    previous = None
    with _managed_requests(engine, project, directory, args, [member]) as run:
        for key in reversed(keys):
            receipt = engine.store.latest_continuity_receipt(key)
            if receipt is not None:
                raise PolicyViolationError(f"Warm Codex pair replay blocked ({receipt.state.value})")
        try:
            with WarmCodexPool(engine.store, idle_ttl_seconds=args.idle_ttl) as pool:
                for prompt, key in zip(prompts, keys, strict=True):
                    call = ManagedWarmTurn(pool, key, previous)
                    try:
                        result = run(member, prompt, warm_turn=call)
                    except PolicyViolationError as exc:
                        return {"status": "stopped", "turns": turns, "error": str(exc)}, 1
                    receipt = engine.store.latest_continuity_receipt(key)
                    state = receipt.state.value if receipt else "not_submitted"
                    turn = {"state": state, "receipt_id": receipt.receipt_id if receipt else None}
                    turns.append(turn)
                    if (not receipt or receipt.state != ContinuityState.COMPLETED
                            or result["status"] != TaskStatus.SUCCEEDED.value):
                        return {"status": "stopped", "turns": turns,
                                "error": call.stop_reason or result.get("error_message") or "Warm turn failed"}, 1
                    turn["output"] = result["output"]
                    previous = receipt.receipt_id
        except WarmCodexError as exc:
            raise PolicyViolationError(str(exc)) from None
    return {
        "status": "completed",
        "turns": turns,
        "access_scope": engine.describe_launch_access(PermissionScope(args.scope), provider=args.profile),
    }, 0


def command(engine: OksokoEngine, path: Path, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if os.environ.get("OKSOKO_MANAGED_ROLE"):
        raise PolicyViolationError("These workflows require a local owner command")
    project, directory = engine._project_for_request(path)
    if engine.paths.is_conversation_workspace(project.canonical_path):
        raise PolicyViolationError("Select a registered user project")
    if args.command == "spend":
        ledger = SpendLedger(engine.paths.data_dir / "simulated-spend", project.project_id,
                             caps=SpendCaps(args.task_cap, args.day_cap, args.project_cap))
        result = ledger.simulate(args.task, args.idempotency_key, args.text, args.unit_price)
        return {"status": "simulated", **asdict(result), "summary": asdict(ledger.summary())}, 0
    if not args.confirm:
        raise PolicyViolationError("Use --confirm to authorize the requested provider calls")
    validate_task_timeout(args.timeout)
    engine.refresh_config()
    if args.command == "arena":
        return _arena(engine, project, directory, args)
    return _warm(engine, project, directory, args)
