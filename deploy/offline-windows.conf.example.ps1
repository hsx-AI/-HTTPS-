# Copy to a machine-local path outside the git repo, for example:
#   D:\NQD-Deploy\offline-windows.conf.ps1
# Do NOT put SSH passwords, sudo passwords, tokens, or private keys in this file or in the release package.
# Keep this file UTF-8 with BOM so Windows PowerShell 5.1 can parse non-ASCII comments reliably.

# Separate work root from the AI bid-evaluation deploy directory.
$NqdWorkRoot = 'D:\NQD-Deploy'

# Public repository; clone/fetch does not require a colleague login for a public repo.
$NqdRepoUrl = 'https://github.com/hsx-AI/-HTTPS-.git'
$NqdRepoDirName = 'nuclear-quality-dashboard-src'
$NqdBranch = 'main'

# Optional pin; empty means current origin/<branch> after fetch.
$NqdCommit = ''

# Target Ubuntu Python for offline wheels (confirmed on nuclear board: 3.12.3).
$NqdPythonVersion = '3.12'
$NqdPipPlatform = 'manylinux2014_x86_64'

# Remote host for SCP/SSH.
# Default auth: interactive password prompts for SSH and sudo (type at the console when asked).
# Optional: pubkey via ssh-agent / ~/.ssh/config, or set $NqdSshExtraArgs = @('-i', 'C:\path\to\id_ed25519').
# Optional: NOPASSWD sudo on the server; not required. Never embed passwords here.
$NqdSshHost = '10.32.116.87'
$NqdSshUser = 'zns'
$NqdRemotePackageDir = '/tmp'

# Allocate a TTY for remote sudo password prompts. Keep $true for interactive sudo.
# Set $false only if the server already allows passwordless sudo for this user.
$NqdSshRequestTty = $true

# Optional extra ssh/scp args (pubkey path, JumpHost, etc.). Do not add BatchMode=yes.
$NqdSshExtraArgs = @()

# Optional absolute path to ssh.exe / scp.exe if not on PATH.
$NqdSshExe = 'ssh'
$NqdScpExe = 'scp'
