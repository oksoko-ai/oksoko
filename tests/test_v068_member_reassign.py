"""Offline coverage for quota reassignment and terminal provider refusals."""

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from oksoko.adapters.base import StderrClassifier, TerminalDiagnostic
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.billing import BillingEvidence
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.conversation import ConversationService
from oksoko.core import OksokoEngine, SubtaskSpec
from oksoko.models import Availability, ErrorKind, Mode, QuotaSnapshot, QuotaWindow, TaskStatus, utc_now_iso
from oksoko.panel_i18n import translate
from oksoko.telegram_bot import Bot
from oksoko.work import WorkService
from test_work_panel import checked_answer


QUOTA_STOP = FakeScriptStep(returncode=1, stdout="", stderr="429 quota exceeded")


class MemberReassignmentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.root / "project"
        self.project.mkdir()

    def adapter(self, name, quota, *, stop=None, phase=None, billing=None):
        def respond(request, _):
            if stop and (phase is None or phase(request)):
                return stop
            return checked_answer(request, _)

        return FakeAdapter(
            name, dynamic_handler=respond, billing=billing,
            quota_snapshot=QuotaSnapshot(
                provider=name, availability=Availability.AVAILABLE, observed_at=utc_now_iso(),
                source="fixture", confidence="high", account_scope=f"fixture-{name}",
                windows=(QuotaWindow("5h", quota),),
            ),
        )

    def engine(self, adapters, *, enabled=True, families=None):
        registry = AdapterRegistry(adapters)
        for name, family in (families or {}).items():
            registry.register(
                registry.get(name), profile=replace(registry.get_profile(name), agent=registry.get_profile(family).agent),
            )
        return OksokoEngine(
            paths=resolve_paths(self.root / "state"), registry=registry,
            config=GlobalConfig(allowed_providers=registry.names(), auto_failover=enabled),
        )

    def work(self, engine, mode):
        engine.refresh_quotas(engine.registry.names())
        service = WorkService(ConversationService(engine), start=False)
        self.addCleanup(service.close)
        job = service.submit(None, {"text": "Compare two approaches", "mode": mode, "request_id": "member-test"})
        service._run(service._claim())
        return service, service.get(job["id"])

    def team(self, engine, *, enabled=True, allowed=None, worker="one"):
        engine.init_project(self.project, auto_failover=enabled, allowed_providers=allowed)
        return engine.run_managed_task(
            project_path=self.project, prompt="Summarize the evidence", mode=Mode.TEAM, director_provider="director",
            subtasks=[SubtaskSpec("Gather evidence", provider=worker)],
        )

    def test_court_reassigns_author_without_using_reserved_family(self):
        author = self.adapter("one", 95, stop=QUOTA_STOP, phase=lambda req: req.working_dir.name == "author")
        critic, judge = self.adapter("two", 90), self.adapter("three", 85)
        same_family, spare = self.adapter("also-two", 80), self.adapter("four", 75)
        engine = self.engine([author, critic, judge, same_family, spare], families={"also-two": "two"})
        service, job = self.work(engine, "court")

        self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual([call.working_dir.name for call in same_family.calls], [])
        self.assertEqual([step["provider"] for step in job["steps"] if step["phase"] in {"author", "critic", "verify"}],
                         ["four", "two", "three"])
        state = service.completed_stage(job["id"], "author")
        attempts = engine.store.list_attempts(state["task_id"])
        self.assertEqual([(item["provider"], item["error_kind"]) for item in attempts],
                         [("one", "quota_exhausted"), ("four", "none")])

    def test_council_competing_workers_do_not_take_each_others_spares(self):
        def is_worker(request):
            return request.env_overrides["OKSOKO_MANAGED_ROLE"] == "worker"

        first = self.adapter("one", 95, stop=QUOTA_STOP, phase=is_worker)
        second = self.adapter("two", 90, stop=QUOTA_STOP, phase=is_worker)
        spares = [self.adapter("three", 85), self.adapter("four", 80)]
        service, job = self.work(self.engine([first, second, *spares]), "council")

        self.assertEqual(job["status"], "succeeded", job)
        state = service.completed_stage(job["id"], "team")
        self.assertEqual({worker["provider"] for worker in state["worker_results"]}, {"three", "four"})

    def test_tournament_replacement_judge_keeps_candidates_independent(self):
        authors = [self.adapter("one", 95), self.adapter("two", 90)]
        judge = self.adapter("three", 85, stop=QUOTA_STOP)
        spare = self.adapter("four", 80)
        _, job = self.work(self.engine([*authors, judge, spare]), "tournament")

        self.assertEqual(job["status"], "succeeded", job)
        self.assertEqual({step["phase"]: step["provider"] for step in job["steps"]},
                         {"candidate-a": "one", "judge-a": "four", "candidate-b": "two", "judge-b": "four"})
        self.assertEqual([call.working_dir.name for call in judge.calls], ["judge-a"])

    def test_team_reassigns_only_stopped_worker_and_skips_paid_and_disallowed(self):
        blocked = self.adapter("one", 95, stop=QUOTA_STOP)
        paid = self.adapter("paid", 99, billing=BillingEvidence("paid_api", "Offline fixture", "fixture"))
        outside, spare, director = self.adapter("outside", 90), self.adapter("two", 70), self.adapter("director", 60)
        engine = self.engine([blocked, paid, outside, spare, director])
        result = self.team(engine, allowed=["one", "paid", "two", "director"])

        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        worker = result.worker_results[0]
        self.assertEqual(worker["provider"], "two")
        switch = worker["failovers"][0]
        self.assertEqual((switch["from"], switch["to"], switch["stop_reason"]), ("one", "two", "quota_exhausted"))
        self.assertEqual(blocked.calls[0].prompt, spare.calls[0].prompt)
        self.assertFalse(spare.calls[0].allow_paid_api_fallback)
        self.assertEqual(paid.calls + outside.calls, [])

    def test_failover_disabled_surfaces_hint_and_preserves_quota_pause(self):
        first = self.adapter("one", 95, stop=QUOTA_STOP)
        spare, director = self.adapter("two", 90), self.adapter("director", 85)
        engine = self.engine([first, spare, director], enabled=False)
        result = self.team(engine, enabled=False)

        self.assertEqual(result.task.status, TaskStatus.PAUSED_QUOTA)
        self.assertEqual(result.task.error_kind, ErrorKind.QUOTA_EXHAUSTED)
        self.assertEqual(result.task.error_message, translate("en", "error.member_failover_disabled"))
        self.assertEqual(spare.calls, [])
    def test_panel_localizes_failover_disabled_hint(self):
        first, spare = self.adapter("one", 95, stop=QUOTA_STOP), self.adapter("two", 90)
        _, job = self.work(self.engine([first, spare], enabled=False), "shadow")
        self.assertEqual(job["status"], "paused_quota")
        self.assertEqual(job["error"], translate("tr", "error.member_failover_disabled"))
        self.assertEqual(spare.calls, [])

    def test_telegram_quota_card_includes_localized_failover_hint(self):
        key = "error.member_failover_disabled"
        bot = Mock()
        bot._task_lookup.return_value = {"task": {"reason": translate("en", key)}}
        Bot._send_quota_card(bot, {"id": 1, "chat_id": 2, "project_name": "Fixture"})
        self.assertIn(translate("tr", key), bot.send.call_args.args[1])

    def test_telegram_policy_refusal_does_not_offer_retry(self):
        bot = Mock()
        bot._file_buttons.return_value = None
        job = {"id": 1, "chat_id": 2, "project_name": "Fixture", "retry_eligible": True}
        Bot._send_result(bot, job, "failed", ErrorKind.POLICY_REFUSAL.value)
        _, message, buttons = bot.send.call_args.args
        self.assertIn(translate("tr", "error.member_policy_refusal"), message)
        self.assertIsNone(buttons)

    def test_provider_policy_refusal_stays_terminal_even_with_quota_wording(self):
        failure = FakeScriptStep(returncode=1, stdout="", stderr="cyber_policy: safety block (429 quota exceeded)")
        first, spare = self.adapter("one", 95, stop=failure), self.adapter("two", 90)
        _, job = self.work(self.engine([first, spare]), "shadow")

        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["error"], translate("tr", "error.member_policy_refusal"))
        self.assertEqual(spare.calls, [])

    def test_bounded_diagnostics_distinguish_provider_codes_from_generic_errors(self):
        diagnostics = StderrClassifier()
        diagnostics.feed(b"429 quota exceeded")
        diagnostics.feed(b"content_policy_violation")
        diagnostics.feed(b"session refresh failed")
        self.assertEqual(diagnostics.result().kind, ErrorKind.POLICY_REFUSAL)
        self.assertEqual(TerminalDiagnostic.classify("Generic provider error").kind, ErrorKind.PROCESS_ERROR)

    def test_worker_with_result_is_not_reassigned(self):
        first = self.adapter("one", 95, stop=replace(QUOTA_STOP, stdout="Produced findings before the stop"))
        spare, director = self.adapter("two", 90), self.adapter("director", 85)
        engine = self.engine([first, spare, director])
        result = self.team(engine)

        self.assertEqual(result.task.status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(result.worker_results[0]["status"], TaskStatus.NEEDS_REVIEW.value)
        self.assertEqual(result.worker_results[0]["failovers"], [])
        self.assertEqual(spare.calls, [])
