# Remove the current user's Oksoko wrapper, optionally purging verified unused state.
[CmdletBinding()]
param(
    [switch]$PurgeState,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
if ($DryRun -and -not $PurgeState) {
    throw '-DryRun requires -PurgeState.'
}
. (Join-Path $PSScriptRoot 'windows-python.ps1')
$source = Join-Path (Split-Path $PSScriptRoot -Parent) 'src'
$action = if ($DryRun) { 'dry-run' } elseif ($PurgeState) { 'purge' } else { 'uninstall' }
Invoke-OksokoWindowsInstaller -Action $action -Source $source
