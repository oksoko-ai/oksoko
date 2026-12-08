# Remove the current user's Oksoko wrapper, optionally purging verified unused state.
[CmdletBinding()]
param(
    [switch]$PurgeState,
    [switch]$DryRun,
    [switch]$RemoveServices,
    [ValidateNotNullOrEmpty()][string]$InstallDir
)

$ErrorActionPreference = 'Stop'
if ($DryRun -and -not $PurgeState) {
    throw '-DryRun requires -PurgeState.'
}
. (Join-Path $PSScriptRoot 'windows-python.ps1')
$source = Join-Path (Split-Path $PSScriptRoot -Parent) 'src'
$action = if ($DryRun) { 'dry-run' } elseif ($PurgeState) { 'purge' } else { 'uninstall' }
$services = if ($RemoveServices -and -not $DryRun) { 'remove' } else { 'none' }
Invoke-OksokoWindowsInstaller -Action $action -Source $source -Services $services -InstallDir $InstallDir
if ($RemoveServices -and $DryRun) {
    Write-Host 'Scheduled tasks were left unchanged during dry-run.'
}
$shortcut = Join-Path ([Environment]::GetFolderPath('Programs')) 'Oksoko.lnk'
if (-not $DryRun -and (Test-Path -LiteralPath $shortcut -PathType Leaf)) {
    # Remove only the shortcut that install.ps1 -OpenPanel created for this wrapper.
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
    if ($link.TargetPath -like '*\bin\oksoko.cmd' -and $link.Arguments -eq 'web open') {
        Remove-Item -LiteralPath $shortcut
    }
}
