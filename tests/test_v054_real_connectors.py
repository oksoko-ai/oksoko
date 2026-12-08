"""Deterministic tests for the opt-in GitHub and Web Research connectors."""

import io
import json
import socket
import sys
import unittest
from email.message import Message
from unittest.mock import Mock, patch

from oksoko.connector_github import GitHubConnector, _run_gh
from oksoko.connector_kit import verify_connector_contract
from oksoko.connector_web_research import WebResearchConnector
from oksoko.connectors import ConnectorError, ConnectorRegistry, real_connectors


class GitHubConnectorTests(unittest.TestCase):
    def setUp(self):
        self.runner = Mock(return_value=b'{"number": 17}')
        self.connector = GitHubConnector(runner=self.runner, timeout=2, max_output_bytes=1024)
        self.registry = ConnectorRegistry([self.connector])
        self.scope = ("workspace", "project", "github")
        self.repo = {"repo": "acme/project.one"}
        for action in self.connector.allowed_actions:
            self.registry.allow(*self.scope, action)

    def test_reads_dispatch_without_approval(self):
        actions = (
            ("list_issues", ["issue", "list", "--limit", "7"], {"limit": 7}, []),
            ("get_issue", ["issue", "view", "17"], {"number": 17}, {"number": 17}),
            ("list_pull_requests", ["pr", "list", "--limit", "30"], {}, []),
            ("get_pull_request", ["pr", "view", "17"], {"number": 17}, {"number": 17}),
            ("repo_info", ["repo", "view", "github.com/acme/project.one"], {}, {"nameWithOwner": "acme/project.one"}),
        )
        for action, command, extra, result in actions:
            with self.subTest(action=action):
                self.runner.return_value = json.dumps(result).encode()
                self.assertEqual(self.registry.execute(*self.scope, action, self.repo | extra), result)
                argv, payload = self.runner.call_args.args
                self.assertEqual(argv[:len(command) + 1], ["gh", *command])
                self.assertIn("github.com/acme/project.one", argv)
                self.assertIn("--json", argv)
                self.assertIsNone(payload)
                self.assertEqual(self.runner.call_args.kwargs, {"timeout": 2, "max_output_bytes": 1024})

    def test_invalid_repo_and_number_are_rejected_before_execution(self):
        for repo in (
            "--help", "--help/repo", "a/b/c", "a/..", "a/.", "a/r%2fother", "a/r?x",
            "https://github.com/a/b", "a/b\\c", "a/b\n", "a b/c", "a--b/c", "a-/b", "a/" + "b" * 101,
        ):
            with self.subTest(repo=repo), self.assertRaises(ConnectorError):
                self.registry.execute(*self.scope, "repo_info", {"repo": repo})
        for action in ("get_issue", "get_pull_request", "comment_issue"):
            for number in (True, 0, -1, 1.0, "17", "--help", None, 2**31):
                extra = {"body": "Hello"} if action == "comment_issue" else {}
                with self.subTest(action=action, number=number), self.assertRaises(ConnectorError):
                    self.registry.dry_run(*self.scope, action, self.repo | extra | {"number": number})
        self.runner.assert_not_called()

    def test_writes_require_verified_action_parameters_and_scope(self):
        for action, fields, endpoint, payload in (
            ("comment_issue", {"number": 17, "body": "--literal body"},
             "repos/acme/project.one/issues/17/comments", {"body": "--literal body"}),
            ("create_issue", {"title": "--literal title", "body": "details"},
             "repos/acme/project.one/issues", {"title": "--literal title", "body": "details"}),
        ):
            with self.subTest(action=action):
                self.runner.reset_mock()
                params = self.repo | fields
                request = (*self.scope, action)
                approval = self.registry.prepare_approval(*request, params)
                confirm = {"approval_digest": approval.digest, "approval_token": approval.token}
                with self.assertRaises(ConnectorError):
                    self.connector.execute(action, params)
                with self.assertRaises(ConnectorError):
                    self.connector.execute(action, params | confirm)
                with self.assertRaises(ConnectorError):
                    self.registry.execute(*request, params)
                with self.assertRaises(ConnectorError):
                    self.registry.execute(*request, params, **(confirm | {"approval_token": "0" * 64}))
                with self.assertRaises(ConnectorError):
                    self.registry.execute(*request, params, **(confirm | {"approval_digest": "0" * 64}))
                with self.assertRaises(ConnectorError):
                    self.registry.execute(*request, params | {"body": "changed"}, **confirm)
                other_scope = ("other", "project", "github", action)
                self.registry.allow(*other_scope)
                with self.assertRaises(ConnectorError):
                    self.registry.execute(*other_scope, params, **confirm)
                self.runner.assert_not_called()
                self.assertEqual(self.registry.execute(*request, params, **confirm), {"number": 17})
                argv, stdin = self.runner.call_args.args
                self.assertEqual(argv, [
                    "gh", "api", endpoint, "--hostname", "github.com", "--method", "POST", "--input", "-",
                ])
                self.assertEqual(json.loads(stdin), payload)
                with self.assertRaises(ConnectorError):
                    self.registry.execute(*request, params, **confirm)
                self.runner.assert_called_once()

    def test_verified_dispatch_rejects_a_mutated_snapshot(self):
        request = (*self.scope, "create_issue")
        params = self.repo | {"title": "Original"}
        approval = self.registry.prepare_approval(*request, params)
        execute = self.connector.execute

        def modified(action, snapshot):
            snapshot["title"] = "Replaced"
            return execute(action, snapshot)

        with patch.object(self.connector, "execute", side_effect=modified), self.assertRaises(ConnectorError):
            self.registry.execute(*request, params, approval_token=approval.token, approval_digest=approval.digest)
        self.runner.assert_not_called()

    def test_outputs_previews_and_errors_redact_secrets(self):
        provider_token = "ghp_" + "A1" * 18
        env_token = "fixture-opaque"
        secret_body = f"Authorization: Bearer {provider_token}\nopaque value {env_token}"
        self.runner.return_value = json.dumps({"body": secret_body, "access_token": "opaque-value"}).encode()
        with patch.dict("os.environ", {"GH_TOKEN": env_token}):
            preview = self.registry.dry_run(*self.scope, "create_issue", self.repo | {"title": secret_body})
            result = self.registry.execute(*self.scope, "get_issue", self.repo | {"number": 17})
        for secret in (provider_token, env_token, "opaque-value"):
            self.assertNotIn(secret, repr((result, preview)))
        self.assertEqual(result["access_token"], "[REDACTED]")

        request = (*self.scope, "create_issue")
        params = self.repo | {"title": "Test"}
        approval = self.registry.prepare_approval(*request, params)
        confirmation = {"approval_token": approval.token, "approval_digest": approval.digest}
        self.runner.side_effect = RuntimeError(secret_body)
        with self.assertRaises(ConnectorError) as error:
            self.registry.execute(*request, params, **confirmation)
        self.assertNotIn(provider_token, str(error.exception))
        self.assertNotIn(env_token, str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)
        with self.assertRaises(ConnectorError):
            self.registry.execute(*request, params, **confirmation)
        self.assertEqual(self.runner.call_count, 2)

    def test_output_limit_applies_to_injected_runner_and_local_subprocess(self):
        self.runner.return_value = b" " * 1025
        with self.assertRaisesRegex(ConnectorError, "oversized"):
            self.registry.execute(*self.scope, "repo_info", self.repo)
        argv = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'a' * 4096)"]
        with self.assertRaisesRegex(ConnectorError, "byte limit"):
            _run_gh(argv, None, timeout=5, max_output_bytes=32)

    def test_connector_kit_contract_and_opt_in_factory(self):
        self.assertTrue(verify_connector_contract(self.connector, approval_action="create_issue").ok)
        self.assertEqual([connector.connector_id for connector in real_connectors()], ["github", "web_research", "gitlab"])


class Response(io.BytesIO):
    def __init__(self, body=b"", *, status=200, **headers):
        super().__init__(body)
        self.status = status
        self.headers = Message()
        for key, value in headers.items():
            self.headers[key.replace("_", "-")] = str(value)


def dns_result(address):
    if ":" in address:
        return (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 80, 0, 0))
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 80))


class WebResearchConnectorTests(unittest.TestCase):
    def setUp(self):
        self.resolver = Mock(return_value=[dns_result("93.184.215.14")])
        self.opener = Mock()
        self.connector = WebResearchConnector(resolver=self.resolver, opener=self.opener, timeout=2)
        self.registry = ConnectorRegistry([self.connector])
        self.request = ("workspace", "project", "web_research", "fetch_page")
        self.registry.allow(*self.request)

    def test_blocked_literal_addresses_and_malformed_urls(self):
        for address in (
            "127.0.0.1", "[::1]", "10.1.2.3", "172.16.4.5", "192.168.1.2", "169.254.169.254",
            "[::ffff:127.0.0.1]", "[::ffff:169.254.169.254]", "0.0.0.0", "[::]", "224.0.0.1",
            "[ff02::1]", "240.0.0.1", "[fd00:ec2::254]", "[fe80::1]", "[64:ff9b::a9fe:a9fe]",
            "100.100.100.200", "168.63.129.16",
        ):
            with self.subTest(address=address), self.assertRaises(ConnectorError):
                self.registry.execute(*self.request, {"url": f"http://{address}/"})
        for url in (
            "file:///etc/passwd", "ftp://public.example/", "https://user:pass@public.example/",
            "https://public.example\\@other.example/", "https://%31%32%37.0.0.1/", "\nhttps://public.example/",
        ):
            with self.subTest(url=url), self.assertRaises(ConnectorError):
                self.registry.execute(*self.request, {"url": url})
        self.resolver.assert_not_called()
        self.opener.assert_not_called()

    def test_rejects_mixed_and_empty_dns_results(self):
        for results in (
            [dns_result("93.184.215.14"), dns_result("10.0.0.1")],
            [dns_result("::ffff:192.168.1.1")], [],
        ):
            with self.subTest(results=results), self.assertRaises(ConnectorError):
                self.resolver.return_value = results
                self.registry.execute(*self.request, {"url": "https://public.example/"})
        self.opener.assert_not_called()

    def test_redirect_to_private_address_or_credentials_is_blocked(self):
        for location in ("http://127.0.0.1/", "//169.254.169.254/latest", "https://u:p@public.example/"):
            with self.subTest(location=location), self.assertRaises(ConnectorError):
                self.opener.reset_mock()
                self.opener.return_value = Response(status=302, Location=location)
                self.registry.execute(*self.request, {"url": "https://public.example/"})
            self.opener.assert_called_once()

    def test_dns_is_rechecked_for_every_redirect_including_same_host(self):
        self.resolver.side_effect = [[dns_result("93.184.215.14")], [dns_result("127.0.0.1")]]
        self.opener.return_value = Response(status=307, Location="/other")
        with self.assertRaises(ConnectorError):
            self.registry.execute(*self.request, {"url": "https://public.example/start"})
        self.assertEqual(self.resolver.call_count, 2)
        self.opener.assert_called_once()

    def test_default_redirect_budget(self):
        self.opener.side_effect = [Response(status=302, Location="/again") for _ in range(4)]
        with self.assertRaisesRegex(ConnectorError, "redirect limit"):
            self.registry.execute(*self.request, {"url": "https://public.example/"})
        self.assertEqual(self.opener.call_count, 4)
        self.assertEqual(self.resolver.call_count, 4)

    def test_streaming_and_declared_response_bounds(self):
        connector = WebResearchConnector(resolver=self.resolver, opener=self.opener, max_response_bytes=4)
        for headers in ({}, {"Content_Length": 5}):
            with self.subTest(headers=headers), self.assertRaisesRegex(ConnectorError, "byte limit"):
                self.opener.return_value = Response(b"hello", **headers)
                connector.execute("fetch_page", {"url": "https://public.example/"})
        self.opener.return_value = Response(b"four", Content_Length=4)
        self.assertEqual(connector.execute("fetch_page", {"url": "https://public.example/"})["text"], "four")

    def test_html_extraction_and_final_citation(self):
        html = (b"<!doctype html><html><head><title>Guide &amp; facts</title>"
                b"<style>hidden</style></head><body><h1>Research</h1>"
                b"<p>Read <strong>this</strong> &lt;page&gt;.</p><script>ignore()</script>"
                b"<template><p>hidden</p></template><p>Next line</p></body></html>")
        final_url = "https://other.example/article?edition=1"
        self.opener.side_effect = [
            Response(status=301, Location=final_url + "#start"),
            Response(html, Content_Type="text/html; charset=utf-8", Content_Length=len(html)),
        ]
        preview = self.registry.dry_run(*self.request, {"url": "https://public.example/"})
        self.assertEqual(preview["url"], "https://public.example/")
        self.resolver.assert_not_called()
        self.opener.assert_not_called()
        result = self.registry.execute(*self.request, {"url": "https://public.example/"})
        self.assertEqual(result, {
            "title": "Guide & facts", "text": "Research Read this <page>. Next line",
            "url": final_url, "citations": [final_url],
        })
        self.assertEqual(self.resolver.call_args.args, ("other.example", 443))
        self.assertEqual([str(address) for address in self.opener.call_args.args[1]], ["93.184.215.14"])
        self.assertEqual(self.opener.call_args.kwargs, {"timeout": 2})

    def test_default_opener_pins_socket_and_preserves_https_hostname(self):
        for url, address, host, port, authority in (
            ("https://public.example:8443/page", "93.184.215.14", "public.example", 8443, "public.example:8443"),
            ("https://[2606:4700::1111]/page", "2606:4700::1111", "2606:4700::1111", 443, "[2606:4700::1111]"),
        ):
            with self.subTest(url=url):
                self.resolver.reset_mock()
                sock = Mock()
                sock.__enter__ = Mock(return_value=sock)
                sock.__exit__ = Mock(return_value=False)
                sock.makefile.return_value = io.BytesIO(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n\r\nHello"
                )
                with (
                    patch("oksoko.connector_web_research.socket.socket", return_value=sock),
                    patch("oksoko.connector_web_research.ssl.create_default_context") as ssl_context,
                ):
                    ssl_context.return_value.wrap_socket.return_value = sock
                    connector = WebResearchConnector(resolver=self.resolver)
                    self.assertEqual(connector.execute("fetch_page", {"url": url})["text"], "Hello")
                target = (address, port, 0, 0) if ":" in address else (address, port)
                sock.connect.assert_called_once_with(target)
                ssl_context.return_value.wrap_socket.assert_called_once_with(sock, server_hostname=host)
                headers = sock.sendall.call_args.args[0]
                self.assertIn(b"GET /page HTTP/1.1\r\n", headers)
                self.assertIn(f"Host: {authority}\r\n".encode(), headers)
                self.assertEqual(self.resolver.call_count, 0 if ":" in address else 1)

    def test_timeout_and_errors_are_sanitized(self):
        self.opener.side_effect = TimeoutError("private upstream details")
        with self.assertRaisesRegex(ConnectorError, "timed out") as error:
            self.registry.execute(*self.request, {"url": "https://public.example/"})
        self.assertNotIn("private upstream details", str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)

    def test_read_only_connector_passes_offline_kit_verification(self):
        report = verify_connector_contract(self.connector, expected_actions={"fetch_page"})
        self.assertTrue(report.ok, report.failures)
        self.resolver.assert_not_called()
        self.opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
