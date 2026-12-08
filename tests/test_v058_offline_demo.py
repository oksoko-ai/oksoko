"""Offline CLI and authenticated Panel coverage for the disposable demo."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

if __package__:
    from . import test_v057_auth_flow_and_api as panel_fixture
else:
    import test_v057_auth_flow_and_api as panel_fixture

from oksoko.demo import DEMO_STREAM, DemoError, run_demo
from oksoko.web import SESSION_COOKIE, PanelServer

DEMO = "/api/demo/try"
STAGES = ["setup", "working", "quota_paused", "handoff", "reviewing", "awaiting_approval"]
SOURCE = Path(__file__).resolve().parents[1] / "src"


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {str(path.relative_to(root)): None if path.is_dir() else path.read_bytes()
            for path in root.rglob("*")}


class OfflineDemoTests(panel_fixture.LocalStateCase):
    def assert_result(self, result, *, applied=False):
        self.assertIs(result["simulated"], True)
        self.assertIn("Simulated offline demo", result["notice"])
        self.assertEqual(result["task"]["status"], "succeeded")
        self.assertEqual([item["stage"] for item in result["stages"]], STAGES + (["applied"] if applied else []))
        for payload in [result["task"], *result["stages"], result["handoff"], result["deliverable"]]:
            self.assertIs(payload["simulated"], True)
        self.assertEqual(result["handoff"]["from"], "demo-primary")
        self.assertEqual(result["handoff"]["to"], "demo-backup")
        self.assertEqual(result["handoff"]["reason"], "quota_exhausted")
        self.assertEqual(result["handoff"]["reset_timing_source"], "estimated")
        delivery = result["deliverable"]
        self.assertEqual(delivery["status"], "applied" if applied else "awaiting_approval")
        self.assertRegex(delivery["manifest_sha256"], r"^[a-f0-9]{64}$")
        self.assertEqual(delivery["patch_sha256"], hashlib.sha256(delivery["patch"].encode()).hexdigest())
        self.assertIn("diff --git a/README.md b/README.md", delivery["patch"])
        self.assertIn("+Open index.html in your browser.", delivery["patch"])
        self.assertNotIn(str(self.root), json.dumps(result))

    def cli(self, *args, **env):
        return subprocess.run(
            [sys.executable, "-B", "-W", "default", "-m", "oksoko", *args], cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(SOURCE), **env}, shell=False,
            capture_output=True, text=True, timeout=30, check=False,
        )

    def test_cli_uses_fake_handoff_and_leaves_live_home_untouched(self):
        for base in (".config", ".local/share", ".local/state", "xdg-config", "xdg-data", "xdg-state"):
            directory = self.home / base / "oksoko"
            directory.mkdir(parents=True)
            (directory / "sentinel").write_bytes(b"existing live state")
        before = snapshot(self.home)
        result = self.cli("try", "--json", OKSOKO_HOME=str(self.home / "dedicated"),
                          XDG_CONFIG_HOME=str(self.home / "xdg-config"), XDG_DATA_HOME=str(self.home / "xdg-data"),
                          XDG_STATE_HOME=str(self.home / "xdg-state"), TMPDIR=str(self.home / ".local/state/oksoko"),
                          GIT_DIR=str(self.home / "unexpected-git"), GIT_WORK_TREE=str(self.home))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assert_result(json.loads(result.stdout))
        self.assertEqual(snapshot(self.home), before)

    def test_explicit_apply_and_cleanup(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        with patch("oksoko.demo._demo_temp_parent", return_value=scratch):
            progress = []

            def observe(event):
                directory, = scratch.iterdir()
                self.assertTrue(directory.name.startswith("oksoko-demo-"))
                progress.append(event)

            result = run_demo(apply=True, on_progress=observe)
            self.assert_result(result, applied=True)
            self.assertEqual(progress, result["stages"])
            self.assertEqual(list(scratch.iterdir()), [])
            with patch.dict(os.environ, {"PATH": str(scratch)}), self.assertRaises(DemoError):
                run_demo()
            self.assertEqual(list(scratch.iterdir()), [])

    def request(self, method, *, headers=None, body=None):
        outgoing = {"Origin": self.server.origin, **(headers or {})}
        with closing(self.connection(*self.server.server_address, timeout=25)) as connection:
            connection.request(method, DEMO, body=body, headers=outgoing)
            with connection.getresponse() as response:
                return response.status, response.headers, response.read()

    def test_panel_requires_auth_exact_origin_and_cookie_csrf(self):
        self.server = self.run_server(PanelServer, remote_origin=panel_fixture.REMOTE)
        bearer = {"Authorization": f"Bearer {self.server.token}"}
        session, csrf = self.server.sessions.issue(self.server.origin)
        cookie = {"Cookie": f"{SESSION_COOKIE}={session}"}
        with patch("oksoko.web.run_demo") as demo:
            for headers, expected in (
                ({}, 401),
                ({**bearer, "Origin": ""}, 403),
                ({**bearer, "Origin": panel_fixture.REMOTE}, 403),
                (cookie, 403),
                ({**cookie, "X-Oksoko-CSRF": "wrong"}, 403),
            ):
                with self.subTest(expected=expected, headers=list(headers)):
                    self.assertEqual(self.request("POST", headers=headers)[0], expected)
            self.assertEqual(self.request("GET", headers=bearer)[0], 405)
            self.assertEqual(self.request("POST", headers={**cookie, "X-Oksoko-CSRF": csrf,
                                                           "Content-Type": "application/json"},
                                          body=b'{"apply": "true"}')[0], 400)
            demo.assert_not_called()

    def test_panel_json_and_progress_leave_live_database_untouched(self):
        self.engine.init_project(self.home, allowed_providers=["fixture"])
        self.engine.set_quota_snapshot(self.quota(0))
        self.server = self.run_server(PanelServer)
        session, csrf = self.server.sessions.issue(self.server.origin)
        browser = {"Cookie": f"{SESSION_COOKIE}={session}", "X-Oksoko-CSRF": csrf, "Content-Type": "application/json"}
        projects = self.engine.store.list_projects()
        quotas = self.engine.store.list_quota_snapshots()
        before = snapshot(self.root / "state")
        for accept in ("application/json", DEMO_STREAM):
            with self.subTest(accept=accept):
                status, headers, body = self.request("POST", headers={**browser, "Accept": accept}, body=b"{}")
                self.assertEqual(status, 200, body)
                self.assertEqual(headers.get_content_type(), accept)
                if accept == DEMO_STREAM:
                    *stages, result = map(json.loads, body.splitlines())
                    self.assertEqual(stages, result["stages"])
                else:
                    result = json.loads(body)
                self.assert_result(result)
                self.assertEqual(snapshot(self.root / "state"), before)
        self.assertEqual(self.engine.store.list_projects(), projects)
        self.assertEqual(self.engine.store.list_quota_snapshots(), quotas)
