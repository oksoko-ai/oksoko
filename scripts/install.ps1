# Install an owned Oksoko command wrapper for the current Windows user.
[CmdletBinding()]
param(
    [switch]$InstallServices,
    [switch]$InstallPython,
    [switch]$OpenPanel,
    [ValidateNotNullOrEmpty()][string]$InstallDir
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'windows-python.ps1')
$source = Join-Path (Split-Path $PSScriptRoot -Parent) 'src'
$services = if ($InstallServices) { 'install' } elseif ($OpenPanel) { 'panel' } else { 'none' }
Invoke-OksokoWindowsInstaller -Action 'install' -Source $source -Services $services -InstallPython:$InstallPython -InstallDir $InstallDir
if ($InstallServices) {
    Write-Host 'Registered OksokoPanel and OksokoTelegramBot for your Windows logon. Use Task Scheduler to run either task now.'
    Write-Host 'The panel listens on http://127.0.0.1:8765. Find its access key in the newest oksoko-web-* directory under your user temp directory.'
    Write-Host 'Configure Telegram with oksoko bot setup before running OksokoTelegramBot.'
}
if ($OpenPanel) {
    # The panel starts at each logon; the Start menu shortcut reopens it already signed in.
    $root = if ($InstallDir) { $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($InstallDir) } else { Join-Path $env:LOCALAPPDATA 'oksoko' }
    $wrapper = Join-Path $root 'bin\oksoko.cmd'
    $shortcut = Join-Path ([Environment]::GetFolderPath('Programs')) 'Oksoko.lnk'
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
    $link.TargetPath = $wrapper
    $link.Arguments = 'web open'
    $link.WorkingDirectory = $root
    $link.WindowStyle = 7
    $link.Description = 'Open the Oksoko panel'
    $link.Save()
    Write-Host 'Registered OksokoPanel for your Windows logon and added Oksoko to the Start menu.'
    & $wrapper web open
    if ($LASTEXITCODE -ne 0) {
        throw "Oksoko installed, but the panel did not open (exit $LASTEXITCODE). Use the Oksoko Start menu shortcut."
    }
}
