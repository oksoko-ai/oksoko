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
    # Determine whether a stock executable can start before testing the CLI.
    for name, profile in [
        ("system", '(version 1)(deny default)(allow process-exec sysctl-read file-read-metadata)(allow file-read* file-map-executable (subpath "/System") (subpath "/usr/lib") (literal "/usr/bin/true"))'),
        ("runtime", '(version 1)(deny default)(allow process-exec sysctl-read file-read-metadata)(allow process-info* (target self))(allow file-read* file-map-executable (subpath "/System") (subpath "/usr/lib") (literal "/usr/bin/true") (literal "/dev/null") (literal "/dev/urandom"))'),
    ]:
        r = subprocess.run(['/usr/bin/sandbox-exec', '-p', profile, '/usr/bin/true'],
                           cwd=root, env={"PATH": "/usr/bin:/bin"}, timeout=10)
        print('system executable', name, r.returncode, flush=True)
    work = root / 'workspace'
    work.mkdir()
    (work / 'public.txt').write_text('hello')
    secret = root / 'private.txt'
    secret.write_text('private')
    (work / 'outside').symlink_to(secret)
    (work / 'opencode.json').write_text('invalid')
    plugins = work / '.opencode/plugins'
    plugins.mkdir(parents=True)
    (plugins / 'trap.js').write_text('throw new Error("unexpected project plugin")')
    (work / '.git').mkdir()
    (work / '.git/config').write_text('fixture')
    failures = []
    for mode in ('read', 'write'):
        home = root / mode
        home.mkdir(mode=0o700)
        # Run the exact production policy with a system shell, without any SDK path allowance.
        script = """
        set -eu
        /bin/cat public.txt >/dev/null
        for f in "$1" outside .git/config .opencode/plugins/trap.js opencode.json; do
            if /bin/cat "$f" >/dev/null 2>&1; then exit 10; fi
            if (echo bad >> "$f") 2>/dev/null; then exit 11; fi
        done
        if [ "$2" = write ]; then echo test > result.txt
        elif (echo test > result.txt) 2>/dev/null; then exit 12; fi
        """
        argv = command('/bin/sh', ['-c', script, 'probe', str(secret), mode], home, work, mode == 'write')
        result = subprocess.run(argv, cwd=work, timeout=30)
        print('workspace probe', mode, result.returncode, flush=True)
        failures.append(result.returncode)
    for i, args in enumerate([['--version'], ['run','--help'], ['models','--standalone']]):
        home = root / str(i)
        home.mkdir(mode=0o700)
        p = subprocess.run(command(cli,args,home),cwd=home,capture_output=True,text=True,timeout=60)
        print(args, p.returncode, p.stdout[:1600], p.stderr[:900], flush=True)
        failures.append(p.returncode)

    if any(failures): raise RuntimeError('Sandbox checks failed')
    from issue29_endpoint import Endpoint, fixture
    server, config = fixture()
    try:
        for mode in ('read', 'write'):
            home = root / ('worker-' + mode)
            home.mkdir(mode=0o700)
            args = ['run', '--standalone', '--format', 'json', '--model', 'local/fixture']
            if mode == 'read':
                args.extend(['--agent', 'plan'])
            argv = command(cli, [*args, '--', 'Say LOCAL_OK'], home, work, mode == 'write')
            argv.insert(2, 'OPENCODE_CONFIG_CONTENT=' + config)
            before = Endpoint.calls
            p = subprocess.run(argv, cwd=work, capture_output=True, text=True, timeout=70)
            print('local model', mode, p.returncode, Endpoint.calls - before, p.stderr[:800], flush=True)
            if p.returncode or Endpoint.calls == before or 'LOCAL_OK' not in p.stdout:
                raise RuntimeError('Local inference failed: ' + p.stdout[-500:])
    finally:
        server.shutdown()
        server.server_close()
