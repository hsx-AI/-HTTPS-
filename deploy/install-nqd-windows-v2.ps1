#Requires -Version 5.1
<#
.SYNOPSIS
  First-time Windows setup for offline deploy V2.

.DESCRIPTION
  Creates D:\NQD-Deploy layout, clones/fetches the public repo, installs the fixed
  entry D:\NQD-Deploy\scripts\deploy-nqd.ps1, and checks WSL Ubuntu-24.04 + Python 3.12.
  Does not modify any AI bid-evaluation environment.
  Daily deploy afterwards:
    & "D:\NQD-Deploy\scripts\deploy-nqd.ps1"
#>
[CmdletBinding()]
param(
  [string]$WorkRoot = 'D:\NQD-Deploy',
  [string]$RepoUrl = 'https://github.com/hsx-AI/-HTTPS-.git',
  [string]$RepoDirName = 'nuclear-quality-dashboard-src',
  [string]$Branch = 'main',
  [string]$WslDistro = 'Ubuntu-24.04'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Fail([string]$Message) { throw "NQD V2 首次接入失败：$Message" }
function Step([string]$Message) { Write-Host ""; Write-Host "==> $Message" -ForegroundColor Cyan }

foreach ($name in @('git', 'npm', 'ssh', 'scp', 'tar', 'wsl')) {
  if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
    Fail "缺少命令：$name"
  }
}

Step "创建工作区 $WorkRoot"
New-Item -ItemType Directory -Force -Path $WorkRoot | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $WorkRoot 'scripts') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $WorkRoot 'packages') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $WorkRoot 'logs') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $WorkRoot 'wheelhouse-linux-cp312') | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $WorkRoot 'wsl-python312') | Out-Null

$repo = Join-Path $WorkRoot $RepoDirName
if (-not (Test-Path -LiteralPath (Join-Path $repo '.git'))) {
  Step "克隆 $RepoUrl -> $repo"
  & git clone --branch $Branch $RepoUrl $repo
  if ($LASTEXITCODE -ne 0) { Fail 'git clone 失败' }
} else {
  Step '仓库已存在，执行 fetch（不 force checkout）'
  & git -C $repo fetch origin $Branch
  if ($LASTEXITCODE -ne 0) { Fail 'git fetch 失败' }
}

$configPath = Join-Path $WorkRoot 'offline-windows.conf.ps1'
if (-not (Test-Path -LiteralPath $configPath)) {
  $exampleV2 = Join-Path $repo 'deploy\offline-windows-v2.conf.example.ps1'
  $exampleV1 = Join-Path $repo 'deploy\offline-windows.conf.example.ps1'
  if (Test-Path -LiteralPath $exampleV2) {
    Copy-Item -LiteralPath $exampleV2 -Destination $configPath
  } elseif (Test-Path -LiteralPath $exampleV1) {
    Copy-Item -LiteralPath $exampleV1 -Destination $configPath
  } else {
    Fail '缺少配置示例'
  }
  Write-Host "已创建配置：$configPath（请按需核对主机/路径；不要写入密码）" -ForegroundColor Yellow
} else {
  Write-Host "保留已有配置：$configPath" -ForegroundColor Green
}

Step '安装固定入口 scripts\deploy-nqd.ps1'
$entrySrc = Join-Path $repo 'deploy\nqd-windows-entry\deploy-nqd.ps1'
$entryDst = Join-Path $WorkRoot 'scripts\deploy-nqd.ps1'
if (-not (Test-Path -LiteralPath $entrySrc)) { Fail "缺少 $entrySrc" }
Copy-Item -LiteralPath $entrySrc -Destination $entryDst -Force

Step "检查 WSL 发行版 $WslDistro"
& wsl -l -q | Out-String | ForEach-Object { $_ } | Out-Null
$distros = & wsl -l -q
$distroOk = $false
foreach ($line in $distros) {
  $name = ($line -replace '\u0000', '').Trim()
  if ($name -eq $WslDistro) { $distroOk = $true }
}
if (-not $distroOk) {
  Fail "未找到 WSL 发行版 $WslDistro。请先安装该发行版；不要重装/改默认 Python 以迁就其他项目。"
}

Step '检查 WSL 内独立 Python 3.12'
$pyCheck = & wsl -d $WslDistro -- bash -lc '/usr/bin/python3.12 -c "import sys; print(\"%d.%d.%d\" % sys.version_info[:3])"'
if ($LASTEXITCODE -ne 0) {
  Fail 'WSL 中 /usr/bin/python3.12 不可用。请在该发行版安装 python3.12，禁止改动 AI 评标的 Python 3.11 环境。'
}
Write-Host "WSL Python: $pyCheck"

Write-Host ""
Write-Host '首次接入完成。以后每次只需：' -ForegroundColor Green
Write-Host '  & "D:\NQD-Deploy\scripts\deploy-nqd.ps1"'
Write-Host '仅预检查：'
Write-Host '  & "D:\NQD-Deploy\scripts\deploy-nqd.ps1" -PreflightOnly'
Write-Host '旧离线入口 deploy\deploy-nqd-windows.ps1 / update-linux-offline.sh 仍保留。'
Write-Host '同事原入口 sudo ./deploy/update-linux.sh 不变。'
