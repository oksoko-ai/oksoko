"""Offline tests for the opt-in Codex app-server pilot."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.codex import CodexAdapter
from oksoko.models import PermissionScope
from oksoko.platform import get_platform
from oksoko.store import ContinuityReplayBlockedError, ContinuityState, InvalidTransitionError, StateStore
from oksoko.warm_codex import WarmCodexError, WarmCodexPool


_FAKE_SERVER = r'''
import json
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

assert sys.argv[-1] == "app-server"
assert "mcp_servers={}" in sys.argv
assert 'web_search="disabled"' in sys.argv
assert "OPENAI_API_KEY" not in os.environ and "CODEX_API_KEY" not in os.environ
trace = Path("wire.jsonl")
chat_only = "features.shell_tool=false" in sys.argv
thread = None
child = None

def send(message):
    print(json.dumps(message), flush=True)

def notify(method, **params):
    send({"method": method, "params": params})

def result(request, **value):
    send({"id": request["id"], "result": value})

def terminate(*args):
    if child is not None:
        child.wait(timeout=2)
    raise SystemExit()

for line in sys.stdin:
    request = json.loads(line)
    method, params = request["method"], request["params"]
    with trace.open("a", encoding="utf-8") as log:
        print(json.dumps([os.getpid(), method, chat_only]), file=log)
    if method == "initialize":
        result(request, userAgent="offline-fixture")
    elif method == "initialized":
        print(json.dumps({"method": "account/updated", "params": {"authMode": "chatgpt"}}), flush=True)
        continue
    elif method == "account/read":
        assert params == {"refreshToken": False}
        account_file = Path("provider-account")
        email = account_file.read_text() if account_file.exists() else "fixture@example.test"
        result(request, account={"type": "chatgpt", "email": email, "planType": "team"})
    elif method in ("thread/start", "thread/resume"):
        assert params["cwd"] == os.getcwd()
        assert params["sandbox"] == "read-only" and params["approvalPolicy"] == "never"
        if method == "thread/resume":
            assert params["excludeTurns"] is True
            thread = params["threadId"]
        else:
            thread = uuid.uuid4().hex
        sandbox = "workspaceWrite" if Path("unsafe-policy").exists() else "readOnly"
        result(request, thread={"id": thread}, cwd=os.getcwd(), approvalPolicy="never",
               sandbox={"type": sandbox, "networkAccess": False}, modelProvider="openai")
    elif method == "turn/start":
        assert params["threadId"] == thread
        assert params["cwd"] == os.getcwd()
        assert params["approvalPolicy"] == "never"
        assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
        assert params["input"][0]["type"] == "text"
        prompt = params["input"][0]["text"]
        turn = uuid.uuid4().hex
        if prompt == "drop-before-ack":
            raise SystemExit()
        if prompt == "start-child":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], shell=False)
            signal.signal(signal.SIGTERM, terminate)
            Path("child-pid").write_text(str(child.pid))
        event = {"threadId": thread, "turnId": turn}
        notify("item/agentMessage/delta", **event, itemId="a", delta="draft ")
        result(request, turn={"id": turn, "status": "inProgress"})
        notify("item/agentMessage/delta", **event, itemId="a", delta="text")
        if prompt == "drop-after-ack":
            raise SystemExit()
        if prompt == "wait-for-timeout":
            next(sys.stdin)
            raise AssertionError("A second request arrived while the turn was active")
        notify("item/agentMessage/delta", threadId="foreign", turnId=turn, itemId="other", delta="wrong")
        notify("item/agentMessage/delta", threadId=thread, turnId="foreign", itemId="other", delta="wrong")
        notify("item/completed", **event, item={"type": "agentMessage", "id": "a", "text": "Final"})
        notify("item/agentMessage/delta", **event, itemId="a", delta="late duplicate")
        notify("item/agentMessage/delta", **event, itemId="b", delta="second ")
        notify("item/agentMessage/delta", **event, itemId="b", delta="message")
        status = "failed" if prompt == "provider-failed" else "completed"
        notify("turn/completed", threadId=thread, turn={"id": turn, "status": status, "items": []})
        if prompt == "complete-and-exit":
            raise SystemExit()
    else:
        raise AssertionError("Unexpected method")
'''


@unittest.skipUnless(os.name == "posix", "The fixture uses a POSIX executable script and signals")
class WarmCodexPilotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.config = self.root / "profile"
        self.config.mkdir()
        self.binary = self.root / "codex"
        self.binary.write_text(f"#!{sys.executable}\n" + _FAKE_SERVER, encoding="utf-8")
        self.binary.chmod(0o700)
        self.store = StateStore(self.root / "state.db")
        self.adapter = CodexAdapter(config_root=self.config)
        binary_patch = patch.object(self.adapter, "_find_binary", return_value=str(self.binary))
        binary_patch.start()
        self.addCleanup(binary_patch.stop)

    def run_turn(self, pool, key, prompt="hello", **overrides):
        options = {
            "auth_profile": "profile-a", "project_id": "project-a", "workspace_path": self.workspace,
            "permission_scope": PermissionScope.READ_ONLY, "idempotency_key": key, "timeout_seconds": 4,
        }
        return self.adapter.run_warm_turn(pool, prompt, **(options | overrides))

    def trace(self, workspace=None):
        return [json.loads(line) for line in ((workspace or self.workspace) / "wire.jsonl").read_text().splitlines()]

    def test_reader_backpressure_blocks_turn_before_hidden_account_change(self):
        from oksoko.warm_codex import _AppServer
        import io
        import queue
        from unittest.mock import Mock
        server = _AppServer.__new__(_AppServer)
        server._incoming = queue.Queue(maxsize=16)
        server._outgoing = queue.Queue()
        server._inbound_epoch = 0
        server.canceled = server._turn_deadline = None
        server._publishing = 0
        server._wire_lock = threading.Lock()
        server._account_changed = threading.Event()
        server._stopped = threading.Event()
        server.account_bound = True
        server.proc = Mock()
        server.proc.stdout = io.BytesIO(b'{"method":"notice"}\n' * 17 + b'{"method":"account/updated"}\n')
        reader = threading.Thread(target=server._read)
        reader.start()
        try:
            with server._incoming.not_empty:
                self.assertTrue(server._incoming.not_empty.wait_for(
                    lambda: len(server._incoming.queue) == 16, timeout=3))
            self.assertFalse(server._account_changed.is_set())
            with self.assertRaisesRegex(WarmCodexError, "Pending Codex notifications"):
                server.send("turn/start", {})
            self.assertTrue(server._outgoing.empty())
        finally:
            server._stopped.set()
            reader.join(timeout=3)
        self.assertFalse(reader.is_alive())

    def test_draining_backlog_does_not_reauthorize_a_queued_prompt(self):
        import queue
        from unittest.mock import Mock
        from oksoko.warm_codex import _AppServer
        server = _AppServer.__new__(_AppServer)
        server._incoming = queue.Queue(maxsize=16)
        server._outgoing = queue.Queue()
        server._inbound_epoch = 0
        server.canceled = server._turn_deadline = None
        server._publishing = 0
        server._wire_lock = threading.Lock()
        server.account_bound = True
        server._account_changed = threading.Event()
        server._stopped = threading.Event()
        server.proc = Mock()
        server.send("turn/start", {"prompt": "fixture"})
        for _ in range(16):
            server._enqueue(b'{"method":"notice"}\n')
        for _ in range(16):
            server._incoming.get_nowait()
        server._outgoing.put_nowait(None)
        with patch("oksoko.warm_codex.os.write", return_value=1024) as write:
            server._write()
        write.assert_not_called()
        self.assertIsNone(server._incoming.get_nowait())

    def test_wire_serializes_account_publication_and_all_partial_writes(self):
        import queue
        from unittest.mock import Mock
        from oksoko.warm_codex import _AppServer
        for incoming_first in (True, False):
            server = _AppServer.__new__(_AppServer)
            server._incoming = queue.Queue(maxsize=16)
            server._outgoing = queue.Queue()
            server._inbound_epoch = server._publishing = 0
            server._wire_lock = threading.Lock()
            server.canceled = server._turn_deadline = None
            server.account_bound = True
            server._account_changed = threading.Event()
            server._stopped = threading.Event()
            server.proc = Mock()
            update = b'{"method":"account/updated"}\n'
            sent = bytearray()
            def descriptor():
                if incoming_first:
                    server._enqueue(update)
                return 42
            server.proc.stdin.fileno.side_effect = descriptor
            def write(fd, chunk):
                self.assertTrue(server._wire_lock.locked())
                self.assertFalse(server._account_changed.is_set())
                sent.extend(chunk[:3])
                return min(3, len(chunk))
            server.send("turn/start", {"prompt": "fixture"})
            server._outgoing.put_nowait(None)
            with patch("oksoko.warm_codex.os.write", side_effect=write):
                server._write()
            if incoming_first:
                self.assertEqual(sent, b"")
            else:
                self.assertEqual(json.loads(sent)["method"], "turn/start")
                server._enqueue(update)
            self.assertTrue(server._account_changed.is_set())

    @unittest.skipUnless(os.name == "posix", "POSIX pipe fixture")
    def test_stalled_pipe_never_completes_a_turn_after_invalidation(self):
        import queue
        from unittest.mock import Mock
        from oksoko.warm_codex import _AppServer
        for reason in ("change", "shutdown", "timeout"):
            server = _AppServer.__new__(_AppServer)
            server._incoming = queue.Queue(maxsize=16)
            server._outgoing = queue.Queue()
            server._inbound_epoch = server._publishing = 0
            server._wire_lock = threading.Lock()
            server.canceled = server._turn_deadline = None
            server.account_bound = True
            server._account_changed = threading.Event()
            server._stopped = threading.Event()
            server.proc = Mock()
            r, w = os.pipe()
            with os.fdopen(r, "rb", buffering=0) as reader, os.fdopen(w, "wb", buffering=0) as writer:
                server.proc.stdin = writer
                os.set_blocking(w, False)
                # Fill the pipe first so the test is independent of pipe capacity.
                with self.assertRaises(BlockingIOError):
                    while True:
                        os.write(w, b"x" * 4096)
                server.send("turn/start", {"prompt": "y" * 100050})
                server._outgoing.put_nowait(None)
                blocked = threading.Event()
                actual_write = os.write
                def observe(fd, data):
                    try:
                        return actual_write(fd, data)
                    except BlockingIOError:
                        blocked.set()
                        raise
                with patch("oksoko.warm_codex.os.write", side_effect=observe):
                    thread = threading.Thread(target=server._write, daemon=True)
                    thread.start()
                    self.assertTrue(blocked.wait(2))
                    if reason == "change":
                        server._enqueue(b'{"method":"account/updated"}\n')
                    elif reason == "shutdown":
                        with server._wire_lock:
                            server._stopped.set()
                    else:
                        server._turn_deadline = 0.0
                    thread.join(2)
                    self.assertFalse(thread.is_alive())
                writer.close()
                self.assertNotIn(b"\n", reader.read())

    def test_queued_account_change_stops_submission_before_turn_start(self):
        from oksoko.warm_codex import _AppServer
        send = _AppServer.send
        def changed(server, method, params, **kwargs):
            if method == "turn/start":
                server._enqueue(b'{"method":"account/updated","params":{}}\n')
            return send(server, method, params, **kwargs)
        with WarmCodexPool(self.store) as pool, patch.object(_AppServer, "send", changed):
            with self.assertRaisesRegex(WarmCodexError, "account change"):
                self.run_turn(pool, "changed-before-start")
        self.assertFalse(any(method == "turn/start" for _, method, _ in self.trace()))

    def test_session_reuse_and_isolation_for_every_binding_field(self):
        alternate = self.root / "other-workspace"
        alternate.mkdir()
        with WarmCodexPool(self.store) as pool:
            initial = self.run_turn(pool, "first")
            same = self.run_turn(pool, "same")
            self.assertEqual(initial.receipt.thread_id, same.receipt.thread_id)
            distinct = [
                self.run_turn(pool, "profile", auth_profile="profile-b"),
                self.run_turn(pool, "project", project_id="project-b"),
                self.run_turn(pool, "workspace", workspace_path=alternate),
                self.run_turn(pool, "scope", permission_scope=PermissionScope.CHAT_ONLY),
            ]
            # The adapter captures the account context from disk on each call.
            (self.config / "auth.json").write_text('{"email":"other@example.test"}')
            distinct.append(self.run_turn(pool, "drift"))
            threads = {value.receipt.thread_id for value in distinct}
            self.assertEqual(len(threads), len(distinct))
            self.assertNotIn(initial.receipt.thread_id, threads)
            self.assertIn(True, [chat_only for _, method, chat_only in self.trace() if method == "turn/start"])
            self.assertEqual(sum(method == "initialize" for _, method, _ in self.trace()), 5)
            with self.assertRaisesRegex(WarmCodexError, "resume receipt"):
                self.run_turn(pool, "invalid-resume", resume_from=initial.receipt.receipt_id)

    def test_workspace_write_refused_before_native_context_or_receipt(self):
        with WarmCodexPool(self.store) as pool, patch.object(self.adapter, "native_context") as context:
            with self.assertRaisesRegex(ValueError, "chat_only and read_only"):
                self.run_turn(pool, "forbidden", permission_scope=PermissionScope.WORKSPACE_WRITE)
        context.assert_not_called()
        self.assertIsNone(self.store.latest_continuity_receipt("forbidden"))
        self.assertFalse((self.workspace / "wire.jsonl").exists())

    def test_server_account_drift_discards_live_session_without_submitting(self):
        with WarmCodexPool(self.store) as pool:
            first = self.run_turn(pool, "first")
            (self.workspace / "provider-account").write_text("drifted@example.test")
            with self.assertRaisesRegex(WarmCodexError, "active Codex account changed"):
                self.run_turn(pool, "drift")
            self.assertEqual(self.store.latest_continuity_receipt("drift").state, ContinuityState.FAILED)
            self.assertEqual(sum(method == "turn/start" for _, method, _ in self.trace()), 1)
            with self.assertRaisesRegex(WarmCodexError, "different Codex account"):
                self.run_turn(pool, "invalid-resume", resume_from=first.receipt.receipt_id)
            fresh = self.run_turn(pool, "fresh")
            self.assertNotEqual(first.receipt.thread_id, fresh.receipt.thread_id)

    def test_server_must_confirm_read_only_policy_before_submission(self):
        (self.workspace / "unsafe-policy").touch()
        with WarmCodexPool(self.store) as pool:
            with self.assertRaisesRegex(WarmCodexError, "read-only policy"):
                self.run_turn(pool, "unsafe-policy")
        self.assertNotIn("turn/start", [method for _, method, _ in self.trace()])
        self.assertEqual(self.store.latest_continuity_receipt("unsafe-policy").state, ContinuityState.FAILED)

    def test_idle_reaper_terminates_entire_process_group_and_allows_resume(self):
        platform = get_platform()
        real_terminate = platform.terminate_process_group
        stopped = threading.Event()
        groups = []

        def terminate(pid, *, grace_seconds):
            result = real_terminate(pid, grace_seconds=grace_seconds)
            groups.append((pid, result))
            stopped.set()
            return result

        with patch.object(platform, "terminate_process_group", side_effect=terminate):
            with WarmCodexPool(self.store, idle_ttl_seconds=0.04) as pool:
                first = self.run_turn(pool, "first", "start-child")
                pid = self.trace()[0][0]
                child_pid = int((self.workspace / "child-pid").read_text())
                self.assertTrue(stopped.wait(4), "Idle reaper did not terminate the process group")
                self.assertIn((pid, True), groups)
                self.assertFalse(platform.is_pid_alive(child_pid))
                self.assertFalse(platform.is_process_group_alive(pid))
                resumed = self.run_turn(pool, "resumed", resume_from=first.receipt.receipt_id)
                self.assertEqual(first.receipt.thread_id, resumed.receipt.thread_id)
                self.assertIn("thread/resume", [method for _, method, _ in self.trace()])
                self.assertNotEqual(first.receipt.turn_id, resumed.receipt.turn_id)

    def test_cursor_and_stream_reconstruction_across_client_restart(self):
        with WarmCodexPool(self.store) as pool:
            first = self.run_turn(pool, "first", "complete-and-exit")
        saved = StateStore(self.store.db_path).get_continuity_receipt(first.receipt.receipt_id)
        self.assertEqual(saved, first.receipt)
        self.assertEqual(first.output_text, "Final\n\nsecond message")
        self.assertEqual(saved.sequence, 6)
        self.assertEqual(saved.state, ContinuityState.COMPLETED)
        with WarmCodexPool(StateStore(self.store.db_path)) as pool:
            resumed = self.run_turn(pool, "resumed", resume_from=saved.receipt_id)
        self.assertEqual(saved.thread_id, resumed.receipt.thread_id)
        self.assertEqual(resumed.receipt.sequence, saved.sequence)
        self.assertEqual(resumed.output_text, first.output_text)

    def test_receipts_block_replay_until_explicitly_reconciled(self):
        expected = {
            "drop-before-ack": [ContinuityState.SUBMITTING, ContinuityState.OUTCOME_UNKNOWN],
            "drop-after-ack": [ContinuityState.SUBMITTING, ContinuityState.ACCEPTED, ContinuityState.OUTCOME_UNKNOWN],
        }
        for mode, states in expected.items():
            with self.subTest(mode=mode):
                with WarmCodexPool(self.store) as pool, patch.object(
                    self.store, "transition_continuity_receipt", wraps=self.store.transition_continuity_receipt,
                ) as transition:
                    with self.assertRaisesRegex(WarmCodexError, "stream closed"):
                        self.run_turn(pool, mode, mode)
                    self.assertEqual([call.args[1] for call in transition.call_args_list], states)
                    unknown = StateStore(self.store.db_path).latest_continuity_receipt(mode)
                    self.assertEqual(unknown.state, ContinuityState.OUTCOME_UNKNOWN)
                    self.assertIsNotNone(unknown.thread_id)
                    self.assertEqual(unknown.turn_id is not None, mode == "drop-after-ack")
                    before = self.trace()
                    with self.assertRaisesRegex(ContinuityReplayBlockedError, "outcome_unknown"):
                        self.run_turn(pool, mode)
                    self.assertEqual(before, self.trace())
                    reconciled = self.store.reconcile_continuity_receipt(unknown.receipt_id)
                    self.assertEqual(reconciled.state, ContinuityState.RECONCILED)
                    completed = self.run_turn(pool, mode)
                    self.assertNotEqual(unknown.receipt_id, completed.receipt.receipt_id)
                    self.assertEqual(completed.receipt.state, ContinuityState.COMPLETED)
                    with self.assertRaisesRegex(ContinuityReplayBlockedError, "completed"):
                        self.run_turn(pool, mode)

    def test_known_provider_failure_and_secret_free_receipts(self):
        key = "private-caller-idempotency-key"
        with WarmCodexPool(self.store) as pool:
            failed = self.run_turn(pool, key, "provider-failed")
            self.assertEqual(failed.receipt.state, ContinuityState.FAILED)
            completed = self.run_turn(pool, key, "private-test-prompt")
            self.assertEqual(completed.receipt.state, ContinuityState.COMPLETED)
        with closing(sqlite3.connect(self.store.db_path)) as conn:
            state = "\n".join(conn.iterdump())
        for secret in (key, "private-test-prompt", "fixture@example.test", "second message", str(self.workspace)):
            self.assertNotIn(secret, state)

    def test_accepted_timeout_preserves_cursor_and_cleans_up(self):
        with WarmCodexPool(self.store, idle_ttl_seconds=0.02) as pool:
            with self.assertRaises(TimeoutError):
                self.run_turn(pool, "timeout", "wait-for-timeout", timeout_seconds=2)
            receipt = self.store.latest_continuity_receipt("timeout")
            self.assertEqual(receipt.state, ContinuityState.OUTCOME_UNKNOWN)
            self.assertEqual(receipt.sequence, 2)
            self.assertIsNotNone(receipt.turn_id)
            self.assertFalse(get_platform().is_process_group_alive(self.trace()[0][0]))


class ContinuityStoreTests(unittest.TestCase):
    def test_additive_schema_and_atomic_reservation(self):
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "state.db"
            StateStore(db)
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("DROP TABLE continuity_receipts")
            self.assertIsNone(StateStore(db, read_only=True).latest_continuity_receipt("key"))
            store = StateStore(db)
            digest = "a" * 64
            receipt = store.prepare_continuity_receipt("key", digest)
            self.assertEqual(receipt.state, ContinuityState.PREPARED)
            with self.assertRaisesRegex(ContinuityReplayBlockedError, "prepared"):
                StateStore(db).prepare_continuity_receipt("key", digest)
            with self.assertRaises(InvalidTransitionError):
                store.transition_continuity_receipt(receipt.receipt_id, ContinuityState.ACCEPTED, turn_id="future")
            with self.assertRaisesRegex(InvalidTransitionError, "live process"):
                store.reconcile_continuity_receipt(receipt.receipt_id)
            store.transition_continuity_receipt(
                receipt.receipt_id, ContinuityState.SUBMITTING, account_digest="b" * 64, thread_id="thread",
            )
            with self.assertRaisesRegex(ContinuityReplayBlockedError, "submitting"):
                store.prepare_continuity_receipt("key", digest)
            store.transition_continuity_receipt(receipt.receipt_id, ContinuityState.ACCEPTED, turn_id="turn")
            with self.assertRaisesRegex(ContinuityReplayBlockedError, "accepted"):
                store.prepare_continuity_receipt("key", digest)
            with self.assertRaisesRegex(InvalidTransitionError, "live process"):
                store.reconcile_continuity_receipt(receipt.receipt_id)

    def test_concurrent_reservation_and_explicit_reconciliation_after_supervisor_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            store = StateStore(Path(temp) / "state.db")
            ready = threading.Barrier(2)
            digest = "a" * 64

            def prepare():
                ready.wait(timeout=4)
                try:
                    return store.prepare_continuity_receipt("key", digest)
                except ContinuityReplayBlockedError:
                    return None

            with ThreadPoolExecutor(max_workers=2) as executor:
                contenders = [executor.submit(prepare) for _ in range(2)]
                receipts = [receipt for future in contenders if (receipt := future.result()) is not None]
            self.assertEqual(len(receipts), 1)
            receipt_id = receipts[0].receipt_id
            store.transition_continuity_receipt(
                receipt_id, ContinuityState.SUBMITTING, account_digest="b" * 64, thread_id="thread",
            )
            with patch.object(get_platform(), "is_pid_alive", return_value=False):
                reconciled = store.reconcile_continuity_receipt(receipt_id)
            self.assertEqual(reconciled.state, ContinuityState.RECONCILED)
            self.assertEqual(store.prepare_continuity_receipt("key", digest).state, ContinuityState.PREPARED)


if __name__ == "__main__":
    unittest.main()
