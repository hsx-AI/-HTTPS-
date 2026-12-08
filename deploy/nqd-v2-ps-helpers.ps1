#Requires -Version 5.1
<#
.SYNOPSIS
  Nuclear Quality Dashboard offline V2 PowerShell helpers (dot-source only).

.DESCRIPTION
  Shared by deploy/deploy-nqd-v2.ps1 and tests/test_nqd_v2_powershell_returns.ps1.
  Conventions:
  - Write-Host / Write-Warning for operator logs (do not use the success stream for logs).
  - Capture native/tool stdout into variables; save $LASTEXITCODE immediately.
  - Functions that callers assign must emit exactly one intended object (or use -Result [ref]).
  - Interactive SSH/SCP must not be assigned; pass structured results via -Result [ref].
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-NqdStep([string]$Message) {
  Write-Host ""
  Write-Host "==> $Message" -ForegroundColor Cyan
}

function Fail-Nqd([string]$Message) {
  throw "Windows 离线发布 V2 失败：$Message"
}

function Get-NqdFullPath([string]$PathValue) {
  return [System.IO.Path]::GetFullPath($PathValue).TrimEnd('\', '/')
}

function Assert-NqdManagedPath {
  param(
    [Parameter(Mandatory = $true)][string]$PathValue,
    [Parameter(Mandatory = $true)][string]$ManagedRoot,
    [Parameter(Mandatory = $true)][string]$Action
  )
  $root = Get-NqdFullPath $ManagedRoot
  $full = Get-NqdFullPath $PathValue
  if ($full -ne $root -and -not $full.StartsWith($root + [System.IO.Path]::DirectorySeparatorChar, [System.StringComparison]::OrdinalIgnoreCase) `
      -and -not $full.StartsWith($root + '/', [System.StringComparison]::OrdinalIgnoreCase)) {
    Fail-Nqd "拒绝${Action}：路径不在核电工作区 $root 内：$full"
  }
  # Single success-stream object only.
  return $full
}

function Get-NqdPythonTool {
  foreach ($candidate in @('py', 'python', 'python3')) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
      return $candidate
    }
  }
  Fail-Nqd '需要本机 Python 以构造配置兼容 / 探测校验（不用于服务器运行）'
}

function Convert-NqdNativeOutputToText {
  param($Output)
  if ($null -eq $Output) { return '' }
  return (($Output | Out-String) -replace '\r\n', "`n").Trim()
}

function Convert-NqdToolOutputToJsonObject {
  <#
  .SYNOPSIS
    Parse a JSON object/array from tool stdout that may include leading/trailing status lines.
  #>
  param(
    [Parameter(Mandatory = $true)][AllowEmptyString()][string]$Text,
    [Parameter(Mandatory = $true)][string]$FailMessage
  )
  $trimmed = if ($null -eq $Text) { '' } else { $Text.Trim() }
  if ([string]::IsNullOrWhiteSpace($trimmed)) {
    Fail-Nqd "$FailMessage：工具未输出 JSON"
  }
  $startObj = $trimmed.IndexOf('{')
  $startArr = $trimmed.IndexOf('[')
  $start = -1
  if ($startObj -ge 0 -and ($startArr -lt 0 -or $startObj -lt $startArr)) {
    $start = $startObj
  } elseif ($startArr -ge 0) {
    $start = $startArr
  }
  if ($start -lt 0) {
    Fail-Nqd "$FailMessage：输出中未找到 JSON"
  }
  $candidate = $trimmed.Substring($start)
  $endObj = $candidate.LastIndexOf('}')
  $endArr = $candidate.LastIndexOf(']')
  $end = [Math]::Max($endObj, $endArr)
  if ($end -lt 0) {
    Fail-Nqd "$FailMessage：JSON 不完整"
  }
  $json = $candidate.Substring(0, $end + 1)
  try {
    return ($json | ConvertFrom-Json)
  } catch {
    Fail-Nqd "$FailMessage：JSON 解析失败"
  }
}

function Clear-NqdLastExitCode {
  # Drop any prior native exit code so the next & cannot inherit success/failure.
  # Under StrictMode, never read $LASTEXITCODE unless Get-Variable shows it exists.
  Remove-Variable -Name LASTEXITCODE -Scope Global -Force -ErrorAction SilentlyContinue
  Remove-Variable -Name LASTEXITCODE -Scope Script -Force -ErrorAction SilentlyContinue
  Remove-Variable -Name LASTEXITCODE -Scope Local -Force -ErrorAction SilentlyContinue
}

function Get-NqdLastExitCodeOrMissing {
  # StrictMode-safe: never dereference bare $LASTEXITCODE when unset.
  foreach ($scope in @('Global', 'Script', 'Local')) {
    $var = Get-Variable -Name LASTEXITCODE -Scope $scope -ErrorAction SilentlyContinue
    if ($null -ne $var) {
      return $var.Value
    }
  }
  if (Test-Path -Path 'Variable:LASTEXITCODE') {
    return (Get-Item -LiteralPath 'Variable:LASTEXITCODE').Value
  }
  return $null
}

function Invoke-NqdNative {
  <#
  .SYNOPSIS
    Run an external program, capture stdout, save exit code, optionally echo logs to host.
  .OUTPUTS
    Does not write to the success stream. Use -StdoutText / -ExitCode refs for data.
  #>
  param(
    [Parameter(Mandatory = $true)][string]$FilePath,
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][string[]]$ArgumentList,
    [Parameter(Mandatory = $true)][string]$FailMessage,
    [switch]$EchoStdoutToHost,
    [ref]$StdoutText,
    [ref]$ExitCode
  )

  if ([string]::IsNullOrWhiteSpace($FilePath)) {
    Fail-Nqd "$FailMessage：可执行程序路径为空"
  }
  # Never treat a .py script as the native executable (Windows file association does not
  # reliably set LASTEXITCODE; callers must pass py/python/python3 as FilePath).
  if ($FilePath -match '(?i)\.py$') {
    Fail-Nqd "$FailMessage：拒绝将 .py 文件直接作为可执行程序启动；请使用 py/python/python3，并把脚本放在 ArgumentList 首项"
  }

  $cmdInfo = Get-Command -Name $FilePath -ErrorAction SilentlyContinue
  $pathExists = $false
  if (Test-Path -LiteralPath $FilePath) {
    $pathExists = $true
  }
  if ($null -eq $cmdInfo -and -not $pathExists) {
    Fail-Nqd "$FailMessage：命令不存在或无法启动：$FilePath"
  }

  Clear-NqdLastExitCode
  $captured = $null
  try {
    $captured = & $FilePath @ArgumentList
  } catch {
    Fail-Nqd "$FailMessage：命令无法启动（$FilePath）：$($_.Exception.Message)"
  }

  $rawCode = Get-NqdLastExitCodeOrMissing
  if ($null -eq $rawCode) {
    Fail-Nqd "$FailMessage：本次调用未产生退出码（拒绝沿用旧值或默认按 0 成功）；请确认 FilePath 为真实本地可执行程序而非脚本文件关联"
  }
  try {
    $code = [int]$rawCode
  } catch {
    Fail-Nqd "$FailMessage：退出码无法解析为整数：$rawCode"
  }

  $text = Convert-NqdNativeOutputToText $captured
  if ($StdoutText) { $StdoutText.Value = $text }
  if ($ExitCode) { $ExitCode.Value = $code }
  if ($EchoStdoutToHost -and -not [string]::IsNullOrWhiteSpace($text)) {
    Write-Host $text
  }
  if ($code -ne 0) {
    Fail-Nqd "$FailMessage（exit=$code）"
  }
}

function Invoke-NqdNativeJson {
  <#
  .SYNOPSIS
    Run external program whose stdout is JSON data (not mixed into caller return).
  .OUTPUTS
    Parsed object only (single success-stream value).
  #>
  param(
    [Parameter(Mandatory = $true)][string]$FilePath,
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][string[]]$ArgumentList,
    [Parameter(Mandatory = $true)][string]$FailMessage
  )

  $text = ''
  $code = 0
  Invoke-NqdNative -FilePath $FilePath -ArgumentList $ArgumentList -FailMessage $FailMessage `
    -StdoutText ([ref]$text) -ExitCode ([ref]$code)
  return (Convert-NqdToolOutputToJsonObject -Text $text -FailMessage $FailMessage)
}

function New-NqdV2RemotePathObject {
  param(
    [Parameter(Mandatory = $true)][string]$Inbox,
    [Parameter(Mandatory = $true)][string]$DeployRoot,
    [Parameter(Mandatory = $true)][string]$Scripts,
    [Parameter(Mandatory = $true)][string]$Probes
  )
  return [pscustomobject]@{
    Inbox      = $Inbox
    DeployRoot = $DeployRoot
    Scripts    = $Scripts
    Probes     = $Probes
  }
}

function Ensure-NqdV2RemoteInboxConfig {
  param(
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [Parameter(Mandatory = $true)][string]$LibPath,
    [Parameter(Mandatory = $true)][string]$SshUser,
    [AllowNull()][string]$CurrentValue,
    [string]$PythonExe = ''
  )

  if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    $PythonExe = Get-NqdPythonTool
  }

  $resolveText = ''
  $resolveExit = 0
  Invoke-NqdNative `
    -FilePath $PythonExe `
    -ArgumentList @($LibPath, 'resolve-remote-inbox', '--current', "$CurrentValue", '--ssh-user', $SshUser) `
    -FailMessage "NqdRemotePackageDir 不被 V2 接受：$CurrentValue（仅允许 /home/$SshUser/nqd-deploy/inbox）" `
    -StdoutText ([ref]$resolveText) `
    -ExitCode ([ref]$resolveExit)

  $resolved = Convert-NqdToolOutputToJsonObject -Text $resolveText -FailMessage 'resolve-remote-inbox 返回了无法解析的 JSON'

  $inbox = [string]$resolved.path
  $deployRoot = [string]$resolved.deploy_root
  $scripts = [string]$resolved.scripts
  $probes = [string]$resolved.probes

  if ([bool]$resolved.migrate) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $backup = "$ConfigPath.v2-compat-bak-$stamp"
    Write-Host "兼容旧配置：NqdRemotePackageDir 从 '$CurrentValue' 迁移为 '$inbox'（$($resolved.reason)）" -ForegroundColor Yellow
    Write-Host "将备份原配置到：$backup（不删除远端旧上传目录）" -ForegroundColor Yellow

    $migrateText = ''
    $migrateExit = 0
    Invoke-NqdNative `
      -FilePath $PythonExe `
      -ArgumentList @(
        $LibPath, 'migrate-remote-inbox-config', $ConfigPath,
        '--new-value', $inbox, '--ssh-user', $SshUser, '--write', '--backup', $backup
      ) `
      -FailMessage '写入 V2 兼容的远端工作区配置失败' `
      -StdoutText ([ref]$migrateText) `
      -ExitCode ([ref]$migrateExit)
    # Tool JSON is operational detail; keep it on the host log stream only.
    if (-not [string]::IsNullOrWhiteSpace($migrateText)) {
      Write-Host "迁移工具输出：$migrateText"
    }
    Write-Host '已更新 NqdRemotePackageDir / NqdRemoteDeployRoot；主机/用户等其余项保留。' -ForegroundColor Green
  }

  if ($inbox -ne "/home/$SshUser/nqd-deploy/inbox") {
    Fail-Nqd "内部错误：V2 inbox 解析结果异常：$inbox"
  }

  # Unique success-stream object — never mix tool stdout into this return.
  return (New-NqdV2RemotePathObject -Inbox $inbox -DeployRoot $deployRoot -Scripts $scripts -Probes $probes)
}

function Read-NqdProbeDecisionsFromFile {
  param(
    [Parameter(Mandatory = $true)][string]$PythonExe,
    [Parameter(Mandatory = $true)][string]$LibPath,
    [Parameter(Mandatory = $true)][string]$LocalResultPath,
    [Parameter(Mandatory = $true)][string]$ProbeId,
    [Parameter(Mandatory = $true)][string]$ExpectedPythonPrefix,
    [Parameter(Mandatory = $true)][string]$ConfigPlatform,
    [string]$RequirementsPath = ''
  )

  $args = @(
    $LibPath, 'validate-probe-result', $LocalResultPath,
    '--probe-id', $ProbeId,
    '--python-prefix', $ExpectedPythonPrefix,
    '--config-platform', $ConfigPlatform
  )
  if (-not [string]::IsNullOrWhiteSpace($RequirementsPath)) {
    $args += @('--requirements', $RequirementsPath)
  }

  $text = ''
  $code = 0
  Invoke-NqdNative `
    -FilePath $PythonExe `
    -ArgumentList $args `
    -FailMessage '探测 JSON 校验失败。可能是旧文件、损坏 JSON、架构冲突或非本次 probe_id' `
    -StdoutText ([ref]$text) `
    -ExitCode ([ref]$code)

  $decisions = Convert-NqdToolOutputToJsonObject -Text $text -FailMessage '探测决策 JSON 解析失败（拒绝损坏输出）'
  if ([string]$decisions.probe_id -cne $ProbeId) {
    Fail-Nqd "探测决策 probe_id 不属于本次调用（期望 $ProbeId，得到 $($decisions.probe_id)）"
  }
  return $decisions
}

function Complete-NqdWheelPrepResult {
  <#
  .SYNOPSIS
    Build the single string path result for Prepare-WheelsInWsl after noisy helpers run.
  #>
  param(
    [Parameter(Mandatory = $true)][string]$WheelDir,
    [Parameter(Mandatory = $true)][int]$WheelCount
  )
  if ($WheelCount -lt 1) { Fail-Nqd 'wheelhouse 为空' }
  Write-Host "已准备 $WheelCount 个 Linux wheel"
  return $WheelDir
}

function Write-NqdCapturedLog {
  <#
  .SYNOPSIS
    Echo captured native/WSL stdout to the host without placing it on the success stream.
  #>
  param([AllowNull()]$Output)
  $text = Convert-NqdNativeOutputToText $Output
  if (-not [string]::IsNullOrWhiteSpace($text)) {
    Write-Host $text
  }
}

function Set-NqdWheelPrepResultFromWsl {
  <#
  .SYNOPSIS
    Apply WSL wheel-prep exit/log/wheel-count into -Result without polluting caller assignment.
  .DESCRIPTION
    Callers must capture WSL stdout into a variable (never leave & wsl.exe unassigned inside an
    assigned function). This helper Write-Hosts the log, fails with the original log on nonzero
    exit, and stores the unique wheel directory on -Result.
  #>
  param(
    [Parameter(Mandatory = $true)][AllowNull()]$WslStdout,
    [Parameter(Mandatory = $true)][int]$WslExitCode,
    [Parameter(Mandatory = $true)][string]$WheelDir,
    [Parameter(Mandatory = $true)][int]$WheelCount,
    [Parameter(Mandatory = $true)][ref]$Result
  )

  Write-NqdCapturedLog $WslStdout
  if ($WslExitCode -ne 0) {
    $detail = Convert-NqdNativeOutputToText $WslStdout
    if ([string]::IsNullOrWhiteSpace($detail)) {
      Fail-Nqd "WSL 轮子准备失败（exit=$WslExitCode）。无捕获到 stdout；请查看上方 stderr/控制台原始错误。已停止。"
    }
    Fail-Nqd "WSL 轮子准备失败（exit=$WslExitCode）。原始输出：`n$detail"
  }
  if ($WheelCount -lt 1) {
    Fail-Nqd 'wheelhouse 为空'
  }
  Write-Host "已准备 $WheelCount 个 Linux wheel"
  $Result.Value = $WheelDir
  # No success-stream return — callers use -Result and must not assign this function.
}

function New-NqdReleasePackageResult {
  param(
    [Parameter(Mandatory = $true)][string]$StageDir,
    [Parameter(Mandatory = $true)][string]$PackagePath,
    [Parameter(Mandatory = $true)][string]$PackageName,
    [Parameter(Mandatory = $true)][string]$ReleaseName
  )
  return [pscustomobject]@{
    StageDir    = $StageDir
    PackagePath = $PackagePath
    PackageName = $PackageName
    ReleaseName = $ReleaseName
  }
}
