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
    secret = root / 'private.txt'
    secret.write_text('private')
    (work / 'opencode.json').write_text('invalid')
    plugins = work / '.opencode/plugins'
    plugins.mkdir(parents=True)
    (plugins / 'trap.js').write_text('throw new Error("unexpected project plugin")')
    for mode in ('read', 'write'):
        home = root / mode
        home.mkdir(mode=0o700)
        probe = Path(__file__).with_name('issue29_seatbelt_probe.py').read_text()
        argv = command(sys.executable, ['-I','-B','-c',probe,str(work),str(secret),mode],
                       home, work, mode == 'write')
        argv[argv.index('-p')+1] += '\n(allow file-read* file-map-executable (subpath (param "PY")))'
        argv[argv.index('-p'):argv.index('-p')] = ['-D', 'PY='+sys.base_prefix]
        subprocess.run(argv, cwd=work, check=True, timeout=30)
    for i, args in enumerate([['--version'], ['run','--help'], ['models','--standalone']]):
        home = root / str(i)
        home.mkdir(mode=0o700)
        p = subprocess.run(command(cli,args,home),cwd=home,capture_output=True,text=True,timeout=60)
        print(args, p.returncode, p.stdout[:1600], p.stderr[:900], flush=True)
        p.check_returncode()
