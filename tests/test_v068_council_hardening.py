"""Offline council regressions for terminal refusals and a leased Git baseline."""

from unittest.mock import patch

from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
from oksoko.git_utils import create_isolated_worktree
from oksoko.models import ErrorKind, PermissionScope, TaskStatus
from test_v068_council_command import CouncilCommandCase


class CouncilHardeningTests(CouncilCommandCase):
    def queue_writer(self, members=("alpha", "beta", "gamma")):
        self.alpha.enqueue(FakeScriptStep(stdout="Review"))
        decisions = "\n".join(f'{{"id": "{name}:SEG-1", "disposition": "accepted"}}' for name in members)
        self.alpha.enqueue(FakeScriptStep(stdout=decisions))
        self.alpha.enqueue(FakeScriptStep(write_file=("solution.txt", "corrected\n")))

    def assert_refusal(self, result, phase, provider):
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["phase"], phase)
        self.assertIn("safety policy", result["reason"])
        skipped, = result["skipped"]
        self.assertEqual((skipped["phase"], skipped["provider"], skipped["error_kind"]),
                         (phase, provider, "policy_refusal"))
        task = self.engine.store.get_task(skipped["task_id"])
        self.assertEqual(task.assigned_provider, provider)
        self.assertEqual(task.error_kind, ErrorKind.POLICY_REFUSAL)
        self.assertEqual(self.council("status", result["id"]), result)

    def test_default_chair_refusal_stops_synthesis(self):
        self.alpha.enqueue(FakeScriptStep(stdout="Review"))
        self.alpha.enqueue(FakeScriptStep(returncode=1, stderr="content_policy_violation"))
        result = self.council("run", "Review", expected=1)
        self.assert_refusal(result, "synthesis", "alpha")
        self.assertEqual([len(a.calls) for a in (self.alpha, self.beta, self.gamma)], [2, 1, 1])
        self.assertNotIn("findings", self.council("show", result["id"]))

    def test_default_auditor_refusal_keeps_delivery_and_stops_audit(self):
        self.queue_writer()
        self.beta.enqueue(FakeScriptStep(stdout="Review"))
        # A secondary read-only integrity failure must not mask the terminal refusal.
        self.beta.enqueue(FakeScriptStep(returncode=1, stderr="content_policy_violation",
                                         write_file=("audit.tmp", "unexpected write")))
        result = self.council("run", "Review", "--fix", expected=1)
        self.assert_refusal(result, "audit", "beta")
        self.assertEqual([len(a.calls) for a in (self.alpha, self.beta, self.gamma)], [3, 2, 1])
        task_id, = result["deliverable_task_ids"]
        self.assertEqual(self.engine.store.get_task(task_id).status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(self.engine.inspect_deliverable(self.repo, task_id)["manifest_sha256"],
                         result["manifest_sha256"])
        self.assertNotIn("audit", self.council("show", result["id"]))

    def test_dirty_tree_at_lease_acquisition_stops_before_review(self):
        acquire = self.engine.store.create_director_session

        def acquire_then_edit(*args, **kwargs):
            session = acquire(*args, **kwargs)
            self.file.write_text("owner edit\n")
            return session

        with patch.object(self.engine.store, "create_director_session", side_effect=acquire_then_edit):
            result = self.council("run", "Review", "--fix", expected=1)
        self.assertIn("clean Git checkout", result["reason"])
        self.assertFalse(any(a.calls for a in (self.alpha, self.beta, self.gamma)))
        self.assertEqual(self.file.read_text(), "owner edit\n")

    def test_all_fix_stages_read_the_same_revision_after_head_moves(self):
        baseline = self.git("rev-parse", "HEAD").decode().strip()
        import json
        import re
        self.queue_writer()
        self.beta.enqueue(FakeScriptStep(stdout="Review"))

        def beta_audit(req, _attempt=None):
            m = re.search(r"Delivery ID: ([^\s.]+)\.", req.prompt)
            if not m:
                return FakeScriptStep(stdout="Review")
            delivery_id = m.group(1)
            body = "\n".join(
                json.dumps({"id": fid, "decision": "verified", "delivery_id": delivery_id, "evidence": "+corrected"})
                for fid in ("alpha:SEG-1", "beta:SEG-1", "gamma:SEG-1")
            )
            return FakeScriptStep(stdout=body)

        self.beta._dynamic_handler = beta_audit
        observations = []
        build = FakeAdapter.build_command

        def observe(adapter, request):
            if not observations:
                self.file.write_text("new owner commit\n")
                self.git("commit", "-qam", "Advance the live checkout")
            cwd = request.working_dir
            revision = self.git("-C", str(cwd), "rev-parse", "HEAD").decode().strip()
            observations.append((cwd, revision, (cwd / "solution.txt").read_text()))
            return build(adapter, request)

        with patch.object(FakeAdapter, "build_command", observe):
            result = self.council("run", "Review", "--fix")
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(len(observations), 6)  # Three reviews, synthesis, fix and audit.
        for cwd, revision, content in observations:
            self.assertNotEqual(cwd, self.repo)
            self.assertEqual((revision, content), (baseline, "original\n"))
        self.assertEqual(self.council("status", result["id"])["base_commit"], baseline)
        delivery = self.engine.inspect_deliverable(self.repo, result["writer_task_id"])
        self.assertEqual(delivery["manifest"]["base_ref"], baseline)
        self.assertEqual(self.file.read_text(), "new owner commit\n")

    def test_verified_delivery_from_different_commit_is_held_without_audit(self):
        previous = self.git("rev-parse", "HEAD").decode().strip()
        self.file.write_text("current baseline\n")
        self.git("commit", "-qam", "Set council baseline")
        self.queue_writer(members=("alpha", "beta"))

        def wrong_writer_base(project, trees, task_id, **kwargs):
            if self.engine.store.get_task(task_id).permission_scope == PermissionScope.WORKSPACE_WRITE:
                kwargs["base_commit"] = previous
            return create_isolated_worktree(project, trees, task_id, **kwargs)

        with patch("oksoko.core.create_isolated_worktree", side_effect=wrong_writer_base):
            result = self.council("run", "Review", "--members", "alpha,beta", "--auditor", "gamma",
                                  "--fix", expected=1)
        self.assertEqual(result["phase"], "audit")
        self.assertIn("different commit", result["reason"])
        self.assertFalse(self.gamma.calls)
        task_id, = result["deliverable_task_ids"]
        delivery = self.engine.inspect_deliverable(self.repo, task_id)
        self.assertEqual(delivery["manifest_sha256"], result["manifest_sha256"])
        self.assertEqual(delivery["manifest"]["base_ref"], previous)
        self.assertNotEqual(previous, result["base_commit"])
