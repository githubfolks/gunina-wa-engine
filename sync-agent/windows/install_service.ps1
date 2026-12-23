# Silent Windows Service Installer for Gunina TallyPrime Sync Agent
# Requires Administrator privileges and NSSM (Non-Sucking Service Manager) in PATH.
# See docs/TALLY_SYNC_AGENT_SETUP.md for the full setup procedure.
param(
    [string]$ServiceName = "GuninaTallySyncAgent",
    [string]$InstallDir = "C:\ProgramData\GuninaTallySyncAgent",
    # Defaults to the virtual environment created by `uv sync` in the install folder,
    # which has the agent's dependencies; the system python.exe does not.
    [string]$PythonExe = ""
)

$ErrorActionPreference = "Stop"

if (-not $PythonExe) {
    $PythonExe = Join-Path $InstallDir ".venv\Scripts\python.exe"
}
if (-not (Test-Path $PythonExe)) {
    throw "Python not found at '$PythonExe'. Run 'uv sync --no-dev' in $InstallDir first."
}
if (-not (Test-Path (Join-Path $InstallDir "agent\runner.py"))) {
    throw "Agent code not found in $InstallDir (expected agent\runner.py)."
}
if (-not (Test-Path (Join-Path $InstallDir ".env"))) {
    throw "Configuration file $InstallDir\.env is missing. Copy .env.example to .env and fill it in."
}
if (-not (Get-Command nssm -ErrorAction SilentlyContinue)) {
    throw "NSSM is not installed or not on PATH."
}

# NSSM does not create log folders; the service fails to start without this one.
New-Item -ItemType Directory -Path (Join-Path $InstallDir "logs") -Force | Out-Null

Write-Host "Installing Windows Service '$ServiceName' from $InstallDir..."
nssm install $ServiceName $PythonExe "-m agent.runner"
nssm set $ServiceName AppDirectory $InstallDir
nssm set $ServiceName Start SERVICE_AUTO_START
nssm set $ServiceName AppStdout "$InstallDir\logs\stdout.log"
nssm set $ServiceName AppStderr "$InstallDir\logs\stderr.log"
nssm set $ServiceName AppRotateFiles 1
nssm set $ServiceName AppRotateBytes 5242880
nssm start $ServiceName

Write-Host "Service '$ServiceName' installed and started (auto-starts on Windows reboot)."
