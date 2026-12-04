"""Local supervisor for a claimed External Director job."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from oksoko.free_tier import strip_free_tier_credentials
from oksoko.config import OksokoPaths
from oksoko.core import OksokoEngine
from oksoko.models import TaskStatus
from oksoko.store import StoreError, is_managed_worker_readonly


@dataclass(frozen=True)
class ExternalDispatchRequest:
    project_path: str
    project_id: str
    owner_fingerprint: str
    worker_profile: str
    job_id: str
    description: str


@dataclass(frozen=True)
class ExternalLaunch:
    receipt: dict[str, Any] | None
    claimed: bool


def supervise_external_job(
    engine: OksokoEngine, request: ExternalDispatchRequest, acknowledge: Callable[[dict[str, Any] | None], None],
    *, report_claim: Callable[[bool], None] | None = None,
) -> None:
    """Claim once, acknowledge before any model launch, then run the normal worker."""
    project_path = Path(request.project_path)
    project = engine.require_project(project_path)
    if project.project_id != request.project_id or request.worker_profile not in project.allowed_providers:
        raise StoreError("External job no longer matches the registered project policy")
    receipt, claimed = engine.store.claim_external_job(
        project_id=request.project_id, owner_fingerprint=request.owner_fingerprint,
        worker_profile=request.worker_profile, job_id=request.job_id,
        request_sha256=hashlib.sha256(request.description.encode("utf-8")).hexdigest(),
    )
    try:
        if report_claim is not None:
            report_claim(claimed)
        acknowledge(receipt)
    except OSError:
        if claimed:
            engine.store.finish_external_job(
                job_id=request.job_id, status=TaskStatus.BLOCKED, message="Could not acknowledge the external job.",
            )
        return
    if claimed:
        engine.dispatch_external_job(
            project_path=project_path, job_id=request.job_id,
            worker=request.worker_profile, description=request.description,
        )


def launch_external_job(paths: OksokoPaths, request: ExternalDispatchRequest) -> ExternalLaunch:
    """Start a local supervisor independent of the MCP client's process lifetime."""
    source = str(Path(__file__).resolve().parents[1])
    launcher = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from oksoko.external_jobs import supervisor_main; supervisor_main()"
    )
    message = {
        "paths": {name: str(getattr(paths, name)) for name in ("config_dir", "data_dir", "state_dir")},
        "request": asdict(request),
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", launcher, source],
            input=json.dumps(message), text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True, timeout=25, check=False, env=strip_free_tier_credentials(),
        )
        response = json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise StoreError("External supervisor could not acknowledge the job. Check its receipt before retrying.") from exc
    if proc.returncode or "error" in response:
        raise StoreError(response.get("error", "External supervisor failed"))
    return ExternalLaunch(response["receipt"], response["claimed"] is True)


def cancel_external_job(
    engine: OksokoEngine, *, project_path: Path, project_id: str, owner_fingerprint: str,
    worker_profile: str, job_id: str,
) -> dict[str, Any] | None:
    """Cancel an owned receipt and verify exit through managed task cancellation."""
    binding = dict(project_id=project_id, owner_fingerprint=owner_fingerprint,
                   worker_profile=worker_profile, job_id=job_id)
    receipt = engine.store.cancel_external_job_receipt(**binding)
    if receipt and receipt.get("task_id") and receipt["status"] not in ("succeeded", "failed", "canceled"):
        engine.cancel_task(receipt["task_id"], project_path=project_path)
        return engine.store.get_external_job_receipt(**binding) or receipt
    return receipt


def supervisor_main() -> None:
    # This is a fresh single-threaded Python process. Reparent the supervisor
    # before acknowledging, so even a client that terminates its MCP tree
    # cannot take the worker down with the stdio connection.
    message = json.load(sys.stdin)
    paths = OksokoPaths(**{name: Path(value) for name, value in message["paths"].items()})
    if is_managed_worker_readonly(paths.db_file):
        print(json.dumps({"error": "Managed workers cannot start external supervisors"}), flush=True)
        return
    if os.fork():
        os._exit(0)
    acknowledged = False

    def acknowledge(payload: dict[str, Any]) -> None:
        nonlocal acknowledged
        print(json.dumps(payload), flush=True)
        acknowledged = True
        fd = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(fd, sys.stdout.fileno())
        finally:
            os.close(fd)

    try:
        request = ExternalDispatchRequest(**message["request"])
        engine = OksokoEngine(paths=paths, require_existing=True)
        claimed = False

        def report_claim(value: bool) -> None:
            nonlocal claimed
            claimed = value

        supervise_external_job(
            engine, request, lambda receipt: acknowledge({"receipt": receipt, "claimed": claimed}),
            report_claim=report_claim,
        )
    except Exception:
        if not acknowledged:
            acknowledge({"error": "External supervisor could not claim the job"})
