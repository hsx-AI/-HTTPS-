#Requires -Version 5.1
<#
.SYNOPSIS
  Real PowerShell regression for V2 return-value purity and native exit codes.

.DESCRIPTION
  Dot-sources deploy/nqd-v2-ps-helpers.ps1 and exercises Ensure-NqdV2RemoteInboxConfig,
  Invoke-NqdNative exit-code handling, wheel/package result builders, and probe decisions.

  Always launches mock/real Python tools as:
    & <py|python|python3> <script.py> <args...>
  Never passes a .py path as -PythonExe / -FilePath.

  Run on Windows PowerShell 5.1 or pwsh:
    powershell -NoProfile -ExecutionPolicy Bypass -File tests\test_nqd_v2_powershell_returns.ps1

  Does not connect to servers and does not modify production trees.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$failed = 0
$passed = 0

function Assert-True([bool]$Condition, [string]$Name) {
  if ($Condition) {
    Write-Host "PASS: $Name" -ForegroundColor Green
    $script:passed++
  } else {
    Write-Host "FAIL: $Name" -ForegroundColor Red
    $script:failed++
  }
}

function Assert-Equal($Expected, $Actual, [string]$Name) {
  if ("$Expected" -ceq "$Actual") {
    Assert-True $true $Name
  } else {
    Write-Host "FAIL: $Name (expected='$Expected' actual='$Actual')" -ForegroundColor Red
    $script:failed++
  }
}

$repoRoot = Split-Path -Parent $PSScriptRoot
$helpers = Join-Path $repoRoot 'deploy\nqd-v2-ps-helpers.ps1'
if (-not (Test-Path -LiteralPath $helpers)) {
  throw "missing helpers: $helpers"
}
. $helpers

$py = $null
foreach ($c in @('py', 'python', 'python3')) {
  if (Get-Command $c -ErrorAction SilentlyContinue) { $py = $c; break }
}
if ($null -eq $py) {
  throw '需要本机 py/python/python3 运行 PowerShell 回归（不要把 .py 当作可执行程序）'
}

$tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("nqd-ps-return-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $tmp | Out-Null
try {
  $mockPy = Join-Path $tmp 'mock-nqd-tool.py'
  $realLib = Join-Path $repoRoot 'deploy\nqd_offline_v2_lib.py'
  $exitZeroPy = Join-Path $tmp 'exit0.py'
  $exitOnePy = Join-Path $tmp 'exit1.py'
  Set-Content -LiteralPath $exitZeroPy -Value 'import sys; print("ok-zero"); sys.exit(0)' -Encoding UTF8
  Set-Content -LiteralPath $exitOnePy -Value 'import sys; print("ok-one"); sys.exit(1)' -Encoding UTF8

  # Noisy helper: status/log lines + JSON. Invoked only as: python mock-nqd-tool.py <cmd> ...
  @'
import json, sys, subprocess
from pathlib import Path

args = sys.argv[1:]
print("status: mock helper starting", flush=True)
print("log: multi-line noise\nlog: still noise", flush=True)

KNOWN = {
    "resolve-remote-inbox",
    "migrate-remote-inbox-config",
    "validate-probe-result",
    "new-probe-id",
}
# Real V2 CLI is: python <lib.py> <cmd> ... — if a placeholder lib path is prepended, strip it.
if args and args[0] not in KNOWN:
    if len(args) >= 2 and args[1] in KNOWN:
        args = args[1:]
    elif args[0].endswith(".py") and len(args) >= 2:
        args = args[1:]

if not args:
    print(json.dumps({"ok": False, "error": "no args"}))
    sys.exit(2)

cmd = args[0]
rest = args[1:]

def emit(obj, code=0):
    print("status: about to emit json", flush=True)
    print(json.dumps(obj, ensure_ascii=True), flush=True)
    print("status: done", flush=True)
    sys.exit(code)

if cmd == "resolve-remote-inbox":
    current = ""
    user = "zns"
    i = 0
    while i < len(rest):
        if rest[i] == "--current" and i + 1 < len(rest):
            current = rest[i + 1]; i += 2; continue
        if rest[i] == "--ssh-user" and i + 1 < len(rest):
            user = rest[i + 1]; i += 2; continue
        i += 1
    root = f"/home/{user}/nqd-deploy"
    target = f"{root}/inbox"
    migrate = True
    if current.strip().rstrip("/") == target:
        migrate = False
    if current.strip() in ("", "/tmp", "/srv/nuclear-quality-dashboard/deploy-inbox"):
        migrate = True
    emit({
        "path": target,
        "migrate": migrate,
        "reason": "mock migrate" if migrate else "already ok",
        "deploy_root": root,
        "scripts": f"{root}/scripts",
        "probes": f"{root}/probes",
    })

if cmd == "migrate-remote-inbox-config":
    import re
    cfg = Path(rest[0])
    new_value = "/home/zns/nqd-deploy/inbox"
    backup = None
    write = False
    i = 1
    while i < len(rest):
        if rest[i] == "--new-value" and i + 1 < len(rest):
            new_value = rest[i + 1]; i += 2; continue
        if rest[i] == "--backup" and i + 1 < len(rest):
            backup = Path(rest[i + 1]); i += 2; continue
        if rest[i] == "--write":
            write = True; i += 1; continue
        if rest[i] == "--ssh-user":
            i += 2; continue
        i += 1
    original = cfg.read_text(encoding="utf-8")
    if write:
        if backup:
            backup.write_text(original, encoding="utf-8")
        updated = original
        if "NqdRemotePackageDir" in updated:
            updated = re.sub(
                r"(?m)^(\s*\$NqdRemotePackageDir\s*=\s*)(['\"]).*?\2",
                r"\1'" + new_value + "'",
                updated,
                count=1,
            )
        else:
            updated += f"\n$NqdRemotePackageDir = '{new_value}'\n"
        if "NqdRemoteDeployRoot" not in updated:
            updated += "$NqdRemoteDeployRoot = '/home/zns/nqd-deploy'\n"
        else:
            updated = re.sub(
                r"(?m)^(\s*\$NqdRemoteDeployRoot\s*=\s*)(['\"]).*?\2",
                r"\1'/home/zns/nqd-deploy'",
                updated,
                count=1,
            )
        cfg.write_text(updated, encoding="utf-8")
    emit({"changed": True, "backup": str(backup) if backup else "", "path": new_value, "deploy_root": "/home/zns/nqd-deploy"})

if cmd == "validate-probe-result":
    real = Path(r"__REAL_LIB__")
    if real.is_file():
        print("status: delegating validate to real lib", flush=True)
        rc = subprocess.call([sys.executable, str(real)] + args)
        sys.exit(rc)
    emit({"ok": False, "error": "no real lib"}, 1)

print("status: unknown", flush=True)
sys.exit(2)
'@ -replace '__REAL_LIB__', ($realLib -replace '\\', '\\') | Set-Content -LiteralPath $mockPy -Encoding UTF8

  # --- Exit-code hardening (fresh / zero / nonzero / missing / no reuse / refuse .py FilePath) ---
  Clear-NqdLastExitCode
  $missingBefore = Get-NqdLastExitCodeOrMissing
  Assert-True ($null -eq $missingBefore) 'fresh session has no LASTEXITCODE before first native call'

  $outZero = ''
  $codeZero = -999
  $retZero = @(Invoke-NqdNative -FilePath $py -ArgumentList @($exitZeroPy) -FailMessage 'exit0 fail' -StdoutText ([ref]$outZero) -ExitCode ([ref]$codeZero))
  Assert-Equal 0 $retZero.Count 'exit0 emits no success-stream objects'
  Assert-Equal 0 $codeZero 'real Python exit 0 recorded'
  Assert-True ($outZero -match 'ok-zero') 'exit0 stdout captured'

  $nonzeroFailed = $false
  $outOne = ''
  $codeOne = -999
  try {
    Invoke-NqdNative -FilePath $py -ArgumentList @($exitOnePy) -FailMessage 'exit1 expected' -StdoutText ([ref]$outOne) -ExitCode ([ref]$codeOne)
  } catch {
    $nonzeroFailed = $true
  }
  Assert-True $nonzeroFailed 'real Python exit nonzero fails'
  Assert-Equal 1 $codeOne 'real Python exit 1 recorded before fail'
  Assert-True ($outOne -match 'ok-one') 'exit1 stdout still captured on failure'

  $missingCmdFailed = $false
  try {
    Invoke-NqdNative -FilePath 'nqd-definitely-missing-cmd-9f3a2c' -ArgumentList @() -FailMessage 'missing cmd'
  } catch {
    $missingCmdFailed = $true
  }
  Assert-True $missingCmdFailed 'missing command fails'

  $pyAsExeFailed = $false
  try {
    Invoke-NqdNative -FilePath $mockPy -ArgumentList @('resolve-remote-inbox', '--current', '/tmp', '--ssh-user', 'zns') -FailMessage 'py-as-exe'
  } catch {
    $pyAsExeFailed = $true
  }
  Assert-True $pyAsExeFailed 'refuses launching .py as FilePath'

  # Success then failure then success: exit codes must not bleed across calls.
  $cA = -999; $tA = ''
  Invoke-NqdNative -FilePath $py -ArgumentList @($exitZeroPy) -FailMessage 'seq A' -StdoutText ([ref]$tA) -ExitCode ([ref]$cA)
  Assert-Equal 0 $cA 'sequence A exit 0'
  $seqBFailed = $false
  $cB = -999; $tB = ''
  try {
    Invoke-NqdNative -FilePath $py -ArgumentList @($exitOnePy) -FailMessage 'seq B' -StdoutText ([ref]$tB) -ExitCode ([ref]$cB)
  } catch {
    $seqBFailed = $true
  }
  Assert-True $seqBFailed 'sequence B nonzero fails'
  Assert-Equal 1 $cB 'sequence B exit 1 (not reused 0)'
  $cC = -999; $tC = ''
  Invoke-NqdNative -FilePath $py -ArgumentList @($exitZeroPy) -FailMessage 'seq C' -StdoutText ([ref]$tC) -ExitCode ([ref]$cC)
  Assert-Equal 0 $cC 'sequence C exit 0 (not reused 1)'

  # --- Ensure: legacy migrate path (real interpreter + mock as LibPath) ---
  $cfgLegacy = Join-Path $tmp 'legacy.conf.ps1'
  @(
    "`$NqdWorkRoot = 'D:\NQD-Deploy'"
    "`$NqdSshHost = '10.32.116.87'"
    "`$NqdSshUser = 'zns'"
    "`$NqdRemotePackageDir = '/tmp'"
  ) | Set-Content -LiteralPath $cfgLegacy -Encoding UTF8

  $paths1 = Ensure-NqdV2RemoteInboxConfig `
    -ConfigPath $cfgLegacy `
    -LibPath $mockPy `
    -SshUser 'zns' `
    -CurrentValue '/tmp' `
    -PythonExe $py

  Assert-True ($paths1 -is [pscustomobject]) 'migrate path returns single PSCustomObject'
  Assert-Equal '/home/zns/nqd-deploy/inbox' $paths1.Inbox 'migrate Inbox'
  Assert-equal '/home/zns/nqd-deploy' $paths1.DeployRoot 'migrate DeployRoot'
  Assert-Equal '/home/zns/nqd-deploy/scripts' $paths1.Scripts 'migrate Scripts'
  Assert-Equal '/home/zns/nqd-deploy/probes' $paths1.Probes 'migrate Probes'
  Assert-True ((Get-Content -LiteralPath $cfgLegacy -Raw) -match "/home/zns/nqd-deploy/inbox") 'legacy config file migrated'
  $bak = @(Get-ChildItem -LiteralPath $tmp -Filter 'legacy.conf.ps1.v2-compat-bak-*' -ErrorAction SilentlyContinue)
  Assert-True ($bak.Count -ge 1) 'legacy config backup created'
  Assert-True (-not ($paths1 -is [System.Array])) 'migrate result is not an Array'

  # --- Ensure: already migrated ---
  $cfgOk = Join-Path $tmp 'ok.conf.ps1'
  @(
    "`$NqdWorkRoot = 'D:\NQD-Deploy'"
    "`$NqdRemotePackageDir = '/home/zns/nqd-deploy/inbox'"
    "`$NqdRemoteDeployRoot = '/home/zns/nqd-deploy'"
  ) | Set-Content -LiteralPath $cfgOk -Encoding UTF8
  $beforeOk = Get-Content -LiteralPath $cfgOk -Raw
  $paths2 = Ensure-NqdV2RemoteInboxConfig `
    -ConfigPath $cfgOk `
    -LibPath $mockPy `
    -SshUser 'zns' `
    -CurrentValue '/home/zns/nqd-deploy/inbox' `
    -PythonExe $py
  Assert-Equal '/home/zns/nqd-deploy/inbox' $paths2.Inbox 'already-migrated Inbox'
  Assert-Equal $beforeOk (Get-Content -LiteralPath $cfgOk -Raw) 'already-migrated config unchanged'
  Assert-True (-not ($paths2 -is [System.Array])) 'already-migrated result is not an Array'

  # --- Wheel / package result purity amid host logs ---
  Write-Host 'status text that must not become the wheel path'
  $wheel = Complete-NqdWheelPrepResult -WheelDir 'D:\NQD-Deploy\wheelhouse-linux-cp312' -WheelCount 3
  Assert-equal 'D:\NQD-Deploy\wheelhouse-linux-cp312' $wheel 'wheel path unique string'
  Assert-True ($wheel -is [string]) 'wheel path is string'

  # Prepare-WheelsInWsl call-boundary: multi-line WSL log must not mix into path Result.
  $expectedWheel = 'D:\NQD-Deploy\wheelhouse-linux-cp312'
  $noisyLog = @(
    'Creating nuclear WSL venv at /mnt/d/NQD-Deploy/wsl-python312/nqd-wheel-venv'
    'Bootstrapping pip/setuptools/wheel via existing uv'
    'WSL wheel prep OK: 3 wheels -> /mnt/d/NQD-Deploy/wheelhouse-linux-cp312'
  )
  $wheelFromWsl = $null
  $assignedWsl = @(Set-NqdWheelPrepResultFromWsl `
      -WslStdout $noisyLog `
      -WslExitCode 0 `
      -WheelDir $expectedWheel `
      -WheelCount 3 `
      -Result ([ref]$wheelFromWsl))
  Assert-equal 0 $assignedWsl.Count 'Set-NqdWheelPrepResultFromWsl success stream empty'
  Assert-equal $expectedWheel $wheelFromWsl 'WSL Result is unique wheel path string'
  Assert-True ($wheelFromWsl -is [string]) 'WSL Result type string'

  $wslFail = $false
  $failHolder = 'should-not-keep'
  try {
    Set-NqdWheelPrepResultFromWsl -WslStdout @('pip download failed (rc=1)', 'No matching distribution') -WslExitCode 1 -WheelDir $expectedWheel -WheelCount 0 -Result ([ref]$failHolder)
  } catch {
    $wslFail = $true
    Assert-True ("$($_.Exception.Message)" -match 'pip download failed') 'WSL failure keeps original error text'
  }
  Assert-True $wslFail 'nonzero WSL exit stops'

  $pkg = New-NqdReleasePackageResult `
    -StageDir 'D:\NQD-Deploy\packages\nqd-v2-release-x' `
    -PackagePath 'D:\NQD-Deploy\packages\nqd-v2-release-x.tgz' `
    -PackageName 'nqd-v2-release-x.tgz' `
    -ReleaseName 'nqd-v2-release-x'
  Assert-True ($pkg -is [pscustomobject]) 'package result PSCustomObject'
  Assert-equal 'D:\NQD-Deploy\packages\nqd-v2-release-x.tgz' $pkg.PackagePath 'package PackagePath'
  Assert-True (-not ($pkg -is [System.Array])) 'package result is not an Array'

  $emptyFailed = $false
  try {
    [void](Complete-NqdWheelPrepResult -WheelDir 'D:\NQD-Deploy\wheelhouse-linux-cp312' -WheelCount 0)
  } catch {
    $emptyFailed = $true
  }
  Assert-True $emptyFailed 'empty wheelhouse stops'

  # Source contract: Prepare-WheelsInWsl must capture wsl stdout and use -Result (not assign).
  $orch = Join-Path $repoRoot 'deploy\deploy-nqd-v2.ps1'
  $orchText = Get-Content -LiteralPath $orch -Raw -Encoding UTF8
  Assert-True ($orchText -match '\$wslOut\s*=\s*&\s*wsl\.exe') 'Prepare-WheelsInWsl captures wsl stdout'
  Assert-True ($orchText -match 'Set-NqdWheelPrepResultFromWsl') 'Prepare-WheelsInWsl uses Set-NqdWheelPrepResultFromWsl'
  Assert-True ($orchText -match '-Result \(\[ref\]\$wheelDir\)') 'main calls Prepare-WheelsInWsl with -Result'
  Assert-True ($orchText -notmatch '\$wheelDir\s*=\s*Prepare-WheelsInWsl') 'main does not assign Prepare-WheelsInWsl'
  Assert-True ($orchText -match 'wheel-release') 'uses per-release wheel staging directory'
  Assert-True ($orchText -match '--wheel-cache') 'passes persistent wheel cache'
  Assert-True ($orchText -match '-WheelDir \$wheelStageWin') 'Result path is staging not full cache'

  # --- Probe decisions from file (no SSH capture) ---
  $probeId = 'nqd-probe-ps-test-001'
  $probeJson = Join-Path $tmp "$probeId.json"
  $probeObj = @{
    schema = 'nqd-env-probe-v2'
    probe_id = $probeId
    ok = $true
    error = $null
    created_at = '2026-03-08T15:00:00+08:00'
    service_user = 'nuclear-dashboard'
    deploy_root = '/srv/nuclear-quality-dashboard'
    system_python = @{ version = '3.12.3'; executable = '/usr/bin/python3'; machine = 'x86_64' }
    venv_python = @{ version = '3.12.3'; executable = '/srv/nuclear-quality-dashboard/venv/bin/python'; machine = 'x86_64' }
    packages = @(
      @{ name = 'fastapi'; version = '0.116.1' }
      @{ name = 'uvicorn'; version = '0.35.0' }
    )
  }
  $utf8NoBom = New-Object System.Text.UTF8Encoding $false
  [System.IO.File]::WriteAllText($probeJson, (($probeObj | ConvertTo-Json -Depth 6) -replace "`r`n", "`n"), $utf8NoBom)

  $req = Join-Path $tmp 'requirements.txt'
  Set-Content -LiteralPath $req -Value "fastapi==0.116.1`nuvicorn==0.35.0`n" -Encoding UTF8
  Write-Host 'fake-ssh: password prompt noise'
  Write-Host 'fake-ssh: more tty lines'
  $decisions = Read-NqdProbeDecisionsFromFile `
    -PythonExe $py `
    -LibPath $realLib `
    -LocalResultPath $probeJson `
    -ProbeId $probeId `
    -ExpectedPythonPrefix '3.12' `
    -ConfigPlatform 'manylinux2014_x86_64' `
    -RequirementsPath $req
  Assert-True ($decisions -is [pscustomobject] -or $decisions.GetType().Name -match 'PSCustomObject|Hashtable|Dictionary') 'probe decisions object'
  Assert-Equal $probeId $decisions.probe_id 'probe decisions probe_id'
  Assert-Equal 'manylinux2014_x86_64' $decisions.pip_platform 'probe decisions pip_platform'
  Assert-True (-not ($decisions -is [System.Array])) 'probe decisions not Array'

  $refHolder = $null
  function Invoke-FakeInteractiveProbe {
    param([Parameter(Mandatory = $true)][ref]$Result)
    Write-Host 'interactive ssh noise must not be assigned'
    $Result.Value = $decisions
  }
  $assigned = @(Invoke-FakeInteractiveProbe -Result ([ref]$refHolder))
  Assert-Equal 0 $assigned.Count 'interactive probe function success stream empty when using -Result'
  Assert-equal $probeId $refHolder.probe_id 'ref Result carries probe decisions'

  $staleFailed = $false
  try {
    [void](Read-NqdProbeDecisionsFromFile -PythonExe $py -LibPath $realLib -LocalResultPath $probeJson -ProbeId 'other-id' -ExpectedPythonPrefix '3.12' -ConfigPlatform 'manylinux2014_x86_64')
  } catch {
    $staleFailed = $true
  }
  Assert-True $staleFailed 'stale probe_id stops'

  # Native capture: mock script is ArgumentList[0], interpreter is FilePath
  $outText = ''
  $exitCode = -1
  $nativeRet = @(Invoke-NqdNative `
      -FilePath $py `
      -ArgumentList @($mockPy, 'resolve-remote-inbox', '--current', '/tmp', '--ssh-user', 'zns') `
      -FailMessage 'native fail' `
      -StdoutText ([ref]$outText) `
      -ExitCode ([ref]$exitCode))
  Assert-Equal 0 $nativeRet.Count 'Invoke-NqdNative emits no success-stream objects'
  Assert-equal 0 $exitCode 'Invoke-NqdNative exit code saved'
  Assert-True ($outText -match 'status: mock helper starting') 'Invoke-NqdNative captured noisy stdout in ref'
  Assert-True ($outText -match '"path"') 'Invoke-NqdNative captured JSON in stdout text'
  $parsed = Convert-NqdToolOutputToJsonObject -Text $outText -FailMessage 'noisy json'
  Assert-equal '/home/zns/nqd-deploy/inbox' $parsed.path 'noisy stdout still yields unique JSON path'

} finally {
  Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host ""
Write-Host "PowerShell return purity: passed=$passed failed=$failed"
if ($failed -gt 0) { exit 1 }
exit 0
