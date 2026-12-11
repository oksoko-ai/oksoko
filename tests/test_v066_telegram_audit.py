"""Offline regressions for the second Telegram release audit."""

import http.client
import json
import subprocess
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from oksoko import telegram_bot as tb
from oksoko import telegram_miniapp as ma
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import build_parser, main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import ErrorKind, Mode, PermissionScope, TaskStatus
from oksoko.setup_wizard import SetupError, TelegramSetupWizard
from oksoko.telegram_pairing import TelegramPairingManager
from tests import test_telegram_bot as fixtures
from tests.test_telegram_miniapp import build_init_data


class TelegramAuditTests(unittest.TestCase):
    def fixture(self):
        fixture = fixtures.TelegramBotTests("test_sentence_to_confirmation_card_to_read_only_job")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        return fixture

    def test_taskless_cli_error_yields_to_ledger_and_does_not_enable_stale_retry(self):
        fixture = self.fixture()
        fixture.start_job(write=True)
        key = fixture.store.job(1)["idempotency_key"]
        task = {"task_id": "parent", "idempotency_key": key, "status": "running", "active": True}
        fixture.status_tasks = [task]
        queued = fixture.store.add_job(fixtures.OWNER, "/p/oksoko", "oksoko", "next", fixture.now)
        fixture.launcher.finish(0, {"status": "failed", "error": "Fencing token changed"})
        fixture.bot.tick()
        self.assertEqual(fixture.store.job(1)["status"], "running")
        self.assertEqual(fixture.store.job(queued)["status"], "queued")
        self.assertEqual(len(fixture.launcher.launched), 1)

        task.update(status="needs_review", active=False, reason="Launch outcome requires manual review")
        fixture.now += tb.RECONCILE_INTERVAL
        fixture.bot.tick()
        job = fixture.store.job(1)
        self.assertEqual((job["status"], job["task_id"]), ("needs_review", "parent"))
        self.assertEqual(job["reason"], task["reason"])
        self.assertEqual(fixture.store.job(queued)["status"], "running")
        self.assertTrue(any("--task-id" in call and "parent" in call for call in fixture.cli_calls))
        self.assertFalse(any("Yeniden dene" in str(sent.get("reply_markup")) for sent in fixture.api.sent()))
        old_confirm = fixture.store.new_callback("old", "rerun_confirm", {"job": 1}, fixtures.OWNER, fixture.now)
        fixture.deliver(fixtures.press(old_confirm))
        self.assertEqual(len(fixture.store.jobs()), 2)

    def test_watchdog_waits_for_ledger_through_kill_and_lookup_failure(self):
        fixture = self.fixture()
        fixture.start_job()
        key = fixture.store.job(1)["idempotency_key"]
        task = {"task_id": "parent", "idempotency_key": key, "status": "failed", "active": True}
        fixture.status_tasks = [task]
        queued = fixture.store.add_job(fixtures.OWNER, "/p/oksoko", "oksoko", "next", fixture.now)
        proc = fixture.launcher.launched[0][2]
        lookup_failed = False

        def cli(argv):
            if argv[3] == "cancel" or lookup_failed and argv[3] == "task-status":
                return subprocess.CompletedProcess(argv, 1, "", "")
            return fixture.fake_cli(argv)

        def terminate(pid):
            self.assertEqual(pid, proc.pid)
            proc.returncode = -9
            return True

        fixture.bot.cli = cli
        fixture.now += tb.STUCK_AFTER_SECONDS + 1
        fake_platform = SimpleNamespace(terminate_process_group=terminate)
        with patch.object(tb, "get_platform", return_value=fake_platform):
            fixture.bot.tick()
        self.assertNotIn(1, fixture.bot.procs)
        self.assertEqual(fixture.store.job(1)["status"], "running")
        self.assertEqual(fixture.store.job(queued)["status"], "queued")

        lookup_failed = True
        fixture.now += tb.RECONCILE_INTERVAL
        fixture.bot.tick()
        self.assertEqual(fixture.store.job(1)["status"], "running")

        lookup_failed = False
        task.update(active=False, reason="process_error")
        fixture.now += tb.RECONCILE_INTERVAL
        fixture.bot.tick()
        self.assertEqual(fixture.store.job(1)["status"], "failed")
        self.assertEqual(fixture.store.job(queued)["status"], "running")
        retry = next(button["callback_data"] for i in range(len(fixture.api.sent()))
                     for button in fixture.api.buttons(i) if button["text"] == tb.msg("btn_retry"))
        fixture.deliver(fixtures.press(retry))
        self.assertEqual(len(fixture.store.jobs()), 2)
        self.assertEqual(fixture.api.buttons()[0]["text"], tb.msg("btn_confirm_rerun"))

    def test_unreadable_ledger_eventually_releases_the_slot_without_rerun(self):
        fixture = self.fixture()
        fixture.start_job()
        fixture.launcher.launched[0][2].returncode = -9
        fixture.bot.cli = lambda argv: subprocess.CompletedProcess(argv, 1, "", "")
        fixture.now += tb.STUCK_AFTER_SECONDS + 1
        fixture.bot.tick()
        self.assertEqual(fixture.store.job(1)["status"], "running")
        fixture.now += tb.STUCK_AFTER_SECONDS
        with patch.object(fixture.bot, "_cli_may_be_running", return_value=False):
            fixture.bot.tick()
        job = fixture.store.job(1)
        self.assertEqual((job["status"], job["retry_eligible"]), ("needs_review", 0))
        self.assertEqual(fixture.api.buttons(), [])

    def test_apply_conflict_rerun_asks_for_confirmation(self):
        fixture = self.fixture()
        _, apply, _ = fixture.finished_write()
        fixture.apply_stderr = "oksoko error: Restore conflict at 'README.md'\n"
        fixture.deliver(fixtures.press(apply))
        fixture.deliver(fixtures.press(fixture.api.buttons()[0]["callback_data"], update_id=3))
        self.assertEqual(fixture.api.buttons()[0]["text"], tb.msg("btn_confirm_rerun"))

    def test_crashed_cli_with_no_ledger_record_needs_review(self):
        fixture = self.fixture()
        fixture.start_job()
        fixture.launcher.launched[0][2].returncode = -9
        fixture.bot._paths_for(1)[1].write_text("private unclassified stderr", encoding="utf-8")
        fixture.bot.tick()
        job = fixture.store.job(1)
        self.assertEqual(job["status"], "needs_review")
        self.assertEqual(job["reason"], tb.msg("orphan_review"))
        self.assertEqual(fixture.api.buttons(), [])

    def test_delivery_retry_survives_rejection_and_inspection_failure(self):
        fixture = self.fixture()
        fixture.start_job(write=True)
        fixture.store.update_job(1, status="succeeded", task_id="parent", answer="done", notify_pending=1)
        fixture.status_tasks = [{
            "task_id": "parent", "status": "succeeded", "idempotency_key": fixture.store.job(1)["idempotency_key"],
            "children": [{"task_id": f"worker-{name}", "role": "worker", "status": "succeeded",
                          "retained_delivery": True} for name in ("a", "b", "c")],
        }]
        for name in ("a", "b", "c"):
            task_id = f"worker-{name}"
            fixture.deliveries[task_id] = {
                "task_id": task_id, "verified": True, "deliverable_dir": str(fixture.root),
                "manifest": {"files": [{"path": f"{name}.txt"}]}, "manifest_sha256": name * 64,
            }
        call = fixture.api.call
        fail_b = True

        def fail_send(method, **params):
            if method == "sendMessage" and params["text"].endswith("b.txt") and fail_b:
                raise tb.BotError("temporary send error")
            return call(method, **params)

        fixture.api.call = fail_send
        fixture.bot._retry_notifications()
        self.assertTrue(fixture.store.delivery_notified(1, "worker-a", "a" * 64))
        fixture.deliver(fixtures.press(fixture.api.buttons()[-1]["callback_data"]))
        self.assertTrue(fixture.store.delivery_rejected(1, "worker-a"))

        fail_b = False
        delivery_c = fixture.deliveries.pop("worker-c")
        fixture.bot._retry_notifications()
        self.assertTrue(fixture.store.delivery_notified(1, "worker-b", "b" * 64))
        self.assertEqual(fixture.store.job(1)["notify_pending"], 1)
        fixture.deliveries["worker-c"] = delivery_c
        fixture.deliveries["worker-b"]["manifest_sha256"] = "d" * 64
        fixture.bot._retry_notifications()
        self.assertTrue(fixture.store.delivery_notified(1, "worker-b", "d" * 64))
        self.assertTrue(fixture.store.delivery_notified(1, "worker-c", "c" * 64))
        self.assertEqual(fixture.store.job(1)["notify_pending"], 0)
        self.assertEqual([text.splitlines()[-1] for text in fixture.api.texts() if text.endswith(".txt")],
                         ["a.txt", "b.txt", "b.txt", "c.txt"])

    def test_setup_cannot_overwrite_member_removal_at_config_read(self):
        fixture = self.fixture()
        owner, member = fixtures.OWNER, fixtures.STRANGER
        third = 3333
        paths = fixture.oksoko_paths
        tb.save_config(paths, tb.BotConfig(fixtures.TOKEN, owner, additional_user_ids=(member, third)))
        pair = TelegramPairingManager(paths, poll=False)
        self.addCleanup(pair.shutdown)
        _, revoked, concurrent = pair.list_members()
        db = tb._state_dir(paths) / "bot.db"
        with closing(tb.BotStore(db)) as store:
            queued = store.add_job(member, "/p/oksoko", "oksoko", "request", fixture.now)

        original_load = tb.load_config
        removal = []

        def interleave(config_paths):
            config = original_load(config_paths)
            removal.append(pair.remove_member(concurrent["slot_id"]))
            return config

        def approve(_):
            self.assertTrue(pair.remove_member(revoked["slot_id"])["ok"])
            return "yes"

        api = fixtures.FakeApi([fixtures.message("pair")])
        with patch.object(tb, "load_config", side_effect=interleave):
            self.assertEqual(tb.setup(paths, ask_token=lambda _: fixtures.TOKEN, ask=approve,
                                      out=lambda _: None, api_factory=lambda _: api), 0)
        self.assertEqual(len(removal), 1)
        self.assertIsNot(removal[0].get("ok"), True)
        self.assertEqual(tb.load_config(paths).allowed_user_ids, (owner, third))
        with closing(tb.BotStore(db)) as store:
            self.assertEqual(store.job(queued)["status"], "canceled")

    def test_wizard_rejects_revocation_during_connection_probe(self):
        fixture = self.fixture()
        owner, member = fixtures.OWNER, fixtures.STRANGER
        paths = fixture.oksoko_paths
        tb.save_config(paths, tb.BotConfig(fixtures.TOKEN, owner, additional_user_ids=(member,)))
        pair = TelegramPairingManager(paths, poll=False)
        self.addCleanup(pair.shutdown)
        slot = pair.list_members()[1]["slot_id"]

        def probe(token, timeout):
            self.assertTrue(pair.remove_member(slot)["ok"])
            return True

        wizard = TelegramSetupWizard(paths, get_me=probe)
        with self.assertRaises(SetupError) as refused:
            wizard.save({"token": fixtures.TOKEN, "allowed_user_ids": [owner, member], "acknowledged": True})
        self.assertEqual(refused.exception.status, 409)
        self.assertEqual(tb.load_config(paths).allowed_user_ids, (owner,))

    def test_unpinned_status_and_progress_show_engine_assignment(self):
        fixture = self.fixture()
        fixture.start_job()
        fixture.status_tasks = [{"task_id": "parent", "idempotency_key": fixture.store.job(1)["idempotency_key"],
                                 "status": "running", "active": True, "assigned": "codex-review"}]
        fixture.now += tb.PROGRESS_FIRST_SECONDS
        fixture.deliver(fixtures.message("durum", update_id=120))
        self.assertTrue(all("codex-review" in text for text in fixture.api.texts()[-2:]))
        job = fixture.store.job(1)
        self.assertIsNone(job["agent"])
        state = ma.build_state_payload([dict(job)], [], allowed_user_id=fixtures.OWNER)
        self.assertEqual(state["jobs"][0]["agent"], "codex-review")

    def test_miniapp_shortens_each_displayed_job_text(self):
        project = "/private/host/project"
        answer = f"See [readme]({project}/README.md) and file:///private/host/report.txt."
        job = {"id": 1, "chat_id": fixtures.OWNER, "project_path": project, "project_name": project,
               "text": f"Read {project}/notes.txt", "status": "succeeded", "answer": answer}
        failed = {**job, "id": 2, "status": "failed", "reason": "Read /private/host/failure.log"}
        payload = ma.build_state_payload([job, failed], [], allowed_user_id=fixtures.OWNER)
        by_id = {entry["id"]: entry for entry in payload["jobs"]}
        self.assertEqual(by_id[1]["answer"], tb._shorten_paths(answer, project))
        self.assertEqual(by_id[1]["text"], "Read notes.txt")
        self.assertEqual(by_id[2]["reason"], "Read failure.log")
        self.assertNotIn("/private/host", json.dumps(payload))

    def test_miniapp_unexpected_state_error_has_stable_localized_json(self):
        for language in ("en", "tr"):
            with self.subTest(language=language):
                handler = object.__new__(ma._MiniAppHandler)
                handler.headers = {"Accept-Language": language}
                handler.path = "/api/state"
                handler._check_host = lambda: True
                handler._extract_init_data = lambda: "fixture"
                handler._send_bytes = lambda status, body, **_: responses.append((status, json.loads(body)))
                responses, logs = [], []

                def fail():
                    raise RuntimeError("host data at /private/host/secrets.json")

                handler.server = SimpleNamespace(bot_token=fixtures.TOKEN, allowed_user_id=fixtures.OWNER,
                                                 clock=lambda: 0, state_provider=fail, log=logs.append)
                with patch.object(ma, "verify_init_data"):
                    handler.do_GET()
                self.assertEqual(responses, [(500, {"code": "unexpected_error",
                                                    "error": ma.translate(language, "error.telegram_action")})])
                self.assertNotIn("/private/host", str(logs))

    def test_miniapp_http_state_error_payload(self):
        def fail():
            raise RuntimeError("host data at /private/host/secrets.json")

        now = 1_700_000_000
        try:
            server, thread = ma.start_miniapp_server(0, bot_token=fixtures.TOKEN, allowed_user_id=fixtures.OWNER,
                                                    state_provider=fail, clock=lambda: now)
        except PermissionError:
            self.skipTest("Sandbox denied binding a loopback HTTP socket")
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as connection:
                connection.request("GET", "/api/state", headers={
                    "X-Telegram-Init-Data": build_init_data(auth_date=now),
                    "Accept-Language": "en",
                })
                response = connection.getresponse()
                self.assertEqual(response.status, 500)
                self.assertEqual(json.loads(response.read()), {
                    "error": ma.translate("en", "error.telegram_action"), "code": "unexpected_error",
                })
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_bot_status_parses_trailing_json(self):
        self.assertTrue(build_parser().parse_args(["bot", "status", "--json"]).json)
        output = StringIO()
        engine = SimpleNamespace(paths=SimpleNamespace(db_file=Path("/tmp/unused")))
        with patch.object(tb, "status", return_value={"running": False}), redirect_stdout(output):
            self.assertEqual(main(["bot", "status", "--json"], engine=engine), 0)
        self.assertEqual(json.loads(output.getvalue()), {"running": False})

    def test_result_envelope_excludes_large_worker_transcript(self):
        fixture = self.fixture()
        fixture.start_job(write=True)
        job = fixture.store.job(1)
        fixture.status_tasks = [{"task_id": "parent", "status": "succeeded",
                                 "idempotency_key": job["idempotency_key"]}]
        answer = "Verified director answer"
        task = SimpleNamespace(task_id="parent", status=TaskStatus.SUCCEEDED, error_kind=ErrorKind.NONE,
                               error_message=None, deliverable_path=None)
        outcome = SimpleNamespace(task=task, final_message=answer, final_output="transcript",
                                  worker_results=[{"output": "x" * (tb.MAX_RESULT_READ + 100)}],
                                  director_provider="fixture", session=SimpleNamespace(fencing_token=1),
                                  checkpoint_id=None, failovers=[], needs_human_action=None, routing_decision=None)
        engine = SimpleNamespace(paths=SimpleNamespace(db_file=Path("/tmp/unused")),
                                 registry=SimpleNamespace(names=lambda: []),
                                 require_control_context=lambda: None, run_managed_task=lambda **_: outcome,
                                 get_task_status=lambda *_: {"task": None})
        output = StringIO()
        argv = fixture.launcher.launched[0][0][6:]
        with redirect_stdout(output):
            self.assertEqual(main(argv, engine=engine), 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload, {"status": "succeeded", "task_id": "parent", "final_message": answer, "reason": None})
        fixture.launcher.finish(0, payload)
        fixture.bot.tick()
        self.assertEqual(fixture.store.job(1)["answer"], answer)
        outcome.final_message = "✅🚀" * (tb.MAX_ANSWER // 2)
        large = StringIO()
        with redirect_stdout(large):
            self.assertEqual(main(argv, engine=engine), 0)
        out_path, _ = fixture.bot._paths_for(1)
        out_path.write_text(large.getvalue(), encoding="utf-8")
        self.assertEqual(fixture.bot._read_outcome(1)["final_message"], outcome.final_message)

    def test_unexpected_run_exception_keeps_host_paths_in_debug_only(self):
        def fail(**_):
            raise RuntimeError("failed at /private/host/file.txt")

        engine = SimpleNamespace(paths=SimpleNamespace(db_file=Path("/tmp/unused")),
                                 require_control_context=lambda: None, run_managed_task=fail)
        for debug in ("", "1"):
            with self.subTest(debug=debug):
                output, errors = StringIO(), StringIO()
                with patch.dict("os.environ", OKSOKO_DEBUG=debug), redirect_stdout(output), redirect_stderr(errors):
                    self.assertEqual(main(["--json", "run", "question"], engine=engine), 1)
                self.assertEqual(json.loads(output.getvalue())["code"], "unexpected_error")
                self.assertNotIn("/private/host", output.getvalue())
                self.assertEqual("/private/host" in errors.getvalue(), bool(debug))

    def test_team_status_recovers_verified_answer_and_preserves_private_memory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            project = root / "project"
            project.mkdir()
            secret = "ghp_" + "a" * 36
            answer = f"Director answer {secret} " + "x" * 5_000
            director = FakeAdapter("director", script=[FakeScriptStep(stdout=answer),
                                                       FakeScriptStep(stdout="private note")])
            parse_output = director.parse_output

            def parse_director_output(process):
                result = parse_output(process)
                return replace(result, raw_metadata={"final_message": result.output_text})

            director.parse_output = parse_director_output
            worker = FakeAdapter("worker")
            engine = OksokoEngine(paths=resolve_paths(root / "state"), registry=AdapterRegistry([director, worker]))
            engine.init_project(project, allowed_providers=["director", "worker"])
            kwargs = dict(project_path=project, prompt="Inspect", director_provider="director", mode=Mode.TEAM,
                          permission_scope=PermissionScope.READ_ONLY,
                          subtasks=[SubtaskSpec("Inspect files", provider="worker")])
            outcome = engine.run_managed_task(**kwargs, idempotency_key="team")
            self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
            status = engine.get_task_status(project, "team", task_id=outcome.task.task_id)["task"]
            self.assertTrue(outcome.final_message.endswith("x" * 5_000))
            self.assertNotIn(secret, outcome.final_message)
            self.assertTrue(outcome.final_message.startswith(status["final_message"].split("…[")[0]))
            self.assertIn("Director answer", status["final_message"])
            self.assertIn("truncated by Oksoko", status["final_message"])
            self.assertNotIn(secret, status["final_message"])

            # The CLI has exited but an attempt row for a native TEAM worker is still open.
            with engine.store.transaction() as tx:
                tx.execute("UPDATE attempts SET status = 'running' WHERE task_id = ?",
                           (status["children"][0]["task_id"],))
            self.assertTrue(engine.get_task_status(project, "team")["task"]["active"])
            with engine.store.transaction() as tx:
                tx.execute("UPDATE attempts SET status = 'succeeded' WHERE task_id = ?",
                           (status["children"][0]["task_id"],))

            with patch.object(engine, "_private_memory_context", return_value="private note"):
                private = engine.run_managed_task(**kwargs, idempotency_key="private")
            self.assertEqual(private.task.status, TaskStatus.SUCCEEDED)
            self.assertIsNone(engine.get_task_status(project, "private")["task"]["final_message"])


if __name__ == "__main__":
    unittest.main()
