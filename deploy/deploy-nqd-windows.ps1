#Requires -Version 5.1
<#
.SYNOPSIS
  Build an offline nuclear-quality-dashboard release on Windows and optionally push it to Ubuntu.

.DESCRIPTION
  Mac develops and pushes. On the station Windows PC (work root e.g. D:\NQD-Deploy):
    1) Fetch the public repo
    2) Build the Vue frontend
    3) Download Linux cp312 wheels for dashboard_api/requirements.txt
    4) Create a versioned .tgz (no data/, no credentials)
    5) Optionally SCP the package and SSH-run deploy/update-linux-offline.sh

  Does not replace deploy/update-linux.sh. Ubuntu needs no outbound network during apply.

  Remote auth defaults to interactive prompts (SSH password and sudo password). Passwords are
  never read from config or written into the package. Pubkey / ssh-agent and NOPASSWD sudo
  remain optional. This script does not set BatchMode or require key-only login.

.EXAMPLE
  # First-time on Windows after copying the example config:
  Copy-Item .\deploy\offline-windows.conf.example.ps1 D:\NQD-Deploy\offline-windows.conf.ps1
  # Edit host/user/work root as needed, then:
  .\deploy\deploy-nqd-windows.ps1 -ConfigPath D:\NQD-Deploy\offline-windows.conf.ps1

.EXAMPLE
  # Package only (no SCP/SSH):
  .\deploy\deploy-nqd-windows.ps1 -ConfigPath D:\NQD-Deploy\offline-windows.conf.ps1 -PackageOnly
#>
[CmdletBinding()]
param(
  [string]$ConfigPath = '',
  [string]$Commit = '',
  [switch]$PackageOnly,
  [switch]$SkipRemoteUpdate,
  [switch]$SkipFetch
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-Step([string]$Message) {
  Write-Host ""
  Write-Host "==> $Message" -ForegroundColor Cyan
}

function Fail([string]$Message) {
  throw "Windows 离线发布失败：$Message"
}

function Require-Command([string]$Name) {
  if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
    Fail "缺少命令：$Name"
  }
}

function Get-PythonLauncher {
  foreach ($candidate in @('py', 'python', 'python3')) {
    $cmd = Get-Command $candidate -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
  }
  Fail '未找到 Python。请安装 Python 3，并确保 py 或 python 在 PATH 中（仅用于在 Windows 上下载 Linux 轮子，不是服务器运行环境）。'
}

function Assert-ConfigValue([string]$Name, $Value) {
  if ($null -eq $Value -or [string]::IsNullOrWhiteSpace([string]$Value)) {
    Fail "配置缺少 $Name"
  }
}

function Invoke-Git {
  param([Parameter(Mandatory = $true)][string[]]$GitArgs, [string]$WorkDir)
  & git -C $WorkDir @GitArgs
  if ($LASTEXITCODE -ne 0) {
    Fail ("git " + ($GitArgs -join ' ') + " 失败，退出码 $LASTEXITCODE")
  }
}

function Ensure-Repo {
  param([string]$Root, [string]$Url, [string]$DirName, [string]$Branch, [string]$WantCommit, [switch]$NoFetch)

  $repo = Join-Path $Root $DirName
  if (-not (Test-Path -LiteralPath (Join-Path $repo '.git'))) {
    Write-Step "克隆公开仓库到 $repo"
    New-Item -ItemType Directory -Force -Path $Root | Out-Null
    & git clone --branch $Branch $Url $repo
    if ($LASTEXITCODE -ne 0) { Fail "git clone 失败（公开仓库 hsx-AI/-HTTPS- 应无需同事账号登录）" }
  }

  if (-not $NoFetch) {
    Write-Step 'Fetch 远程分支'
    Invoke-Git -WorkDir $repo -GitArgs @('fetch', 'origin', $Branch)
  }

  $target = $WantCommit
  if ([string]::IsNullOrWhiteSpace($target)) {
    $target = "origin/$Branch"
  }

  Write-Step "检出 $target"
  Invoke-Git -WorkDir $repo -GitArgs @('checkout', '--force', $target)
  # Detached HEAD is OK for a pinned release build.
  $script:RepoPath = $repo
  $script:FullSha = (& git -C $repo rev-parse HEAD).Trim()
  $script:ShortSha = (& git -C $repo rev-parse --short HEAD).Trim()
  if (-not $script:FullSha) { Fail '无法解析提交号' }
}

function Build-Frontend([string]$Repo) {
  $front = Join-Path $Repo 'nuclear-quality-dashboard'
  if (-not (Test-Path -LiteralPath (Join-Path $front 'package-lock.json'))) {
    Fail '缺少 nuclear-quality-dashboard/package-lock.json'
  }
  Write-Step '安装前端依赖并构建（相对路径 /api）'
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
  if (-not (Test-Path -LiteralPath $index)) {
    Fail '前端构建未生成 dist/index.html'
  }
}

function Download-LinuxWheels {
  param(
    [string]$Repo,
    [string]$WheelDir,
    [string]$PythonVersion,
    [string]$Platform,
    [string]$PythonExe
  )

  $req = Join-Path $Repo 'dashboard_api\requirements.txt'
  if (-not (Test-Path -LiteralPath $req)) { Fail '缺少 dashboard_api/requirements.txt' }
  if (Test-Path -LiteralPath $WheelDir) { Remove-Item -LiteralPath $WheelDir -Recurse -Force }
  New-Item -ItemType Directory -Force -Path $WheelDir | Out-Null

  Write-Step "下载适配 Linux / Python $PythonVersion 的离线轮子（$Platform）"
  # Use Windows Python only as a downloader. Target ABI matches Ubuntu 3.12.3 board runtime.
  $pipArgs = @(
    '-m', 'pip', 'download',
    '-r', $req,
    '-d', $WheelDir,
    '--python-version', $PythonVersion,
    '--platform', $Platform,
    '--implementation', 'cp',
    '--abi', "cp$($PythonVersion.Replace('.', ''))",
    '--only-binary=:all:'
  )
  & $PythonExe @pipArgs
  if ($LASTEXITCODE -ne 0) {
    Fail 'pip download 失败。请确认本机可访问 PyPI，且依赖均有 manylinux cp312 轮子。'
  }
  $count = @(Get-ChildItem -LiteralPath $WheelDir -File).Count
  if ($count -lt 1) { Fail 'python-wheels 目录为空' }
  Write-Host "已下载 $count 个离线包文件"
}

function New-ReleasePackage {
  param(
    [string]$Repo,
    [string]$OutRoot,
    [string]$FullSha,
    [string]$ShortSha,
    [string]$PythonVersion,
    [string]$Platform,
    [string]$WheelDir
  )

  $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
  $name = "nqd-release-$stamp-$ShortSha"
  $stage = Join-Path $OutRoot $name
  if (Test-Path -LiteralPath $stage) { Fail "发布目录已存在：$stage" }

  Write-Step "组装发布目录 $stage"
  New-Item -ItemType Directory -Force -Path $stage | Out-Null
  New-Item -ItemType Directory -Force -Path (Join-Path $stage 'nuclear-quality-dashboard') | Out-Null
  New-Item -ItemType Directory -Force -Path (Join-Path $stage 'deploy') | Out-Null

  Copy-Item -Recurse -Force (Join-Path $Repo 'dashboard_api') (Join-Path $stage 'dashboard_api')
  Get-ChildItem -LiteralPath (Join-Path $stage 'dashboard_api') -Recurse -Directory -Filter '__pycache__' |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

  Copy-Item -Recurse -Force (Join-Path $Repo 'nuclear-quality-dashboard\dist') (Join-Path $stage 'nuclear-quality-dashboard\dist')

  $deployFiles = @(
    'nuclear-quality-dashboard-api.service',
    'nuclear-quality-dashboard.nginx.conf',
    'update-linux-offline.sh',
    'update-linux.conf.example',
    'update-linux.sh',
    'offline-windows.conf.example.ps1',
    'deploy-nqd-windows.ps1'
  )
  foreach ($file in $deployFiles) {
    $src = Join-Path $Repo "deploy\$file"
    if (Test-Path -LiteralPath $src) {
      Copy-Item -Force $src (Join-Path $stage "deploy\$file")
    }
  }
  if (-not (Test-Path -LiteralPath (Join-Path $stage 'deploy\update-linux-offline.sh'))) {
    Fail '发布包缺少 update-linux-offline.sh'
  }

  Copy-Item -Recurse -Force $WheelDir (Join-Path $stage 'python-wheels')

  # Hard guarantee: never package local business data or env secrets.
  foreach ($forbidden in @('data', '.venv', 'node_modules', '.env')) {
    $bad = Join-Path $stage $forbidden
    if (Test-Path -LiteralPath $bad) {
      Remove-Item -LiteralPath $bad -Recurse -Force
      Write-Warning "已从发布包移除 $forbidden"
    }
  }
  Get-ChildItem -LiteralPath $stage -Recurse -File -Include *.db,*.sqlite,*.sqlite3,*.env,*token*,*password* -ErrorAction SilentlyContinue |
    ForEach-Object {
      Write-Warning "已从发布包移除可疑文件：$($_.FullName)"
      Remove-Item -LiteralPath $_.FullName -Force
    }

  $meta = [ordered]@{
    name           = 'nuclear-quality-dashboard'
    revision       = $ShortSha
    commit         = $FullSha
    python_target  = $PythonVersion
    pip_platform   = $Platform
    built_at       = (Get-Date).ToString('o')
    built_on       = $env:COMPUTERNAME
    api_base_path  = '/api'
    notes          = 'Offline package for update-linux-offline.sh; does not include data/ or credentials.'
  }
  $metaPath = Join-Path $stage 'META.json'
  $meta | ConvertTo-Json | Set-Content -LiteralPath $metaPath -Encoding UTF8

  $tgz = Join-Path $OutRoot "$name.tgz"
  if (Test-Path -LiteralPath $tgz) { Remove-Item -LiteralPath $tgz -Force }

  Write-Step "打包 $tgz"
  # Prefer tar (Windows 10+); package top-level folder for clearer extract layout.
  Require-Command tar
  Push-Location $OutRoot
  try {
    & tar -czf $tgz $name
    if ($LASTEXITCODE -ne 0) { Fail 'tar 打包失败' }
  } finally {
    Pop-Location
  }

  return [pscustomobject]@{
    StageDir    = $stage
    PackagePath = $tgz
    PackageName = "$name.tgz"
    ReleaseName = $name
  }
}

function Get-NqdSshExtraArgs {
  # Optional array from config, e.g. @('-i', 'C:\Users\you\.ssh\id_ed25519') for pubkey.
  # Never inject BatchMode=yes or PreferredAuthentications=publickey here.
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

function Publish-ToUbuntu {
  param(
    [string]$PackagePath,
    [string]$PackageName,
    [string]$OfflineScriptPath,
    [string]$SshHost,
    [string]$SshUser,
    [string]$RemoteDir,
    [string]$SshExe,
    [string]$ScpExe,
    [switch]$SkipUpdate,
    [bool]$RequestTty = $true
  )

  $remotePackage = "$RemoteDir/$PackageName"
  $remoteScript = "$RemoteDir/update-linux-offline.sh"
  $target = "${SshUser}@${SshHost}"
  $extraArgs = Get-NqdSshExtraArgs

  Write-Host '远程步骤支持交互式 SSH 密码；若未配置公钥，请在提示时输入 zns 密码（不会写入脚本或配置）。' -ForegroundColor Yellow
  if ($RequestTty -and -not $SkipUpdate) {
    Write-Host '随后 SSH 会分配伪终端以便交互输入 sudo 密码（不要求免密 sudo；公钥/免密为可选项）。' -ForegroundColor Yellow
  }

  Write-Step "SCP 上传发布包到 ${target}:$remotePackage"
  & $ScpExe @extraArgs $PackagePath "${target}:$remotePackage"
  if ($LASTEXITCODE -ne 0) {
    Fail 'scp 上传发布包失败（可使用交互式 SSH 密码或可选公钥；勿把口令写入配置或源码）'
  }

  Write-Step "SCP 上传离线更新脚本到 ${target}:$remoteScript"
  & $ScpExe @extraArgs $OfflineScriptPath "${target}:$remoteScript"
  if ($LASTEXITCODE -ne 0) { Fail 'scp 上传 update-linux-offline.sh 失败' }

  if ($SkipUpdate) {
    Write-Host "已上传。请在服务器执行：sudo bash $remoteScript $remotePackage"
    return
  }

  Write-Step 'SSH 调用 Linux 离线更新脚本（可交互输入 sudo 密码）'
  # -tt: allocate a TTY so remote sudo can prompt for a password. Do not use BatchMode.
  # Pubkey users / NOPASSWD sudo still work with the same command.
  $sshArgs = @()
  if ($RequestTty) { $sshArgs += '-tt' }
  $sshArgs += $extraArgs
  $sshArgs += @($target, "sudo bash $remoteScript $remotePackage")
  & $SshExe @sshArgs
  if ($LASTEXITCODE -ne 0) {
    Fail '远程离线更新失败。可再次 SSH 登录后查看失败步骤；代码可用 releases/previous-* 恢复，数据库仅在有迁移备份时从 /srv/nuclear-quality-dashboard/backups 手工恢复。'
  }
}

# ---- main ----
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoFromScript = Split-Path -Parent $scriptDir

if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
  $defaultConfig = 'D:\NQD-Deploy\offline-windows.conf.ps1'
  if (Test-Path -LiteralPath $defaultConfig) {
    $ConfigPath = $defaultConfig
  } elseif (Test-Path -LiteralPath (Join-Path $repoFromScript 'deploy\offline-windows.conf.ps1')) {
    $ConfigPath = Join-Path $repoFromScript 'deploy\offline-windows.conf.ps1'
  } else {
    Fail "请用 -ConfigPath 指定配置，或将示例复制为 D:\NQD-Deploy\offline-windows.conf.ps1"
  }
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
  Fail "配置文件不存在：$ConfigPath。请复制 deploy/offline-windows.conf.example.ps1 到例如 D:\NQD-Deploy\offline-windows.conf.ps1 后填写。"
}
# Dot-source at script scope so config variables are visible to the rest of this script.
. $ConfigPath
Assert-ConfigValue 'NqdWorkRoot' $NqdWorkRoot
Assert-ConfigValue 'NqdRepoUrl' $NqdRepoUrl
Assert-ConfigValue 'NqdRepoDirName' $NqdRepoDirName
Assert-ConfigValue 'NqdBranch' $NqdBranch
Assert-ConfigValue 'NqdPythonVersion' $NqdPythonVersion
Assert-ConfigValue 'NqdPipPlatform' $NqdPipPlatform
Assert-ConfigValue 'NqdSshHost' $NqdSshHost
Assert-ConfigValue 'NqdSshUser' $NqdSshUser
Assert-ConfigValue 'NqdRemotePackageDir' $NqdRemotePackageDir
if (-not (Get-Variable -Name NqdSshExe -ErrorAction SilentlyContinue) -or [string]::IsNullOrWhiteSpace($NqdSshExe)) { $NqdSshExe = 'ssh' }
if (-not (Get-Variable -Name NqdScpExe -ErrorAction SilentlyContinue) -or [string]::IsNullOrWhiteSpace($NqdScpExe)) { $NqdScpExe = 'scp' }
if (-not (Get-Variable -Name NqdCommit -ErrorAction SilentlyContinue)) { $NqdCommit = '' }
# Default true: allocate TTY for interactive sudo password. Set false only when remote sudo is NOPASSWD.
if (-not (Get-Variable -Name NqdSshRequestTty -ErrorAction SilentlyContinue)) { $NqdSshRequestTty = $true }
elseif ($null -eq $NqdSshRequestTty) { $NqdSshRequestTty = $true }

# Environment overrides (credentials still must not be written into the package).
if ($env:NQD_SSH_HOST) { $NqdSshHost = $env:NQD_SSH_HOST }
if ($env:NQD_SSH_USER) { $NqdSshUser = $env:NQD_SSH_USER }
if ($env:NQD_WORK_ROOT) { $NqdWorkRoot = $env:NQD_WORK_ROOT }
if (-not [string]::IsNullOrWhiteSpace($Commit)) { $NqdCommit = $Commit }

Require-Command git
Require-Command npm
Require-Command tar
$pythonExe = Get-PythonLauncher
Require-Command $NqdSshExe
Require-Command $NqdScpExe

New-Item -ItemType Directory -Force -Path $NqdWorkRoot | Out-Null
$packagesRoot = Join-Path $NqdWorkRoot 'packages'
$wheelsRoot = Join-Path $NqdWorkRoot 'wheelhouse-linux-cp312'
New-Item -ItemType Directory -Force -Path $packagesRoot | Out-Null

Ensure-Repo -Root $NqdWorkRoot -Url $NqdRepoUrl -DirName $NqdRepoDirName -Branch $NqdBranch -WantCommit $NqdCommit -NoFetch:$SkipFetch
Build-Frontend -Repo $RepoPath
Download-LinuxWheels -Repo $RepoPath -WheelDir $wheelsRoot -PythonVersion $NqdPythonVersion -Platform $NqdPipPlatform -PythonExe $pythonExe
$built = New-ReleasePackage -Repo $RepoPath -OutRoot $packagesRoot -FullSha $FullSha -ShortSha $ShortSha -PythonVersion $NqdPythonVersion -Platform $NqdPipPlatform -WheelDir $wheelsRoot

Write-Host ""
Write-Host "发布包已生成：" -ForegroundColor Green
Write-Host "  $($built.PackagePath)"
Write-Host "  提交 $FullSha"

if ($PackageOnly) {
  Write-Host '已按 -PackageOnly 结束（未上传）。'
  exit 0
}

$offlineScript = Join-Path $RepoPath 'deploy\update-linux-offline.sh'
Publish-ToUbuntu `
  -PackagePath $built.PackagePath `
  -PackageName $built.PackageName `
  -OfflineScriptPath $offlineScript `
  -SshHost $NqdSshHost `
  -SshUser $NqdSshUser `
  -RemoteDir $NqdRemotePackageDir `
  -SshExe $NqdSshExe `
  -ScpExe $NqdScpExe `
  -SkipUpdate:$SkipRemoteUpdate `
  -RequestTty:([bool]$NqdSshRequestTty)

Write-Host ""
Write-Host 'Windows 离线发布流程完成。线上 data/ 与 /etc/nuclear-quality-dashboard.env 不应被本流程覆盖。' -ForegroundColor Green
Write-Host '同事仍可在服务器 Git 检出目录执行：sudo ./deploy/update-linux.sh'
