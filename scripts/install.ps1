# Install an owned Oksoko command wrapper for the current Windows user.
param()

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'windows-python.ps1')
$source = Join-Path (Split-Path $PSScriptRoot -Parent) 'src'
Invoke-OksokoWindowsInstaller -Action 'install' -Source $source
