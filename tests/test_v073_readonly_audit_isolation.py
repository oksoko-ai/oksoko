"""Tests for v0.7.3 TD-02 read-only audit isolation, auditor pre-checks, and DOC-V072-01."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from oksoko import cli
from oksoko.platform import PlatformUnsupportedError
from oksoko.runner import ProcessRunner
from oksoko.verify_readonly import (
    _canonical_receipt_digest,
    check_auditor_tempdir_capability,
    compute_source_tree_digest,
    probe_provider_tempdir_policy,
    run_readonly_verification,
)


def _has_bwrap() -> bool:
    try:
        ProcessRunner.verify_readonly_sandbox()
        return True
    except PlatformUnsupportedError:
        return False


class TestReadonlyAuditIsolation(unittest.TestCase):
    @unittest.skipUnless(_has_bwrap(), "Linux bwrap read-only sandbox unavailable")
    def test_bwrap_readonly_sandbox_allows_private_0700_tmpfs_and_blocks_repo_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            logs = root / "logs"
            repo.mkdir(mode=0o700)
            (repo / "sample.py").write_text("VALUE = 42\n", encoding="utf-8")

            script = (
                "import errno, json, os, stat, tempfile\n"
                "tmp_mode = oct(stat.S_IMODE(os.stat('/tmp').st_mode))\n"
                "d = tempfile.mkdtemp(prefix='audit-')\n"
                "p = os.path.join(d, 'ok.txt')\n"
                "open(p, 'w').write('written')\n"
                "tmp_ok = open(p).read() == 'written'\n"
                "repo_blocked = False\n"
                "try:\n"
                "    open('mutated.txt', 'w').write('nope')\n"
                "except OSError as exc:\n"
                "    repo_blocked = exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)\n"
                "print(json.dumps({'tmp_mode': tmp_mode, 'tmp_ok': tmp_ok, 'repo_blocked': repo_blocked}))\n"
            )
            receipt_file = root / "receipt.json"
            receipt = run_readonly_verification(
                repo_path=repo,
                argv=[sys.executable, "-B", "-c", script],
                logs_dir=logs,
                prefer_os_sandbox=True,
                allow_network=False,
                receipt_path=receipt_file,
            )
            self.assertTrue(receipt["ok"], receipt)
            self.assertEqual(receipt["isolation_mode"], "linux_bwrap_ro_tmpfs")
            self.assertEqual(receipt["readonly_enforcement"], "kernel_ro_bind")
            self.assertTrue(receipt["network_isolated"])
            self.assertTrue(receipt["source_integrity_ok"])
            self.assertEqual(receipt["pre_tree_sha256"], receipt["post_tree_sha256"])
            self.assertEqual(receipt["receipt_sha256"], _canonical_receipt_digest(receipt))
            self.assertFalse((repo / "mutated.txt").exists())

            payload = json.loads(receipt["stdout_tail"].strip().splitlines()[-1])
            self.assertEqual(payload["tmp_mode"], "0o700")
            self.assertTrue(payload["tmp_ok"])
            self.assertTrue(payload["repo_blocked"])

            saved = json.loads(receipt_file.read_text(encoding="utf-8"))
            self.assertEqual(saved["receipt_sha256"], receipt["receipt_sha256"])
            self.assertEqual(stat.S_IMODE(receipt_file.stat().st_mode), 0o600)

    def test_fallback_isolated_tmpdir_runs_tempfile_tests_and_verifies_tree_hash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            logs = root / "logs"
            repo.mkdir(mode=0o700)
            (repo / "mod.py").write_text("X = 1\n", encoding="utf-8")

            script = (
                "import json, os, stat, tempfile; "
                "d = tempfile.mkdtemp(prefix='fb-'); "
                "open(os.path.join(d, 't.txt'), 'w').write('ok'); "
                "parent = os.path.dirname(d); "
                "print(json.dumps({'tmpdir': os.environ.get('TMPDIR'), "
                "'mode': oct(stat.S_IMODE(os.stat(parent).st_mode))}))"
            )
            receipt = run_readonly_verification(
                repo_path=repo,
                argv=[sys.executable, "-B", "-c", script],
                logs_dir=logs,
                prefer_os_sandbox=False,
            )
            self.assertTrue(receipt["ok"], receipt)
            self.assertEqual(receipt["isolation_mode"], "isolated_tmpdir_tree_hash")
            self.assertEqual(receipt["readonly_enforcement"], "end_state_tree_hash_only")
            self.assertTrue(receipt["source_integrity_ok"])
            payload = json.loads(receipt["stdout_tail"].strip().splitlines()[-1])
            self.assertTrue(payload["tmpdir"])
            if os.name == "posix":
                self.assertEqual(payload["mode"], "0o700")

    def test_fallback_fails_closed_when_command_mutates_source_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            logs = root / "logs"
            repo.mkdir(mode=0o700)
            (repo / "clean.txt").write_text("v1\n", encoding="utf-8")

            receipt = run_readonly_verification(
                repo_path=repo,
                argv=[sys.executable, "-B", "-c", "open('dirty.txt', 'w').write('tamper')"],
                logs_dir=logs,
                prefer_os_sandbox=False,
            )
            self.assertEqual(receipt["exit_code"], 0)
            self.assertFalse(receipt["source_integrity_ok"])
            self.assertNotEqual(receipt["pre_tree_sha256"], receipt["post_tree_sha256"])
            self.assertFalse(receipt["ok"])
            self.assertEqual(compute_source_tree_digest(repo), receipt["post_tree_sha256"])

    def test_receipt_redacts_secrets_from_stdout_and_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            logs = root / "logs"
            repo.mkdir(mode=0o700)
            secret = "synth_v073_audit_secret_9911"
            receipt = run_readonly_verification(
                repo_path=repo,
                argv=[
                    sys.executable, "-B", "-c",
                    f"import sys; print('X-Api-Key: {secret}'); print('authorization={secret}', file=sys.stderr)",
                ],
                logs_dir=logs,
                prefer_os_sandbox=False,
            )
            self.assertNotIn(secret, receipt["stdout_tail"])
            self.assertNotIn(secret, receipt["stderr_tail"])
            self.assertNotIn(secret, json.dumps(receipt["command"]))

    @unittest.skipIf(os.name == "nt", "Directory symlinks require elevated privileges on Windows")
    def test_tree_digest_detects_directory_symlink_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            target_dir = root / "external_dir"
            logs = root / "logs"
            repo.mkdir(mode=0o700)
            target_dir.mkdir(mode=0o700)
            (repo / "keep.txt").write_text("clean\n", encoding="utf-8")

            receipt = run_readonly_verification(
                repo_path=repo,
                argv=[sys.executable, "-B", "-c", f"import os; os.symlink({str(target_dir)!r}, 'linked_dir')"],
                logs_dir=logs,
                prefer_os_sandbox=False,
            )
            self.assertEqual(receipt["exit_code"], 0)
            self.assertFalse(receipt["source_integrity_ok"])
            self.assertFalse(receipt["ok"])

    @unittest.skipUnless(_has_bwrap(), "Linux bwrap read-only sandbox unavailable")
    def test_bwrap_refuses_tmp_root_as_cwd_with_writable_tmpfs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            runner = ProcessRunner(
                logs_dir=Path(td) / "logs",
                os_readonly_sandbox=True,
                sandbox_writable_tmpfs=True,
            )
            with self.assertRaisesRegex(ValueError, "/tmp"):
                runner.run([sys.executable, "-B", "-c", "print('no')"], cwd=Path("/tmp"), read_only=True)

    def test_check_auditor_tempdir_capability_and_provider_policies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            logs = root / "logs"
            repo.mkdir(mode=0o700)
            probe = check_auditor_tempdir_capability(
                cwd=repo,
                logs_dir=logs,
                provider="codex-2",
            )
            self.assertTrue(probe["ok"], probe)
            self.assertEqual(probe["direct_tempdir_tests"], "supported")
            self.assertTrue(probe["source_integrity_ok"])
            if os.name == "posix":
                self.assertEqual(probe["tmp_parent_mode"], "0o700")
            self.assertEqual(probe["provider_policy"]["provider_family"], "codex")
            self.assertEqual(probe["provider_policy"]["direct_tempdir_tests"], "blocked_by_provider_sandbox")
            self.assertEqual(probe["provider_policy"]["recommended_mechanism"], "oksoko verify-readonly")

            claude_pol = probe_provider_tempdir_policy("claude")
            self.assertEqual(claude_pol["direct_tempdir_tests"], "blocked_by_provider_sandbox")

    def test_cli_verify_readonly_check_tempdir_and_command_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir(mode=0o700)
            (repo / "hello.txt").write_text("hi\n", encoding="utf-8")
            receipt_path = root / "cli-receipt.json"

            env_patch = {
                "XDG_DATA_HOME": str(root / "xdg-data"),
                "XDG_STATE_HOME": str(root / "xdg-state"),
                "XDG_CONFIG_HOME": str(root / "xdg-config"),
            }
            with mock.patch.dict(os.environ, env_patch):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli.main(["verify-readonly", "--path", str(repo), "--check-tempdir", "--provider", "claude", "--json"])
                self.assertEqual(rc, 0)
                probe = json.loads(buf.getvalue())
                self.assertTrue(probe["ok"])
                self.assertEqual(probe["provider_policy"]["provider_family"], "claude")

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli.main([
                        "verify-readonly", "--path", str(repo), "--receipt", str(receipt_path), "--json",
                        "--", sys.executable, "-B", "-c", "import tempfile; d = tempfile.mkdtemp(); print('ok')",
                    ])
                self.assertEqual(rc2, 0)
                rec = json.loads(buf2.getvalue())
                self.assertTrue(rec["ok"])
                self.assertTrue(receipt_path.exists())

    def test_docs_include_dissent_json_examples_en_and_tr(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        for rel in ("docs/USAGE.md", "docs/tr/docs/USAGE.md"):
            text = (repo_root / rel).read_text(encoding="utf-8")
            self.assertIn('{"type":"DISSENT","sources":["r1-2"]', text, rel)
            self.assertIn('{"type":"CHANGED","sources":[', text, rel)
            self.assertIn("oksoko verify-readonly", text, rel)


if __name__ == "__main__":
    unittest.main()
