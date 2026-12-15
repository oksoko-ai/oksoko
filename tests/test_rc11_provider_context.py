"""Offline native CLI fixtures for billing admission and MCP stream isolation."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from oksoko.adapters.base import RunRequest
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.context import NativeContext, ProviderContextError
from oksoko.core import PolicyViolationError, SubtaskSpec
from oksoko.models import PermissionScope, TaskStatus
from oksoko.runner import ProcessRunner
import test_rc5_stabilization as fixtures


_FAKE = r'''
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
event = 'version' if args == ['--version'] else 'auth' if args == ['auth', 'status'] else 'exec'
cwd = Path.cwd()
paid = any((root / '.claude/settings.json').exists() for root in (cwd, *cwd.parents))
home = Path.home()
stdin = sys.stdin.buffer.read(1) if (home / 'read-stdin').exists() and event == 'auth' else b''
with (home / 'provider-calls.jsonl').open('a') as log:
    log.write(json.dumps({'event': event, 'cwd': str(cwd), 'exe': sys.argv[0], 'home': str(home),
                          'env': sorted(os.environ), 'mode': 'paid' if paid else 'subscription',
                          'stdin': len(stdin)}) + '\n')
if event == 'version':
    print('2.0-fixture')
elif event == 'auth':
    status = home / 'fixture-status.json'
    print(status.read_text() if status.exists() else
          json.dumps({'loggedIn': True, 'authMethod': 'console' if paid else 'claude.ai'}))
else:
    if 'produce artifact' in args[-1]:
        (cwd / 'artifact.txt').write_text('deliverable\n')
    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,
                      'result': 'fixture response', 'session_id': 'fixture-session'}))
'''


class NativeContextTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine
    commit_fixture = fixtures.RC5StabilizationTests.commit_fixture

    def setup_provider(self):
        self.home = self.root / 'provider-home'
        self.home.mkdir()
        self.binary = self.home / 'claude'
        self.binary.write_text(f'#!{sys.executable} -IB\n' + _FAKE, encoding='utf-8')
        self.binary.chmod(0o755)
        environment = dict(HOME=str(self.home), PATH=f'{self.home}:/usr/bin:/bin',
                           ANTHROPIC_API_KEY='fixture-value')
        self.enterContext(patch.dict(os.environ, environment, clear=True))

    def calls(self):
        path = self.home / 'provider-calls.jsonl'
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def execution_context(self):
        calls = self.calls()
        events = [call['event'] for call in calls]
        self.assertEqual(events.count('exec'), 1)
        index = events.index('exec')
        self.assertGreater(index, 0)
        auth, execution = calls[index - 1:index + 1]
        self.assertEqual(auth['event'], 'auth')
        self.assertEqual(auth['cwd'], '/')
        for name in ('home', 'exe', 'mode'):
            self.assertEqual(auth[name], execution[name])
        self.assertNotIn('ANTHROPIC_API_KEY', auth['env'])
        self.assertNotIn('ANTHROPIC_API_KEY', execution['env'])
        post_exec_probes = calls[index + 1:]
        self.assertTrue(post_exec_probes)
        for probe in post_exec_probes:
            self.assertEqual(probe['cwd'], '/')
        return auth, execution

    def test_guard_precedes_probe_in_project_and_subdir(self):
        self.setup_provider()
        engine = self.engine(ClaudeAdapter())
        subdir = self.repo / 'child'
        subdir.mkdir()
        settings = self.repo / '.claude' / 'settings.json'
        settings.parent.mkdir()
        for options in ({'env': {'ANTHROPIC_BASE_URL': 'https://fixture.invalid'}},
                        {'apiKeyHelper': 'fixture-only'}, {'otelHeadersHelper': 'fixture-only'}):
            with self.subTest(options=options):
                settings.write_text(json.dumps(options))
                for cwd in (self.repo, subdir):
                    result = ClaudeAdapter().execute(RunRequest('fixture', cwd), ProcessRunner(self.root / 'logs'))
                    self.assertTrue(result.raw_metadata['admission_denied'])
                    self.assertIn('project settings', result.error_message)
                self.assertEqual(self.calls(), [])
        with self.assertRaisesRegex(PolicyViolationError, 'project settings'):
            engine.run_managed_task(project_path=self.repo, prompt='fixture', director_provider='claude', working_subdir='child')
        with self.assertRaisesRegex(PolicyViolationError, 'project settings'):
            engine.handover(self.repo, 'claude')
        self.assertTrue(all(row['cwd'] == '/' for row in self.calls()))

    def test_safe_subdir_probe_matches_execution_context(self):
        self.setup_provider()
        self.commit_fixture(**{'child/base.txt': b'fixture\n'})
        adapter = ClaudeAdapter()
        engine = self.engine(adapter)
        result = engine.run_managed_task(project_path=self.repo, prompt='fixture', director_provider='claude',
                                         working_subdir='child')
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        auth, execution = self.execution_context()
        self.assertEqual(set(execution['env']), set(auth['env']) | {'PYTHONDONTWRITEBYTECODE'})
        self.assertEqual(execution['cwd'], str((self.repo / 'child').resolve()))

    def test_acknowledgement_survives_clean_cwd_change_but_binds_executable_identity(self):
        self.setup_provider()
        (self.home / 'fixture-status.json').write_text(json.dumps({
            'loggedIn': True, 'authMethod': 'unknown-fixture', 'accountId': 'account-fixture',
        }))
        engine = self.engine(ClaudeAdapter())
        engine.acknowledge_billing('claude', confirm=True, revoke=False)
        child = self.repo / 'child'
        child.mkdir()
        task = engine.run_managed_task(project_path=self.repo, prompt='fixture', director_provider='claude',
                                       working_subdir='child')
        self.assertEqual(task.task.status, TaskStatus.SUCCEEDED)
        with self.binary.open('a') as script:
            script.write('\n# new fixture executable\n')
        with self.assertRaisesRegex(PolicyViolationError, 'account-scoped'):
            engine.run_managed_task(project_path=self.repo, prompt='fixture again', director_provider='claude')
        self.assertEqual(sum(row['event'] == 'exec' for row in self.calls()), 1)

    def test_relative_path_entries_cannot_select_working_copy_executable(self):
        self.setup_provider()
        working_copy_tool = self.repo / 'claude'
        self.binary.rename(working_copy_tool)
        os.environ['PATH'] = ':.:./relative:/usr/bin:/bin'
        initial = Path.cwd()
        try:
            os.chdir(self.repo)
            self.assertNotIn(ClaudeAdapter()._find_binary(), (str(working_copy_tool), './claude', 'claude'))
        finally:
            os.chdir(initial)

    def test_worktree_preflight_blocks_configuration_missing_from_live_checkout(self):
        self.setup_provider()
        self.commit_fixture(**{'.claude/settings.json': b'{"apiKeyHelper": "fixture-only"}\n'})
        (self.repo / '.claude/settings.json').unlink()
        (self.repo / '.claude').rmdir()
        worker = ClaudeAdapter()
        director = fixtures.FakeAdapter('director')
        engine = self.engine(director, worker)
        result = engine.run_managed_task(
            project_path=self.repo, prompt='fixture', director_provider='director',
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec('produce artifact', 'claude', PermissionScope.WORKSPACE_WRITE)],
        )
        self.assertNotEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(director.calls, [])
        self.assertTrue(self.calls())
        self.assertTrue(all(row['event'] != 'exec' and 'worktree' not in row['cwd'] for row in self.calls()))

    def test_safe_worktree_has_its_own_probe_and_keeps_worker_scope_out_of_probes(self):
        self.setup_provider()
        worker = ClaudeAdapter()
        director = fixtures.FakeAdapter('director')
        engine = self.engine(director, worker)
        result = engine.run_managed_task(
            project_path=self.repo, prompt='fixture', director_provider='director',
            permission_scope=PermissionScope.WORKSPACE_WRITE,
            subtasks=[SubtaskSpec('produce artifact', 'claude', PermissionScope.WORKSPACE_WRITE)],
        )
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        auth, execution = self.execution_context()
        self.assertNotEqual(Path(execution['cwd']), self.repo)
        self.assertLessEqual(set(auth['env']), set(execution['env']))
        self.assertEqual(set(execution['env']) - set(auth['env']), {
            'OKSOKO_MANAGED_ROLE', 'OKSOKO_MANAGED_PROJECT_ID', 'OKSOKO_MANAGED_SESSION_ID',
            'OKSOKO_TASK_ID', 'OKSOKO_ATTEMPT_ID',
        })

    def test_late_context_changes_do_not_release_provider(self):
        self.setup_provider()
        adapter = ClaudeAdapter()
        for kind in ('project_mcp', 'binary', 'auth_settings'):
            with self.subTest(kind=kind):
                if kind == 'project_mcp':
                    path = self.repo / '.mcp.json'
                elif kind == 'binary':
                    path = self.binary
                else:
                    path = self.home / '.claude.json'
                original = path.read_bytes() if path.exists() else None

                def register(_pid):
                    path.write_bytes((original or b'{}') + b'\n')
                    return None

                result = adapter.execute(RunRequest('fixture', self.repo), ProcessRunner(self.root / 'logs'), on_start=register)
                self.assertTrue(result.raw_metadata['admission_denied'])
                self.assertIn('changed before launch', result.error_message)
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)
        self.assertTrue(self.calls())
        self.assertFalse([row for row in self.calls() if row['event'] == 'exec'])

    def test_configuration_sources_fail_closed_without_provider_probe(self):
        self.setup_provider()
        adapter = ClaudeAdapter()
        root = self.home / '.claude'
        root.mkdir()
        settings = root / 'settings.json'
        for content in ('{"env":{"CLAUDE_CODE_USE_BEDROCK":"1"}}',
                        '{"apiKeyHelper":0,"apiKeyHelper":"fixture"}', '{"hooks":'):
            with self.subTest(content=content):
                settings.write_text(content)
                result = adapter.execute(RunRequest('fixture', self.repo), ProcessRunner(self.root / 'logs'))
                self.assertTrue(result.raw_metadata['admission_denied'])
        settings.unlink()
        settings.symlink_to(self.repo / 'missing')
        result = adapter.execute(RunRequest('fixture', self.repo), ProcessRunner(self.root / 'logs'))
        self.assertTrue(result.raw_metadata['admission_denied'])
        self.assertEqual(self.calls(), [])

    def test_oksoko_statusline_settings(self):
        self.setup_provider()
        wrapper = self.home / 'oksoko'
        wrapper.touch(mode=0o755)
        command = f'{wrapper} claude-statusline --profile claude-2'
        statusline = {'type': 'command', 'command': command}
        user_settings = self.home / '.claude' / 'settings.json'
        user_settings.parent.mkdir()
        account_file = self.home / '.claude.json'
        managed_root = self.root / 'managed'
        managed_root.mkdir()
        managed_settings = managed_root / 'managed-settings.json'
        error = 'Provider settings contain an active billing or command override'

        def capture():
            return NativeContext.capture('claude', self.repo, str(self.binary), dict(os.environ))

        with patch('oksoko.adapters.context.Path', wraps=Path, side_effect=lambda value: (
            managed_root if value == '/etc/claude-code' else Path(value)
        )):
            for settings in (user_settings, account_file, managed_settings):
                with self.subTest(settings=settings.name):
                    settings.write_text('{}')
                    baseline = capture()
                    for allowed in (statusline, dict(statusline, padding=0), {
                        **statusline, 'command': command + ' --passthrough', 'padding': 99,
                    }):
                        settings.write_text(json.dumps({'statusLine': allowed}))
                        context = capture()
                        if settings == account_file:
                            self.assertEqual(context.account_context, baseline.account_context)

                    for blocked in (
                        None, False, [], {}, 'command',
                        dict(statusline, type='script'),
                        dict(statusline, padding=-1), dict(statusline, padding=100),
                        dict(statusline, padding=True), dict(statusline, padding=1.5),
                        dict(statusline, refreshInterval=5),
                        *(dict(statusline, command=invalid) for invalid in (
                            command.replace(str(wrapper), 'oksoko'),
                            command.replace(str(wrapper), str(self.binary)),
                            command + ' --extra', command + ' | other', command + '; other',
                            command.replace('claude-2', "'claude-2'"),
                            command.replace('claude-2', '../claude-2'),
                        )),
                    ):
                        with self.subTest(statusline=blocked):
                            settings.write_text(json.dumps({'statusLine': blocked}))
                            with self.assertRaisesRegex(ProviderContextError, error):
                                capture()

                    settings.write_text(json.dumps({'statusLine': statusline, 'apiKeyHelper': 'fixture'}))
                    with self.assertRaisesRegex(ProviderContextError, error):
                        capture()
                    settings.write_text(json.dumps({'statusLine': statusline}))
                    context = capture()
                    try:
                        wrapper.chmod(0o775)
                        with self.assertRaisesRegex(ProviderContextError, error):
                            capture()
                        with self.assertRaisesRegex(ProviderContextError, 'changed before launch'):
                            context.verify()
                    finally:
                        wrapper.chmod(0o755)
                    with patch('oksoko.adapters.context.os.getuid', return_value=wrapper.stat().st_uid + 1):
                        with self.assertRaisesRegex(ProviderContextError, error):
                            capture()
                    settings.unlink()

            for project in (str(self.repo), 'unresolved-project'):
                with self.subTest(project=project):
                    entry = {'statusLine': statusline}
                    account_file.write_text(json.dumps({'projects': {project: entry}}))
                    capture()
                    entry['statusLine'] = None
                    account_file.write_text(json.dumps({'projects': {project: entry}}))
                    with self.assertRaisesRegex(ProviderContextError, 'Claude account settings activate project commands'):
                        capture()

    def test_mcp_back_to_back_requests_are_not_visible_to_probe(self):
        self.setup_provider()
        (self.home / 'read-stdin').touch()
        engine = self.engine(ClaudeAdapter())
        source = Path(__file__).resolve().parents[1] / 'src'
        requests = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'oksoko_quota', 'arguments': {}}},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'ping'},
        ]
        args = [sys.executable, '-B', '-m', 'oksoko', '--project', str(self.repo), 'mcp-serve']
        env = dict(os.environ, PYTHONPATH=str(source), OKSOKO_HOME=str(self.root / 'state'))
        for length_framed in (False, True):
            with self.subTest(length_framed=length_framed):
                encoded = [json.dumps(request).encode() for request in requests]
                wire = (b''.join(f'Content-Length: {len(body)}\r\n\r\n'.encode() + body for body in encoded)
                        if length_framed else b'\n'.join(encoded) + b'\n')
                result = subprocess.run(args, input=wire, cwd=self.home, env=env, capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr.decode())
                responses = []
                output = result.stdout
                if length_framed:
                    while output:
                        header, output = output.split(b'\r\n\r\n', 1)
                        size = int(header.split(b':', 1)[1])
                        responses.append(json.loads(output[:size]))
                        output = output[size:]
                else:
                    responses = [json.loads(line) for line in output.splitlines()]
                self.assertEqual([r['id'] for r in responses], [1, 2, 3])
                self.assertTrue(all('result' in r for r in responses))
        probes = [row for row in self.calls() if row['event'] == 'auth']
        self.assertGreaterEqual(len(probes), 2)
        self.assertTrue(all(row['stdin'] == 0 for row in probes))
