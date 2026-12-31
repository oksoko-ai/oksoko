"""Regressions for narrow RC11 state and data safety changes."""

import json
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from oksoko.adapters.codex import CodexAdapter
from oksoko.config import DEFAULT_SENSITIVE_EXCLUDES, resolve_paths
from oksoko.git_utils import GitError, _restore_move, capture_worktree_deliverable, restore_deliverable, verify_deliverable
from oksoko.mcp_server import OksokoMCPServer, render_integration_dry_run
from oksoko.platform import LinuxPlatformAdapter, MacOSPlatformAdapter
from oksoko.security import redact_data, redact_secrets, sanitize_persisted_text
from oksoko.state_ownership import OWNER_FILE, StateOwnershipError, ensure_roots, runtime_guard
import test_rc5_stabilization as fixtures


class NarrowStabilizationTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    worktree = fixtures.RC5StabilizationTests.worktree
    engine = fixtures.RC5StabilizationTests.engine
    cli = fixtures.RC5StabilizationTests.cli

    def test_relative_xdg_uses_defaults_and_pins_owner_xdg_in_mcp_proposal(self):
        import hashlib

        home = self.root / 'home'
        home.mkdir()
        rel = {'XDG_CONFIG_HOME': './relative', 'XDG_STATE_HOME': 'state', 'XDG_DATA_HOME': '../data'}
        for platform in (LinuxPlatformAdapter(), MacOSPlatformAdapter()):
            with self.subTest(platform=type(platform).__name__):
                self.assertEqual(platform.resolve_dirs(home, rel), platform.resolve_dirs(home, {}))
        with patch.dict(os.environ, {'HOME': str(home), **rel}, clear=True):
            initial = Path.cwd()
            try:
                os.chdir(self.repo)
                first = resolve_paths()
                os.chdir(self.root)
                self.assertEqual(resolve_paths(), first)
                self.assertEqual({row['source'] for row in first.describe()}, {'platform'})
            finally:
                os.chdir(initial)
            alias = self.root / 'abs-alias'
            alias.symlink_to(home, target_is_directory=True)
            os.environ['XDG_STATE_HOME'] = str(alias)
            canonical_home = home.resolve()
            state = {'XDG_STATE_HOME': str(canonical_home)}
            # Empty macOS pins keep config and data under Application Support.
            support = canonical_home / 'Library/Application Support/oksoko'
            mac_roots = [str(support / 'config'), str(support / 'data'), str(canonical_home / 'oksoko')]
            for platform, expected in (
                (LinuxPlatformAdapter(), {
                    **state,
                    'XDG_CONFIG_HOME': str(canonical_home / '.config'),
                    'XDG_DATA_HOME': str(canonical_home / '.local/share'),
                }),
                (MacOSPlatformAdapter(), {
                    **state,
                    'OKSOKO_HOME': '',
                    'XDG_CONFIG_HOME': '',
                    'XDG_DATA_HOME': '',
                    'OKSOKO_MCP_ROOTS_SHA256': hashlib.sha256(json.dumps(mac_roots).encode()).hexdigest(),
                }),
            ):
                with self.subTest(platform=platform.os_family), patch(
                    'oksoko.platform._DEFAULT_PLATFORM', platform
                ):
                    preview = render_integration_dry_run(project_path=str(self.repo))
                    entry = preview['claude_code (~/.claude.json or .mcp.json)']['mcpServers']['oksoko']
                    self.assertEqual(entry['env'], expected)
                    self.assertEqual(platform.resolve_dirs(canonical_home, entry['env']),
                                     platform.resolve_dirs(canonical_home, state))
        self.assertEqual(list(home.iterdir()), [])

    def test_new_secret_signatures_are_idempotent_and_preserve_near_misses(self):
        alpha = 'FixtureAlpha0123456789abcdefghijklmnopqrstuvwxyz'
        examples = (
            f'ya29.{alpha}', f'1//{alpha}', f'glpat-{alpha}',
            f'https://hooks.slack.com/services/T000/B123/{alpha}',
            f'SG.{alpha[:20]}.{alpha}', f'123456789:AA{alpha}',
            f'dop_v1_{alpha}', f'hvs.{alpha}', f'dckr_pat_{alpha}',
            f'Cookie: sid={alpha}; ignored=next', f'Set-Cookie: device={alpha}',
            f'AccountName=fixture;AccountKey={alpha}==;EndpointSuffix=fixture.invalid',
        )
        for secret in examples:
            with self.subTest(signature=secret[:10]):
                masked = redact_secrets(f'before\n{secret}\nafter')
                self.assertNotIn(alpha, masked)
                self.assertIn('[REDACTED', masked)
                self.assertTrue(masked.startswith('before\n') and masked.endswith('\nafter'))
                self.assertEqual(redact_secrets(masked), masked)
        near_misses = [
            'glpat-example', 'ya29.example', '1//src/config.py', '123456789:abc',
            'https://hooks.slack.com/docs/services/T000/B123/fixture',
            'account_key_schema=public', 'cookie_name=locale', 'my-cookie: example',
            'abcdefghijklmnopqrstuvwxyz0123456789ABCD',
        ]
        self.assertEqual(redact_secrets('\n'.join(near_misses)), '\n'.join(near_misses))
        self.assertEqual(redact_data({'AccountKey': alpha, 'Cookie': alpha, 'fencing_token': 17}),
                         {'AccountKey': '[REDACTED]', 'Cookie': '[REDACTED]', 'fencing_token': 17})
        long_key = 'AccountKey=' + 'k' * (128 * 1024) + alpha
        self.assertEqual(sanitize_persisted_text(long_key), 'AccountKey=[REDACTED]')

    def test_gitlab_signature_is_masked_in_store_cli_and_mcp_status(self):
        engine = self.engine(fixtures.FakeAdapter('director'))
        fixture_token = 'glpat-' + 'FixtureAb1234567890'
        result = engine.run_managed_task(project_path=self.repo, prompt='CI input ' + fixture_token)
        self.assertIsNotNone(result.task)
        row = engine.store.get_task(result.task.task_id)
        self.assertIn('[REDACTED', row.description)
        self.assertNotIn(fixture_token, row.description)
        code, cli_status = self.cli(engine, 'status')
        self.assertEqual(code, 0)
        self.assertNotIn(fixture_token, json.dumps(cli_status))
        server = OksokoMCPServer(engine, bound_project_path=self.repo)
        server.handle_message({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'})
        status = server.handle_message({
            'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
            'params': {'name': 'oksoko_status', 'arguments': {'project_path': str(self.repo)}},
        })
        self.assertFalse(status['result']['isError'])
        self.assertNotIn(fixture_token, json.dumps(status))

    def test_marker_is_invisible_until_atomic_publication_and_foreign_root_stays_foreign(self):
        paths = resolve_paths(self.root / 'parallel-app')
        staging, finish = Event(), Event()

        def pause_first_marker(parent, source, target):
            if not staging.is_set():
                staging.set()
                self.assertTrue(finish.wait(10), 'test did not release publication')
            _restore_move(parent, source, target)

        with patch('oksoko.git_utils._restore_move', side_effect=pause_first_marker):
            with ThreadPoolExecutor(max_workers=1) as executor:
                initializing = executor.submit(ensure_roots, paths)
                try:
                    self.assertTrue(staging.wait(10), 'initializer did not reach publication')
                    with runtime_guard(paths, create_base=False):
                        self.assertFalse((paths.config_dir / OWNER_FILE).exists())
                finally:
                    finish.set()
                roots = initializing.result(timeout=10)
        self.assertTrue(all(root.classification == 'owned' for root in roots))
        self.assertEqual(len({root.marker['install_id'] for root in roots}), 1)
        foreign = resolve_paths(self.root / 'unowned')
        foreign.config_dir.mkdir(parents=True)
        file = foreign.config_dir / 'my-file'
        file.write_bytes(b'operator fixture')
        with self.assertRaises(StateOwnershipError):
            ensure_roots(foreign)
        self.assertEqual(file.read_bytes(), b'operator fixture')
        self.assertFalse((foreign.config_dir / OWNER_FILE).exists())

    def test_credential_delivery_paths_skipped_and_legacy_bundle_refused(self):
        handle = self.worktree()
        guarded = {'.aws/credentials', 'nested/.git-credentials', 'nested/.docker/config.json',
                   '.kube/config', 'db/.pgpass'}
        allowed = {'.aws/README', 'nested/.docker/README', 'example/config.json'}
        for name in guarded | allowed:
            path = handle.worktree_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f'fixture: {name}\n')
        previous = DEFAULT_SENSITIVE_EXCLUDES[:DEFAULT_SENSITIVE_EXCLUDES.index('.git-credentials')]
        with patch('oksoko.git_utils.DEFAULT_SENSITIVE_EXCLUDES', previous):
            legacy = capture_worktree_deliverable(handle, self.root / 'deliveries', 'old')
        new = capture_worktree_deliverable(handle, self.root / 'deliveries', 'new')
        self.assertEqual(set(new.skipped_sensitive_files), guarded)
        self.assertEqual({record['path'] for record in verify_deliverable(new.deliverable_dir)['files']}, allowed)
        for verify in (lambda: verify_deliverable(legacy.deliverable_dir),
                       lambda: restore_deliverable(legacy.deliverable_dir, self.repo)):
            with self.assertRaisesRegex(GitError, 'protected path'):
                verify()
        self.assertTrue(all((handle.worktree_path / name).exists() for name in guarded))
        self.assertTrue(all(not (self.repo / name).exists() for name in guarded))

    def test_codex_negative_auth_lines_never_establish_subscription(self):
        home = self.root / 'codex-home'
        home.mkdir()
        binary = home / 'codex'
        adapter = CodexAdapter()
        for status, authenticated, mode in (
            ('Not logged in', False, 'unknown'),
            ('Logged in using ChatGPT\nNot logged in', False, 'unknown'),
            ('Logged in using ChatGPT', True, 'subscription'),
            ('Logged in using an API key', True, 'paid_api'),
        ):
            with self.subTest(status=status):
                binary.write_text(f'#!{sys.executable} -B\nimport sys\n'
                                  f'print("fixture-version" if sys.argv[1] == "--version" else {status!r})\n')
                binary.chmod(0o755)
                with patch.dict(os.environ, {'HOME': str(home), 'PATH': str(home)}, clear=True):
                    discovery = adapter.discover()
                self.assertEqual((discovery.authenticated, discovery.billing.mode), (authenticated, mode))
