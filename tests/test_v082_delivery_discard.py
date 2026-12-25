"""Rejecting a reviewed delivery records the decision and leaves every file in place."""

import http.client
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

import test_v04_reconcile_sandbox_handover as fixture
from oksoko.adapters.registry import AdapterRegistry
from oksoko.cli import main as cli_main
from oksoko.core import PolicyViolationError
from oksoko.git_utils import capture_worktree_deliverable, create_isolated_worktree
from oksoko.models import Mode
from oksoko.panel_i18n import translate
from oksoko.store import LeaseConflictError, StoreError
from oksoko.web import LOOPBACK, _PanelHandler


class DeliveryDiscardTests(fixture.OfflineFixture):
    git = fixture.PanelDeliveryTests.git

    def setUp(self):
        super().setUp()
        self.repo = self.directory("project")
        self.git("init", "-b", "main")
        self.target = self.repo / "report.txt"
        self.target.write_text("Original\n", encoding="utf-8")
        self.git("add", "report.txt")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Fixture")
        self.core = self.engine(AdapterRegistry([]))
        self.project = self.core.init_project(self.repo)
        self.task_id = "delivery-fixture"
        self.bundle = self.capture(self.task_id, "Delivered\n")
        self.digest = self.bundle.manifest_sha256

    def capture(self, task_id, text):
        worktree = create_isolated_worktree(self.repo, self.root / "worktrees", task_id)
        try:
            (worktree.worktree_path / "report.txt").write_text(text, encoding="utf-8")
            return capture_worktree_deliverable(
                worktree, self.core.paths.deliverables_dir / self.project.project_id, task_id,
            )
        finally:
            self.git("worktree", "remove", "--force", str(worktree.worktree_path))
            self.git("branch", "-D", worktree.branch_name)

    def discard(self, task_id=None, digest=None, **kwargs):
        return self.core.discard_deliverable(
            self.repo, task_id or self.task_id, confirm=True, expected_manifest_sha256=digest or self.digest, **kwargs,
        )

    def events(self, name="deliverable.discarded"):
        return self.core.store.list_events(project_id=self.project.project_id, event_type=name)

    def request(self, data, *, action="discard", method="POST", project_id=None, task_id=None, auth=True, lang="en"):
        host = f"{LOOPBACK}:3100"
        server = SimpleNamespace(host=host, origin=f"http://{host}", token="fixture-token",
                                 jobs=SimpleNamespace(engine=self.core))
        path = (f"/api/projects/{project_id or self.project.project_id}/deliverables/"
                f"{task_id or self.task_id}/{action}")
        body = json.dumps(data).encode()
        headers = [f"{method} {path} HTTP/1.1", f"Host: {host}", f"Accept-Language: {lang}", f"Origin: {server.origin}",
                   "Content-Type: application/json", f"Content-Length: {len(body)}"]
        if auth:
            headers.append(f"Authorization: Bearer {server.token}")
        handler = _PanelHandler.__new__(_PanelHandler)
        handler.server = server
        handler.client_address = (LOOPBACK, 12345)
        handler.rfile = io.BytesIO(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
        handler.wfile = io.BytesIO()
        handler.handle_one_request()
        handler.wfile.seek(0)
        with http.client.HTTPResponse(SimpleNamespace(makefile=lambda *_: handler.wfile)) as response:
            response.begin()
            return response.status, json.loads(response.read())

    def test_rejected_delivery_cannot_be_applied_and_keeps_its_files(self):
        manifest = self.bundle.manifest_path.read_bytes()
        self.assertEqual([item["task_id"] for item in self.core.list_deliverables(self.repo)], [self.task_id])
        result = self.discard()
        self.assertEqual((result["discarded"], result["already_discarded"]), (True, False))
        self.assertEqual(self.core.list_deliverables(self.repo), [])
        self.assertTrue(self.core.inspect_deliverable(self.repo, self.task_id)["discarded"])
        with self.assertRaisesRegex(PolicyViolationError, "was discarded"):
            self.core.apply_deliverable(self.repo, self.task_id, confirm=True, expected_manifest_sha256=self.digest)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "Original\n")
        self.assertEqual(self.bundle.manifest_path.read_bytes(), manifest)
        self.assertTrue(self.discard()["already_discarded"])
        event, = self.events()
        self.assertEqual((event["actor"], event["task_id"], event["payload"]),
                         ("oksoko.user", self.task_id, {"manifest_sha256": self.digest}))

    def test_confirmation_and_reviewed_manifest_are_required(self):
        for options, message in (
            ({"expected_manifest_sha256": self.digest}, "explicit user confirmation"),
            ({"confirm": True}, "approved manifest SHA-256"),
            ({"confirm": True, "expected_manifest_sha256": "short"}, "manifest changed"),
            ({"confirm": True, "expected_manifest_sha256": "0" * 64}, "manifest changed"),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(PolicyViolationError, message):
                self.core.discard_deliverable(self.repo, self.task_id, **options)
        for task_id in ("missing", "../" + self.task_id):
            with self.subTest(task_id=task_id), self.assertRaises(PolicyViolationError):
                self.discard(task_id)
        self.bundle.manifest_path.write_bytes(self.bundle.manifest_path.read_bytes() + b"\n")
        with self.assertRaisesRegex(PolicyViolationError, "manifest changed"):
            self.discard()
        self.assertEqual(self.events(), [])
        with patch.object(self.core, "require_control_context", side_effect=PolicyViolationError("worker")):
            with self.assertRaisesRegex(PolicyViolationError, "worker"):
                self.discard()

    def test_applied_or_applying_delivery_is_refused(self):
        store = self.core.store
        session = store.create_director_session(self.project.project_id, "deliverable-restore", Mode.SOLO)
        with self.assertRaisesRegex(LeaseConflictError, "being applied"):
            self.discard()
        with self.assertRaisesRegex(LeaseConflictError, "being applied"):
            store.discard_delivery(self.project.project_id, self.task_id, self.digest, pid_alive_fn=lambda _pid: True)
        store.release_session(session.session_id, status="failed")
        self.core.apply_deliverable(self.repo, self.task_id, confirm=True, expected_manifest_sha256=self.digest)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "Delivered\n")
        with self.assertRaisesRegex(StoreError, "already applied"):
            self.discard()
        self.assertEqual(self.events(), [])

    def test_other_deliveries_stay_pending(self):
        other = self.capture("second-fixture", "Second\n")
        self.discard()
        pending = self.core.list_deliverables(self.repo, include_manifest=True)
        self.assertEqual([(item["task_id"], item["manifest_sha256"]) for item in pending],
                         [("second-fixture", other.manifest_sha256)])

    def test_panel_endpoint_checks_the_request_and_explains_refusals(self):
        approved = {"confirm": True, "manifest_sha256": self.digest}
        other = self.core.init_project(self.directory("other"))
        for data, options, expected in (
            (approved, {"auth": False}, 401),
            (approved, {"method": "GET"}, 405),
            ({"manifest_sha256": self.digest}, {}, 400),
            ({**approved, "confirm": 1}, {}, 400),
            ({**approved, "extra": True}, {}, 400),
            ({**approved, "manifest_sha256": "short"}, {}, 400),
            ({**approved, "manifest_sha256": "0" * 64}, {}, 409),
            (approved, {"project_id": other.project_id}, 404),
            (approved, {"task_id": "missing"}, 404),
            (approved, {"task_id": "..%2Fproject"}, 404),
        ):
            with self.subTest(data=data, options=options):
                self.assertEqual(self.request(data, **options)[0], expected)
        self.assertEqual(self.events(), [])
        status, payload = self.request(approved)
        self.assertEqual((status, payload["discarded"]), (200, True))
        status, payload = self.request(approved, action="apply", lang="tr")
        self.assertEqual(status, 409)
        self.assertEqual(self.target.read_text(encoding="utf-8"), "Original\n")
        with patch.object(self.core.store, "discard_delivery", side_effect=StoreError("applied")):
            status, payload = self.request(approved, lang="tr")
        self.assertEqual((status, payload["error"]), (409, translate("tr", "error.deliverable_not_discarded")))

    def test_cli_requires_confirmation_and_the_reviewed_manifest(self):
        args = ["--project", os.fspath(self.repo), "--json", "deliverables", "discard", self.task_id]
        for extra, message in (
            ([], "explicit user confirmation"),
            (["--confirm"], "approved manifest SHA-256"),
            (["--confirm", "--expect-manifest-sha256", "0" * 64], "manifest changed"),
        ):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(cli_main([*args, *extra], engine=self.core), 1)
            self.assertIn(message, stderr.getvalue())
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli_main([*args, "--confirm", "--expect-manifest-sha256", self.digest],
                                      engine=self.core), 0)
        self.assertTrue(json.loads(output.getvalue())["discarded"])
        self.assertEqual(len(self.events()), 1)

    def test_menu_and_project_tab_have_different_names(self):
        catalog = (fixture.Path(fixture.__file__).resolve().parents[1] / "src/oksoko/ui/static/js/i18n.js").read_text(
            encoding="utf-8")
        self.assertIn('navJobs: ["All jobs", "Tüm işler"]', catalog)
        self.assertIn('jobs: ["Project jobs", "Proje işleri"]', catalog)
        self.assertIn('deliveryReject: ["Reject", "Reddet"]', catalog)
        self.assertNotIn("Projects & Jobs", catalog)
        self.assertNotIn("Projeler & İşler", catalog)


if __name__ == "__main__":
    unittest.main()
