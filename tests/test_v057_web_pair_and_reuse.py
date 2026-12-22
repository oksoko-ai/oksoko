"""Regression tests for rapid panel restarts and pairing with a running panel."""

import http.client
import json
import os
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from unittest.mock import patch

from oksoko.cli import main
from oksoko.security import redact_secrets
from oksoko.web import PanelServer, mint_running_panel_pair_code
from test_v057_auth_flow_and_api import LocalStateCase


class TestPanelReuse(unittest.TestCase):
    def test_reuses_address(self):
        self.assertIs(PanelServer.allow_reuse_address, True)


@unittest.skipUnless(os.name == "posix", "Requires POSIX private access-key fixtures")
class TestRunningPanelPairing(LocalStateCase):
    def setUp(self):
        super().setUp()
        self.server = self.run_server(PanelServer)
        self.port = self.server.server_port
        self.runtime = self.root / "runtime"
        self.temp = self.root / "temp"
        self.temp.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "XDG_RUNTIME_DIR": str(self.runtime),
            "HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1",
            "NO_PROXY": "", "no_proxy": "",
        }))
        self.enterContext(patch("oksoko.web.tempfile.gettempdir", return_value=str(self.temp)))
        # LocalStateCase uses in-memory HTTP only when the sandbox denies loopback sockets.
        if self.connection is not http.client.HTTPConnection:
            self.enterContext(patch("oksoko.web.http.client.HTTPConnection", self.connection))

    def key_path(self, root, name):
        path = root / f"oksoko-web-{name}" / "access-key"
        path.parent.mkdir(mode=0o700, parents=True)
        return path

    def write_key(self, path, key):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(key + "\n")

    def assert_redeemable(self, result):
        self.assertEqual(set(result), {"code", "expires_at"})
        self.assertRegex(result["code"], r"^[0-9A-HJKMNP-TV-Z]{8}$")
        self.assertGreater(datetime.fromisoformat(result["expires_at"]), datetime.now(timezone.utc))
        with closing(self.connection("127.0.0.1", self.port, timeout=3)) as conn:
            conn.request("POST", "/api/access/pair", body=json.dumps({"code": result["code"]}), headers={
                "Origin": self.server.origin, "Content-Type": "application/json",
            })
            with conn.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertTrue(json.load(response).get("access_key") == self.server.token)

    def test_mints_with_newest_private_key_across_runtime_and_temp(self):
        old_key = self.key_path(self.temp, "older")
        self.write_key(old_key, "0" * 64)
        os.utime(old_key, (1, 1))
        self.write_key(self.key_path(self.runtime / "oksoko-panel", "current"), self.server.token)
        self.assert_redeemable(mint_running_panel_pair_code(self.port, runtime_dir=self.runtime))

    def test_refuses_symlinked_and_non_private_keys(self):
        target = self.root / "private-key"
        self.write_key(target, self.server.token)
        self.key_path(self.runtime / "oksoko-panel", "symlink").symlink_to(target)
        public_key = self.key_path(self.temp, "public")
        self.write_key(public_key, self.server.token)
        public_key.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "No private access-key file") as refused:
            mint_running_panel_pair_code(self.port)
        self.assertIn("Skipped 2 unusable file(s)", str(refused.exception))
        # The CLI redacts its errors, so the reason has to survive that step.
        self.assertIn(f"{public_key} (the file is not private to this user)", redact_secrets(str(refused.exception)))
        self.assertNotIn(self.server.token, str(refused.exception))

    def test_cli_prints_only_code_or_json(self):
        self.write_key(self.key_path(self.temp, "current"), self.server.token)
        for json_output in (False, True):
            with self.subTest(json_output=json_output):
                stdout, stderr = StringIO(), StringIO()
                args = ["web", "pair", "--port", str(self.port)]
                if json_output:
                    args.append("--json")
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    self.assertEqual(main(args, engine=self.engine), 0)
                output = stdout.getvalue()
                self.assertFalse(self.server.token in output)
                self.assertEqual(stderr.getvalue(), "")
                if json_output:
                    self.assert_redeemable(json.loads(output))
                else:
                    self.assertRegex(output, r"\A[0-9A-HJKMNP-TV-Z]{8}\n\Z")
