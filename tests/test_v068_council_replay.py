"""Council must not replay a synthesis or audit that already produced a result."""

import os
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.fake import FakeScriptStep
from oksoko.models import ErrorKind, TaskStatus
from oksoko.panel_i18n import translate
from test_v068_council_command import CouncilCommandCase


class CouncilReplayTests(CouncilCommandCase):
    def assert_stopped_after_result(self, result, phase, provider, lang):
        self.assertEqual((result["status"], result["phase"]), ("stopped", phase))
        reason = translate(lang, "error.quota_after_result")
        self.assertEqual(result["reason"], reason)
        entry, = result["skipped"]
        self.assertEqual((entry["phase"], entry["provider"], entry["reason"]), (phase, provider, reason))
        self.assertEqual(entry["replay_blocked_reason"], "quota_after_result")
        self.assertEqual(entry["error_kind"], ErrorKind.QUOTA_EXHAUSTED.value)
        task = self.engine.store.get_task(entry["task_id"], project_id=self.project.project_id)
        self.assertEqual((task.assigned_provider, task.status), (provider, TaskStatus.NEEDS_REVIEW))
        self.assertEqual(self.council("status", result["id"]), result)

    def test_default_chair_stops_after_synthesis_result(self):
        self.alpha.enqueue(FakeScriptStep(stdout="Review"))
        self.alpha.enqueue(FakeScriptStep(returncode=1, stdout="Merged findings", stderr="429 quota exceeded"))
        with patch.dict(os.environ, LC_ALL="tr_TR.UTF-8"):
            result = self.council("run", "Review", expected=1)
        self.assert_stopped_after_result(result, "synthesis", "alpha", "tr")
        self.assertEqual([len(a.calls) for a in (self.alpha, self.beta, self.gamma)], [2, 1, 1])
        self.assertNotIn("findings", self.council("show", result["id"]))
        self.assertEqual(result["deliverable_task_ids"], [])

    def test_default_auditor_stops_and_keeps_writer_delivery(self):
        self.alpha.enqueue(FakeScriptStep(stdout="Review"))
        self.alpha.enqueue(FakeScriptStep(
            stdout='{"id": "alpha:SEG-1", "disposition": "accepted"}\n{"id": "beta:SEG-1", "disposition": "accepted"}\n{"id": "gamma:SEG-1", "disposition": "accepted"}',
        ))
        self.alpha.enqueue(FakeScriptStep(write_file=("solution.txt", "corrected\n")))
        self.beta.enqueue(FakeScriptStep(stdout="Review"))
        self.beta.enqueue(FakeScriptStep(returncode=1, stdout="Audit result", stderr="429 quota exceeded",
                                         write_file=("audit.tmp", "unexpected write")))
        result = self.council("run", "Review", "--fix", expected=1)
        self.assert_stopped_after_result(result, "audit", "beta", "en")
        self.assertEqual([len(a.calls) for a in (self.alpha, self.beta, self.gamma)], [3, 2, 1])
        self.assertNotIn("audit", self.council("show", result["id"]))
        task_id, = result["deliverable_task_ids"]
        self.assertEqual(task_id, result["writer_task_id"])
        self.assertEqual(self.engine.store.get_task(task_id).status, TaskStatus.NEEDS_REVIEW)
        self.assertEqual(self.engine.inspect_deliverable(self.repo, task_id)["manifest_sha256"],
                         result["manifest_sha256"])
        audit_task = self.engine.store.get_task(result["skipped"][0]["task_id"])
        self.assertEqual((Path(audit_task.worktree_path) / "audit.tmp").read_text(), "unexpected write")
        self.assertEqual(self.file.read_text(), "original\n")

    def test_default_chair_can_change_on_quota_before_result(self):
        self.alpha.enqueue(FakeScriptStep(stdout="Review"))
        self.alpha.enqueue(FakeScriptStep(returncode=1, stderr="429 quota exceeded"))
        result = self.council("run", "Review")
        self.assertEqual((result["status"], result["chair"]), ("completed", "beta"))
        entry, = result["skipped"]
        self.assertEqual((entry["phase"], entry["provider"]), ("synthesis", "alpha"))
        self.assertNotIn("replay_blocked_reason", entry)
