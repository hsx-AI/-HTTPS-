# Offline deploy V2 config example.
# First-time: copy to D:\NQD-Deploy\offline-windows.conf.ps1 (or keep your existing file).
# V2 reads the existing V1 keys and adds optional V2 keys with defaults.
# Keep UTF-8 with BOM for Windows PowerShell 5.1.
# Never put SSH passwords, sudo passwords, tokens, or private keys in this file.

# Nuclear-only Windows work root (leaf name must be NQD-Deploy). Do not point at other projects.
$NqdWorkRoot = 'D:\NQD-Deploy'

# Public repository.
$NqdRepoUrl = 'https://github.com/hsx-AI/-HTTPS-.git'
$NqdRepoDirName = 'nuclear-quality-dashboard-src'
$NqdBranch = 'main'
$NqdCommit = ''

# Target Ubuntu Python for offline wheels (confirmed: 3.12.3).
$NqdPythonVersion = '3.12'
$NqdPipPlatform = 'manylinux2014_x86_64'
$NqdPipAbi = 'cp312'

# WSL2 distro and isolated Python 3.12 (do not reuse AI bid-eval 3.11 env).
$NqdWslDistro = 'Ubuntu-24.04'
$NqdWslPython = '/usr/bin/python3.12'
$NqdWslVenvDir = '/mnt/d/NQD-Deploy/wsl-python312/nqd-wheel-venv'
# Optional: path to an existing uv binary inside WSL (default: ~/.local/bin/uv etc.).
# Used only to bootstrap pip/setuptools/wheel into the nuclear venv when missing.
# uv cache: D:\NQD-Deploy\uv-cache. Persistent wheels: D:\NQD-Deploy\wheelhouse-linux-cp312 (never wiped).
# Per-release selected wheels: D:\NQD-Deploy\wheel-release\nqd-wheels-<stamp> (packaged only).
# $NqdWslUvBin = '/home/zhuziqing/.local/bin/uv'
# Field-verified pip download defaults (isolated; does not edit global pip.conf):
# $NqdPipTimeout = '60'
# $NqdPipRetries = '2'
# $NqdPipIndexUrl = 'https://pypi.org/simple'

# Remote host. Interactive SSH/sudo passwords by default; never embed secrets here.
$NqdSshHost = '10.32.116.87'
$NqdSshUser = 'zns'
# Nuclear-only remote workspace under the SSH user home (NOT production /srv tree).
# Production stays 750 nuclear-dashboard; zns uploads here then sudo applies.
$NqdRemoteDeployRoot = '/home/zns/nqd-deploy'
$NqdRemotePackageDir = '/home/zns/nqd-deploy/inbox'

$NqdSshRequestTty = $true
$NqdSshExtraArgs = @()
$NqdSshExe = 'ssh'
$NqdScpExe = 'scp'
