"""Run a scripted Oksoko job with fake providers and disposable state."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.git_utils import _run_git
from oksoko.models import ErrorKind, PermissionScope, TaskStatus
from oksoko.platform import get_platform

DEMO_NOTICE = "Simulated offline demo. Oksoko discards the sample workspace after the run."
DEMO_STREAM = "application/x-ndjson"
Sample = dict[str, Any]
Progress = Callable[[Sample], None]


class DemoError(RuntimeError):
    """The disposable demo could not complete."""


def demo_error() -> Sample:
    return {"simulated": True, "notice": DEMO_NOTICE, "type": "error",
            "error": "The simulated demo could not complete. Check that Git is installed."}


def _demo_temp_parent() -> Path:
    # Avoid tempfile's writable-directory probe against a user-controlled TMPDIR.
    platform = get_platform()
    configured = resolve_paths()
    protected = (configured.config_dir, configured.data_dir, configured.state_dir,
                 *platform.resolve_dirs(Path.home(), {}))
    system_temp = Path.home() / "AppData" / "Local" / "Temp" if os.name == "nt" else Path("/tmp")
    candidates = (system_temp, *(Path(os.environ[key]) for key in ("TMPDIR", "TEMP", "TMP") if os.environ.get(key)))
    for path in candidates:
        if path.is_absolute() and path.is_dir():
            parent = path.resolve()
            if not any(parent.is_relative_to(root.resolve()) for root in protected):
                return parent
    raise DemoError("No temporary directory is available for the simulated demo.")


def run_demo(*, apply: bool = False, on_progress: Progress | None = None) -> Sample:
    """Isolate process configuration as well as the repository and database."""
    try:
        with tempfile.TemporaryDirectory(prefix="oksoko-demo-", dir=_demo_temp_parent()) as directory:
            return _run_demo_process(Path(directory).resolve(), apply, on_progress)
    except (OSError, ValueError) as exc:
        raise DemoError(demo_error()["error"]) from exc


def _run_demo_process(root: Path, apply: bool, on_progress: Progress | None) -> Sample:
    home = root / "home"
    home.mkdir()
    # Preserve the executable search path and basic Windows process requirements.
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT") if key in os.environ}
    env.update(
        HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home / "config"),
        APPDATA=str(home / "roaming"), LOCALAPPDATA=str(home / "local"),
        TMPDIR=str(root), TMP=str(root), TEMP=str(root), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1",
    )
    # The package might be running directly from a source checkout.
    bootstrap = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from oksoko.demo import _child_main; _child_main()"
    )
    result = None
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-c", bootstrap, str(Path(__file__).resolve().parents[1]),
         str(root), str(int(apply))],
        cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", shell=False,
    ) as child:
        assert child.stdout is not None
        for line in child.stdout:
            message = json.loads(line)
            if message["type"] == "progress" and on_progress is not None:
                on_progress(message)
            if message["type"] == "result":
                result = message
        if child.wait() != 0 or result is None:
            raise DemoError(demo_error()["error"])
    return result


def _child_main() -> None:
    def send(payload: Sample) -> None:
        print(json.dumps(payload, allow_nan=False), flush=True)

    send(_run_sample(Path(sys.argv[2]), sys.argv[3] == "1", send))


def _run_sample(root: Path, apply: bool, send: Progress) -> Sample:
    stages: list[Sample] = []

    def stage(name: str, message: str) -> None:
        entry = {"simulated": True, "type": "progress", "stage": name, "message": message}
        stages.append(entry)
        send(entry)

    stage("setup", "Preparing a disposable Git project and isolated Oksoko state.")
    project = root / "sample"
    project.mkdir()
    original = "# Trail Notes\n"
    updated = original + "\n## Run locally\n\nOpen index.html in your browser.\n"
    readme = project / "README.md"
    readme.write_bytes(original.encode("utf-8"))
    (project / "index.html").write_text("<title>Trail Notes</title>\n", encoding="utf-8")
    for args in (
        ["init", "--template=", "--initial-branch=main"],
        ["add", "--", "README.md", "index.html"],
        ["-c", "user.name=Oksoko Demo", "-c", "user.email=demo@example.invalid",
         "commit", "--no-gpg-sign", "-m", "Create sample project"],
    ):
        if _run_git(args, project, isolated_config=True).returncode:
            raise DemoError("Could not initialize the simulated Git project.")

    def first_worker(*_args: object) -> FakeScriptStep:
        stage("working", "demo-primary started the README update in a Git worktree.")
        return FakeScriptStep(returncode=1, stderr="429 rate limit exceeded")

    def successor(*_args: object) -> FakeScriptStep:
        stage("quota_paused", "demo-primary paused after a simulated quota error.")
        stage("handoff", "demo-backup took over the README update.")
        return FakeScriptStep(stdout="Added local run instructions.", write_file=("README.md", updated))

    def review(*_args: object) -> FakeScriptStep:
        stage("reviewing", "demo-director is reviewing the captured worktree patch.")
        return FakeScriptStep(stdout="The README patch is ready for approval.")

    adapters = [
        FakeAdapter("demo-primary", dynamic_handler=first_worker),
        FakeAdapter("demo-backup", dynamic_handler=successor),
        FakeAdapter("demo-director", dynamic_handler=review),
    ]
    state_root = root / "home" / "oksoko-state"
    state_root.mkdir(mode=0o700)
    engine = OksokoEngine(paths=resolve_paths(state_root), registry=AdapterRegistry(adapters), config=GlobalConfig())
    registered = engine.init_project(project, allowed_providers=[adapter.name for adapter in adapters],
                                     auto_failover=True, auto_resume=False)
    goal = "Add instructions to the Trail Notes README for opening the sample locally."
    outcome = engine.run_managed_task(
        project_path=project, prompt=goal, director_provider="demo-director", timeout_seconds=15,
        permission_scope=PermissionScope.WORKSPACE_WRITE,
        subtasks=[SubtaskSpec(description=goal, provider="demo-primary", timeout_seconds=15,
                              permission_scope=PermissionScope.WORKSPACE_WRITE, idempotent=True)],
    )
    if outcome.task.status != TaskStatus.SUCCEEDED or readme.read_text(encoding="utf-8") != original:
        raise DemoError("The simulated task did not complete with an unchanged sample checkout.")
    worker, = outcome.worker_results
    handoff, = engine.get_task_timeline(registered.project_id, worker["task_id"])["handoff_cards"]
    if (handoff["stopped_provider"], handoff["successor_provider"], handoff["stop_reason"]) != (
        "demo-primary", "demo-backup", ErrorKind.QUOTA_EXHAUSTED.value
    ):
        raise DemoError("The simulated quota handoff was not recorded.")
    patch = engine.read_deliverable_patch(project, worker["task_id"], limit=8192)
    delivery = {
        "simulated": True, "status": "awaiting_approval", "manifest_sha256": patch["manifest_sha256"],
        "patch_sha256": patch["patch_sha256"], "patch": patch["head"].decode("utf-8"),
    }
    stage("awaiting_approval", "The verified patch is awaiting explicit approval.")
    if apply:
        engine.apply_deliverable(
            project, worker["task_id"], confirm=True, expected_manifest_sha256=delivery["manifest_sha256"],
            expected_touched_paths=["README.md"],
        )
        if readme.read_text(encoding="utf-8") != updated:
            raise DemoError("Could not verify the applied demo patch.")
        delivery["status"] = "applied"
        stage("applied", "Applied and verified the approved patch in the disposable checkout.")

    return {
        "type": "result", "simulated": True, "notice": DEMO_NOTICE,
        "task": {"simulated": True, "goal": goal, "status": outcome.task.status.value},
        "stages": stages,
        "handoff": {"simulated": True, "from": handoff["stopped_provider"], "to": handoff["successor_provider"],
                    "reason": handoff["stop_reason"], "reset_timing_source": handoff["reset_timing_source"]},
        "deliverable": delivery,
    }
