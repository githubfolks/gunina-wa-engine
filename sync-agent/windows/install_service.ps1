# Silent Windows Service Installer for Gunina TallyPrime Sync Agent
# Requires Administrator privileges and NSSM (Non-Sucking Service Manager) in PATH.
param(
    [string]$ServiceName = "GuninaTallySyncAgent",
    [string]$InstallDir = "C:\ProgramData\GuninaTallySyncAgent",
    [string]$PythonExe = "python.exe"
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $InstallDir)) {
    New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
}

Write-Host "Installing Windows Service '$ServiceName' in $InstallDir..."
nssm install $ServiceName $PythonExe "-m agent.runner"
nssm set $ServiceName AppDirectory $InstallDir
nssm set $ServiceName Start SERVICE_AUTO_START
nssm set $ServiceName AppStdout "$InstallDir\logs\stdout.log"
nssm set $ServiceName AppStderr "$InstallDir\logs\stderr.log"
nssm set $ServiceName AppRotateFiles 1
nssm set $ServiceName AppRotateBytes 5242880
nssm start $ServiceName

Write-Host "Service '$ServiceName' installed and started (auto-starts on Windows reboot)."
