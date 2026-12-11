"""Regressions from the closing independent check."""

import argparse
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from oksoko import telegram_bot as tb
from oksoko.adapters.base import (
    StderrClassifier, TerminalDiagnostic, classify_structured_error, diagnostic_windows, extract_retry_after_seconds,
)
from oksoko.cli import main
from oksoko.config import resolve_paths
from oksoko.core import OksokoEngine
from oksoko.models import ErrorKind
from oksoko.runner import MAX_RECORD_BYTES, ProcessRunner
from tests import test_telegram_bot as fixtures


class StderrTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def run_child(self, code):
        return ProcessRunner(self.root).run(
            [sys.executable, "-c", code], cwd=self.root, timeout_seconds=60, retain_raw_output=False,
        )

    def test_ordinary_stderr_never_reaches_the_full_classifier(self):
        with patch("oksoko.adapters.base.TerminalDiagnostic.classify") as classify:
            result = self.run_child("import sys\nfor i in range(2000): sys.stderr.write('loading reçu module\\n')")
        self.assertEqual(result.returncode, 0)
        classify.assert_not_called()

    def test_noisy_candidates_are_bounded(self):
        for line in (b"token refresh enabled\n", b"refresh " * 8192 + b"\n", "reçu limit ".encode() * 400 + b"\n"):
            classifier = StderrClassifier()
            with patch.object(classifier, "_classify") as classify:
                for _ in range(16 * 1024 * 1024 // len(line)):
                    classifier.feed(line)
                classifier.result()
            self.assertLessEqual(sum(len(call.args[0]) for call in classify.call_args_list),
                                 StderrClassifier.HEAD_BYTES + StderrClassifier.TAIL_BYTES)

    def test_long_terminal_record_after_many_candidates_is_kept(self):
        classifier = StderrClassifier()
        for _ in range(20_000):
            classifier.feed(b"retry-after policy loaded\n")
        classifier.feed(b"x" * 4096 + b" HTTP 402 payment required; Retry-After: 123\n")
        self.assertEqual(classifier.result(), TerminalDiagnostic(ErrorKind.QUOTA_EXHAUSTED, 123))

    def test_window_cuts_do_not_invent_or_lose_evidence(self):
        cause = b"HTTP 402 payment required; Retry-After: 123"
        expected = TerminalDiagnostic(ErrorKind.QUOTA_EXHAUSTED, 123)
        for pad in range(900, 1200):
            classifier = StderrClassifier()
            classifier.feed(cause.ljust(pad) + b"401234567\n")
            self.assertEqual(classifier.result(), expected, pad)
        classifier = StderrClassifier()
        for _ in range(20_000):
            classifier.feed(b"retry-after policy loaded\n")
        classifier.feed(cause + b" refresh" * 22_000)
        self.assertEqual(classifier.result(), expected)

    def test_terminal_cause_after_many_candidates_is_kept(self):
        result = self.run_child(
            "import sys\nfor i in range(6000): sys.stderr.write('retry-after policy loaded\\n')\n"
            "sys.stderr.write('HTTP 402 payment required\\nRetry-After: 123\\n')\nsys.exit(1)")
        self.assertEqual((result.stderr_error_kind, result.stderr_retry_after_seconds),
                         (ErrorKind.QUOTA_EXHAUSTED, 123))

    def test_diagnosis_at_the_start_of_a_huge_line_is_kept(self):
        result = self.run_child(
            f"import sys\nsys.stderr.write('HTTP 402 payment required ' + 'x' * {MAX_RECORD_BYTES + 10})\nsys.exit(1)")
        self.assertEqual(result.stderr_error_kind, ErrorKind.QUOTA_EXHAUSTED)

    def test_prefilter_admits_everything_the_classifiers_match(self):
        for text in (
            "Rate Limit", "quota exceeded", "too many requests", "429", "hit your limit", "credit balance", "resets in",
            "run out of credits", "HTTP/1.1 402", "unable to refresh token", "session refresh failed", "invalid_grant",
            "not logged in", "unauthenticated", "authentication failed", "invalid API key", "token expired",
            "login required", "401", "403", "unauthorized", "ECONNREFUSED", "etimedout", "connection reset",
            "temporary failure in name resolution", "network is unreachable", "dns lookup failed", "socket hang up",
            "TLS handshake", "connectıon reſet", "try agaın ın 5 seconds", "Retry-After: 5", "try again in 5 seconds",
        ):
            with self.subTest(text):
                self.assertTrue(classify_structured_error(text) != ErrorKind.PROCESS_ERROR
                                or extract_retry_after_seconds(text))
                folded = b"".join(diagnostic_windows(text.encode())).decode()
                self.assertEqual(classify_structured_error(folded), classify_structured_error(text))
                self.assertEqual(extract_retry_after_seconds(folded), extract_retry_after_seconds(text))


class TelegramClosingTests(unittest.TestCase):
    def fixture(self):
        fixture = fixtures.TelegramBotTests("test_sentence_to_confirmation_card_to_read_only_job")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        return fixture

    def test_job_refused_before_admission_releases_the_queue_at_once(self):
        fixture = self.fixture()
        fixture.start_job()
        queued = fixture.store.add_job(fixtures.OWNER, "/p/oksoko", "oksoko", "next", fixture.now)
        fake_cli = fixture.bot.cli
        fixture.bot.cli = lambda argv: (subprocess.CompletedProcess(argv, 1, "", "")
                                        if argv[3] == "task-status" else fake_cli(argv))
        fixture.launcher.finish(0, {"status": "failed", "code": "not_admitted", "error": "Project not registered"})
        fixture.bot.tick()
        job = fixture.store.job(1)
        self.assertEqual((job["status"], job["reason"], job["retry_eligible"]), ("failed", "Project not registered", 1))
        self.assertEqual(fixture.store.job(queued)["status"], "running")

    def test_failed_parent_with_unreviewed_worker_offers_no_rerun(self):
        for child, expected in (("needs_review", "needs_review"), ("failed", "failed")):
            with self.subTest(child):
                fixture = self.fixture()
                fixture.start_job(write=True)
                fixture.status_tasks = [{
                    "task_id": "parent", "idempotency_key": fixture.store.job(1)["idempotency_key"], "status": "failed",
                    "active": False, "reason": "process_error",
                    "children": [{"task_id": "worker", "role": "worker", "status": child}],
                }]
                fixture.launcher.finish(0, {"status": "failed", "error": "Fencing token changed"})
                fixture.bot.tick()
                job = fixture.store.job(1)
                self.assertEqual((job["status"], job["retry_eligible"]), (expected, int(child == "failed")))

    def test_old_rerun_cards_recheck_the_ledger(self):
        for action in ("rerun", "rerun_confirm"):
            with self.subTest(action):
                fixture = self.fixture()
                fixture.start_job(write=True)
                task = {"task_id": "parent", "idempotency_key": fixture.store.job(1)["idempotency_key"],
                        "status": "failed", "active": False, "reason": "process_error", "children": []}
                fixture.status_tasks = [task]
                fixture.launcher.finish(0, {"status": "failed", "error": "x"})
                fixture.bot.tick()
                button = fixture.store.new_callback("card", action, {"job": 1}, fixtures.OWNER, fixture.now)
                fake_cli, fixture.bot.cli = fixture.bot.cli, lambda argv: subprocess.CompletedProcess(argv, 1, "", "")
                fixture.deliver(fixtures.press(button))
                self.assertEqual(fixture.api.answers()[-1]["text"], tb.msg("rerun_unknown"))
                self.assertEqual(fixture.store.job(1)["retry_eligible"], 1)

                fixture.bot.cli = fake_cli
                task["children"] = [{"task_id": "worker", "role": "worker", "status": "needs_review"}]
                fixture.deliver(fixtures.press(button, update_id=9))
                self.assertEqual(fixture.api.texts()[-1], tb.msg("orphan_review"))
                self.assertEqual(len(fixture.store.jobs()), 1)

    def test_moved_checkout_is_reported_as_not_admitted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            project = root / "project"
            project.mkdir()
            engine = OksokoEngine(paths=resolve_paths(root / "state"))
            engine.init_project(project, allowed_providers=["codex"])
            project.rename(root / "moved")
            for path in (project, root / "moved"):
                output = io.StringIO()
                with (self.subTest(path.name), patch.object(engine, "run_managed_task") as run,
                      redirect_stdout(output), redirect_stderr(io.StringIO())):
                    self.assertEqual(main(["--project", str(path), "--json", "run", "--result-envelope",
                                           "--idempotency-key", "k", "hello"], engine=engine), 1)
                    self.assertEqual(json.loads(output.getvalue())["code"], "not_admitted")
                    run.assert_not_called()

    def test_windows_paths_are_shortened(self):
        text = r"Wrote C:\Users\me\app\src\a.py, D:/data/b.txt and \\nas\team\c.txt; see https://example.com/x"
        self.assertEqual(tb._shorten_paths(r'"C:\Users\Audit User\private\report.txt"', None), '"report.txt"')
        self.assertEqual(tb._shorten_paths(r"""at "C:\Users\O'Brien\private\report.txt" now""", None),
                         'at "report.txt" now')
        self.assertEqual(tb._shorten_paths(text, r"C:\Users\me\app"),
                         r"Wrote src\a.py, b.txt and c.txt; see https://example.com/x")


class HelpTests(unittest.TestCase):
    def test_every_subcommand_help_can_be_shown(self):
        parsers = []

        class Stop(Exception):
            pass

        def capture(parser, *_args, **_kwargs):
            parsers.append(parser)
            raise Stop

        with patch.object(argparse.ArgumentParser, "parse_known_args", capture), self.assertRaises(Stop):
            main(["status"])
        pending, shown = [parsers[0]], 0
        while pending:
            parser = pending.pop()
            with self.subTest(command=parser.prog):
                self.assertIn("usage:", parser.format_help())
            shown += 1
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    pending.extend(action.choices.values())
        self.assertGreater(shown, 30)


if __name__ == "__main__":
    unittest.main()
