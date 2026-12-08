#Requires -Version 5.1
<#
.SYNOPSIS
  Fixed Windows entry for Nuclear Quality Dashboard offline deploy V2.

.DESCRIPTION
  Installed to D:\NQD-Deploy\scripts\deploy-nqd.ps1 by install-nqd-windows-v2.ps1.
  Daily use:
    & "D:\NQD-Deploy\scripts\deploy-nqd.ps1"
  Optional:
    & "D:\NQD-Deploy\scripts\deploy-nqd.ps1" -PreflightOnly
#>
[CmdletBinding()]
param(
  [string]$ConfigPath = 'D:\NQD-Deploy\offline-windows.conf.ps1',
  [string]$Commit = '',
  [switch]$PreflightOnly,
  [switch]$PackageOnly,
  [switch]$SkipFetch
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$workRoot = 'D:\NQD-Deploy'
$repo = Join-Path $workRoot 'nuclear-quality-dashboard-src'
$orchestrator = Join-Path $repo 'deploy\deploy-nqd-v2.ps1'

if (-not (Test-Path -LiteralPath $orchestrator)) {
  throw "Missing $orchestrator. Run deploy\install-nqd-windows-v2.ps1 once first."
}

# Named-parameter splat for PowerShell scripts (not a string argv of '-ConfigPath', value).
$forward = @{
  ConfigPath = $ConfigPath
}
if (-not [string]::IsNullOrWhiteSpace($Commit)) {
  $forward['Commit'] = $Commit
}
if ($PreflightOnly) {
  $forward['PreflightOnly'] = $true
}
if ($PackageOnly) {
  $forward['PackageOnly'] = $true
}
if ($SkipFetch) {
  $forward['SkipFetch'] = $true
}

& $orchestrator @forward
exit $LASTEXITCODE
