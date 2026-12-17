"""Project-bound v0.7.6 panel API coverage with temporary state and offline adapters."""

from __future__ import annotations

import hashlib
import http.client
import json
import socketserver
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.fake import FakeScriptStep
from oksoko.adapters.registry import AdapterRegistry
from oksoko.campaign import CampaignStore
from oksoko.config import edit_auth_profiles, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.council import Council
from oksoko.models import AgentProfile, Availability, QuotaSnapshot, QuotaWindow
from oksoko.verify_readonly import _canonical_receipt_digest
from oksoko.web import PanelServer
from test_v068_council_command import CouncilCommandCase
from test_v070_council_findings import decision, finding

PARENT = "alpha:F-01"
REPORT = ("F-01 | solution.txt:1 | high | Input and retry problems | review evidence\n"
          "Claim A: the input check accepts empty values.\n"
          "Claim B: the retry loop has no upper bound.\n")


class PanelClient:
    """Small loopback HTTP client shared by the route tests."""

    connection = http.client.HTTPConnection

    def start_panel(self, engine, *, in_memory=False):
        if in_memory:
            def init_without_socket(server, address, handler):
                host, port = address
                socketserver.BaseServer.__init__(server, (host, port or 31357), handler)
                server.server_port = server.server_address[1]
                server.socket = Mock()

            with patch.object(socketserver.TCPServer, "__init__", init_without_socket):
                server = self.server = self.enterContext(PanelServer(engine))

            class InMemoryConnection(http.client.HTTPConnection):
                def connect(self):
                    request = BytesIO()

                    def respond(_mode):
                        response = BytesIO()
                        peer = Mock()
                        peer.makefile.return_value = BytesIO(request.getvalue())
                        peer.sendall.side_effect = response.write
                        server.finish_request(peer, ("127.0.0.1", 0))
                        response.seek(0)
                        return response

                    self.sock = Mock()
                    self.sock.sendall.side_effect = request.write
                    self.sock.makefile.side_effect = respond

            self.connection = InMemoryConnection
            return
        self.server = self.enterContext(PanelServer(engine))
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, *, bearer=True, headers=None, raw=None):
        outgoing = {}
        if bearer:
            outgoing["Authorization"] = f"Bearer {self.server.token}"
        if method in {"POST", "DELETE"}:
            outgoing.update({"Origin": self.server.origin, "Content-Type": "application/json"})
        outgoing.update(headers or {})
        payload = raw if raw is not None else (json.dumps(body) if body is not None else None)
        conn = self.connection(*self.server.server_address, timeout=10)
        try:
            conn.request(method, path, body=payload, headers=outgoing)
            response = conn.getresponse()
            data = response.read()
            return response.status, json.loads(data), data, response.headers
        finally:
            conn.close()

    def ok(self, method, path, body=None, status=200, **kwargs):
        code, data, raw, _ = self.call(method, path, body, **kwargs)
        self.assertEqual(code, status, data)
        return data, raw

    def refused(self, method, path, body=None, *, status, code=None, **kwargs):
        actual, data, _, _ = self.call(method, path, body, **kwargs)
        self.assertEqual(actual, status, data)
        self.assertIn("error", data)
        if code is not None:
            self.assertEqual(data.get("code"), code, data)
        return data

    def assert_no_local_paths(self, raw, *paths):
        for path in paths:
            self.assertNotIn(str(path).encode(), raw)
            self.assertNotIn(json.dumps(str(path))[1:-1].encode(), raw)
        self.assertNotIn(b'"directory"', raw)
        self.assertNotIn(b'"canonical_path"', raw)


class CouncilApiTests(PanelClient, CouncilCommandCase):
    def setUp(self):
        super().setUp()
        self.alpha.enqueue(FakeScriptStep(stdout=REPORT))
        for adapter in (self.beta, self.gamma):
            adapter.enqueue(FakeScriptStep(stdout=finding(f"Finding from {adapter.name}")))
        self.alpha.enqueue(FakeScriptStep(stdout="\n".join([
            "# Synthesis", decision(PARENT, "unresolved"), decision("beta:F-01"), decision("gamma:F-01"),
        ])))
        result = Council(self.engine, self.repo).run("Review", members=["alpha", "beta", "gamma"], chair="alpha")
        self.assertEqual(result["finding_tracking"][PARENT]["disposition"], "unresolved")
        self.council_id = result["id"]
        self.state_dir = Path(result["directory"])
        self.start_panel(self.engine)
        self.base = f"/api/projects/{quote(self.project.project_id)}"
        self.decide = f"{self.base}/councils/{self.council_id}/findings/{quote(PARENT, safe='')}"

    def test_list_and_detail_expose_evidence_and_decisions_without_reports_or_paths(self):
        listing, raw = self.ok("GET", f"{self.base}/councils")
        self.assertEqual([item["council_id"] for item in listing["councils"]], [self.council_id])
        self.assertEqual((listing["councils"][0]["unresolved_count"], listing["councils"][0]["resolution_revision"]),
                         (1, 0))
        self.assert_no_local_paths(raw, self.repo, self.state_dir, self.engine.paths.state_dir)

        detail, raw = self.ok("GET", f"{self.base}/councils/{self.council_id}")
        self.assertEqual(detail["project_id"], self.project.project_id)
        self.assertEqual(detail["decisions"]["findings"][PARENT]["disposition"], "unresolved")
        self.assertIn(PARENT, detail["decisions"]["missing_findings"].get("unresolved", []))
        reports = detail["evidence"]["rounds"]["1"]["reports"]
        self.assertEqual({entry["provider"] for entry in reports}, {"alpha", "beta", "gamma"})
        self.assertTrue(all(len(entry["sha256"]) == 64 and "file" not in entry for entry in reports))
        self.assertFalse(detail["outcome"]["complete"])
        self.assertNotIn(b"Claim A: the input check", raw)
        self.assert_no_local_paths(raw, self.repo, self.state_dir, self.engine.paths.state_dir)

        self.refused("GET", f"{self.base}/councils/{'0' * 32}", status=404, code="council_missing")
        self.refused("GET", f"{self.base}/councils/not-a-council", status=400, code="invalid_council_id")
        self.refused("GET", f"{self.base}/councils?extra=1", status=400)
        self.refused("DELETE", f"{self.base}/councils/{self.council_id}", status=405)

    def test_resolution_requires_confirmation_authority_and_the_current_revision(self):
        body = {"action": "accept", "rationale": "Confirmed by owner", "expected_revision": 0, "confirm": True}
        self.refused("POST", self.decide + "/resolve", {**body, "confirm": False}, status=400,
                     code="confirmation_required")
        self.refused("POST", self.decide + "/resolve", {**body, "expected_revision": 3}, status=409,
                     code="stale_revision")
        self.refused("POST", self.decide + "/resolve", {**body, "expected_revision": True}, status=400)
        self.refused("POST", self.decide + "/resolve", {**body, "extra": 1}, status=400)
        self.refused("POST", self.decide + "/resolve", body, status=403, headers={"Origin": "https://foreign.invalid"})
        self.refused("POST", self.decide + "/resolve", body, status=401, bearer=False)
        self.refused("POST", f"{self.base}/councils/{self.council_id}/findings/unknown/resolve", body,
                     status=404, code="finding_missing")
        with patch.object(self.engine.store, "_read_only", True):
            self.refused("POST", self.decide + "/resolve", body, status=403)
        with patch.object(self.engine, "is_managed_worker_context", return_value=True):
            self.refused("POST", self.decide + "/resolve", body, status=403)
        self.assertEqual(Council(self.engine, self.repo).read(self.council_id).get("resolution_revision", 0), 0)

        updated, _ = self.ok("POST", self.decide + "/resolve", body)
        self.assertEqual(updated["resolution_revision"], 1)
        self.assertEqual(updated["decisions"]["findings"][PARENT]["disposition"], "accepted")
        self.assertEqual(updated["decisions"]["history"][-1]["action"], "accept")
        # A second operator acting on the reviewed revision is told the state moved on.
        self.refused("POST", self.decide + "/resolve", body, status=409, code="stale_revision")
        rejected = self.refused("POST", self.decide + "/resolve", {**body, "expected_revision": 1}, status=409,
                                code="council_decision_rejected")
        self.assertIn("unresolved", rejected["detail"])

    def test_split_reuses_council_validation(self):
        text = (self.state_dir / "review-1.md").read_text(encoding="utf-8")
        middle = text.index("Claim B")
        body = {"spans": [f"0:{middle}", f"{middle}:{len(text.rstrip())}"], "expected_revision": 0,
                "confirm": True}
        self.refused("POST", self.decide + "/split", {**body, "spans": ["0:1", "1:2"]}, status=409,
                     code="council_decision_rejected")
        updated, _ = self.ok("POST", self.decide + "/split", body)
        findings = updated["decisions"]["findings"]
        self.assertEqual(findings[PARENT]["disposition"], "split")
        self.assertEqual(findings[PARENT + "#C1"]["parent"], PARENT)
        self.assertEqual(updated["resolution_revision"], 1)
        self.refused("POST", self.decide + "/merge", body, status=404, code="unknown_action")

    def test_quota_history_is_project_bound(self):
        history, raw = self.ok("GET", f"{self.base}/quota-history")
        self.assertEqual(history["project_id"], self.project.project_id)
        self.assertEqual(history["attribution"], "pool_observation_only")
        council, _ = self.ok("GET", f"{self.base}/quota-history?run_id={self.council_id}")
        self.assertEqual(council["run_id"], self.council_id)
        self.assert_no_local_paths(raw, self.repo, self.engine.paths.state_dir)
        self.refused("GET", f"{self.base}/quota-history?run_id=../x", status=400, code="invalid_run_id")
        self.refused("GET", f"{self.base}/quota-history?run_id=tsk-000000000000", status=404, code="run_missing")
        self.refused("GET", f"{self.base}/quota-history?run_id={'0' * 32}", status=404, code="run_missing")
        self.refused("GET", f"{self.base}/quota-history?other=1", status=400)
        self.refused("POST", f"{self.base}/quota-history", {}, status=405)

    def test_other_project_cannot_read_this_council(self):
        other = self.repo.parent / "other"
        other.mkdir()
        project = self.engine.init_project(other, allowed_providers=["alpha"])
        path = f"/api/projects/{quote(project.project_id)}/councils/{self.council_id}"
        self.refused("GET", path, status=404, code="council_missing")
        listing, _ = self.ok("GET", f"/api/projects/{quote(project.project_id)}/councils")
        self.assertEqual(listing["councils"], [])


class CampaignApiTests(PanelClient, unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([]))
        self.projects = []
        for name in ("app", "docs"):
            (self.root / name).mkdir()
            self.projects.append(self.engine.init_project(self.root / name, allowed_providers=["primary", "standby"]))
        app, docs = self.projects
        campaigns = CampaignStore(self.engine.store, holder_proof=b"a" * 32)

        def charter(*projects):
            return {"goal": "Publish", "scope": "Coordinate", "acceptance": ["Offline tests pass"],
                    "authority": {"coordinators": ["primary", "standby"]},
                    "projects": [{"project_id": item.project_id, "base_sha": "a" * 40, "branch": "main"}
                                 for item in projects]}

        campaigns.create("solo", charter(app), owner="director-a", profile="primary")
        campaigns.create("joint", charter(app, docs), owner="director-a", profile="primary")
        self.start_panel(self.engine, in_memory=True)
        self.app = f"/api/projects/{quote(app.project_id)}/campaigns"
        self.docs = f"/api/projects/{quote(docs.project_id)}/campaigns"
        self.claim = {"holder_proof": "61" * 32, "owner": "director-a", "fence": 1, "expected_charter_version": 1, "confirm": True}

    def test_listing_marks_multi_project_campaigns_and_hides_detail(self):
        listing, raw = self.ok("GET", self.app)
        by_id = {item["campaign_id"]: item for item in listing["campaigns"]}
        self.assertEqual(by_id["solo"]["scope"], "single_project")
        self.assertTrue(by_id["solo"]["detail_available"])
        self.assertEqual(by_id["joint"], {"campaign_id": "joint", "scope": "multi_project", "project_count": 2,
                                          "detail_available": False})
        self.assert_no_local_paths(raw, self.root)
        docs, _ = self.ok("GET", self.docs)
        self.assertEqual([item["campaign_id"] for item in docs["campaigns"]], ["joint"])

        self.refused("GET", self.app + "/joint", status=409, code="campaign_multi_project")
        self.refused("POST", self.app + "/joint/renew", self.claim, status=409, code="campaign_multi_project")
        self.refused("GET", self.docs + "/solo", status=404, code="campaign_missing")
        self.refused("POST", self.docs + "/solo/renew", self.claim, status=404, code="campaign_missing")
        self.refused("GET", self.app + "/missing", status=404, code="campaign_missing")
        self.refused("GET", self.app + "/bad%20id", status=400, code="invalid_campaign_id")

    def test_detail_and_operator_actions_check_claim_and_revision(self):
        detail, raw = self.ok("GET", self.app + "/solo?limit=10")
        self.assertEqual((detail["owner"], detail["fence"], detail["charter_version"]), ("director-a", 1, 1))
        self.assertEqual(detail["journal"][0]["kind"], "created")
        self.assertTrue(detail["lease_live"])
        self.assert_no_local_paths(raw, self.root)
        self.refused("GET", self.app + "/solo?limit=0", status=400)
        self.refused("GET", self.app + "/solo?after=-1", status=400)
        self.refused("GET", self.app + "/solo?other=1", status=400)

        self.refused("POST", self.app + "/solo/renew", {**self.claim, "confirm": False}, status=400,
                     code="confirmation_required")
        self.refused("POST", self.app + "/solo/renew", {**self.claim, "fence": 2}, status=409, code="stale_claim")
        self.refused("POST", self.app + "/solo/renew", {**self.claim, "expected_charter_version": 2}, status=409,
                     code="stale_revision")
        self.refused("POST", self.app + "/solo/unknown", self.claim, status=404, code="unknown_action")
        with patch.object(self.engine.store, "_read_only", True):
            self.refused("POST", self.app + "/solo/renew", self.claim, status=403)
        self.ok("POST", self.app + "/solo/renew", self.claim)

        checkpoint, _ = self.ok("POST", self.app + "/solo/checkpoint",
                                {**self.claim, "kind": "decision", "summary": "Keep the API stable"})
        self.assertEqual(checkpoint["result"]["payload"]["project_id"], self.projects[0].project_id)

        target = {"target": "director-b", "profile": "standby", "mode": "manual"}
        successor_proof = b"b" * 32
        digest = hashlib.sha256(successor_proof).hexdigest()
        nomination = {**self.claim, **target, "reason": "Hand over"}
        self.refused("POST", self.app + "/solo/nominate", nomination, status=400, code="invalid_fields")
        self.refused("POST", self.app + "/solo/nominate", {**nomination, "successor_proof_digest": digest.upper()},
                     status=400, code="campaign_invalid")
        offer, raw = self.ok("POST", self.app + "/solo/nominate", {**nomination, "successor_proof_digest": digest})
        self.assertNotIn(digest.encode(), raw)
        sequence = offer["result"]["sequence"]
        check_body = {key: value for key, value in self.claim.items() if key not in ("confirm", "holder_proof")}
        checked, _ = self.ok("POST", self.app + "/solo/check-takeover", {**check_body, **target, "offer": sequence})
        self.assertTrue(checked["result"]["eligible"])
        acceptance = {**self.claim, **target, "offer": sequence, "reason": "Planned handover"}
        before, raw = self.ok("GET", self.app + "/solo")
        self.assertNotIn(digest.encode(), raw)
        for wrong in ("63" * 32, digest):
            rejected = self.refused("POST", self.app + "/solo/takeover", {**acceptance, "holder_proof": wrong},
                                    status=409, code="stale_claim")
            self.assertNotIn(wrong, json.dumps(rejected))
        after, _ = self.ok("GET", self.app + "/solo")
        self.assertEqual(after, before)
        moved, _ = self.ok("POST", self.app + "/solo/takeover", {**acceptance, "holder_proof": successor_proof.hex()})
        self.assertEqual((moved["result"]["owner"], moved["result"]["fence"]), ("director-b", 2))
        # The previous coordinator's claim is fenced out.
        self.refused("POST", self.app + "/solo/renew", self.claim, status=409, code="stale_claim")
        next_claim = {**self.claim, "owner": "director-b", "fence": 2}
        self.refused("POST", self.app + "/solo/renew", next_claim, status=409)
        _, response = self.ok("POST", self.app + "/solo/renew", {**next_claim, "holder_proof": "62" * 32})
        self.assertNotIn("62" * 32, str(response))
        self.refused("POST", self.app + "/solo/renew", {**next_claim, "holder_proof": "ab"}, status=400)

    def test_quota_takeover_rechecks_disk_registration_before_mutating(self):
        source, target = "claude-source", "claude-target"
        with edit_auth_profiles(self.engine.paths) as profiles:
            for name in (source, target):
                root = self.root / name
                root.mkdir(mode=0o700)
                profiles[name] = {"provider": "claude", "config_root": str(root)}
                self.engine.registry.register(ClaudeAdapter(config_root=root), profile=AgentProfile(
                    profile_id=name, agent="claude", provider="claude", auth_profile=name,
                ))
        stamp = self.engine.paths.config_file.stat()
        now = datetime.fromtimestamp(max(stamp.st_mtime, stamp.st_ctime), timezone.utc) + timedelta(seconds=1)
        project = self.engine.store.register_project(Path(self.projects[0].canonical_path),
                                                     allowed_providers=[source, target])
        charter = {"goal": "Publish", "scope": "Coordinate", "acceptance": ["Offline tests pass"],
                   "authority": {"coordinators": [source, target], "allow_quota_takeover": True},
                   "projects": [{"project_id": project.project_id, "base_sha": "a" * 40, "branch": "main"}]}

        def store(*args, **kwargs):
            return CampaignStore(*args, **kwargs, clock=lambda: now)

        campaigns = store(self.engine.store, holder_proof=b"a" * 32)
        campaigns.create("quota", charter, owner="director-a", profile=source)
        for name, percent, account in ((source, 2, "a"), (target, 90, "b")):
            self.engine.store.save_quota_snapshot(QuotaSnapshot(
                provider=name, availability=Availability.AVAILABLE, observed_at=now.isoformat(), confidence="high",
                account_scope="claude:org:" + account * 64, auth_profile=name, quota_pool=f"claude:{name}",
                windows=(QuotaWindow("short", remaining_pct=percent),),
            ))

        def remove_target(_path, evidence):
            with edit_auth_profiles(self.engine.paths) as profiles:
                del profiles[target]
            return evidence

        path = self.app + "/quota"
        successor = b"b" * 32
        candidate = {"target": "director-b", "profile": target, "mode": "quota"}
        with patch("oksoko.panel_campaign_routes.CampaignStore", side_effect=store):
            nomination, _ = self.ok("POST", path + "/nominate", {**self.claim, **candidate, "reason": "Low quota",
                                      "successor_proof_digest": hashlib.sha256(successor).hexdigest()})
            claim = {**candidate, "owner": "director-a", "fence": 1, "expected_charter_version": 1,
                     "offer": nomination["result"]["sequence"]}
            preview, _ = self.ok("POST", path + "/check-takeover", claim)
            self.assertTrue(preview["result"]["eligible"])
            before = campaigns.show("quota")
            with patch("oksoko.campaign.observe_spools", side_effect=remove_target) as inspect:
                self.refused("POST", path + "/takeover", {**claim, "holder_proof": successor.hex(),
                             "reason": "Ready", "confirm": True}, status=409, code="campaign_rejected")
                inspect.assert_called_once()
            self.assertIsNotNone(self.engine.registry.get(target))
            self.refused("POST", path + "/check-takeover", claim, status=409, code="campaign_rejected")
            self.assertEqual(campaigns.show("quota"), before)

    def test_moved_project_directory_fails_closed(self):
        (self.root / "app").rename(self.root / "moved")
        self.refused("GET", self.app, status=409, code="project_binding_changed")
        self.refused("GET", "/api/projects/not%20valid/campaigns", status=400)


class ReceiptApiTests(PanelClient, unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = OksokoEngine(paths=resolve_paths(self.root / "state"), registry=AdapterRegistry([]))
        (self.root / "repo").mkdir()
        self.project = self.engine.init_project(self.root / "repo", allowed_providers=["primary"])
        self.start_panel(self.engine)
        self.path = f"/api/projects/{quote(self.project.project_id)}/receipts/verify-readonly"

    def receipt(self, **changes):
        receipt = {
            "schema_version": "1", "oksoko_version": "0.7.6", "repo_path": self.project.canonical_path,
            "head_sha": None, "command": ["python3", "-B", "-m", "unittest", self.project.canonical_path],
            "isolation_mode": "linux_bwrap_ro_tmpfs", "readonly_enforcement": "kernel_ro_bind",
            "network_isolated": True, "pre_tree_sha256": "1" * 64, "post_tree_sha256": "1" * 64,
            "source_integrity_ok": True, "exit_code": 0, "timed_out": False, "duration_seconds": 1.25, "ok": True,
            "stdout_tail": "fixture-stdout-marker", "stderr_tail": "...\nRan 3 tests in 0.010s\n\nOK\n",
            **changes,
        }
        receipt["receipt_sha256"] = _canonical_receipt_digest(receipt)
        return receipt

    def test_valid_receipt_summary_omits_paths_output_and_command(self):
        summary, raw = self.ok("POST", self.path, {"receipt": self.receipt()})
        self.assertTrue(summary["verified"] and summary["digest_valid"])
        self.assertEqual(summary["unittest"], {"tests_run": 3, "result": "ok", "counts": {}})
        self.assertEqual(summary["issues"], ["head_unknown"])
        self.assertIsNone(summary["head_current"])
        self.assertFalse(summary["persisted"])
        self.assertEqual(summary["command_argc"], 5)
        self.assertNotIn(b"fixture-stdout-marker", raw)
        self.assert_no_local_paths(raw, self.root)

    def test_tampered_mismatched_and_malformed_receipts(self):
        tampered = self.receipt()
        tampered["exit_code"] = 1
        summary, _ = self.ok("POST", self.path, {"receipt": tampered})
        self.assertFalse(summary["verified"] or summary["digest_valid"])
        self.assertIn("digest_mismatch", summary["issues"])
        self.assertIsNone(summary["unittest"])

        failed, _ = self.ok("POST", self.path, {"receipt": self.receipt(
            exit_code=1, ok=False, stderr_tail="Ran 2 tests in 0.1s\n\nFAILED (failures=1)\n")})
        self.assertFalse(failed["verified"])
        self.assertEqual(failed["unittest"], {"tests_run": 2, "result": "failed", "counts": {"failures": 1}})
        inconsistent, _ = self.ok("POST", self.path, {"receipt": self.receipt(exit_code=1)})
        self.assertIn("inconsistent_fields", inconsistent["issues"])
        self.assertFalse(inconsistent["verified"])

        for repo in (str(self.root), str(self.root / "repo" / "sub"), "/elsewhere"):
            with self.subTest(repo=repo):
                self.refused("POST", self.path, {"receipt": self.receipt(repo_path=repo)}, status=409,
                             code="receipt_project_mismatch")
        extra = self.receipt()
        extra["extra"] = 1
        for body in ({"receipt": extra}, {"receipt": self.receipt(schema_version="2")},
                     {"receipt": self.receipt(isolation_mode="linux_bwrap_ro_tmpfs",
                                              readonly_enforcement="end_state_tree_hash_only")},
                     {"receipt": self.receipt(), "path": "/tmp/receipt.json"}, {"receipt": []}):
            with self.subTest(body=list(body)):
                self.refused("POST", self.path, body, status=400)
        self.refused("GET", self.path, status=405)
        self.refused("POST", self.path, {"receipt": self.receipt()}, status=403,
                     headers={"Origin": "https://foreign.invalid"})
        self.refused("POST", self.path, {"receipt": self.receipt()}, status=401, bearer=False)
        self.refused("POST", f"/api/projects/{quote(self.project.project_id)}/receipts/other", {}, status=404)

    def test_cookie_sessions_need_csrf(self):
        _, session, _, headers = self.call("POST", "/api/auth/session", {})
        cookie = {"Cookie": headers["Set-Cookie"].split(";", 1)[0]}
        body = {"receipt": self.receipt()}
        self.refused("POST", self.path, body, status=403, bearer=False, headers=cookie)
        self.ok("POST", self.path, body, bearer=False, headers={**cookie, "X-Oksoko-CSRF": session["csrf_token"]})


if __name__ == "__main__":
    unittest.main()
