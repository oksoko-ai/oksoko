"""Panel API contract regressions for the v0.6.6 fix slice."""

from __future__ import annotations

import subprocess
import time
import unittest
from unittest.mock import patch

from oksoko.auth_flow import SIGN_IN
from oksoko.panel_i18n import translate
from oksoko.provider_install import ProviderInstaller
from oksoko.web import PanelServer, _next_action, _safe_error_detail, _validate_runtime_settings_patch, _PanelHandler


class PanelApiContractTests(unittest.TestCase):
    def test_antigravity_signin_is_native_and_never_submits_a_prompt(self):
        self.assertEqual(SIGN_IN["agy"][0], ("agy", "login", "--no-browser"))
        self.assertNotIn("--print", SIGN_IN["agy"][0])

    def test_agent_next_action_and_safe_error_detail(self):
        cases = {
            ("missing", False, None): "install",
            ("sign_in_required", True, False): "signin",
            ("paid_session", True, True): "signin",
            ("routing_policy", True, True): "allow_routing",
            ("quota_unknown", True, True): "refresh_quota",
            ("verification_failed", True, True): "verify",
            (None, True, True): "none",
        }
        for args, expected in cases.items():
            with self.subTest(args=args):
                self.assertEqual(_next_action(*args), expected)
        self.assertEqual(_safe_error_detail("billing_unverified"), "billing_unverified")
        self.assertIsNone(_safe_error_detail("provider said secret-token-abc"))
        self.assertIsNone(_safe_error_detail("process_error\nprivate output"))

    def test_work_job_preserves_and_localizes_core_error_detail(self):
        payload = {"jobs": [{"error": "Uygun ajan kotası dolu.",
                             "error_detail": translate("en", "status.paused_quota")},
                            {"error": "Provider output", "error_detail": None}]}
        _PanelHandler._present_jobs(None, payload, "tr")
        self.assertEqual(payload["jobs"][0]["error_detail"], translate("tr", "status.paused_quota"))
        self.assertIsNone(payload["jobs"][1]["error_detail"])

    def test_quota_reserve_null_is_preserved_as_a_clear_operation(self):
        self.assertEqual(_validate_runtime_settings_patch({"quota_reserves": {"codex": None}}),
                         {"quota_reserves": {"codex": None}})

    def test_signin_result_separates_account_authentication_from_admission(self):
        value = _PanelHandler._signin_result({
            "state": "completed", "signed_in": True, "admitted": False,
            "code": "billing_unverified",
        }, "en")
        self.assertTrue(value["signed_in"])
        self.assertFalse(value["admitted"])
        self.assertEqual(value["code"], "billing_unverified")
        self.assertIn("Signed in", value["message"])

    def test_contract_messages_are_bilingual(self):
        for key in ("agent.reason.install", "agent.reason.billing", "agent.reason.routing",
                    "error.panel_busy", "error.pair_invalid", "error.quota_method",
                    "error.onboarding_changed"):
            with self.subTest(key=key):
                self.assertTrue(translate("tr", key))
                self.assertTrue(translate("en", key))

    def test_busy_panel_returns_bounded_retry_response(self):
        class FakeRequest:
            response = b""

            def settimeout(self, _timeout):
                pass

            @staticmethod
            def recv(_size, _flags):
                return b"GET / HTTP/1.1\r\nAccept-Language: en\r\n\r\n"

            def sendall(self, value):
                self.response = value

        class FakeServer:
            slots = type("Slots", (), {"acquire": lambda *_args, **_kwargs: False})()

            @staticmethod
            def shutdown_request(_request):
                pass

        request = FakeRequest()
        PanelServer.process_request(FakeServer(), request, ("127.0.0.1", 1))
        response = request.response
        self.assertIn(b"503 Service Unavailable", response)
        self.assertIn(b"Retry-After: 2", response)
        self.assertIn(b'"code": "busy"', response)

    def test_installer_success_requires_panel_cli_detection(self):
        installer = ProviderInstaller(
            runner=lambda _argv, _timeout: subprocess.CompletedProcess([], 0, "", ""),
            npm="/fixture/npm", platform="linux",
        )
        with patch("oksoko.provider_install.shutil.which", return_value="/fixture/gemini"), \
             patch("oksoko.provider_install.subprocess.run",
                   return_value=subprocess.CompletedProcess([], 0)) as verify:
            installer.start("gemini", confirmed=True)
            deadline = time.monotonic() + 2
            while installer.status("gemini")["state"] == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
            result = installer.status("gemini")
        self.assertEqual(result["state"], "succeeded")
        verify.assert_called_once()

    def test_installer_exit_zero_without_cli_is_not_success(self):
        installer = ProviderInstaller(
            runner=lambda _argv, _timeout: subprocess.CompletedProcess([], 0, "", ""),
            npm="/fixture/npm", platform="linux",
        )
        with patch("oksoko.provider_install.shutil.which", return_value=None):
            installer.start("gemini", confirmed=True)
            deadline = time.monotonic() + 2
            while installer.status("gemini")["state"] == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
            result = installer.status("gemini")
        self.assertEqual(result["state"], "failed")
        self.assertIn("could not be started", result["output"])


if __name__ == "__main__":
    unittest.main()
