# Shared PowerShell entry point for the user-local Windows installer.

function Find-OksokoPython {
    $ErrorActionPreference = 'Continue'
    $PSNativeCommandUseErrorActionPreference = $false
    $candidates = @(
        foreach ($name in 'python.exe', 'python3.exe') {
            Get-Command $name -CommandType Application -All -ErrorAction SilentlyContinue |
                Where-Object { $_.Path -notlike '*\Microsoft\WindowsApps\*' } |
                ForEach-Object { $_.Path }
        }
        # List registered runtimes without asking the launcher to install one.
        foreach ($launcher in (Get-Command py.exe -CommandType Application -All -ErrorAction SilentlyContinue)) {
            foreach ($line in (& $launcher.Path -0p 2>$null)) {
                if ($line -match '(?i)((?:[a-z]:\\|\\\\).+\.exe)\s*$') {
                    $Matches[1]
                }
            }
        }
        if ($env:LOCALAPPDATA) {
            $pythonRoot = Join-Path $env:LOCALAPPDATA 'Programs\Python'
            foreach ($directory in (Get-ChildItem -LiteralPath $pythonRoot -Directory -ErrorAction SilentlyContinue)) {
                $binary = Join-Path $directory.FullName 'python.exe'
                if (Test-Path -LiteralPath $binary -PathType Leaf) {
                    $binary
                }
            }
        }
    )

    $outdated = $false
    foreach ($candidate in ($candidates | Select-Object -Unique)) {
        # The sentinel keeps stray launcher output from becoming a command path.
        $result = & $candidate -I -B -c "import base64, os, sys; sys.version_info >= (3, 11) or sys.exit(42); print('OKSOKO_PYTHON=' + base64.b64encode(os.path.realpath(sys.executable).encode('utf-8')).decode('ascii'))" 2>$null
        if ($LASTEXITCODE -eq 42) {
            $outdated = $true
        }
        $encoded = (@($result) -match '^OKSOKO_PYTHON=[A-Za-z0-9+/]+={0,2}$') | Select-Object -Last 1
        if ($LASTEXITCODE -eq 0 -and $encoded) {
            $resolved = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($encoded.Substring(14)))
            if ($resolved -and [IO.Path]::IsPathRooted($resolved) -and (Test-Path -LiteralPath $resolved -PathType Leaf)) {
                return $resolved
            }
        }
    }

    if ($outdated) {
        Write-Host 'A Python interpreter was found, but it is older than Python 3.11.'
    } else {
        Write-Host 'No usable Python 3.11 or newer interpreter was found.'
    }
    return $null
}

function Get-OksokoPython {
    param([switch]$InstallPython)

    $python = Find-OksokoPython
    if ($python) {
        return $python
    }
    $guidance = 'Install Python 3.11 or newer from https://www.python.org/downloads/windows/. Choose the current-user installation, leave any all-users launcher option unchecked, and enable the PATH option if offered. Keep your existing system Python and its settings in place. Open a new PowerShell window and run this script again.'
    $winget = Get-Command winget.exe -CommandType Application -ErrorAction SilentlyContinue
    if (-not $winget) {
        throw "WinGet is unavailable. $guidance"
    }
    if (-not $InstallPython) {
        throw "Run install.ps1 -InstallPython for a user-scoped WinGet installation. $guidance"
    }
    $PSNativeCommandUseErrorActionPreference = $false
    & $winget.Path install --id Python.Python.3.13 --exact --source winget --scope user --custom 'InstallLauncherAllUsers=0' | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "The user-scoped WinGet installation failed. $guidance"
    }
    $python = Find-OksokoPython
    if (-not $python) {
        throw 'WinGet finished, but Python 3.11 or newer is not visible in this PowerShell window. Open a new PowerShell window and run install.ps1 again.'
    }
    return $python
}

function Invoke-OksokoWindowsInstaller {
    param(
        [string]$Action,
        [string]$Source,
        [ValidateSet('none', 'install', 'panel', 'remove')][string]$Services = 'none',
        [switch]$InstallPython,
        [string]$InstallDir
    )

    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
        throw 'This installer requires native Windows.'
    }
    $python = Get-OksokoPython -InstallPython:$InstallPython
    $entry = @'
import sys
sys.path.insert(0, sys.argv[1])
from oksoko.windows_install import run
try:
    if sys.argv[3] == 'remove':
        from oksoko.windows_services import remove_source_services
        remove_source_services()
    if len(sys.argv) > 4:
        from pathlib import Path
        run(sys.argv[2], install_dir=Path(sys.argv[4]))
    else:
        run(sys.argv[2])
    if sys.argv[3] in ('install', 'panel'):
        from pathlib import Path
        from oksoko.windows_services import install_source_services
        install_source_services(Path(sys.argv[1]), ('panel',) if sys.argv[3] == 'panel' else ('panel', 'bot'))
except (OSError, ValueError, RuntimeError) as exc:
    raise SystemExit(f'Oksoko {sys.argv[2]} refused: {exc}')
'@
    $arguments = @($Source, $Action, $Services)
    if ($InstallDir) {
        $arguments += $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir)
    }
    & $python -I -B -c $entry @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Oksoko $Action failed (exit $LASTEXITCODE)."
    }
}
