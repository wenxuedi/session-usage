# Installs Session Usage into Antigravity IDE on Windows.
#   install.cmd                 finds the IDE by itself (double-click works too)
#   install.cmd "<IDE folder>"  for an IDE in an unusual place
param([string]$IdeFolder = '')

function Fail($Message) { Write-Host "Error: $Message" -ForegroundColor Red; exit 1 }

$vsix = Join-Path $PSScriptRoot 'session-usage.vsix'
if (-not (Test-Path -LiteralPath $vsix)) { Fail 'session-usage.vsix is missing next to this script.' }

# The antigravity-ide command inside an IDE folder, if it is there.
function Get-IdeCommand($Folder) {
    if (-not $Folder) { return }
    $file = Join-Path (Join-Path $Folder 'bin') 'antigravity-ide.cmd'
    if (Test-Path -LiteralPath $file) { $file }
}

function Find-Ide {
    $onPath = Get-Command 'antigravity-ide.cmd' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($onPath) { return $onPath.Source }
    $folders = @()
    if ($env:LOCALAPPDATA) { $folders += Join-Path (Join-Path $env:LOCALAPPDATA 'Programs') 'Antigravity IDE' }
    if ($env:ProgramFiles) { $folders += Join-Path $env:ProgramFiles 'Antigravity IDE' }
    # Windows remembers the folder chosen in the installer.
    foreach ($root in 'HKCU:', 'HKLM:') {
        $folders += Get-ItemProperty "$root\Software\Microsoft\Windows\CurrentVersion\Uninstall\*" -ErrorAction SilentlyContinue |
            Where-Object { $_.DisplayName -like 'Antigravity IDE*' } | ForEach-Object { $_.InstallLocation }
    }
    foreach ($folder in $folders) {
        $found = Get-IdeCommand $folder
        if ($found) { return $found }
    }
}

if ($IdeFolder) {
    $ide = Get-IdeCommand $IdeFolder
    if (-not $ide) { Fail "Antigravity IDE is not in $IdeFolder" }
} else {
    $ide = Find-Ide
    if (-not $ide) { Fail 'Antigravity IDE was not found. Give its folder: install.cmd "C:\path\to\Antigravity IDE"' }
}

Write-Host "Installing into $ide"
& $ide --install-extension $vsix --force
if ($LASTEXITCODE -ne 0) { Fail 'the IDE could not install the extension.' }

# The "python" that comes with Windows only opens the Microsoft Store; it fails this check too.
$pythonOk = $false
if (Get-Command python -CommandType Application -ErrorAction SilentlyContinue) {
    & python -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>$null
    $pythonOk = $LASTEXITCODE -eq 0
}
if (-not $pythonOk) {
    Write-Host ''
    Write-Host 'Python 3.10 or newer is also needed, and "python" is missing or older.' -ForegroundColor Yellow
    Write-Host 'Install it from python.org with "Add python.exe to PATH" ticked, or set "sessionUsage.pythonPath" in the IDE.'
}
Write-Host ''
Write-Host 'Done. If the buttons are not above the chat yet, run "Developer: Reload Window" in the IDE.'
exit 0
