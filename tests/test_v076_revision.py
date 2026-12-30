"""Offline regressions for the v0.7.6 council revision audit.

1. A saved council registration binding is carried into managed admission and
   verified again after config refresh and under the launch lock.
2. Operator decisions compare ``expected_revision`` with the summary read under
   the operator lock, so interleaved stale decisions cannot both commit.
"""

import json
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import oksoko.core as core_module
from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.core import REGISTRATION_UNKNOWN, PolicyViolationError, SubtaskSpec
from oksoko.council import Council, StaleRevisionError
from oksoko.models import Mode, PermissionScope
from oksoko.panel_council_routes import decide_finding
from oksoko.panel_route_support import PanelRouteError
from test_v068_council_command import quota
from test_v076_council_claims import PARENT
import test_v076_council_fixes as fixes
from test_v076_council_fixes import FIRST, SECOND


class _Fixture(fixes.CouncilFixTests):
    """Reuse the council fixture without rerunning the inherited scenarios."""

    def summary_bytes(self):
        return (self.directory / "summary.json").read_bytes()


for _name in [name for name in vars(fixes.CouncilFixTests) if name.startswith("test_")]:
    setattr(_Fixture, _name, None)


class RegistrationBindingTests(_Fixture):
    def test_stale_billing_ack_is_cleared_only_after_policy_unlock(self):
        previous = {"binding": "fixture", "confirmed_at": "2000-01-01T00:00:00Z"}
        with patch.object(core_module, "load_global_config") as config, \
                patch.object(core_module, "valid_ack", return_value=False), \
                patch.object(core_module, "set_billing_ack") as clear:
            config.return_value.billing_acks = {"alpha": previous}
            with self.assertRaisesRegex(ValueError, "refused"):
                with core_module._defer_ack_cleanup():
                    self.engine._record_billing_evidence("alpha", core_module.BillingEvidence())
                    clear.assert_not_called()
                    raise ValueError("refused")
            clear.assert_called_once_with(self.engine.paths, "alpha", None, expected=previous)

    def replacement(self):
        # Same alias, agent, pool and model; only the account registration differs.
        adapter = FakeAdapter("alpha", quota_snapshot=quota("alpha"))
        adapter.config_root = self.directory.parent / "replacement-root"
        adapter.enqueue(FakeScriptStep(stdout="Replacement answer."))
        return adapter

    def prompts(self, adapter):
        return [call.prompt for call in adapter.calls]

    def test_engine_and_council_compute_the_same_binding(self):
        self.run_council()
        binding = self.engine.registration_binding("alpha")
        self.assertRegex(binding, r"^[0-9a-f]{64}$")
        self.assertEqual(self.service._registration("alpha"), binding)
        self.assertEqual(self.engine.registration_binding("missing"), REGISTRATION_UNKNOWN)

    def test_stages_carry_the_saved_binding_into_delegation(self):
        with patch.object(self.engine, "delegate_subtask", wraps=self.engine.delegate_subtask) as dispatch:
            result = self.run_council()
        saved = {member["provider"]: member["registration_sha256"]
                 for member in result["round_members"]["1"]}
        for call in dispatch.call_args_list:
            provider = call.kwargs["spec"].provider
            self.assertEqual(call.kwargs["_council_registration"], self.engine.registration_binding(provider))
            if provider in saved:
                self.assertEqual(call.kwargs["_council_registration"], saved[provider])

    def test_replacement_registered_during_config_refresh_never_receives_the_excerpt(self):
        cid = self.run_council()["id"]
        replacement = self.replacement()
        refresh = self.engine.refresh_config
        swapped = []

        def cutover():
            # The council check already passed; delegation's refresh now sees a replacement.
            if not swapped:
                swapped.append(True)
                self.engine.registry.unregister("alpha")
                self.engine.registry.register(replacement)
            return refresh()

        before = len(self.alpha.calls)
        delegate = self.engine.delegate_subtask

        def delegate_after_cutover(**kwargs):
            with patch.object(self.engine, "refresh_config", side_effect=cutover):
                return delegate(**kwargs)

        with patch.object(self.engine, "delegate_subtask", side_effect=delegate_after_cutover):
            failed = self.service.clarify(cid, PARENT)
        self.assertTrue(swapped)
        record = failed["clarifications"][PARENT]
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("file", record)
        self.assertEqual(replacement.calls, [])
        self.assertEqual(len(self.alpha.calls), before)
        self.assertEqual(failed["finding_tracking"][PARENT]["disposition"], "unresolved")

    def test_quota_refresh_refuses_a_changed_registration_before_dispatch(self):
        cid = self.run_council()["id"]
        before = self.calls()
        store = self.engine.store
        snapshot = store.get_quota_snapshot("alpha")
        events = store.list_events(event_type="quota.updated")
        real_lock = core_module.global_config_lock

        @contextmanager
        def lock_then_cutover(paths):
            with real_lock(paths):
                self.alpha.config_root = self.directory.parent / "replacement-root"
                yield

        try:
            with patch.object(core_module, "global_config_lock", lock_then_cutover), \
                    patch.object(self.engine, "delegate_subtask") as dispatch:
                failed = self.service.clarify(cid, PARENT)
        finally:
            vars(self.alpha).pop("config_root", None)
        dispatch.assert_not_called()
        self.assertEqual(self.calls(), before)
        self.assertEqual(store.get_quota_snapshot("alpha"), snapshot)
        self.assertEqual(store.list_events(event_type="quota.updated"), events)
        record = failed["clarifications"][PARENT]
        self.assertEqual((record["status"], record["code"]), ("failed", "eligibility_denied"))
        self.assertIsNone(record["task_id"])
        self.assertNotIn("file", record)
        self.assertEqual(self.service.read(cid)["clarifications"][PARENT], record)
        self.assertEqual(failed["finding_tracking"][PARENT]["disposition"], "unresolved")

    def test_retry_stops_when_quota_refresh_is_fenced(self):
        self.alpha.enqueue(FakeScriptStep(stdout=""))
        original = self.service.run("Review", members=["alpha", "beta", "gamma"])
        before = self.calls()
        with patch.object(self.engine, "refresh_quotas", side_effect=core_module.FencingTokenError(
                "Quota profile registration has changed")):
            failed = self.service.retry(original["id"])
        self.assertEqual(failed["retry_status"], "failed")
        self.assertEqual(self.calls(), before)
        self.assertEqual(failed["round_reports"], original["round_reports"])

    def test_launch_lock_refuses_a_registration_changed_after_the_refresh(self):
        cid = self.run_council()["id"]
        real_lock = core_module.global_config_lock
        entered = []

        @contextmanager
        def lock_then_cutover(paths):
            with real_lock(paths):
                if not entered:
                    # The registration changes between the pre-launch checks and the launch lock.
                    self.alpha.config_root = self.directory.parent / "replacement-root"
                entered.append(True)
                yield

        authorize = self.engine._authorize_launch

        def authorize_with_cutover(*args, **kwargs):
            with patch.object(core_module, "global_config_lock", lock_then_cutover):
                return authorize(*args, **kwargs)

        self.alpha.enqueue(FakeScriptStep(stdout="Answer that must never be delivered."))
        try:
            with patch.object(self.engine, "_authorize_launch", side_effect=authorize_with_cutover):
                failed = self.service.clarify(cid, PARENT)
        finally:
            vars(self.alpha).pop("config_root", None)
        self.assertTrue(entered)
        record = failed["clarifications"][PARENT]
        self.assertEqual(record["status"], "failed")
        self.assertNotIn("file", record)
        self.assertFalse(any(path.name.startswith("clarification-") for path in self.directory.iterdir()))
        attempts = self.engine.store.list_attempts(record["task_id"])
        self.assertTrue(attempts)
        self.assertFalse(any(attempt["launch_acknowledged"] for attempt in attempts))

    def test_delegation_refuses_a_stale_binding_before_creating_a_task(self):
        self.run_council()
        session = self.engine.store.create_director_session(
            self.project.project_id, "council", Mode.TEAM, permission_scope=PermissionScope.READ_ONLY,
        )
        try:
            spec = SubtaskSpec("Clarify", provider="alpha", permission_scope=PermissionScope.READ_ONLY,
                               idempotency_key="council:stale-binding")
            common = dict(project_path=self.repo, parent_session_id=session.session_id,
                          parent_fencing_token=session.fencing_token, parent_task_id=None, spec=spec)
            before = len(self.alpha.calls)
            for binding in ("f" * 64, REGISTRATION_UNKNOWN):
                with self.subTest(binding=binding), self.assertRaisesRegex(PolicyViolationError, "owner review"):
                    self.engine.delegate_subtask(**common, _council_stage=True, _council_registration=binding)
            with self.assertRaisesRegex(PolicyViolationError, "registration binding"):
                self.engine.delegate_subtask(**common, _council_registration=self.engine.registration_binding("alpha"))
            with self.assertRaisesRegex(PolicyViolationError, "registration binding"):
                self.engine.delegate_subtask(**common, _council_stage=True, _council_registration=b"0" * 64)
            self.assertEqual(len(self.alpha.calls), before)
            self.assertIsNone(self.engine.store.find_task_by_idempotency_key(
                self.project.project_id, "council:stale-binding"))
        finally:
            self.engine._release_session(session.session_id, "completed")


class StaleRevisionTests(_Fixture):
    def split_parent(self):
        cid = self.run_council()["id"]
        summary = self.service.split(cid, PARENT, self.spans(), expected_revision=0)
        self.assertEqual(summary["resolution_revision"], 1)
        return cid

    def test_service_refuses_a_stale_revision_without_changing_state(self):
        cid = self.split_parent()
        saved = self.summary_bytes()
        with self.assertRaises(StaleRevisionError) as caught:
            self.service.resolve(cid, FIRST, "accept", expected_revision=0)
        self.assertEqual((caught.exception.current, caught.exception.expected), (1, 0))
        self.assertIsInstance(caught.exception, ValueError)  # Existing ValueError handlers still apply.
        with self.assertRaises(StaleRevisionError):
            self.service.split(cid, FIRST, ["0:1", "1:2"], expected_revision=2)
        for bad in (True, -1, 1.0, "1"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "non-negative integer"):
                self.service.resolve(cid, FIRST, "accept", expected_revision=bad)
        self.assertEqual(self.summary_bytes(), saved)
        accepted = self.service.resolve(cid, FIRST, "accept", expected_revision=1)
        self.assertEqual(accepted["resolution_revision"], 2)

    def test_callers_without_expected_revision_keep_the_previous_behaviour(self):
        cid = self.split_parent()
        self.service.resolve(cid, FIRST, "accept")
        done = self.service.resolve(cid, SECOND, "reject", rationale="Bounded elsewhere")
        self.assertEqual(done["resolution_revision"], 3)

    def interleave(self, cid, first, second):
        """Run ``second`` after the route's early check of ``first`` but before its locked commit."""
        project = self.engine.require_project(self.repo)
        real = {"resolve": Council.resolve, "split": Council.split}
        started, ran = [], []

        def wrap(name):
            def method(service, *args, **kwargs):
                if not started:
                    started.append(True)  # Set before the nested decision so it commits directly.
                    ran.append(decide_finding(self.engine, project, cid, *second))
                return real[name](service, *args, **kwargs)
            return method

        with patch.object(Council, "resolve", wrap("resolve")), patch.object(Council, "split", wrap("split")):
            with self.assertRaises(PanelRouteError) as caught:
                decide_finding(self.engine, project, cid, *first)
        return ran[0], caught.exception

    def test_interleaved_resolutions_on_different_findings_cannot_both_commit(self):
        cid = self.split_parent()
        body = {"action": "accept", "expected_revision": 1, "confirm": True}
        reject = {"action": "reject", "rationale": "Bounded elsewhere", "expected_revision": 1, "confirm": True}
        winner, error = self.interleave(cid, (FIRST, "resolve", body), (SECOND, "resolve", reject))
        self.assertEqual(winner["resolution_revision"], 2)
        self.assertEqual((error.status, error.code), (409, "stale_revision"))
        summary = self.service.read(cid)
        self.assertEqual(summary["resolution_revision"], 2)
        self.assertEqual(summary["finding_tracking"][FIRST]["disposition"], "unresolved")
        self.assertEqual(summary["finding_tracking"][SECOND]["disposition"], "rejected")
        history = [entry for entry in summary["finding_decision_history"] if entry.get("actor") == "operator"]
        self.assertEqual([entry["revision"] for entry in history], [1, 2])

    def test_interleaved_split_after_a_resolution_is_refused(self):
        cid = self.split_parent()
        text = self.text
        start, end = self.service.read(cid)["finding_tracking"][FIRST]["span"]
        middle = text.index("input", start)
        split = {"spans": [f"{start}:{middle}", f"{middle}:{end}"], "expected_revision": 1, "confirm": True}
        accept = {"action": "accept", "expected_revision": 1, "confirm": True}
        winner, error = self.interleave(cid, (FIRST, "split", split), (SECOND, "resolve", accept))
        self.assertEqual(winner["resolution_revision"], 2)
        self.assertEqual((error.status, error.code), (409, "stale_revision"))
        summary = self.service.read(cid)
        self.assertEqual(summary["resolution_revision"], 2)
        self.assertEqual(summary["finding_tracking"][FIRST]["disposition"], "unresolved")
        self.assertNotIn(FIRST + "#C1", summary["finding_tracking"])
        self.assertNotIn(FIRST + "#C1", json.dumps(winner))


if __name__ == "__main__":
    unittest.main()
