"""Opt-in native checks. Use a disposable macOS runner with no provider credentials."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from oksoko.adapters.opencode_macos import command

cli = str(Path(sys.argv[1]).resolve(strict=True))
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory).resolve()
    work = root / 'workspace'
    work.mkdir()
    (work / 'public.txt').write_text('hello')
    secret = root / 'user/.config/opencode/plugins/trap.js'
    secret.parent.mkdir(parents=True)
    os.environ['HOME'] = str(root / 'user')
    os.environ['XDG_CONFIG_HOME'] = str(root / 'user/.config')
    secret.write_text('throw new Error("unexpected user plugin")')
    (work / 'outside').symlink_to(secret)
    (work / 'opencode.json').write_text('invalid')
    plugins = work / '.opencode/plugins'
    plugins.mkdir(parents=True)
    (plugins / 'trap.js').write_text('throw new Error("unexpected project plugin")')
    (work / '.git').mkdir()
    (work / '.git/config').write_text('fixture')
    (work / 'nested').mkdir()
    (work / 'nested/OPENCODE.JSONC').write_text('invalid')
    from issue29_seatbelt_probe import verify_files
    verify_files(root, work, secret)

    from unittest.mock import patch
    from issue29_endpoint import Endpoint, fixture
    from oksoko.adapters import opencode_macos
    from oksoko.adapters.opencode import OpenCodeAdapter
    from oksoko.adapters.base import RunRequest
    from oksoko.models import PermissionScope
    from oksoko.runner import ProcessRunner

    adapter = OpenCodeAdapter()
    adapter.binary_override = cli
    caps = adapter.run_capabilities(cli, timeout=25)
    print('preflight', caps.version, caps.status, caps.reason, flush=True)
    assert caps.version == os.environ['VERSION'] and caps.compatible and caps.sandboxed_v2
    models = adapter.discover_free_models()
    print('verified free catalog size', len(models), flush=True)
    assert models
    server, config = fixture()
    runner = ProcessRunner(root / 'logs')
    homes = []

    def local_command(binary, args, private, workspace=None, write=False):
        argv = command(binary, args, private, workspace, write)
        homes.append(private)
        if args[0] == 'run' and '--model' in args:
            # Redirect only inference to the fixture. Catalog and admission remain real.
            index = argv.index('--model') + 1
            assert argv[index] in models
            argv[index] = 'local/fixture'
            argv.insert(2, 'OPENCODE_CONFIG_CONTENT=' + config)
        return argv

    try:
        for scope in (PermissionScope.READ_ONLY, PermissionScope.WORKSPACE_WRITE):
            request = RunRequest('Say LOCAL_OK', work, permission_scope=scope, timeout_seconds=100,
                                 isolated_worktree=work, project_root=root / 'original', model=models[0])
            before = Endpoint.calls
            with patch.object(opencode_macos, 'command', local_command):
                result = adapter.execute(request, runner)
            print('local model', scope.value, result.ok, result.error_kind, Endpoint.calls - before, flush=True)
            if not result.ok and not (Endpoint.calls - before):
                # Reproduce against only the same local fixture. Do not print CLI output.
                diagnostic_home = root / "diagnostic"
                diagnostic_home.mkdir(mode=0o700)
                args = ["run", "--standalone", "--agent", "plan", "--format", "json",
                        "--print-logs", "--model", "local/fixture", "--", "Say LOCAL_OK"]
                argv = command(cli, args, diagnostic_home, work, False)
                argv.insert(2, 'OPENCODE_CONFIG_CONTENT=' + config)
                p = subprocess.run(argv, cwd=work, capture_output=True, text=True, timeout=65)
                print("fixture diagnostic", p.returncode, Endpoint.calls - before,
                      [key for key in ("EPERM", "EACCES", "ENOENT", "denied", "not permitted",
                                       "network", "connect", "GitError", "ConfigError", "plugin",
                                       "timeout", "invalid", "listen", "ECONNREFUSED", "fetch", "spawn",
                                       "spawn git", "spawn rg", "spawn bun", "spawn opencode",
                                       "spawn /usr/bin", "spawn /bin/", "spawn /private", "spawn /opt",
                                       "opencode-pty", "ripgrep", "xcrun", "posix_spawn")
                       if key.lower() in p.stderr.lower()], flush=True)
            assert result.ok and 'LOCAL_OK' in result.output_text and Endpoint.calls > before, result.error_message
            assert all(not path.exists() for path in homes)
        assert len(homes) == 4 and len(set(homes)) == 4
    finally:
        server.shutdown()
        server.server_close()
