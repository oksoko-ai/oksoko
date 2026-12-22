"""Offline acceptance of automatic provider routing and MCP admission scope."""

import json
import os
import sys
import unittest
from unittest.mock import patch

from oksoko.adapters.agy import AgyAdapter
from oksoko.adapters.base import RunRequest
from oksoko.adapters.claude import ClaudeAdapter
from oksoko.adapters.codex import CodexAdapter
from oksoko.adapters.fake import FakeAdapter
from oksoko.adapters.registry import AdapterRegistry
from oksoko.config import GlobalConfig, resolve_paths
from oksoko.core import OksokoEngine
from oksoko.mcp_server import OksokoMCPServer
from oksoko.models import TaskStatus
from oksoko.runner import ProcessRunner
import test_rc5_stabilization as fixtures


_CLI_FIXTURE = r"""
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
home = Path.home()
if args == ['--version']:
    print('fixture 1.0')
elif args == ['auth', 'status']:
    print(json.dumps({'loggedIn': True, 'authMethod': 'claude.ai'}))
elif args == ['login', 'status']:
    print('Logged in using ChatGPT')
elif args == ['-c', 'mcp_servers={}', 'app-server']:
    sys.exit(0)
else:
    with (home / 'fixture-launches').open('a') as log:
        log.write(name + '\n')
    deny = name == (home / 'exhausted-provider').read_text().strip()
    if name == 'claude':
        print(json.dumps({'type': 'result', 'subtype': 'success' if not deny else 'error_during_execution',
                          'is_error': deny, 'result': '429 rate limit exceeded' if deny else 'fixture ready'}))
    elif name == 'codex':
        if deny:
            print(json.dumps({'type':'turn.failed','error':{'message':'429 rate limit exceeded'}}))
        else:
            print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'fixture ready'}}))
            print(json.dumps({'type':'turn.completed','usage':{}}))
    sys.exit(1 if deny else 0)
"""


class ReleaseScopeTests(unittest.TestCase):
    setUp = fixtures.RC5StabilizationTests.setUp
    git = fixtures.RC5StabilizationTests.git
    engine = fixtures.RC5StabilizationTests.engine

    def test_admin_enable_does_not_opt_a_project_into_antigravity(self):
        self.assertEqual(GlobalConfig().allowed_providers, ['claude', 'codex'])
        self.assertEqual(GlobalConfig().provider_priority, ['claude', 'codex'])
        adapter = AgyAdapter()
        engine = self.engine(FakeAdapter('claude'), adapter)
        engine.update_project_config(self.repo, allowed_providers=['claude'])
        engine.enable_adapter('agy', persist=False)
        engine.set_quota_snapshot(fixtures.quota('agy', 100))
        with patch.object(engine.registry, 'safe_probe_quota', wraps=engine.registry.safe_probe_quota) as probe, \
                patch.object(adapter, '_find_binary', side_effect=AssertionError('must not discover agy')) as discover:
            result = engine.run_managed_task(project_path=self.repo, prompt='fixture')
            attempt = adapter.execute(RunRequest('fixture', self.repo, billing_check=lambda _: None),
                                      ProcessRunner(self.root / 'logs'))
        self.assertGreaterEqual(probe.call_count, 1)
        self.assertTrue(all(c.args == ('claude',) and not c.kwargs for c in probe.call_args_list))
        discover.assert_not_called()
        self.assertTrue(attempt.raw_metadata['admission_denied'])
        self.assertIn('isolated worktree', attempt.error_message)
        self.assertEqual(result.director_provider, 'claude')
        self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual([row['provider'] for row in result.routing_decision.candidates], ['claude'])

    def test_native_fixture_failover_is_bidirectional_without_agy_allowlist(self):
        home = self.root / 'home'
        home.mkdir()
        for name in ('claude', 'codex', 'agy'):
            script = home / name
            script.write_text(f'#!{sys.executable} -IB\n' + _CLI_FIXTURE)
            script.chmod(0o755)
        environment = {'HOME': str(home), 'PATH': f'{home}:/usr/bin:/bin'}
        with patch.dict(os.environ, environment, clear=True):
            for start, target in (('claude', 'codex'), ('codex', 'claude')):
                with self.subTest(start=start, target=target):
                    (home / 'exhausted-provider').write_text(start)
                    ledger = home / 'fixture-launches'
                    ledger.unlink(missing_ok=True)
                    registry = AdapterRegistry([ClaudeAdapter(), CodexAdapter(), AgyAdapter()])
                    engine = OksokoEngine(paths=resolve_paths(self.root / f'state-{start}'), registry=registry)
                    engine.init_project(self.repo, allowed_providers=['claude', 'codex'], auto_failover=True)
                    engine.set_quota_snapshot(fixtures.quota('agy', 100))
                    with patch.object(registry.get('agy'), '_find_binary', return_value=str(home / 'agy')) as probe:
                        result = engine.run_managed_task(project_path=self.repo, prompt='offline fixture',
                                                         director_provider=start)
                    probe.assert_not_called()
                    self.assertEqual(result.task.status, TaskStatus.SUCCEEDED)
                    self.assertEqual(result.director_provider, target)
                    self.assertEqual([(row['from'], row['to']) for row in result.failovers], [(start, target)])
                    self.assertEqual(ledger.read_text().splitlines(), [start, target])

    def test_mcp_discovery_stays_read_only_and_cannot_register_agy(self):
        engine = self.engine(AgyAdapter(), FakeAdapter('claude'))
        read_only = OksokoMCPServer(engine, bound_project_path=self.repo)
        writable = OksokoMCPServer(engine, bound_project_path=self.repo, read_only=False)

        def request(server, method, **params):
            return server.handle_message({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})

        for server in (read_only, writable):
            request(server, 'initialize')
        tools = request(read_only, 'tools/list')['result']['tools']
        self.assertEqual({item['name'] for item in tools},
                         {'oksoko_status', 'oksoko_quota', 'oksoko_read_memory', 'oksoko_trace', 'oksoko_route_explain'})
        status = request(read_only, 'tools/call', name='oksoko_status', arguments={'project_path': str(self.repo)})
        self.assertFalse(status['result']['isError'])
        other = request(read_only, 'tools/call', name='oksoko_status', arguments={'project_path': str(self.root)})
        self.assertIn('bound', json.dumps(other))
        with patch.object(engine.registry.get('agy'), 'discover', side_effect=AssertionError('registration must not probe')):
            denied = request(writable, 'tools/call', name='oksoko_register_session',
                             arguments={'project_path': str(self.repo), 'provider': 'agy'})
        self.assertIn('unavailable for MCP director registration', json.dumps(denied))
        self.assertIsNone(engine.store.get_lease(engine.require_project(self.repo).project_id))
