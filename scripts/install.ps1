# Install an owned Oksoko command wrapper for the current Windows user.
[CmdletBinding()]
param(
    [switch]$InstallServices,
    [switch]$InstallPython,
    [ValidateNotNullOrEmpty()][string]$InstallDir
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'windows-python.ps1')
$source = Join-Path (Split-Path $PSScriptRoot -Parent) 'src'
$services = if ($InstallServices) { 'install' } else { 'none' }
Invoke-OksokoWindowsInstaller -Action 'install' -Source $source -Services $services -InstallPython:$InstallPython -InstallDir $InstallDir
if ($InstallServices) {
    Write-Host 'Registered OksokoPanel and OksokoTelegramBot for your Windows logon. Use Task Scheduler to run either task now.'
    Write-Host 'The panel listens on http://127.0.0.1:8765. Find its access key in the newest oksoko-web-* directory under your user temp directory.'
    Write-Host 'Configure Telegram with oksoko bot setup before running OksokoTelegramBot.'
}
