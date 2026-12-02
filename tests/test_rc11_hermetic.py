"""Offline regression coverage for test isolation on a clean or warm checkout."""

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_rc9_store_contention as contention


class HermeticSuiteTests(unittest.TestCase):
    def test_installer_fixtures_ignore_cached_bytecode_on_warm_checkout(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = Path(__file__).resolve().parents[1]
            for name in ('src', 'tests', 'scripts'):
                shutil.copytree(source / name, root / name,
                                ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            cache = root / 'src/oksoko/__pycache__'
            cache.mkdir()
            (cache / 'fixture.pyc').touch()
            (root / 'src/oksoko/old.pyc').touch()
            environment = {**os.environ, 'PYTHONPATH': 'src:tests'}
            environment.pop('PYTHONDONTWRITEBYTECODE', None)
            selected = [
                'test_rc9_install_wrapper.WrapperTests.test_pinned_wrapper_survives_empty_and_misleading_path',
            ]
            result = subprocess.run([sys.executable, '-B', '-W', 'default', '-m', 'unittest', *selected],
                                    cwd=root, env=environment, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual({file.name for file in (root / 'src').rglob('*.pyc')}, {'fixture.pyc', 'old.pyc'})

    def test_sqlite_migration_fixture_closes_connections_even_on_schema_rejection(self):
        connect = sqlite3.connect
        connections = []

        def tracked(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connections.append(connection)
            return connection

        suite = unittest.TestSuite([contention.StoreBoundaries('test_rc8_database_migrates_without_data_loss')])
        with patch('sqlite3.connect', side_effect=tracked):
            result = suite.run(unittest.TestResult())
        try:
            self.assertTrue(result.wasSuccessful(), (result.errors, result.failures))
            self.assertGreaterEqual(len(connections), 3)
            for connection in connections:
                with self.assertRaisesRegex(sqlite3.ProgrammingError, 'closed database'):
                    connection.execute('SELECT 1')
        finally:
            for connection in connections:
                connection.close()
