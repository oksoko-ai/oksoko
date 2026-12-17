"""Deterministic regression tests for v0.7.4 (TD-05 durable spool + v0.7.3 field fixes)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import stat
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from oksoko import cli
from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.context import NativeContext
from oksoko.attempt_spool import (
    MAX_RECEIPT_BYTES,
    SpoolConfig,
    inspect_attempt_spool,
    prepare_attempt_spool,
)
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import Mode, PermissionScope, Role, TaskStatus, utc_now_iso
from oksoko.platform import _START_GATE, PlatformUnsupportedError
from oksoko.runner import _WINDOWS_START_GATE, ProcessRunner
from oksoko.store import StateStore


class DurableSpoolRunnerTests(unittest.TestCase):
    def test_windows_gate_publishes_short_events_before_eof(self):
        # Exercise the embedded gate's pump on all platforms without launching a provider.
        block = _WINDOWS_START_GATE.split("    def _pump(", 1)[1].split("    t_o =", 1)[0]
        context = dict(os=os, stat=stat, hashlib=hashlib, max_bytes=65536,
                       oversized_by_stream={"stdout": False}, write_failed_flag=[False], pump_results={})
        exec(textwrap.dedent("    def _pump(" + block), context)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(os, "O_BINARY", getattr(os, "O_BINARY", 0), create=True):
            path = Path(tmp) / "stdout.log"
            event = b'{"type":"rate_limit_event"}\n'
            pipe = mock.Mock(spec=io.BufferedReader)
            def chunks():
                yield event
                self.assertEqual(path.read_bytes(), event)
                yield b""
            pipe.read1.side_effect = chunks()
            pipe.read.side_effect = AssertionError("Buffered read can wait for EOF")
            context["_pump"](pipe, str(path), "stdout")
            self.assertFalse(context["write_failed_flag"][0])
            self.assertEqual(context["pump_results"]["stdout"], (len(event), hashlib.sha256(event).hexdigest()))

    def test_fast_json_command_final_tail_drain_and_cleanup(self) -> None:
        """Constraint 2 & 4: fast exiting JSON command drains trailing bytes and cleans spool after closing handles."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spool = prepare_attempt_spool(root, "att-fast-1", "tsk-fast-1", fencing_token=7)
            runner = ProcessRunner(root / "logs", create=True)
            payload = {"status": "ok", "items": ["x" * 200 for _ in range(50)], "tail": "FINAL_MARKER_999"}
            code = f"import json, sys; sys.stdout.write(json.dumps({payload!r})); sys.stdout.flush()"
            res = runner.run(
                [sys.executable, "-c", code],
                cwd=root,
                timeout_seconds=30,
                spool=spool,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(res.output_incomplete)
            parsed = json.loads(res.stdout)
            self.assertEqual(parsed["tail"], "FINAL_MARKER_999")
            self.assertEqual(len(parsed["items"]), 50)
            # Spool directory was cleaned up after all tail handles closed.
            self.assertFalse(spool.spool_dir.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "bwrap is Linux-only")
    def test_bwrap_ro_bind_writes_via_inherited_fds_while_gate_writes_receipt_outside(self) -> None:
        """Constraint 1: _START_GATE opens spool and writes exit.json outside bwrap; child inside bwrap only uses inherited FDs."""
        try:
            ProcessRunner.verify_readonly_sandbox()
        except PlatformUnsupportedError:
            self.skipTest("trusted bwrap binary not available")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            spool = prepare_attempt_spool(root, "att-bwrap-1", "tsk-bwrap-1", fencing_token=11)
            runner = ProcessRunner(root / "logs", create=True, os_readonly_sandbox=True)
            # Child tries to write to spool_dir directly (must fail with EROFS) and writes JSON to stdout FD.
            child_code = (
                "import errno, json, sys\n"
                f"target = {str(spool.spool_dir / 'illegal.txt')!r}\n"
                "try:\n"
                "    open(target, 'w').write('x')\n"
                "    ro_ok = False\n"
                "except OSError as exc:\n"
                "    ro_ok = exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)\n"
                "sys.stdout.write(json.dumps({'ro_enforced': ro_ok, 'marker': 'bwrap_fd_ok'}))\n"
                "sys.stderr.write('bwrap_err_ok')\n"
            )
            res = runner.run(
                [sys.executable, "-c", child_code],
                cwd=root,
                timeout_seconds=30,
                read_only=True,
                spool=spool,
                preserve_spool=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            parsed = json.loads(res.stdout)
            self.assertTrue(parsed["ro_enforced"], "Child inside bwrap should not be able to write to spool_dir")
            self.assertEqual(parsed["marker"], "bwrap_fd_ok")
            self.assertIn("bwrap_err_ok", res.stderr)
            # Gate wrote verified exit.json outside bwrap.
            inspection = inspect_attempt_spool(
                root,
                "att-bwrap-1",
                expected_task_id="tsk-bwrap-1",
                expected_fencing_token=11,
                expected_pgid=None,
            )
            self.assertEqual(inspection.status, "recovered", inspection.reason)
            assert inspection.recovered is not None
            self.assertEqual(inspection.recovered.returncode, 0)
            self.assertIn("bwrap_fd_ok", inspection.recovered.redacted_stdout)

    def test_oversized_spool_fails_closed_before_hashing(self) -> None:
        """Constraint 3: spools exceeding max_spool_bytes fail closed both in gate and during inspection."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spool = prepare_attempt_spool(root, "att-big-1", "tsk-big-1", fencing_token=3, max_spool_bytes=256)
            runner = ProcessRunner(root / "logs", create=True)
            res = runner.run(
                [sys.executable, "-c", "import sys; sys.stdout.write('A' * 1024)"],
                cwd=root,
                timeout_seconds=30,
                spool=spool,
                preserve_spool=True,
            )
            self.assertEqual(res.returncode, 0)
            # Live bounded disk write: stdout.log on disk must never exceed max_spool_bytes.
            self.assertLessEqual((spool.spool_dir / "stdout.log").stat().st_size, 256)
            receipt = json.loads((spool.spool_dir / "exit.json").read_text(encoding="utf-8"))
            self.assertTrue(receipt["oversized"])
            self.assertTrue(receipt["stdout_oversized"])
            self.assertFalse(receipt["stderr_oversized"])
            self.assertIsNone(receipt["stdout_sha256"])

            insp = inspect_attempt_spool(
                root, "att-big-1", expected_task_id="tsk-big-1", expected_fencing_token=3,
                expected_pgid=None, max_spool_bytes=256,
            )
            self.assertEqual(insp.status, "oversized")
            self.assertIsNone(insp.recovered)

            # The fstat cap also rejects oversized stdout.log when all flags are false.
            (spool.spool_dir / "stdout.log").write_bytes(b"B" * 512)
            receipt["oversized"] = False
            receipt["stdout_oversized"] = False
            receipt["stdout_sha256"] = "0" * 64
            receipt["stderr_sha256"] = hashlib.sha256(b"").hexdigest()
            (spool.spool_dir / "exit.json").write_text(json.dumps(receipt), encoding="utf-8")
            insp2 = inspect_attempt_spool(
                root, "att-big-1", expected_task_id="tsk-big-1", expected_fencing_token=3,
                expected_pgid=None, max_spool_bytes=256,
            )
            self.assertEqual(insp2.status, "oversized")
            self.assertEqual(insp2.reason, "stdout_oversized")
            self.assertIsNone(insp2.recovered)

    def test_stderr_oversized_does_not_truncate_stdout_and_marks_output_incomplete(self) -> None:
        """Round 2 New P1 #2: per-stream oversized isolation + output_incomplete when spool overflows."""
        class _DummyObserver:
            line_oriented = False
            def feed(self, chunk):
                return None
            def result(self):
                return True, "ok"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spool = prepare_attempt_spool(root, "att-errbig-1", "tsk-errbig-1", fencing_token=4, max_spool_bytes=128)
            runner = ProcessRunner(root / "logs", create=True)
            res = runner.run(
                [sys.executable, "-c", "import sys; sys.stderr.write('E'*512); sys.stdout.write('OK_STDOUT')"],
                cwd=root,
                timeout_seconds=30,
                spool=spool,
                preserve_spool=True,
                stdout_observer=_DummyObserver(),
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout, "OK_STDOUT")
            receipt = json.loads((spool.spool_dir / "exit.json").read_text(encoding="utf-8"))
            self.assertFalse(receipt["stdout_oversized"])
            self.assertTrue(receipt["stderr_oversized"])
            self.assertIsNotNone(receipt["stdout_sha256"])
            self.assertIsNone(receipt["stderr_sha256"])
            self.assertTrue(res.output_incomplete)
            self.assertEqual(res.stdout_validation, (False, None))

    def test_missing_oversized_or_write_failed_receipt_marks_output_incomplete(self) -> None:
        cases = (
            ("missing", "os.replace(tmp_path, dst_path)", "os.unlink(tmp_path)"),
            (
                "oversized",
                'json.dumps(receipt, sort_keys=True).encode("utf-8")',
                f"json.dumps(receipt, sort_keys=True).encode('utf-8').ljust({MAX_RECEIPT_BYTES + 1}, b' ')",
            ),
            ("write_failed", "h.update(blk)", "raise OSError('Injected spool write failure')"),
        )
        for case, original, replacement in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                spool = prepare_attempt_spool(root, "att-receipt-1", "tsk-receipt-1", fencing_token=5)
                runner = ProcessRunner(root / "logs", create=True)
                # Change the gate before launch so receipt generation cannot race the runner's read.
                with mock.patch.multiple(
                    "oksoko.runner",
                    _START_GATE=_START_GATE.replace(original, replacement),
                    _WINDOWS_START_GATE=_WINDOWS_START_GATE.replace(original, replacement),
                ):
                    res = runner.run(
                        [sys.executable, "-c", "print('output')"],
                        cwd=root,
                        timeout_seconds=30,
                        spool=spool,
                        preserve_spool=True,
                    )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIs(res.output_incomplete, True)
                receipt_path = spool.spool_dir / "exit.json"
                if case == "missing":
                    self.assertFalse(receipt_path.exists())
                elif case == "oversized":
                    self.assertEqual(receipt_path.stat().st_size, MAX_RECEIPT_BYTES + 1)
                else:
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    self.assertIs(receipt["write_failed"], True)

    def test_invalid_receipt_flags_or_missing_digest_mark_output_incomplete(self) -> None:
        receipt = {
            "oversized": False,
            "stdout_oversized": False,
            "stderr_oversized": False,
            "write_failed": False,
            "stderr_sha256": hashlib.sha256(b"").hexdigest(),
        }
        with_stdout_digest = {**receipt, "stdout_sha256": hashlib.sha256(b"output").hexdigest()}
        cases = {
            "null_oversized": {**with_stdout_digest, "oversized": None},
            "zero_write_failed": {**with_stdout_digest, "write_failed": 0},
            "missing_stdout_sha256": receipt,
        }
        for case, invalid_receipt in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                spool = prepare_attempt_spool(root, "att-invalid-1", "tsk-invalid-1", fencing_token=5)
                runner = ProcessRunner(root / "logs", create=True)
                with mock.patch(
                    "oksoko.runner._read_private_bounded",
                    return_value=(json.dumps(invalid_receipt).encode("utf-8"), None),
                ):
                    res = runner.run(
                        [sys.executable, "-c", "print('output', end='')"],
                        cwd=root,
                        timeout_seconds=30,
                        spool=spool,
                    )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIs(res.output_incomplete, True)

    @unittest.skipUnless(sys.platform.startswith("linux"), "real Linux <boot_id>:<starttime> test")
    def test_real_start_gate_receipt_matches_linux_process_start_id_in_reconcile(self) -> None:
        """Round 1 P1 #1 & P1 #2: real _START_GATE receipt matches store process_start_id and survives until commit."""
        from oksoko.platform import get_platform
        from oksoko.runner import attempt_spool_context

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            store = StateStore(root / "oksoko.db")
            proj_dir = root / "proj"
            proj_dir.mkdir()
            project = store.register_project(proj_dir, allowed_providers=["claude"])
            session = store.create_director_session(project.project_id, "claude", Mode.SOLO, pid=999999)
            lease = store.get_lease(project.project_id)
            assert lease is not None
            task, _ = store.create_task(
                project_id=project.project_id,
                session_id=lease.session_id,
                director_provider="claude",
                assigned_provider="claude",
                role=Role.DIRECTOR,
                mode=Mode.SOLO,
                description="real gate test",
                permission_scope=PermissionScope.READ_ONLY,
                working_dir=str(proj_dir),
            )
            with store.transaction() as tx:
                tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (task.task_id,))
            att_id = store.record_attempt_start(task.task_id, lease.session_id, "claude", 1, None)
            spool = prepare_attempt_spool(root, att_id, task.task_id, lease.fencing_token)
            runner = ProcessRunner(root / "logs", create=True)

            def on_start(pid: int):
                store.update_attempt_pid(att_id, pid, pgid=pid)
                start_id = get_platform().process_start_id(pid)
                with store.transaction() as tx:
                    tx.execute(
                        "UPDATE attempts SET launch_authorized = 1, launch_acknowledged = 1, "
                        "process_start_id = ? WHERE attempt_id = ?",
                        (start_id, att_id),
                    )
                return None

            with attempt_spool_context(spool, preserve_spool=True):
                res = runner.run(
                    [sys.executable, "-c", "import sys; sys.stdout.write('real_gate_output_ok')"],
                    cwd=root,
                    timeout_seconds=30,
                    on_start=on_start,
                )
            self.assertEqual(res.returncode, 0)
            # Spool MUST still exist after runner.run() returns (before record_attempt_finish commits).
            self.assertTrue((spool.spool_dir / "exit.json").exists())

            # Simulate supervisor crash before record_attempt_finish(): reconcile must recover using real start_id!
            recovered = store.reconcile_stale_leases(pid_alive_fn=lambda _pid: False, project_id=project.project_id)
            self.assertEqual(len(recovered), 1)
            self.assertEqual(recovered[0].get("recovered_attempts"), [att_id])
            updated = store.get_task(task.task_id)
            assert updated is not None
            self.assertEqual(updated.status, TaskStatus.NEEDS_REVIEW)
            self.assertIn("real_gate_output_ok", updated.result_summary or "")


class OrphanSpoolReconciliationTests(unittest.TestCase):
    def _setup_orphaned_attempt(self, root: Path, *, attempt_id: str, secret_stdout: str):
        store = StateStore(root / "oksoko.db")
        proj_dir = root / "proj"
        proj_dir.mkdir()
        project = store.register_project(proj_dir, allowed_providers=["claude", "codex"])
        session = store.create_director_session(project.project_id, "codex", Mode.SOLO, pid=999999)
        lease = store.get_lease(project.project_id)
        assert lease is not None
        task, _ = store.create_task(
            project_id=project.project_id,
            session_id=lease.session_id,
            director_provider="codex",
            assigned_provider="claude",
            role=Role.DIRECTOR,
            mode=Mode.SOLO,
            description="audit repo",
            permission_scope=PermissionScope.READ_ONLY,
            working_dir=str(proj_dir),
        )
        with store.transaction() as tx:
            tx.execute("UPDATE tasks SET status = 'running' WHERE task_id = ?", (task.task_id,))
        att_id = store.record_attempt_start(
            task.task_id, lease.session_id, "claude", 1, 424242, pgid=424242,
        )
        with store.transaction() as tx:
            tx.execute(
                "UPDATE attempts SET launch_authorized = 1, launch_acknowledged = 1, "
                "process_start_id = 'linux-ticks:12345' WHERE attempt_id = ?",
                (att_id,),
            )
        spool = prepare_attempt_spool(root, att_id, task.task_id, lease.fencing_token)
        out_bytes = secret_stdout.encode("utf-8")
        err_bytes = b""
        (spool.spool_dir / "stdout.log").write_bytes(out_bytes)
        (spool.spool_dir / "stderr.log").write_bytes(err_bytes)
        if os.name != "nt":
            os.chmod(spool.spool_dir / "stdout.log", 0o600)
            os.chmod(spool.spool_dir / "stderr.log", 0o600)
        receipt = {
            "attempt_id": att_id,
            "task_id": task.task_id,
            "fencing_token": lease.fencing_token,
            "pgid": 424242,
            "process_start_id": "linux-ticks:12345",
            "returncode": 0,
            "finished_at": utc_now_iso(),
            "stdout_bytes": len(out_bytes),
            "stderr_bytes": 0,
            "stdout_sha256": hashlib.sha256(out_bytes).hexdigest(),
            "stderr_sha256": hashlib.sha256(err_bytes).hexdigest(),
            "oversized": False,
        }
        (spool.spool_dir / "exit.json").write_text(json.dumps(receipt), encoding="utf-8")
        if os.name != "nt":
            os.chmod(spool.spool_dir / "exit.json", 0o600)
        return store, project, lease, task, att_id, spool

    def test_reconcile_recovers_verified_orphan_output_redacted_into_needs_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = "sk-ant-api03-SECRETTOKENVALUE1234567890"
            store, project, lease, task, att_id, _ = self._setup_orphaned_attempt(
                root, attempt_id="att-rec-1", secret_stdout=f"Result ok token={secret}",
            )
            recovered = store.reconcile_stale_leases(pid_alive_fn=lambda _pid: False, project_id=project.project_id)
            self.assertEqual(len(recovered), 1)
            self.assertEqual(recovered[0]["recovered_attempts"], [att_id])

            updated_task = store.get_task(task.task_id)
            assert updated_task is not None
            # Fail-closed: never silently promoted to SUCCEEDED.
            self.assertEqual(updated_task.status, TaskStatus.NEEDS_REVIEW)
            self.assertIn("Result ok", updated_task.result_summary or "")
            self.assertNotIn(secret, updated_task.result_summary or "")

            attempts = store.list_attempts(task.task_id)
            self.assertEqual(attempts[-1]["status"], "recovered")
            self.assertTrue(attempts[-1]["exit_receipt_sha256"])
            self.assertNotIn(secret, attempts[-1]["recovered_output"] or "")

    def test_reconcile_fails_closed_on_tampered_digest_or_fence_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store, project, _lease, task, att_id, spool = self._setup_orphaned_attempt(
                root, attempt_id="att-bad-1", secret_stdout="original",
            )
            # Tamper stdout after receipt was written.
            (spool.spool_dir / "stdout.log").write_bytes(b"tampered")
            recovered = store.reconcile_stale_leases(pid_alive_fn=lambda _pid: False, project_id=project.project_id)
            self.assertEqual(len(recovered), 1)
            self.assertNotIn("recovered_attempts", recovered[0])
            self.assertIn(att_id, recovered[0].get("spool_diagnostics", {}))
            attempts = store.list_attempts(task.task_id)
            self.assertEqual(attempts[-1]["status"], "launch_uncertain")
            self.assertIsNone(attempts[-1]["recovered_output"])
            updated_task = store.get_task(task.task_id)
            assert updated_task is not None
            self.assertEqual(updated_task.status, TaskStatus.NEEDS_REVIEW)

    def test_inspect_rejects_non_false_write_failed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, _, lease, task, att_id, spool = self._setup_orphaned_attempt(
                root, attempt_id="att-write-failed-1", secret_stdout="output",
            )
            receipt_path = spool.spool_dir / "exit.json"
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            for write_failed in (True, 0):
                with self.subTest(write_failed=write_failed):
                    receipt["write_failed"] = write_failed
                    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                    insp = inspect_attempt_spool(
                        root, att_id, expected_task_id=task.task_id,
                        expected_fencing_token=lease.fencing_token, expected_pgid=424242,
                    )
                    self.assertEqual(insp.status, "invalid")
                    self.assertEqual(insp.reason, "spool_write_failed")

    def test_inspect_validates_oversized_flags(self) -> None:
        cases = (
            ({"oversized": False, "stdout_oversized": True}, "invalid", "contradictory_oversized_flags"),
            ({"oversized": False, "stderr_oversized": True}, "invalid", "contradictory_oversized_flags"),
            ({"stdout_oversized": True}, "oversized", "spool_marked_oversized"),
            ({"oversized": 0}, "invalid", "invalid_oversized_flag"),
            ({"stdout_oversized": None}, "invalid", "invalid_oversized_flag"),
            ({"oversized": True, "stderr_oversized": 0}, "invalid", "invalid_oversized_flag"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, _, lease, task, att_id, spool = self._setup_orphaned_attempt(
                root, attempt_id="att-oversized-flags-1", secret_stdout="output",
            )
            receipt_path = spool.spool_dir / "exit.json"
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            del receipt["oversized"]
            for flags, status, reason in cases:
                with self.subTest(flags=flags):
                    receipt_path.write_text(json.dumps({**receipt, **flags}), encoding="utf-8")
                    inspection = inspect_attempt_spool(
                        root, att_id, expected_task_id=task.task_id,
                        expected_fencing_token=lease.fencing_token, expected_pgid=424242,
                    )
                    self.assertEqual(inspection.status, status)
                    self.assertEqual(inspection.reason, reason)

    @unittest.skipUnless(os.name == "posix", "symlink test requires POSIX")
    def test_inspect_rejects_symlink_spool_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store, project, lease, task, att_id, spool = self._setup_orphaned_attempt(
                root, attempt_id="att-sym-1", secret_stdout="hello",
            )
            decoy = root / "decoy.txt"
            decoy.write_text("hello", encoding="utf-8")
            (spool.spool_dir / "stdout.log").unlink()
            (spool.spool_dir / "stdout.log").symlink_to(decoy)
            insp = inspect_attempt_spool(
                root, att_id, expected_task_id=task.task_id,
                expected_fencing_token=lease.fencing_token, expected_pgid=424242,
            )
            self.assertEqual(insp.status, "invalid")


class V073FieldFixesTests(unittest.TestCase):
    def test_quota_history_changed_project_inode_falls_back_global_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "myproj"
            proj_dir.mkdir()
            eng = OksokoEngine(paths=resolve_paths(root / "oksoko-home"))
            eng.init_project(proj_dir)
            eng.store.record_quota_measurement(
                "att-qh-1", task_id="tsk-qh-1", parent_task_id=None,
                profile_id="codex-5", provider="codex", quota_pool="codex:codex-5",
                before=None, started_at=utc_now_iso(),
            )
            # Replace directory via rename to guarantee a different inode.
            moved = root / "myproj-old"
            proj_dir.rename(moved)
            proj_dir.mkdir()

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--project", str(proj_dir), "quota", "history", "--json"], engine=eng)
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["scope"], "global")
            self.assertTrue(payload["warnings"])
            self.assertEqual(payload["measurement_count"], 1)

    def test_agy_probe_retries_once_on_transient_error_and_never_on_auth_or_paid(self) -> None:
        ctx = mock.MagicMock(spec=NativeContext)
        ctx.binary = "/usr/bin/agy"
        ctx.verify = mock.MagicMock()

        ok_json = json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}})

        with mock.patch.object(AgyAdapter, "_TRANSIENT_PROBE_BACKOFF_SECONDS", 0.0):
            # 1) Transient timeout then success -> retried once (2 calls total).
            with mock.patch(
                "oksoko.adapters.agy.run_probe_cmd",
                side_effect=[(-1, "", "Probe command timed out after 30s"), (0, ok_json, "")],
            ) as m:
                rc, data = AgyAdapter._probe(ctx, "usage")
                self.assertEqual(rc, 0)
                self.assertEqual(data, {"groups": []})
                self.assertEqual(m.call_count, 2)
                self.assertEqual(ctx.verify.call_count, 1)

            # 2) Persistent transient timeout -> max 1 retry (2 calls total), fails closed.
            ctx.verify.reset_mock()
            with mock.patch(
                "oksoko.adapters.agy.run_probe_cmd",
                side_effect=[
                    (-1, "", "Probe command timed out after 30s"),
                    (-1, "", "Probe command timed out after 30s"),
                ],
            ) as m:
                rc, data = AgyAdapter._probe(ctx, "usage")
                self.assertEqual(rc, -1)
                self.assertEqual(data, {})
                self.assertEqual(m.call_count, 2)

            # 3) Permanent rc=-1 spawn error or byte-limit error -> 0 retries, fail-closed.
            ctx.verify.reset_mock()
            for permanent_err in (
                "No such file or directory",
                "Probe command output exceeded maximum byte limit",
                "[Errno 11] Resource temporarily unavailable",
                "[Errno 110] Probe command timed out",
                "spawn timed out",
            ):
                with self.subTest(stderr=permanent_err), mock.patch(
                    "oksoko.adapters.agy.run_probe_cmd", return_value=(-1, "", permanent_err),
                ) as m:
                    rc, data = AgyAdapter._probe(ctx, "usage")
                    self.assertEqual(rc, -1)
                    self.assertEqual(data, {})
                    self.assertEqual(m.call_count, 1)
                    ctx.verify.assert_not_called()

            # 3) Explicit auth failure -> 0 retries (1 call total), fail-closed.
            ctx.verify.reset_mock()
            with mock.patch("oksoko.adapters.agy.run_probe_cmd", return_value=(1, "", "User is not signed in")) as m:
                rc, data = AgyAdapter._probe(ctx, "usage")
                self.assertEqual(rc, 1)
                self.assertEqual(data, {})
                self.assertEqual(m.call_count, 1)

            # 4) Paid API rc=2 -> 0 retries (1 call total), fail-closed.
            with mock.patch("oksoko.adapters.agy.run_probe_cmd", return_value=(2, "", "")) as m:
                rc, data = AgyAdapter._probe(ctx, "usage")
                self.assertEqual(rc, 2)
                self.assertEqual(data, {})
                self.assertEqual(m.call_count, 1)

            # 5) Unknown non-zero failure (not in transient allowlist) -> 0 retries, fail-closed.
            with mock.patch("oksoko.adapters.agy.run_probe_cmd", return_value=(1, "", "unexpected permanent error")) as m:
                rc, data = AgyAdapter._probe(ctx, "usage")
                self.assertEqual(rc, 1)
                self.assertEqual(data, {})
                self.assertEqual(m.call_count, 1)

    def test_known_limitations_en_and_tr_document_linux_bwrap_fallback(self) -> None:
        repo = Path(__file__).resolve().parent.parent
        en_text = (repo / "KNOWN_LIMITATIONS.md").read_text(encoding="utf-8")
        tr_text = (repo / "docs" / "tr" / "KNOWN_LIMITATIONS.md").read_text(encoding="utf-8")
        self.assertIn("network_isolated=false", en_text)
        self.assertIn("including on Linux fallback hosts", en_text)
        self.assertIn("network_isolated=false", tr_text)
        self.assertIn("Linux yedek ortamları", tr_text)


if __name__ == "__main__":
    unittest.main()
