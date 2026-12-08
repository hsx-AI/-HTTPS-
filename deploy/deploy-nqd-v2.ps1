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

function Write-Step([string]$Message) {
  Write-Host ""
  Write-Host "==> $Message" -ForegroundColor Cyan
}
function Fail([string]$Message) { throw "Windows 离线发布 V2 失败：$Message" }
function Require-Command([string]$Name) {
  if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) { Fail "缺少命令：$Name" }
}
function Assert-ConfigValue([string]$Name, $Value) {
  if ($null -eq $Value -or [string]::IsNullOrWhiteSpace([string]$Value)) { Fail "配置缺少 $Name" }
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
    Fail "拒绝${Action}：路径不在核电工作区 $root 内：$full"
  }
  return $full
}
function Invoke-Git {
  param([Parameter(Mandatory = $true)][string[]]$GitArgs, [string]$WorkDir)
  & git -C $WorkDir @GitArgs
  if ($LASTEXITCODE -ne 0) { Fail ("git " + ($GitArgs -join ' ') + " 失败，退出码 $LASTEXITCODE") }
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

function Ensure-RepoV2 {
  param([string]$Root, [string]$Url, [string]$DirName, [string]$Branch, [string]$WantCommit, [switch]$NoFetch)

  $repo = Join-Path $Root $DirName
  if (-not (Test-Path -LiteralPath (Join-Path $repo '.git'))) {
    Write-Step "克隆公开仓库到 $repo"
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
    & git clone --branch $Branch $Url $repo
    if ($LASTEXITCODE -ne 0) { Fail 'git clone 失败' }
  }

  if (-not $NoFetch) {
    Write-Step "Fetch origin/$Branch（失败必须停止，不用旧代码）"
    Invoke-Git -WorkDir $repo -GitArgs @('fetch', 'origin', $Branch)
  } else {
    Write-Warning '已跳过 fetch（-SkipFetch）；仅用于本地调试'
  }

  $porcelain = & git -C $repo status --porcelain --untracked-files=no
  if ($LASTEXITCODE -ne 0) { Fail 'git status 失败' }
  if (-not [string]::IsNullOrWhiteSpace(($porcelain | Out-String).Trim())) {
    Write-Host $porcelain
    Fail '部署副本存在未提交的受跟踪修改。已停止，不会 force checkout/reset/clean。请先处理本地修改。'
  }

  $target = $WantCommit
  if ([string]::IsNullOrWhiteSpace($target)) { $target = "origin/$Branch" }

  Write-Step "检出 $target（无 force）"
  # Prefer detach to pinned commit without discarding local tracked changes (already refused above).
  if ($target -match '^[0-9a-fA-F]{7,40}$') {
    Invoke-Git -WorkDir $repo -GitArgs @('checkout', '--detach', $target)
  } else {
    Invoke-Git -WorkDir $repo -GitArgs @('checkout', '--detach', $target)
  }

  $script:RepoPath = $repo
  $script:FullSha = (& git -C $repo rev-parse HEAD).Trim()
  $script:ShortSha = (& git -C $repo rev-parse --short HEAD).Trim()
  if (-not $script:FullSha) { Fail '无法解析提交号' }
  if (-not $NoFetch -and [string]::IsNullOrWhiteSpace($WantCommit)) {
    $remoteSha = (& git -C $repo rev-parse "origin/$Branch").Trim()
    if ($script:FullSha -ne $remoteSha) {
      Fail "本地 HEAD $script:FullSha 与 origin/$Branch $remoteSha 不一致"
    }
  }
  Write-Host "本次发布提交：$script:FullSha"
}

function Get-NqdPythonTool {
  foreach ($candidate in @('py', 'python', 'python3')) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) { return $candidate }
  }
  Fail '需要本机 Python 以构造 SSH 探测命令 / 配置兼容（不用于服务器运行）'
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
    [string]$RequirementsPath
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
  $probeId = (& $py $LibPath new-probe-id | Select-Object -Last 1).ToString().Trim()
  if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($probeId)) { Fail '生成 probe_id 失败' }

  # LF/UTF-8 no BOM copy under nuclear Windows work root only (never sed tracked repo).
  $runDir = Assert-NqdManagedPath -PathValue (Join-Path $WorkRoot 'wsl-run') -ManagedRoot $WorkRoot -Action '准备探测脚本副本'
  New-Item -ItemType Directory -Force -Path $runDir | Out-Null
  $localProbe = Join-Path $runDir 'nqd-env-probe-v2.sh'
  & $py $LibPath write-lf-copy $probeSrc $localProbe --root $WorkRoot
  if ($LASTEXITCODE -ne 0) { Fail '探测脚本 LF 副本失败' }

  $target = "${SshUser}@${SshHost}"
  $extra = @()
  if ($null -ne $ExtraArgs) { $extra = @($ExtraArgs) }

  # zns-owned workspace only; do not touch /srv/nuclear-quality-dashboard permissions.
  Write-Step "初始化核电远端工作区 $RemoteDeployRoot/{inbox,scripts,probes}"
  $mkCmd = "mkdir -p '$RemoteDeployRoot/inbox' '$remoteScripts' '$remoteProbes' && chmod 700 '$RemoteDeployRoot' && chmod 700 '$RemoteDeployRoot/inbox' '$remoteScripts' '$remoteProbes'"
  $sshMk = @()
  if ($RequestTty) { $sshMk += '-tt' }
  $sshMk += $extra
  $sshMk += @($target, $mkCmd)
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
  # Do not capture interactive TTY output.
  & $SshExe @sshRun
  $runExit = $LASTEXITCODE
  if ($runExit -ne 0) { Fail "远端环境探测失败（exit=$runExit）。未修改正式 venv/生产权限。" }

  Write-Step "SCP 下载探测结果 ${target}:$remoteResult"
  & $ScpExe @extra "${target}:$remoteResult" $LocalResultPath
  $scpDown = $LASTEXITCODE
  if ($scpDown -ne 0) { Fail "SCP 下载探测 JSON 失败（exit=$scpDown）" }
  if (-not (Test-Path -LiteralPath $LocalResultPath)) { Fail "本地探测结果不存在：$LocalResultPath" }

  $validateArgs = @(
    $LibPath, 'validate-probe-result', $LocalResultPath,
    '--probe-id', $probeId,
    '--python-prefix', $ExpectedPythonPrefix,
    '--config-platform', $ConfigPlatform
  )
  if (-not [string]::IsNullOrWhiteSpace($RequirementsPath)) {
    $validateArgs += @('--requirements', $RequirementsPath)
  }
  $validate = & $py @validateArgs
  $valExit = $LASTEXITCODE
  if ($valExit -ne 0) {
    Fail "探测 JSON 校验失败（exit=$valExit）。可能是旧文件、损坏 JSON、架构冲突或非本次 probe_id。"
  }
  $jsonText = ($validate | Out-String).Trim()
  try {
    $decisions = $jsonText | ConvertFrom-Json
  } catch {
    Fail '探测决策 JSON 解析失败（拒绝损坏输出）'
  }
  if ([string]$decisions.probe_id -cne $probeId) {
    Fail "探测决策 probe_id 不属于本次调用（期望 $probeId，得到 $($decisions.probe_id)）"
  }
  Write-Host "探测 OK：$probeId；venv=$($decisions.python_full)；arch=$($decisions.machine)；packages=$($decisions.package_count)"
  if ($null -ne $decisions.deps) {
    Write-Host "依赖对照（结构化 packages_freeze）：satisfied=$($decisions.deps.satisfied)；missing=$($decisions.deps.missing.Count)；installed=$($decisions.deps.installed_count)"
  }
  return $decisions
}

function Ensure-NqdV2RemoteInboxConfig {
  param(
    [Parameter(Mandatory = $true)][string]$ConfigPath,
    [Parameter(Mandatory = $true)][string]$LibPath,
    [Parameter(Mandatory = $true)][string]$SshUser,
    [AllowNull()][string]$CurrentValue
  )

  $py = Get-NqdPythonTool
  $resolveJson = & $py $LibPath resolve-remote-inbox --current "$CurrentValue" --ssh-user $SshUser
  if ($LASTEXITCODE -ne 0) {
    Fail "NqdRemotePackageDir 不被 V2 接受：$CurrentValue（仅允许 /home/$SshUser/nqd-deploy/inbox）"
  }
  $resolved = $resolveJson | ConvertFrom-Json
  $inbox = [string]$resolved.path
  $deployRoot = [string]$resolved.deploy_root

  if ([bool]$resolved.migrate) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $backup = "$ConfigPath.v2-compat-bak-$stamp"
    Write-Host "兼容旧配置：NqdRemotePackageDir 从 '$CurrentValue' 迁移为 '$inbox'（$($resolved.reason)）" -ForegroundColor Yellow
    Write-Host "将备份原配置到：$backup（不删除远端旧上传目录）" -ForegroundColor Yellow
    & $py $LibPath migrate-remote-inbox-config $ConfigPath --new-value $inbox --ssh-user $SshUser --write --backup $backup
    if ($LASTEXITCODE -ne 0) { Fail '写入 V2 兼容的远端工作区配置失败' }
    Write-Host "已更新 NqdRemotePackageDir / NqdRemoteDeployRoot；主机/用户等其余项保留。" -ForegroundColor Green
  }

  if ($inbox -ne "/home/$SshUser/nqd-deploy/inbox") {
    Fail "内部错误：V2 inbox 解析结果异常：$inbox"
  }
  return [pscustomobject]@{
    Inbox     = $inbox
    DeployRoot = $deployRoot
    Scripts   = [string]$resolved.scripts
    Probes    = [string]$resolved.probes
  }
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
    if ($LASTEXITCODE -ne 0) { Fail 'npm ci 失败' }
    & npm run build
    if ($LASTEXITCODE -ne 0) { Fail 'npm run build 失败' }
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
    [string]$PythonVersion
  )

  $workRootFull = Assert-NqdManagedPath -PathValue $WorkRoot -ManagedRoot $WorkRoot -Action '使用工作区'
  $reqWin = Join-Path $Repo 'dashboard_api\requirements.txt'
  if (-not (Test-Path -LiteralPath $reqWin)) { Fail '缺少 dashboard_api/requirements.txt' }
  $wheelWin = Assert-NqdManagedPath -PathValue (Join-Path $workRootFull 'wheelhouse-linux-cp312') -ManagedRoot $workRootFull -Action '准备 wheel 缓存'
  $reportWin = Assert-NqdManagedPath -PathValue (Join-Path $workRootFull 'logs\deps-report.json') -ManagedRoot $workRootFull -Action '写依赖报告'
  $scriptSrc = Join-Path $Repo 'deploy\nqd-wsl-prepare-wheels-v2.sh'
  if (-not (Test-Path -LiteralPath $scriptSrc)) { Fail '缺少 deploy/nqd-wsl-prepare-wheels-v2.sh' }

  # LF copy under nuclear work root only. Never sed/chmod the tracked repo copy.
  $runDir = Assert-NqdManagedPath -PathValue (Join-Path $workRootFull 'wsl-run') -ManagedRoot $workRootFull -Action '准备 WSL 运行副本'
  New-Item -ItemType Directory -Force -Path $runDir | Out-Null
  $scriptWin = Join-Path $runDir 'nqd-wsl-prepare-wheels-v2.sh'
  # Prefer shared lib when Windows Python is available; otherwise byte-normalize locally.
  $libPath = Join-Path $Repo 'deploy\nqd_offline_v2_lib.py'
  $wrote = $false
  foreach ($candidate in @('py', 'python', 'python3')) {
    if (Get-Command $candidate -ErrorAction SilentlyContinue) {
      & $candidate $libPath write-lf-copy $scriptSrc $scriptWin --root $workRootFull
      if ($LASTEXITCODE -eq 0) { $wrote = $true; break }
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
    # Prefer --exec to avoid shell quoting.
    $out = & wsl.exe -d $Distro --exec wslpath -a "$WinPath"
    if ($LASTEXITCODE -ne 0) { Fail "wslpath 失败：$WinPath" }
    return ($out | Select-Object -Last 1).ToString().Trim()
  }

  $req = Convert-ToWslPath $reqWin
  $wheel = Convert-ToWslPath $wheelWin
  $report = Convert-ToWslPath $reportWin
  $script = Convert-ToWslPath $scriptWin
  $managed = Convert-ToWslPath $workRootFull
  if ([string]::IsNullOrWhiteSpace($WslVenv)) {
    $WslVenv = Convert-ToWslPath (Join-Path $workRootFull 'wsl-python312\nqd-wheel-venv')
  }
  # WSL script enforces --managed-root allowlist before creating/deleting venv or wheels.

  Write-Step "WSL($Distro) 使用独立 Python $PythonVersion 解析/下载 Linux 轮子（--exec，不改仓库源码）"
  # Separate argv via --exec /bin/bash script args... (no bash -lc string concatenation).
  & wsl.exe -d $Distro --exec /bin/bash $script `
    --requirements $req `
    --wheel-dir $wheel `
    --report $report `
    --python $WslPython `
    --venv $WslVenv `
    --managed-root $managed `
    --platform $Platform `
    --abi $Abi `
    --python-version $PythonVersion
  if ($LASTEXITCODE -ne 0) { Fail 'WSL 轮子准备失败（可能缺 manylinux 轮子或需要源码/系统库）。已停止。' }
  $wheels = @(Get-ChildItem -LiteralPath $wheelWin -File -Filter '*.whl' -ErrorAction SilentlyContinue)
  if ($wheels.Count -lt 1) { Fail 'wheelhouse 为空' }
  Write-Host "已准备 $($wheels.Count) 个 Linux wheel"
  return $wheelWin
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
    'nqd-wsl-prepare-wheels-v2.sh',
    'nuclear-quality-dashboard-api.service',
    'nuclear-quality-dashboard.nginx.conf',
    'update-linux.conf.example',
    'offline-windows-v2.conf.example.ps1',
    'deploy-nqd-v2.ps1',
    'install-nqd-windows-v2.ps1',
    # Keep references to V1 names inside package for documentation continuity only.
    'update-linux-offline.sh',
    'update-linux.sh'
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
  $py = 'python'
  if (Get-Command py -ErrorAction SilentlyContinue) { $py = 'py' }
  elseif (Get-Command python3 -ErrorAction SilentlyContinue) { $py = 'python3' }
  elseif (Get-Command python -ErrorAction SilentlyContinue) { $py = 'python' }
  else { Fail '需要本机 Python 调用 nqd_offline_v2_lib.py（仅作打包工具）' }

  Write-Step '排除业务库/PDF/凭据，并规范 Linux 文本为 LF、UTF-8 无 BOM'
  & $py $lib filter-stage $stage
  if ($LASTEXITCODE -ne 0) { Fail 'filter-stage 失败' }
  & $py $lib normalize-lf $stage
  if ($LASTEXITCODE -ne 0) { Fail 'normalize-lf 失败' }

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
  # UTF-8 no BOM for Linux-consumed JSON
  $utf8NoBom = New-Object System.Text.UTF8Encoding $false
  [System.IO.File]::WriteAllText($metaPath, ($metaJson -replace "`r`n", "`n" -replace "`r", "`n"), $utf8NoBom)

  Write-Step 'META 写入后再规范一次 LF，并生成 SHA-256 / 做打包前检查'
  & $py $lib normalize-lf $stage
  if ($LASTEXITCODE -ne 0) { Fail 'normalize-lf(after META) 失败' }
  & $py $lib write-manifest $stage
  if ($LASTEXITCODE -ne 0) { Fail 'write-manifest 失败' }
  & $py $lib verify-stage $stage
  if ($LASTEXITCODE -ne 0) { Fail '打包前完整性检查失败' }

  $tgz = Join-Path $OutRoot "$name.tgz"
  if (Test-Path -LiteralPath $tgz) { Remove-Item -LiteralPath $tgz -Force }
  Write-Step "打包 $tgz"
  Require-Command tar
  Push-Location $OutRoot
  try {
    & tar -czf $tgz $name
    if ($LASTEXITCODE -ne 0) { Fail 'tar 打包失败' }
  } finally {
    Pop-Location
  }

  Write-Step '归档后完整性检查（含脚本真实字节）'
  & $py $lib verify-archive $tgz $name
  if ($LASTEXITCODE -ne 0) { Fail '归档后完整性检查失败' }

  return [pscustomobject]@{
    StageDir    = $stage
    PackagePath = $tgz
    PackageName = "$name.tgz"
    ReleaseName = $name
  }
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

  # Workspace owned by zns — no production permission changes.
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
  # After Ensure-Repo later we also have RepoPath; for config migrate need lib now from script tree or work copy.
  $libForConfig = Join-Path (Join-Path $NqdWorkRoot $NqdRepoDirName) 'deploy\nqd_offline_v2_lib.py'
}
if (-not (Test-Path -LiteralPath $libForConfig)) { Fail "缺少 nqd_offline_v2_lib.py，无法做 V2 配置兼容" }

$currentInbox = ''
if (Get-Variable -Name NqdRemotePackageDir -ErrorAction SilentlyContinue) {
  $currentInbox = [string]$NqdRemotePackageDir
}
$remotePaths = Ensure-NqdV2RemoteInboxConfig -ConfigPath $ConfigPath -LibPath $libForConfig -SshUser $NqdSshUser -CurrentValue $currentInbox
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
  $script:NqdProbeSummary = Invoke-RemoteProbe `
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
    -RequirementsPath $reqForProbe
  # Structured probe JSON drives version/arch for subsequent wheel prep (not SSH-text regex).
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
$wheelDir = Prepare-WheelsInWsl -Repo $RepoPath -WorkRoot $NqdWorkRoot -Distro $NqdWslDistro -WslPython $NqdWslPython -WslVenv $NqdWslVenvDir -Platform $NqdPipPlatform -Abi $NqdPipAbi -PythonVersion $NqdPythonVersion
$depsReport = Join-Path $NqdWorkRoot 'logs\deps-report.json'
$built = New-ReleasePackageV2 -Repo $RepoPath -OutRoot $packagesRoot -FullSha $FullSha -ShortSha $ShortSha -PythonVersion $NqdPythonVersion -Platform $NqdPipPlatform -WheelDir $wheelDir -DepsReport $depsReport -ProbeDecisions $script:NqdProbeSummary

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
