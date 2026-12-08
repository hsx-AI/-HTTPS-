#Requires -Version 5.1
<#
.SYNOPSIS
  First-time Windows setup for offline deploy V2.

.DESCRIPTION
  Creates D:\NQD-Deploy layout, clones/fetches the public repo, installs the fixed
  entry D:\NQD-Deploy\scripts\deploy-nqd.ps1, and checks WSL Ubuntu-24.04 + Python 3.12.
  Does not modify any AI bid-evaluation environment, shared tools, or global Python.
  Daily deploy afterwards:
    & "D:\NQD-Deploy\scripts\deploy-nqd.ps1"
#>
[CmdletBinding()]
param(
  [string]$WorkRoot = 'D:\NQD-Deploy',
  [string]$RepoUrl = 'https://github.com/hsx-AI/-HTTPS-.git',
  [string]$RepoDirName = 'nuclear-quality-dashboard-src',
  [string]$Branch = 'main',
  [string]$WslDistro = 'Ubuntu-24.04',
  [string]$WslPython = '/usr/bin/python3.12',
  [string]$ExpectedPythonPrefix = '3.12'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Fail([string]$Message) { throw "NQD V2 首次接入失败：$Message" }
function Step([string]$Message) { Write-Host ""; Write-Host "==> $Message" -ForegroundColor Cyan }

function Assert-NqdWorkRoot([string]$Root) {
  if ([string]::IsNullOrWhiteSpace($Root)) { Fail 'WorkRoot 为空' }
  if (-not [System.IO.Path]::IsPathRooted($Root)) { Fail "WorkRoot 必须是绝对路径：$Root" }
  $full = [System.IO.Path]::GetFullPath($Root).TrimEnd('\', '/')
  # Positive identity: nuclear Windows work root only (not a shared or foreign project tree).
  $leaf = Split-Path -Leaf $full
  if ($leaf -cne 'NQD-Deploy') {
    Fail "WorkRoot 必须是核电专用目录（叶名 NQD-Deploy），拒绝：$full"
  }
  return $full
}

function Test-NqdWslPython {
  param(
    [Parameter(Mandatory = $true)][string]$Distro,
    [Parameter(Mandatory = $true)][string]$PythonPath,
    [Parameter(Mandatory = $true)][string]$ExpectedPrefix
  )

  # Use --exec (no bash -lc) to avoid nested-quote syntax errors seen on PS 5.1.
  $output = & wsl.exe -d $Distro --exec $PythonPath --version 2>&1
  $code = $LASTEXITCODE
  $text = ($output | Out-String).Trim()

  if ($code -ne 0) {
    $joined = ($text + ' ' + ($output | ForEach-Object { "$_" } | Out-String)).ToLowerInvariant()
    if ($joined -match 'no such file|not found|cannot execute|execv') {
      Fail "WSL($Distro) 中未找到可执行文件 $PythonPath（exit=$code）。请在该发行版安装独立的 Python $ExpectedPrefix；不要改动其他项目的 Python，不要重装 WSL 或改全局默认 Python。输出：$text"
    }
    Fail "WSL($Distro) 调用 $PythonPath --version 失败（exit=$code），更像是调用/环境错误而非版本字符串解析问题。输出：$text"
  }

  if ($text -notmatch 'Python\s+(\d+\.\d+(?:\.\d+)?)') {
    Fail "WSL($Distro) $PythonPath --version 输出无法解析为版本号：$text"
  }
  $ver = $Matches[1]
  if (-not $ver.StartsWith($ExpectedPrefix)) {
    Fail "WSL($Distro) $PythonPath 版本为 $ver，需要 $ExpectedPrefix.x。不要改用或其他项目的解释器。"
  }
  return $ver
}

foreach ($name in @('git', 'npm', 'ssh', 'scp', 'tar', 'wsl')) {
  if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
    Fail "缺少命令：$name"
  }
}

$WorkRoot = Assert-NqdWorkRoot $WorkRoot

Step "创建核电工作区 $WorkRoot"
New-Item -ItemType Directory -Force -Path $WorkRoot | Out-Null
foreach ($sub in @('scripts', 'packages', 'logs', 'wheelhouse-linux-cp312', 'wheel-release', 'uv-cache', 'wsl-python312', 'wsl-run')) {
  New-Item -ItemType Directory -Force -Path (Join-Path $WorkRoot $sub) | Out-Null
}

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
$distros = & wsl.exe -l -q
$distroOk = $false
foreach ($line in $distros) {
  $name = (($line -replace '\u0000', '') + '').Trim()
  if ($name -eq $WslDistro) { $distroOk = $true }
}
if (-not $distroOk) {
  Fail "未找到 WSL 发行版 $WslDistro。请使用已有发行版；不要为迁就本项目重装 WSL 或修改全局默认 Python。"
}

Step "检查 WSL 内独立 Python（--exec $WslPython --version）"
$pyVer = Test-NqdWslPython -Distro $WslDistro -PythonPath $WslPython -ExpectedPrefix $ExpectedPythonPrefix
Write-Host "WSL Python OK: $WslPython -> $pyVer"

Write-Host ""
Write-Host '首次接入完成。以后每次只需：' -ForegroundColor Green
Write-Host '  & "D:\NQD-Deploy\scripts\deploy-nqd.ps1"'
Write-Host '仅预检查：'
Write-Host '  & "D:\NQD-Deploy\scripts\deploy-nqd.ps1" -PreflightOnly'
Write-Host '旧离线入口 deploy\deploy-nqd-windows.ps1 / update-linux-offline.sh 仍保留。'
Write-Host '同事原入口 sudo ./deploy/update-linux.sh 不变。'
