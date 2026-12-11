# Sets up pin sync for the Session Usage plugin on Windows: installs Google Drive for desktop if needed,
# creates "My Drive\<folder>" and points the plugin at it.
param(
    [string]$FolderName = "Antigravity",
    [string]$LocalFolder = "",
    [int]$WaitSeconds = 600,
    [switch]$Off,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
$PluginName = "session-usage"

function Write-Log {
    param([string]$Message)
    Write-Host "[session-usage] $Message"
}

function Fail {
    param([string]$Message)
    Write-Host "[session-usage] ERROR: $Message" -ForegroundColor Red
    exit 1
}

function Show-Usage {
    @"
Usage: powershell -ExecutionPolicy Bypass -File setup-pin-sync.ps1 [OPTIONS]

Sets up pin sync for the Session Usage plugin through Google Drive on Windows:
  1. installs Google Drive for desktop (winget) if it is missing,
  2. waits for you to sign in to Google Drive,
  3. creates "My Drive\$FolderName",
  4. turns pin sync on in the plugin.
Run the matching script on your other devices (setup-pin-sync.sh, setup-pin-sync-macos.sh)
with the same folder name.

Options:
  -FolderName <name>   Drive folder to sync through (default: Antigravity)
  -LocalFolder <dir>   Skip Google Drive: use a folder that is already synced (Dropbox, OneDrive...)
  -Off                 Turn pin sync off (Drive files are kept)
  -Help                Show this help message

Examples:
  powershell -ExecutionPolicy Bypass -File setup-pin-sync.ps1
  powershell -ExecutionPolicy Bypass -File setup-pin-sync.ps1 -LocalFolder "`$env:USERPROFILE\OneDrive\Antigravity"
  powershell -ExecutionPolicy Bypass -File setup-pin-sync.ps1 -Off
"@
}

if ($Help) { Show-Usage; exit 0 }
if ($FolderName -match '[\\/:*?"<>|]') { Fail "-FolderName must be a single folder name, not a path." }

# The plugin's server sets the folder, so the path is checked the same way as in the dashboard.
$UserHome = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
# Prefer a copy with its own .venv (the installed plugin): a plain clone has no MCP SDK to import.
$Candidates = @((Join-Path $UserHome ".gemini\config\plugins\$PluginName"), $PSScriptRoot) | Where-Object { $_ -and (Test-Path (Join-Path $_ "server.py")) }
$PluginDir = $Candidates | Where-Object { Test-Path (Join-Path $_ ".venv\Scripts\python.exe") } | Select-Object -First 1
if ($PluginDir) {
    $PluginPy = Join-Path $PluginDir ".venv\Scripts\python.exe"
} else {
    $PluginDir = $Candidates | Select-Object -First 1
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $PluginDir -or -not $cmd) { Fail "Session Usage plugin not found. Install it first (install.ps1)." }
    $PluginPy = $cmd.Source
}

function Set-PluginFolder {
    param([string]$Folder)
    # Windows PowerShell turns a native program's stderr into errors; don't let a warning stop the script.
    $ErrorActionPreference = "Continue"
    # Python writes to a pipe in the ANSI code page and fails on a path like "Drive của tôi": use UTF-8 both ways.
    $env:PYTHONIOENCODING = "utf-8"
    $consoleEncoding = [Console]::OutputEncoding
    try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
    # "--opt=value" keeps an empty value: Windows PowerShell drops empty arguments to native programs.
    $output = & $PluginPy (Join-Path $PluginDir "server.py") "--set-pin-sync-folder=$Folder" 2>&1
    $code = $LASTEXITCODE
    try { [Console]::OutputEncoding = $consoleEncoding } catch { }
    $output | ForEach-Object { Write-Log "$_" }
    return ($code -eq 0)
}

if ($Off) {
    [void](Set-PluginFolder "")
    Write-Log "Pin sync is off. Your Drive folder and its files were left as they are."
    exit 0
}

if ($LocalFolder) {
    New-Item -ItemType Directory -Force -Path $LocalFolder | Out-Null
    $full = (Resolve-Path $LocalFolder).Path
    if (-not (Set-PluginFolder $full)) { Fail "The plugin did not accept $full." }
    Write-Log "Done. Use the same synced folder on your other devices."
    exit 0
}

# ---------- 1. Google Drive for desktop ----------
$DriveRoot = Join-Path $env:ProgramFiles "Google\Drive File Stream"
function Find-DriveExe {
    Get-ChildItem -Path $DriveRoot -Filter "GoogleDriveFS.exe" -Recurse -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
}
$DriveExe = Find-DriveExe
if (-not $DriveExe) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Log "Installing Google Drive for desktop with winget (Windows may ask for permission)..."
        winget install --id Google.GoogleDrive -e --accept-package-agreements --accept-source-agreements
        $DriveExe = Find-DriveExe
    }
    if (-not $DriveExe) {
        Start-Process "https://www.google.com/drive/download/"
        Fail "Install Google Drive for desktop from the page that just opened, then run this script again."
    }
}
if (-not (Get-Process -Name "GoogleDriveFS" -ErrorAction SilentlyContinue)) {
    Start-Process $DriveExe.FullName
}

# ---------- 2. Signed-in Drive ----------
function Find-DriveRoot {
    # Google Drive's virtual drive (G: by default) is labelled "Google Drive"; Get-Volume may not list it.
    $drives = @([System.IO.DriveInfo]::GetDrives() | Where-Object { $_.IsReady })
    $byLabel = $drives | Where-Object { $_.VolumeLabel -eq "Google Drive" } | Select-Object -First 1
    if ($byLabel) { return $byLabel.RootDirectory.FullName }
    $byFolder = $drives | Where-Object { Test-Path (Join-Path $_.RootDirectory.FullName "My Drive") } | Select-Object -First 1
    if ($byFolder) { return $byFolder.RootDirectory.FullName }
    return $null
}
Write-Log "Waiting for Google Drive: sign in from its tray icon if it asks (up to $([int]($WaitSeconds / 60)) minutes)..."
$DriveLetter = $null
for ($i = 0; $i -lt $WaitSeconds; $i++) {
    $DriveLetter = Find-DriveRoot
    if ($DriveLetter) { break }
    Start-Sleep -Seconds 1
}
if (-not $DriveLetter) {
    Fail "Google Drive did not show up as a drive. Sign in to Google Drive (or, if it is set to a folder instead of a drive letter, run again with -LocalFolder `"<My Drive path>\$FolderName`")."
}

# "My Drive" is translated to the language of Google Drive: take the one folder that isn't a known other.
$MyDrive = Join-Path $DriveLetter "My Drive"
if (-not (Test-Path $MyDrive)) {
    $skip = @("Shared drives", "Other computers", "`$RECYCLE.BIN", "System Volume Information")
    $candidates = @(Get-ChildItem -Path $DriveLetter -Directory -Force -ErrorAction SilentlyContinue |
        Where-Object { $skip -notcontains $_.Name -and -not $_.Name.StartsWith(".") })
    if ($candidates.Count -eq 1) {
        $MyDrive = $candidates[0].FullName
    } else {
        Fail "Can't tell which folder on $DriveLetter is My Drive. Run again with -LocalFolder `"<My Drive path>\$FolderName`"."
    }
}

# ---------- 3. Drive folder ----------
$Target = Join-Path $MyDrive $FolderName
if (Test-Path $Target) {
    Write-Log "Using the existing folder '$Target'."
} else {
    Write-Log "Creating '$Target'..."
    New-Item -ItemType Directory -Force -Path $Target | Out-Null
}

# ---------- 4. Plugin ----------
if (-not (Set-PluginFolder $Target)) { Fail "The plugin did not accept $Target." }

Write-Host ""
Write-Log "Pin sync is set up."
Write-Host "Local folder:  $Target"
Write-Host ""
Write-Host "Keep Google Drive running (it starts at sign-in by default)."
Write-Host "On your other devices, run setup-pin-sync.sh or setup-pin-sync-macos.sh"
Write-Host "with the same Google account and folder name (`"$FolderName`")."
