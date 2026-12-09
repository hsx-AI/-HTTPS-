#Requires -Version 5.1
<#
.SYNOPSIS
  Nuclear Quality Dashboard offline deploy V2 orchestrator (Windows + WSL2 + Ubuntu).

.DESCRIPTION
  Prefer the fixed entry after first-time install:
    & "D:\NQD-Deploy\scripts\deploy-nqd.ps1"

  Flow: fetch GitHub main -> upload probe script to /home/zns/nqd-deploy -> sudo probe JSON ->
  WSL Python 3.12 wheels -> npm ci/build -> versioned package -> upload to
  /home/zns/nqd-deploy/inbox -> remote --check -> confirm YES -> remote --apply.
  Does not chmod production /srv/nuclear-quality-dashboard (keeps 750).

  Keeps colleague entry deploy/update-linux.sh and V1 offline scripts unchanged.
  Passwords are interactive only; never stored in config or logs.

.PARAMETER PreflightOnly
  Stop after remote --check; do not prompt for apply.
#>
[CmdletBinding()]
param(
  [string]$ConfigPath = '',
  [string]$Commit = '',
  [switch]$PreflightOnly,
  [switch]$PackageOnly,
  [switch]$SkipFetch
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$script:NqdV2HelperPath = Join-Path $PSScriptRoot 'nqd-v2-ps-helpers.ps1'
if (-not (Test-Path -LiteralPath $script:NqdV2HelperPath)) {
  throw "Windows 离线发布 V2 失败：缺少 $script:NqdV2HelperPath"
}
. $script:NqdV2HelperPath

function Write-Step([string]$Message) { Write-NqdStep $Message }
function Fail([string]$Message) { Fail-Nqd $Message }
function Require-Command([string]$Name) {
  if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) { Fail "缺少命令：$Name" }
}
function Assert-ConfigValue([string]$Name, $Value) {
  if ($null -eq $Value -or [string]::IsNullOrWhiteSpace([string]$Value)) { Fail "配置缺少 $Name" }
}

function Get-NqdSshExtraArgs {
  if (Get-Variable -Name NqdSshExtraArgs -ErrorAction SilentlyContinue) {
    if ($null -eq $NqdSshExtraArgs) { return @() }
    if ($NqdSshExtraArgs -is [string]) {
      if ([string]::IsNullOrWhiteSpace($NqdSshExtraArgs)) { return @() }
      return @($NqdSshExtraArgs)
    }
    return @($NqdSshExtraArgs)
  }
  return @()
}

function Invoke-Git {
  param([Parameter(Mandatory = $true)][string[]]$GitArgs, [string]$WorkDir)
  # Git console output stays on the host; do not assign this helper's output.
  & git -C $WorkDir @GitArgs
  $gitExit = $LASTEXITCODE
  if ($gitExit -ne 0) { Fail ("git " + ($GitArgs -join ' ') + " 失败，退出码 $gitExit") }
}

function Ensure-RepoV2 {
  param([string]$Root, [string]$Url, [string]$DirName, [string]$Branch, [string]$WantCommit, [switch]$NoFetch)

  $repo = Join-Path $Root $DirName
  if (-not (Test-Path -LiteralPath (Join-Path $repo '.git'))) {
    Write-Step "克隆公开仓库到 $repo"
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
    & git clone --branch $Branch $Url $repo
    $cloneExit = $LASTEXITCODE
    if ($cloneExit -ne 0) { Fail "git clone 失败（exit=$cloneExit）" }
  }

  if (-not $NoFetch) {
    Write-Step "Fetch origin/$Branch（失败必须停止，不用旧代码）"
    Invoke-Git -WorkDir $repo -GitArgs @('fetch', 'origin', $Branch)
  } else {
    Write-Warning '已跳过 fetch（-SkipFetch）；仅用于本地调试'
  }

  $porcelain = & git -C $repo status --porcelain --untracked-files=no
  $statusExit = $LASTEXITCODE
  if ($statusExit -ne 0) { Fail "git status 失败（exit=$statusExit）" }
  if (-not [string]::IsNullOrWhiteSpace((Convert-NqdNativeOutputToText $porcelain))) {
    Write-Host (Convert-NqdNativeOutputToText $porcelain)
    Fail '部署副本存在未提交的受跟踪修改。已停止，不会 force checkout/reset/clean。请先处理本地修改。'
  }

  $target = $WantCommit
  if ([string]::IsNullOrWhiteSpace($target)) { $target = "origin/$Branch" }

  Write-Step "检出 $target（无 force）"
  if ($target -match '^[0-9a-fA-F]{7,40}$') {
    Invoke-Git -WorkDir $repo -GitArgs @('checkout', '--detach', $target)
  } else {
    Invoke-Git -WorkDir $repo -GitArgs @('checkout', '--detach', $target)
  }

  $script:RepoPath = $repo
  $headOut = & git -C $repo rev-parse HEAD
  $headExit = $LASTEXITCODE
  if ($headExit -ne 0) { Fail "无法解析提交号（exit=$headExit）" }
  $script:FullSha = (Convert-NqdNativeOutputToText $headOut)
  $shortOut = & git -C $repo rev-parse --short HEAD
  $shortExit = $LASTEXITCODE
  if ($shortExit -ne 0) { Fail "无法解析短提交号（exit=$shortExit）" }
  $script:ShortSha = (Convert-NqdNativeOutputToText $shortOut)
  if (-not $script:FullSha) { Fail '无法解析提交号' }
  if (-not $NoFetch -and [string]::IsNullOrWhiteSpace($WantCommit)) {
    $remoteOut = & git -C $repo rev-parse "origin/$Branch"
    $remoteExit = $LASTEXITCODE
    if ($remoteExit -ne 0) { Fail "无法解析 origin/$Branch（exit=$remoteExit）" }
    $remoteSha = (Convert-NqdNativeOutputToText $remoteOut)
    if ($script:FullSha -ne $remoteSha) {
      Fail "本地 HEAD $script:FullSha 与 origin/$Branch $remoteSha 不一致"
    }
  }
  Write-Host "本次发布提交：$script:FullSha"
}

function Invoke-RemoteProbe {
  param(
    [string]$SshExe,
    [string]$ScpExe,
    [string]$SshHost,
    [string]$SshUser,
    [string[]]$ExtraArgs,
    [bool]$RequestTty,
    [string]$RemoteDeployRoot,
    [string]$Repo,
    [string]$WorkRoot,
    [string]$LibPath,
    [string]$LocalResultPath,
    [string]$ExpectedPythonPrefix,
    [string]$ConfigPlatform,
    [string]$RequirementsPath,
    [Parameter(Mandatory = $true)][ref]$Result
  )

  Write-Step '环境探测：上传脚本 → sudo -tt 交互执行 → 下载 JSON（不改生产权限/正式 venv）'
  Write-Host '请在控制台输入 SSH/sudo 密码；本步骤不捕获交互输出，不记录密码。' -ForegroundColor Yellow
  if (-not (Test-Path -LiteralPath $LibPath)) { Fail "缺少 $LibPath" }

  $pathsOk = $RemoteDeployRoot -match "^/home/$([regex]::Escape($SshUser))/nqd-deploy$"
  if (-not $pathsOk) {
    Fail "RemoteDeployRoot 必须是 /home/$SshUser/nqd-deploy，拒绝：$RemoteDeployRoot"
  }
  $remoteScripts = "$RemoteDeployRoot/scripts"
  $remoteProbes = "$RemoteDeployRoot/probes"
  $probeSrc = Join-Path $Repo 'deploy\nqd-env-probe-v2.sh'
  if (-not (Test-Path -LiteralPath $probeSrc)) { Fail "缺少 $probeSrc" }

  $py = Get-NqdPythonTool
  $probeIdText = ''
  $probeIdExit = 0
  Invoke-NqdNative `
    -FilePath $py `
    -ArgumentList @($LibPath, 'new-probe-id') `
    -FailMessage '生成 probe_id 失败' `
    -StdoutText ([ref]$probeIdText) `
    -ExitCode ([ref]$probeIdExit)
  $probeId = $probeIdText.Trim()
  if ([string]::IsNullOrWhiteSpace($probeId)) { Fail '生成 probe_id 失败' }

  $runDir = Assert-NqdManagedPath -PathValue (Join-Path $WorkRoot 'wsl-run') -ManagedRoot $WorkRoot -Action '准备探测脚本副本'
  New-Item -ItemType Directory -Force -Path $runDir | Out-Null
  $localProbe = Join-Path $runDir 'nqd-env-probe-v2.sh'
  $lfOut = ''
  $lfExit = 0
  Invoke-NqdNative `
    -FilePath $py `
    -ArgumentList @($LibPath, 'write-lf-copy', $probeSrc, $localProbe, '--root', $WorkRoot) `
    -FailMessage '探测脚本 LF 副本失败' `
    -StdoutText ([ref]$lfOut) `
    -ExitCode ([ref]$lfExit)

  $target = "${SshUser}@${SshHost}"
  $extra = @()
  if ($null -ne $ExtraArgs) { $extra = @($ExtraArgs) }

  Write-Step "初始化核电远端工作区 $RemoteDeployRoot/{inbox,scripts,probes}"
  $mkCmd = "mkdir -p '$RemoteDeployRoot/inbox' '$remoteScripts' '$remoteProbes' && chmod 700 '$RemoteDeployRoot' && chmod 700 '$RemoteDeployRoot/inbox' '$remoteScripts' '$remoteProbes'"
  $sshMk = @()
  if ($RequestTty) { $sshMk += '-tt' }
  $sshMk += $extra
  $sshMk += @($target, $mkCmd)
  # Interactive SSH: never assign/capture; keep console TTY for passwords.
  & $SshExe @sshMk
  $mkExit = $LASTEXITCODE
  if ($mkExit -ne 0) { Fail "创建远端核电工作区失败（exit=$mkExit）" }

  $remoteProbeScript = "$remoteScripts/nqd-env-probe-v2.sh"
  $remoteResult = "$remoteProbes/$probeId.json"
  Write-Step "SCP 上传探测脚本到 ${target}:$remoteProbeScript"
  & $ScpExe @extra $localProbe "${target}:$remoteProbeScript"
  $scpUp = $LASTEXITCODE
  if ($scpUp -ne 0) { Fail "SCP 上传探测脚本失败（exit=$scpUp）" }

  Write-Step "SSH -tt 执行：sudo bash …/nqd-env-probe-v2.sh（以 nuclear-dashboard 只读查询正式 venv）"
  $runCmd = "sudo bash '$remoteProbeScript' --probe-id '$probeId' --result '$remoteResult' --owner '$SshUser'"
  $sshRun = @()
  if ($RequestTty) { $sshRun += '-tt' }
  $sshRun += $extra
  $sshRun += @($target, $runCmd)
  # Do not capture interactive TTY output (no assignment, no 2>&1).
  & $SshExe @sshRun
  $runExit = $LASTEXITCODE
  if ($runExit -ne 0) { Fail "远端环境探测失败（exit=$runExit）。未修改正式 venv/生产权限。" }

  Write-Step "SCP 下载探测结果 ${target}:$remoteResult"
  & $ScpExe @extra "${target}:$remoteResult" $LocalResultPath
  $scpDown = $LASTEXITCODE
  if ($scpDown -ne 0) { Fail "SCP 下载探测 JSON 失败（exit=$scpDown）" }
  if (-not (Test-Path -LiteralPath $LocalResultPath)) { Fail "本地探测结果不存在：$LocalResultPath" }

  # Structured result comes only from the downloaded JSON file + validator — not from SSH text.
  $decisions = Read-NqdProbeDecisionsFromFile `
    -PythonExe $py `
    -LibPath $LibPath `
    -LocalResultPath $LocalResultPath `
    -ProbeId $probeId `
    -ExpectedPythonPrefix $ExpectedPythonPrefix `
    -ConfigPlatform $ConfigPlatform `
    -RequirementsPath $RequirementsPath

  Write-Host "探测 OK：$probeId；venv=$($decisions.python_full)；arch=$($decisions.machine)；packages=$($decisions.package_count)"
  if ($null -ne $decisions.PSObject.Properties['deps'] -and $null -ne $decisions.deps) {
    Write-Host "依赖对照（结构化 packages_freeze）：satisfied=$($decisions.deps.satisfied)；missing=$($decisions.deps.missing.Count)；installed=$($decisions.deps.installed_count)"
  }

  $Result.Value = $decisions
  # No success-stream return: callers must use -Result and must not assign this function.
}

function Build-FrontendV2([string]$Repo) {
  $front = Join-Path $Repo 'nuclear-quality-dashboard'
  if (-not (Test-Path -LiteralPath (Join-Path $front 'package-lock.json'))) {
    Fail '缺少 nuclear-quality-dashboard/package-lock.json'
  }
  Write-Step 'Windows 执行 npm ci 与 npm run build'
  Push-Location $front
  try {
    & npm ci
    $npmCiExit = $LASTEXITCODE
    if ($npmCiExit -ne 0) { Fail "npm ci 失败（exit=$npmCiExit）" }
    & npm run build
    $npmBuildExit = $LASTEXITCODE
    if ($npmBuildExit -ne 0) { Fail "npm run build 失败（exit=$npmBuildExit）" }
  } finally {
    Pop-Location
  }
  $index = Join-Path $front 'dist\index.html'
  if (-not (Test-Path -LiteralPath $index)) { Fail '未生成 dist/index.html' }
  $indexText = Get-Content -LiteralPath $index -Raw -ErrorAction Stop
  if ($indexText -notmatch 'id=["'']app["'']') { Fail 'dist/index.html 缺少 id=app' }
  if ($indexText -match 'https?://[^"''\s]+/api') {
    Fail '前端构建产物含绝对 /api 地址；核电看板必须继续使用相对路径 /api'
  }
}

function Prepare-WheelsInWsl {
  param(
    [string]$Repo,
    [string]$WorkRoot,
    [string]$Distro,
    [string]$WslPython,
    [string]$WslVenv,
    [string]$Platform,
    [string]$Abi,
    [string]$PythonVersion,
    [string]$UvBin = '',
    [Parameter(Mandatory = $true)][ref]$Result
  )

  $workRootFull = Assert-NqdManagedPath -PathValue $WorkRoot -ManagedRoot $WorkRoot -Action '使用工作区'
  $reqWin = Join-Path $Repo 'dashboard_api\requirements.txt'
  if (-not (Test-Path -LiteralPath $reqWin)) { Fail '缺少 dashboard_api/requirements.txt' }
  # Persistent cache (never wiped by WSL prep) vs per-release staging (selected wheels only).
  $wheelCacheWin = Assert-NqdManagedPath -PathValue (Join-Path $workRootFull 'wheelhouse-linux-cp312') -ManagedRoot $workRootFull -Action '使用持久 wheel 缓存'
  $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
  $wheelStageWin = Assert-NqdManagedPath -PathValue (Join-Path $workRootFull ("wheel-release\nqd-wheels-{0}" -f $stamp)) -ManagedRoot $workRootFull -Action '准备本次发布 wheel 目录'
  $reportWin = Assert-NqdManagedPath -PathValue (Join-Path $workRootFull 'logs\deps-report.json') -ManagedRoot $workRootFull -Action '写依赖报告'
  $uvCacheWin = Assert-NqdManagedPath -PathValue (Join-Path $workRootFull 'uv-cache') -ManagedRoot $workRootFull -Action '准备 uv 缓存'
  $scriptSrc = Join-Path $Repo 'deploy\nqd-wsl-prepare-wheels-v2.sh'
  if (-not (Test-Path -LiteralPath $scriptSrc)) { Fail '缺少 deploy/nqd-wsl-prepare-wheels-v2.sh' }

  $runDir = Assert-NqdManagedPath -PathValue (Join-Path $workRootFull 'wsl-run') -ManagedRoot $workRootFull -Action '准备 WSL 运行副本'
  New-Item -ItemType Directory -Force -Path $runDir | Out-Null
  New-Item -ItemType Directory -Force -Path $uvCacheWin | Out-Null
  New-Item -ItemType Directory -Force -Path $wheelCacheWin | Out-Null
  $scriptWin = Join-Path $runDir 'nqd-wsl-prepare-wheels-v2.sh'
  $libPath = Join-Path $Repo 'deploy\nqd_offline_v2_lib.py'
  $wrote = $false
  foreach ($candidate in @('py', 'python', 'python3')) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
      $copyText = ''
      $copyExit = 0
      try {
        Invoke-NqdNative `
          -FilePath $candidate `
          -ArgumentList @($libPath, 'write-lf-copy', $scriptSrc, $scriptWin, '--root', $workRootFull) `
          -FailMessage 'write-lf-copy 失败' `
          -StdoutText ([ref]$copyText) `
          -ExitCode ([ref]$copyExit)
        $wrote = $true
        break
      } catch {
        # Try next Python candidate.
      }
    }
  }
  if (-not $wrote) {
    $raw = [System.IO.File]::ReadAllBytes($scriptSrc)
    $offset = 0
    if ($raw.Length -ge 3 -and $raw[0] -eq 0xEF -and $raw[1] -eq 0xBB -and $raw[2] -eq 0xBF) { $offset = 3 }
    $text = [System.Text.Encoding]::UTF8.GetString($raw, $offset, $raw.Length - $offset)
    $text = $text -replace "`r`n", "`n" -replace "`r", "`n"
    $utf8NoBom = New-Object System.Text.UTF8Encoding $false
    [System.IO.File]::WriteAllText($scriptWin, $text, $utf8NoBom)
  }

  function Convert-ToWslPath([string]$WinPath) {
    # Assign so wslpath stdout cannot leak into Prepare-WheelsInWsl success stream.
    $out = & wsl.exe -d $Distro --exec wslpath -a "$WinPath"
    $wslPathExit = $LASTEXITCODE
    if ($null -eq $wslPathExit) { Fail "wslpath 失败：$WinPath（未产生退出码）" }
    if ($wslPathExit -ne 0) { Fail "wslpath 失败：$WinPath（exit=$wslPathExit）" }
    return (Convert-NqdNativeOutputToText $out)
  }

  $req = Convert-ToWslPath $reqWin
  $wheelStage = Convert-ToWslPath $wheelStageWin
  $wheelCache = Convert-ToWslPath $wheelCacheWin
  $report = Convert-ToWslPath $reportWin
  $script = Convert-ToWslPath $scriptWin
  $managed = Convert-ToWslPath $workRootFull
  $uvCache = Convert-ToWslPath $uvCacheWin
  if ([string]::IsNullOrWhiteSpace($WslVenv)) {
    $WslVenv = Convert-ToWslPath (Join-Path $workRootFull 'wsl-python312\nqd-wheel-venv')
  }

  $pipTimeout = '60'
  $pipRetries = '2'
  $pipIndex = 'https://pypi.org/simple'
  if (Get-Variable -Name NqdPipTimeout -ErrorAction SilentlyContinue) {
    if (-not [string]::IsNullOrWhiteSpace([string]$NqdPipTimeout)) { $pipTimeout = [string]$NqdPipTimeout }
  }
  if (Get-Variable -Name NqdPipRetries -ErrorAction SilentlyContinue) {
    if (-not [string]::IsNullOrWhiteSpace([string]$NqdPipRetries)) { $pipRetries = [string]$NqdPipRetries }
  }
  if (Get-Variable -Name NqdPipIndexUrl -ErrorAction SilentlyContinue) {
    if (-not [string]::IsNullOrWhiteSpace([string]$NqdPipIndexUrl)) { $pipIndex = [string]$NqdPipIndexUrl }
  }

  Write-Step "WSL($Distro) 准备 Linux 轮子：持久缓存=$wheelCacheWin ；本次发布目录=$wheelStageWin"
  $wslArgs = @(
    '/bin/bash', $script,
    '--requirements', $req,
    '--wheel-dir', $wheelStage,
    '--wheel-cache', $wheelCache,
    '--report', $report,
    '--python', $WslPython,
    '--venv', $WslVenv,
    '--managed-root', $managed,
    '--uv-cache', $uvCache,
    '--platform', $Platform,
    '--abi', $Abi,
    '--python-version', $PythonVersion,
    '--pip-timeout', $pipTimeout,
    '--pip-retries', $pipRetries,
    '--pip-index-url', $pipIndex
  )
  if (-not [string]::IsNullOrWhiteSpace($UvBin)) {
    $wslArgs += @('--uv', $UvBin)
  }
  # Capture stdout so multi-line WSL logs never become $wheelDir when callers assign wrongly.
  # stderr remains on the console for live progress / raw errors.
  $wslOut = & wsl.exe -d $Distro --exec @wslArgs
  $wslExit = $LASTEXITCODE
  if ($null -eq $wslExit) {
    Write-NqdCapturedLog $wslOut
    Fail 'WSL 轮子准备失败：未产生退出码'
  }
  $wheels = @(Get-ChildItem -LiteralPath $wheelStageWin -File -Filter '*.whl' -ErrorAction SilentlyContinue)
  Set-NqdWheelPrepResultFromWsl `
    -WslStdout $wslOut `
    -WslExitCode ([int]$wslExit) `
    -WheelDir $wheelStageWin `
    -WheelCount $wheels.Count `
    -Result $Result
  # No success-stream return. Packaging must use the staging path, not the full persistent cache.
}

function New-ReleasePackageV2 {
  param(
    [string]$Repo,
    [string]$OutRoot,
    [string]$FullSha,
    [string]$ShortSha,
    [string]$PythonVersion,
    [string]$Platform,
    [string]$WheelDir,
    [string]$DepsReport,
    $ProbeDecisions = $null
  )

  $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
  $name = "nqd-v2-release-$stamp-$ShortSha"
  $stage = Join-Path $OutRoot $name
  if (Test-Path -LiteralPath $stage) { Fail "发布目录已存在：$stage" }

  Write-Step "组装 V2 发布目录 $stage"
  New-Item -ItemType Directory -Force -Path $stage | Out-Null
  New-Item -ItemType Directory -Force -Path (Join-Path $stage 'nuclear-quality-dashboard') | Out-Null
  New-Item -ItemType Directory -Force -Path (Join-Path $stage 'deploy') | Out-Null

  Copy-Item -Recurse -Force (Join-Path $Repo 'dashboard_api') (Join-Path $stage 'dashboard_api')
  Get-ChildItem -LiteralPath (Join-Path $stage 'dashboard_api') -Recurse -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
  Copy-Item -Recurse -Force (Join-Path $Repo 'nuclear-quality-dashboard\dist') (Join-Path $stage 'nuclear-quality-dashboard\dist')

  $deployFiles = @(
    'update-linux-offline-v2.sh',
    'nqd-env-probe-v2.sh',
    'nqd_offline_v2_lib.py',
    'nqd-v2-ps-helpers.ps1',
    'nqd-wsl-prepare-wheels-v2.sh',
    'nuclear-quality-dashboard-api.service',
    'nuclear-quality-dashboard.nginx.conf',
    'update-linux.conf.example',
    'offline-windows-v2.conf.example.ps1',
    'deploy-nqd-v2.ps1',
    'install-nqd-windows-v2.ps1',
    'update-linux-offline.sh',
    'update-linux.sh',
    'nqd-intranet-doc-monitor.service',
    'nqd-intranet-doc-monitor.timer',
    'nqd-intranet-doc-monitor.env.example',
    'configure-nqd-intranet-doc-monitor.sh',
    'install-nqd-intranet-doc-monitor-units.sh'
  )
  foreach ($file in $deployFiles) {
    $src = Join-Path $Repo "deploy\$file"
    if (Test-Path -LiteralPath $src) {
      Copy-Item -Force $src (Join-Path $stage "deploy\$file")
    }
  }
  $entryDir = Join-Path $stage 'deploy\nqd-windows-entry'
  New-Item -ItemType Directory -Force -Path $entryDir | Out-Null
  Copy-Item -Force (Join-Path $Repo 'deploy\nqd-windows-entry\deploy-nqd.ps1') (Join-Path $entryDir 'deploy-nqd.ps1')

  Copy-Item -Recurse -Force $WheelDir (Join-Path $stage 'python-wheels')
  if (Test-Path -LiteralPath $DepsReport) {
    Copy-Item -Force $DepsReport (Join-Path $stage 'DEPENDENCIES.json')
  } else {
    Fail '缺少依赖报告 DEPENDENCIES.json'
  }

  $lib = Join-Path $Repo 'deploy\nqd_offline_v2_lib.py'
  $py = Get-NqdPythonTool

  Write-Step '排除业务库/PDF/凭据，并规范 Linux 文本为 LF、UTF-8 无 BOM'
  $toolOut = ''
  $toolExit = 0
  Invoke-NqdNative -FilePath $py -ArgumentList @($lib, 'filter-stage', $stage) -FailMessage 'filter-stage 失败' -EchoStdoutToHost -StdoutText ([ref]$toolOut) -ExitCode ([ref]$toolExit)
  Invoke-NqdNative -FilePath $py -ArgumentList @($lib, 'normalize-lf', $stage) -FailMessage 'normalize-lf 失败' -EchoStdoutToHost -StdoutText ([ref]$toolOut) -ExitCode ([ref]$toolExit)

  $meta = [ordered]@{
    name            = 'nuclear-quality-dashboard'
    schema_version  = 'v2'
    revision        = $ShortSha
    commit          = $FullSha
    python_target   = $PythonVersion
    pip_platform    = $Platform
    built_at        = (Get-Date).ToString('o')
    built_on        = $env:COMPUTERNAME
    api_base_path   = '/api'
    notes           = 'Offline V2 package for update-linux-offline-v2.sh; excludes data/ and credentials; does not force softlinks.'
  }
  if ($null -ne $ProbeDecisions) {
    $meta['probe_id'] = [string]$ProbeDecisions.probe_id
    $meta['probe_machine'] = [string]$ProbeDecisions.machine
    $meta['probe_python_full'] = [string]$ProbeDecisions.python_full
    $meta['probe_package_count'] = [int]$ProbeDecisions.package_count
  }
  $metaJson = $meta | ConvertTo-Json -Depth 5
  $metaPath = Join-Path $stage 'META.json'
  $utf8NoBom = New-Object System.Text.UTF8Encoding $false
  [System.IO.File]::WriteAllText($metaPath, ($metaJson -replace "`r`n", "`n" -replace "`r", "`n"), $utf8NoBom)

  Write-Step 'META 写入后再规范一次 LF，并生成 SHA-256 / 做打包前检查'
  Invoke-NqdNative -FilePath $py -ArgumentList @($lib, 'normalize-lf', $stage) -FailMessage 'normalize-lf(after META) 失败' -EchoStdoutToHost -StdoutText ([ref]$toolOut) -ExitCode ([ref]$toolExit)
  Invoke-NqdNative -FilePath $py -ArgumentList @($lib, 'write-manifest', $stage) -FailMessage 'write-manifest 失败' -EchoStdoutToHost -StdoutText ([ref]$toolOut) -ExitCode ([ref]$toolExit)
  Invoke-NqdNative -FilePath $py -ArgumentList @($lib, 'verify-stage', $stage) -FailMessage '打包前完整性检查失败' -EchoStdoutToHost -StdoutText ([ref]$toolOut) -ExitCode ([ref]$toolExit)

  $tgz = Join-Path $OutRoot "$name.tgz"
  if (Test-Path -LiteralPath $tgz) { Remove-Item -LiteralPath $tgz -Force }
  Write-Step "打包 $tgz"
  Require-Command tar
  Push-Location $OutRoot
  try {
    & tar -czf $tgz $name
    $tarExit = $LASTEXITCODE
    if ($tarExit -ne 0) { Fail "tar 打包失败（exit=$tarExit）" }
  } finally {
    Pop-Location
  }

  Write-Step '归档后完整性检查（含脚本真实字节）'
  Invoke-NqdNative -FilePath $py -ArgumentList @($lib, 'verify-archive', $tgz, $name) -FailMessage '归档后完整性检查失败' -EchoStdoutToHost -StdoutText ([ref]$toolOut) -ExitCode ([ref]$toolExit)

  return (New-NqdReleasePackageResult -StageDir $stage -PackagePath $tgz -PackageName "$name.tgz" -ReleaseName $name)
}

function Publish-And-DeployV2 {
  param(
    [string]$PackagePath,
    [string]$PackageName,
    [string]$OfflineScriptPath,
    [string]$SshHost,
    [string]$SshUser,
    [string]$RemoteDeployRoot,
    [string]$RemoteInbox,
    [string]$SshExe,
    [string]$ScpExe,
    [bool]$RequestTty,
    [switch]$CheckOnly
  )

  $target = "${SshUser}@${SshHost}"
  $extra = Get-NqdSshExtraArgs
  if ($RemoteDeployRoot -notmatch "^/home/$([regex]::Escape($SshUser))/nqd-deploy$") {
    Fail "拒绝非核电专用远端工作区：$RemoteDeployRoot"
  }
  if ($RemoteInbox -ne "$RemoteDeployRoot/inbox") {
    Fail "RemoteInbox 必须是 $RemoteDeployRoot/inbox"
  }
  $remoteScripts = "$RemoteDeployRoot/scripts"
  $remotePackage = "$RemoteInbox/$PackageName"
  $remoteScript = "$remoteScripts/update-linux-offline-v2.sh"

  Write-Host '远程步骤支持交互式 SSH/sudo 密码；不使用 BatchMode，不在配置中保存密码。' -ForegroundColor Yellow
  Write-Host '上传区在 /home/zns/nqd-deploy；不会 chmod/chown 生产 /srv/nuclear-quality-dashboard。' -ForegroundColor Yellow

  Write-Step "确保远端核电工作区存在：$RemoteDeployRoot"
  $sshMk = @()
  if ($RequestTty) { $sshMk += '-tt' }
  $sshMk += $extra
  $sshMk += @($target, "mkdir -p '$RemoteInbox' '$remoteScripts' '$RemoteDeployRoot/probes'")
  & $SshExe @sshMk
  $mkExit = $LASTEXITCODE
  if ($mkExit -ne 0) { Fail "无法准备远端核电工作区（exit=$mkExit）" }

  Write-Step "SCP 上传发布包到 ${target}:$remotePackage"
  & $ScpExe @extra $PackagePath "${target}:$remotePackage"
  $scpPkgExit = $LASTEXITCODE
  if ($scpPkgExit -ne 0) { Fail "scp 上传发布包失败（exit=$scpPkgExit）" }

  Write-Step "SCP 上传 V2 离线脚本到 ${target}:$remoteScript"
  & $ScpExe @extra $OfflineScriptPath "${target}:$remoteScript"
  $scpScriptExit = $LASTEXITCODE
  if ($scpScriptExit -ne 0) { Fail "scp 上传 update-linux-offline-v2.sh 失败（exit=$scpScriptExit）" }

  Write-Step '远端 --check（不更新正式程序/venv，不迁移，不重启）'
  $sshCheck = @()
  if ($RequestTty) { $sshCheck += '-tt' }
  $sshCheck += $extra
  $sshCheck += @($target, "sudo bash '$remoteScript' --check '$remotePackage'")
  & $SshExe @sshCheck
  $checkExit = $LASTEXITCODE
  if ($checkExit -ne 0) { Fail "远端 --check 失败（exit=$checkExit）" }

  if ($CheckOnly) {
    Write-Host 'PreflightOnly：检查完成，不进入正式部署。' -ForegroundColor Green
    return
  }

  Write-Host ""
  Write-Host '预检查已通过。输入大写 YES 后才会执行 --apply；其他输入均取消。' -ForegroundColor Yellow
  $answer = Read-Host '确认正式部署请输入 YES'
  if ($answer -cne 'YES') {
    Write-Host '已取消正式更新（未执行 --apply）。' -ForegroundColor Yellow
    return
  }

  Write-Step '远端 --apply'
  $sshApply = @()
  if ($RequestTty) { $sshApply += '-tt' }
  $sshApply += $extra
  $sshApply += @($target, "sudo bash '$remoteScript' --apply '$remotePackage'")
  & $SshExe @sshApply
  $applyExit = $LASTEXITCODE
  if ($applyExit -ne 0) {
    Fail "远端 --apply 失败（exit=$applyExit）。请查看失败阶段；代码可从 releases/previous-v2-* 恢复，数据库需从 backups 手工恢复。"
  }
}

# ---- main ----
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoFromScript = Split-Path -Parent $scriptDir

if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
  $defaultConfig = 'D:\NQD-Deploy\offline-windows.conf.ps1'
  if (Test-Path -LiteralPath $defaultConfig) { $ConfigPath = $defaultConfig }
  elseif (Test-Path -LiteralPath (Join-Path $repoFromScript 'deploy\offline-windows.conf.ps1')) {
    $ConfigPath = Join-Path $repoFromScript 'deploy\offline-windows.conf.ps1'
  } else {
    Fail '请先运行 install-nqd-windows-v2.ps1，或用 -ConfigPath 指定配置'
  }
}
if (-not (Test-Path -LiteralPath $ConfigPath)) { Fail "配置不存在：$ConfigPath" }
. $ConfigPath

Assert-ConfigValue 'NqdWorkRoot' $NqdWorkRoot
Assert-ConfigValue 'NqdRepoUrl' $NqdRepoUrl
Assert-ConfigValue 'NqdRepoDirName' $NqdRepoDirName
Assert-ConfigValue 'NqdBranch' $NqdBranch
Assert-ConfigValue 'NqdPythonVersion' $NqdPythonVersion
Assert-ConfigValue 'NqdPipPlatform' $NqdPipPlatform
Assert-ConfigValue 'NqdSshHost' $NqdSshHost
Assert-ConfigValue 'NqdSshUser' $NqdSshUser
$NqdWorkRoot = Get-NqdFullPath $NqdWorkRoot
if ((Split-Path -Leaf $NqdWorkRoot) -cne 'NQD-Deploy') {
  Fail "NqdWorkRoot 必须是核电专用目录（叶名 NQD-Deploy），拒绝：$NqdWorkRoot"
}

$libForConfig = Join-Path $repoFromScript 'deploy\nqd_offline_v2_lib.py'
if (-not (Test-Path -LiteralPath $libForConfig)) {
  $libForConfig = Join-Path (Join-Path $NqdWorkRoot $NqdRepoDirName) 'deploy\nqd_offline_v2_lib.py'
}
if (-not (Test-Path -LiteralPath $libForConfig)) { Fail "缺少 nqd_offline_v2_lib.py，无法做 V2 配置兼容" }

$currentInbox = ''
if (Get-Variable -Name NqdRemotePackageDir -ErrorAction SilentlyContinue) {
  $currentInbox = [string]$NqdRemotePackageDir
}
$remotePaths = Ensure-NqdV2RemoteInboxConfig -ConfigPath $ConfigPath -LibPath $libForConfig -SshUser $NqdSshUser -CurrentValue $currentInbox
if ($null -eq $remotePaths -or [string]::IsNullOrWhiteSpace([string]$remotePaths.Inbox)) {
  Fail 'Ensure-NqdV2RemoteInboxConfig 未返回唯一路径对象（Inbox 缺失）'
}
$NqdRemotePackageDir = [string]$remotePaths.Inbox
$NqdRemoteDeployRoot = [string]$remotePaths.DeployRoot
if (-not (Get-Variable -Name NqdSshExe -ErrorAction SilentlyContinue) -or [string]::IsNullOrWhiteSpace($NqdSshExe)) { $NqdSshExe = 'ssh' }
if (-not (Get-Variable -Name NqdScpExe -ErrorAction SilentlyContinue) -or [string]::IsNullOrWhiteSpace($NqdScpExe)) { $NqdScpExe = 'scp' }
if (-not (Get-Variable -Name NqdCommit -ErrorAction SilentlyContinue)) { $NqdCommit = '' }
if (-not (Get-Variable -Name NqdSshRequestTty -ErrorAction SilentlyContinue) -or $null -eq $NqdSshRequestTty) { $NqdSshRequestTty = $true }
if (-not (Get-Variable -Name NqdWslDistro -ErrorAction SilentlyContinue) -or [string]::IsNullOrWhiteSpace([string]$NqdWslDistro)) { $NqdWslDistro = 'Ubuntu-24.04' }
if (-not (Get-Variable -Name NqdWslPython -ErrorAction SilentlyContinue) -or [string]::IsNullOrWhiteSpace([string]$NqdWslPython)) { $NqdWslPython = '/usr/bin/python3.12' }
if (-not (Get-Variable -Name NqdWslVenvDir -ErrorAction SilentlyContinue)) { $NqdWslVenvDir = '' }
if (-not (Get-Variable -Name NqdPipAbi -ErrorAction SilentlyContinue) -or [string]::IsNullOrWhiteSpace([string]$NqdPipAbi)) { $NqdPipAbi = 'cp312' }
if (-not [string]::IsNullOrWhiteSpace($Commit)) { $NqdCommit = $Commit }

Require-Command git
Require-Command npm
Require-Command tar
Require-Command wsl
Require-Command $NqdSshExe
Require-Command $NqdScpExe

New-Item -ItemType Directory -Force -Path $NqdWorkRoot | Out-Null
$packagesRoot = Join-Path $NqdWorkRoot 'packages'
$logsRoot = Join-Path $NqdWorkRoot 'logs'
New-Item -ItemType Directory -Force -Path $packagesRoot | Out-Null
New-Item -ItemType Directory -Force -Path $logsRoot | Out-Null

Ensure-RepoV2 -Root $NqdWorkRoot -Url $NqdRepoUrl -DirName $NqdRepoDirName -Branch $NqdBranch -WantCommit $NqdCommit -NoFetch:$SkipFetch

$probeFile = Join-Path $logsRoot ("server-probe-{0}.json" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))
$probeLib = Join-Path $RepoPath 'deploy\nqd_offline_v2_lib.py'
$reqForProbe = Join-Path $RepoPath 'dashboard_api\requirements.txt'
$script:NqdProbeSummary = $null
if (-not $PackageOnly) {
  # Do NOT assign Invoke-RemoteProbe — interactive SSH must not be captured.
  $probeSummary = $null
  Invoke-RemoteProbe `
    -SshExe $NqdSshExe `
    -ScpExe $NqdScpExe `
    -SshHost $NqdSshHost `
    -SshUser $NqdSshUser `
    -ExtraArgs (Get-NqdSshExtraArgs) `
    -RequestTty ([bool]$NqdSshRequestTty) `
    -RemoteDeployRoot $NqdRemoteDeployRoot `
    -Repo $RepoPath `
    -WorkRoot $NqdWorkRoot `
    -LibPath $probeLib `
    -LocalResultPath $probeFile `
    -ExpectedPythonPrefix $NqdPythonVersion `
    -ConfigPlatform $NqdPipPlatform `
    -RequirementsPath $reqForProbe `
    -Result ([ref]$probeSummary)
  if ($null -eq $probeSummary) { Fail '探测结果未通过 -Result 返回' }
  $script:NqdProbeSummary = $probeSummary
  $NqdPythonVersion = [string]$script:NqdProbeSummary.python_version
  $NqdPipPlatform = [string]$script:NqdProbeSummary.pip_platform
  $decisionsPath = Join-Path $logsRoot 'server-probe-decisions.json'
  $utf8NoBom = New-Object System.Text.UTF8Encoding $false
  $decisionsJson = ($script:NqdProbeSummary | ConvertTo-Json -Depth 8)
  [System.IO.File]::WriteAllText($decisionsPath, ($decisionsJson -replace "`r`n", "`n" -replace "`r", "`n"), $utf8NoBom)
} else {
  Write-Warning 'PackageOnly：跳过 SSH 探测；继续使用配置中的 Python/平台'
}

Build-FrontendV2 -Repo $RepoPath
$wheelDir = $null
$uvBin = ''
if (Get-Variable -Name NqdWslUvBin -ErrorAction SilentlyContinue) {
  $uvBin = [string]$NqdWslUvBin
}
# Do NOT assign Prepare-WheelsInWsl — WSL logs must not mix into the wheel path.
Prepare-WheelsInWsl `
  -Repo $RepoPath `
  -WorkRoot $NqdWorkRoot `
  -Distro $NqdWslDistro `
  -WslPython $NqdWslPython `
  -WslVenv $NqdWslVenvDir `
  -Platform $NqdPipPlatform `
  -Abi $NqdPipAbi `
  -PythonVersion $NqdPythonVersion `
  -UvBin $uvBin `
  -Result ([ref]$wheelDir)
if ([string]::IsNullOrWhiteSpace([string]$wheelDir)) { Fail 'Prepare-WheelsInWsl 未通过 -Result 返回唯一 wheel 路径' }
$depsReport = Join-Path $NqdWorkRoot 'logs\deps-report.json'
$built = New-ReleasePackageV2 -Repo $RepoPath -OutRoot $packagesRoot -FullSha $FullSha -ShortSha $ShortSha -PythonVersion $NqdPythonVersion -Platform $NqdPipPlatform -WheelDir $wheelDir -DepsReport $depsReport -ProbeDecisions $script:NqdProbeSummary
if ($null -eq $built -or [string]::IsNullOrWhiteSpace([string]$built.PackagePath)) {
  Fail 'New-ReleasePackageV2 未返回唯一发布包对象'
}

Write-Host ""
Write-Host "V2 发布包：$($built.PackagePath)" -ForegroundColor Green
Write-Host "提交 $FullSha"

if ($PackageOnly) {
  Write-Host '已按 -PackageOnly 结束（未上传）。'
  exit 0
}

$offlineScript = Join-Path $RepoPath 'deploy\update-linux-offline-v2.sh'
Publish-And-DeployV2 `
  -PackagePath $built.PackagePath `
  -PackageName $built.PackageName `
  -OfflineScriptPath $offlineScript `
  -SshHost $NqdSshHost `
  -SshUser $NqdSshUser `
  -RemoteDeployRoot $NqdRemoteDeployRoot `
  -RemoteInbox $NqdRemotePackageDir `
  -SshExe $NqdSshExe `
  -ScpExe $NqdScpExe `
  -RequestTty ([bool]$NqdSshRequestTty) `
  -CheckOnly:$PreflightOnly

Write-Host ""
Write-Host 'Windows 离线发布 V2 流程结束。线上 data/ 与环境文件不应被覆盖；systemd/Nginx 不被 V2 改写。' -ForegroundColor Green
Write-Host '同事仍可：sudo ./deploy/update-linux.sh'
Write-Host '旧离线入口仍保留：deploy/deploy-nqd-windows.ps1 + update-linux-offline.sh'
