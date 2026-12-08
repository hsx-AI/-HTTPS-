#Requires -Version 5.1
<#
.SYNOPSIS
  Nuclear Quality Dashboard offline deploy V2 orchestrator (Windows + WSL2 + Ubuntu).

.DESCRIPTION
  Prefer the fixed entry after first-time install:
    & "D:\NQD-Deploy\scripts\deploy-nqd.ps1"

  Flow: fetch GitHub main -> SSH probe server Python/pip -> WSL Python 3.12 wheels ->
  npm ci/build -> versioned package (LF, SHA256, no business data) -> upload to nuclear
  deploy-inbox -> remote --check -> confirm YES -> remote --apply.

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

function Invoke-RemoteProbe {
  param([string]$SshExe, [string]$Target, [string[]]$ExtraArgs, [bool]$RequestTty, [string]$OutFile)

  Write-Step 'SSH 查询服务器 Python 与正式 venv pip list（不读取环境文件全文）'
  Write-Host '如提示，请输入 SSH 密码（不会写入配置或日志）。' -ForegroundColor Yellow
  $remote = @'
set -euo pipefail
python_bin=/usr/bin/python3
if [[ -x /usr/bin/python3 ]]; then python_bin=/usr/bin/python3; fi
"$python_bin" - <<'PY'
import json, platform, sys
print(json.dumps({
  "python": "%d.%d.%d" % sys.version_info[:3],
  "executable": sys.executable,
  "machine": platform.machine(),
}, ensure_ascii=False))
PY
echo '---PIP---'
if [[ -x /srv/nuclear-quality-dashboard/venv/bin/python ]]; then
  /srv/nuclear-quality-dashboard/venv/bin/python -m pip list --format=freeze
else
  echo 'NQD_VENV_MISSING'
  exit 2
fi
'@

  $sshArgs = @()
  if ($RequestTty) { $sshArgs += '-tt' }
  $sshArgs += $ExtraArgs
  $sshArgs += @($Target, "bash -s")
  $output = & $SshExe @sshArgs $remote
  if ($LASTEXITCODE -ne 0) { Fail 'SSH 查询服务器环境失败' }
  $text = ($output | Out-String)
  if ($text -match 'NQD_VENV_MISSING') { Fail '服务器正式 venv 不存在' }
  Set-Content -LiteralPath $OutFile -Value $text -Encoding UTF8
  return $text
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
    [string]$DepsReport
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
    [string]$RemoteDir,
    [string]$SshExe,
    [string]$ScpExe,
    [bool]$RequestTty,
    [switch]$CheckOnly
  )

  $target = "${SshUser}@${SshHost}"
  $extra = Get-NqdSshExtraArgs
  $remotePackage = "$RemoteDir/$PackageName"
  $remoteScript = "$RemoteDir/update-linux-offline-v2.sh"

  Write-Host '远程步骤支持交互式 SSH/sudo 密码；不使用 BatchMode，不在配置中保存密码。' -ForegroundColor Yellow

  Write-Step "确保远端核电部署目录存在：$RemoteDir"
  $sshMk = @()
  if ($RequestTty) { $sshMk += '-tt' }
  $sshMk += $extra
  $sshMk += @($target, "sudo mkdir -p '$RemoteDir' && sudo chown ${SshUser}: '${RemoteDir}'")
  & $SshExe @sshMk
  if ($LASTEXITCODE -ne 0) { Fail '无法准备远端 deploy-inbox' }

  Write-Step "SCP 上传发布包到 ${target}:$remotePackage"
  & $ScpExe @extra $PackagePath "${target}:$remotePackage"
  if ($LASTEXITCODE -ne 0) { Fail 'scp 上传发布包失败' }

  Write-Step "SCP 上传 V2 离线脚本到 ${target}:$remoteScript"
  & $ScpExe @extra $OfflineScriptPath "${target}:$remoteScript"
  if ($LASTEXITCODE -ne 0) { Fail 'scp 上传 update-linux-offline-v2.sh 失败' }

  Write-Step '远端 --check（不更新正式程序/venv，不迁移，不重启）'
  $sshCheck = @()
  if ($RequestTty) { $sshCheck += '-tt' }
  $sshCheck += $extra
  $sshCheck += @($target, "sudo bash '$remoteScript' --check '$remotePackage'")
  & $SshExe @sshCheck
  if ($LASTEXITCODE -ne 0) { Fail '远端 --check 失败' }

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
  if ($LASTEXITCODE -ne 0) {
    Fail '远端 --apply 失败。请查看失败阶段；代码可从 releases/previous-v2-* 恢复，数据库需从 backups 手工恢复。'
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
if (-not (Get-Variable -Name NqdRemotePackageDir -ErrorAction SilentlyContinue) -or [string]::IsNullOrWhiteSpace([string]$NqdRemotePackageDir)) {
  $NqdRemotePackageDir = '/srv/nuclear-quality-dashboard/deploy-inbox'
}
# Remote inbox must stay under the nuclear deploy root, not a shared/foreign path.
if ($NqdRemotePackageDir -notmatch '^/srv/nuclear-quality-dashboard(/|$)') {
  Fail "NqdRemotePackageDir 必须位于 /srv/nuclear-quality-dashboard 下：$NqdRemotePackageDir"
}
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

$probeFile = Join-Path $logsRoot ("server-probe-{0}.txt" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))
if (-not $PackageOnly) {
  $probeText = Invoke-RemoteProbe -SshExe $NqdSshExe -Target "$NqdSshUser@$NqdSshHost" -ExtraArgs (Get-NqdSshExtraArgs) -RequestTty ([bool]$NqdSshRequestTty) -OutFile $probeFile
  if ($probeText -notmatch '"python": "3\.12') {
    Fail "服务器 Python 不是 3.12.x，探测结果已写入 $probeFile"
  }
} else {
  Write-Warning 'PackageOnly：跳过 SSH 探测'
}

Build-FrontendV2 -Repo $RepoPath
$wheelDir = Prepare-WheelsInWsl -Repo $RepoPath -WorkRoot $NqdWorkRoot -Distro $NqdWslDistro -WslPython $NqdWslPython -WslVenv $NqdWslVenvDir -Platform $NqdPipPlatform -Abi $NqdPipAbi -PythonVersion $NqdPythonVersion
$depsReport = Join-Path $NqdWorkRoot 'logs\deps-report.json'
$built = New-ReleasePackageV2 -Repo $RepoPath -OutRoot $packagesRoot -FullSha $FullSha -ShortSha $ShortSha -PythonVersion $NqdPythonVersion -Platform $NqdPipPlatform -WheelDir $wheelDir -DepsReport $depsReport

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
  -RemoteDir $NqdRemotePackageDir `
  -SshExe $NqdSshExe `
  -ScpExe $NqdScpExe `
  -RequestTty ([bool]$NqdSshRequestTty) `
  -CheckOnly:$PreflightOnly

Write-Host ""
Write-Host 'Windows 离线发布 V2 流程结束。线上 data/ 与环境文件不应被覆盖；systemd/Nginx 不被 V2 改写。' -ForegroundColor Green
Write-Host '同事仍可：sudo ./deploy/update-linux.sh'
Write-Host '旧离线入口仍保留：deploy/deploy-nqd-windows.ps1 + update-linux-offline.sh'
