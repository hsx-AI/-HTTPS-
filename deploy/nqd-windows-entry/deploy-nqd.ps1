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

$argsList = @('-ConfigPath', $ConfigPath)
if (-not [string]::IsNullOrWhiteSpace($Commit)) { $argsList += @('-Commit', $Commit) }
if ($PreflightOnly) { $argsList += '-PreflightOnly' }
if ($PackageOnly) { $argsList += '-PackageOnly' }
if ($SkipFetch) { $argsList += '-SkipFetch' }

& $orchestrator @argsList
exit $LASTEXITCODE
