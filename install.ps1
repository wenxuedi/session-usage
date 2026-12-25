[CmdletBinding()]
param(
    [string]$IdeFolder = "",
    [switch]$Plugin,
    [string]$Workspace = "",
    [string]$Python = "",
    [switch]$SystemPython,
    [switch]$Uninstall,
    [switch]$Help
)

$ErrorActionPreference = "Stop"

$PluginName = "session-usage"
$McpSpec = "mcp>=2.0.0"

function Write-Log {
    param([string]$Message)
    Write-Host "[session-usage] $Message"
}

function Fail {
    param([string]$Message)
    [Console]::Error.WriteLine("[session-usage] ERROR: $Message")
    exit 1
}

function Join-Paths {
    param(
        [Parameter(Mandatory = $true)][string]$Base,
        [Parameter(Mandatory = $true)][string[]]$Parts
    )
    $current = $Base
    foreach ($part in $Parts) {
        $current = Join-Path $current $part
    }
    return $current
}

function Normalize-Path {
    param([string]$PathValue)
    $trimmed = $PathValue.TrimEnd('\', '/')
    if (-not $trimmed) {
        return $PathValue
    }
    return [System.IO.Path]::GetFullPath($trimmed).TrimEnd('\', '/')
}

function Show-Usage {
    $scriptName = Split-Path -Leaf $PSCommandPath
    @"
Usage: .\$scriptName [IDE folder]
       .\$scriptName -Plugin [PLUGIN OPTIONS]

Installs the Session Usage extension into Antigravity IDE.
With -Plugin, installs the Session Usage & Telemetry plugin instead, globally to
%USERPROFILE%\.gemini\config\plugins\$PluginName with an isolated Python virtual
environment (.venv) containing $McpSpec.

Plugin options (with -Plugin):
  -Workspace <dir>   Install into <dir>\.agents\plugins\$PluginName instead of global plugins
  -Python <path>     Path to a Python 3.10+ executable (skips auto-discovery)
  -SystemPython      Use 'python -m pip install --user' instead of creating an isolated .venv
  -Uninstall         Remove the installed plugin (honors -Workspace if provided)
  -Help              Show this help message

Examples:
  powershell -ExecutionPolicy Bypass -File .\$scriptName
  powershell -ExecutionPolicy Bypass -File .\$scriptName -Plugin
  powershell -ExecutionPolicy Bypass -File .\$scriptName -Plugin -Workspace C:\projects\my-app
  powershell -ExecutionPolicy Bypass -File .\$scriptName -Plugin -Python "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
  powershell -ExecutionPolicy Bypass -File .\$scriptName -Plugin -Uninstall
"@ | Write-Host
}

function Get-UserHome {
    if ($env:USERPROFILE -and $env:USERPROFILE.Trim()) {
        return $env:USERPROFILE.Trim()
    }
    if ($HOME -and $HOME.Trim()) {
        return $HOME.Trim()
    }
    Fail "Could not determine user home directory (USERPROFILE/HOME not set)."
}

function Refresh-SessionPath {
    $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $parts = New-Object 'System.Collections.Generic.List[string]'

    foreach ($scopePath in @($env:Path, [Environment]::GetEnvironmentVariable("Path", "Machine"), [Environment]::GetEnvironmentVariable("Path", "User"))) {
        if (-not $scopePath) {
            continue
        }
        foreach ($entry in ($scopePath -split ';')) {
            $trimmed = $entry.Trim()
            if ($trimmed -and $seen.Add($trimmed)) {
                $parts.Add($trimmed)
            }
        }
    }

    if ($parts.Count -gt 0) {
        $env:Path = ($parts -join ';')
    }
}

function Test-PythonCandidate {
    param(
        [Parameter(Mandatory = $true)][string]$Exe,
        [string[]]$PrefixArgs = @(),
        [ref]$TooOldRef
    )

    $probeArgs = @()
    if ($PrefixArgs -and $PrefixArgs.Count -gt 0) {
        $probeArgs += $PrefixArgs
    }
    $probeArgs += @("-c", "import sys; print(sys.executable if sys.version_info >= (3, 10) else 'TOO_OLD:' + sys.version.split()[0])")

    $output = & $Exe @probeArgs 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $output) {
        return $null
    }

    $line = ($output | Select-Object -First 1).ToString().Trim()
    if ($line.StartsWith("TOO_OLD:")) {
        if ($TooOldRef -and -not $TooOldRef.Value) {
            $TooOldRef.Value = $line.Substring(8)
        }
        return $null
    }

    if ($line -and (Test-Path -LiteralPath $line -PathType Leaf)) {
        return $line
    }
    return $null
}

function Find-Python {
    param([string]$ExplicitPython = "")

    $tooOldVersion = $null
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"

    try {
        if ($ExplicitPython -and $ExplicitPython.Trim()) {
            $explicitTrimmed = $ExplicitPython.Trim()
            if (-not (Test-Path -LiteralPath $explicitTrimmed -PathType Leaf)) {
                $ErrorActionPreference = $prevPref
                Fail "Specified Python executable not found: $explicitTrimmed"
            }
            $resolved = Test-PythonCandidate -Exe $explicitTrimmed -TooOldRef ([ref]$tooOldVersion)
            if ($resolved) {
                return $resolved
            }
            $ErrorActionPreference = $prevPref
            if ($tooOldVersion) {
                Fail "Specified Python ($explicitTrimmed) is version $tooOldVersion; Python 3.10+ is required."
            }
            Fail "Specified path is not a working Python 3.10+ executable: $explicitTrimmed"
        }

        Refresh-SessionPath

        $pathCandidates = @(
            @{ Cmd = "py"; PrefixArgs = @("-3") },
            @{ Cmd = "python"; PrefixArgs = @() },
            @{ Cmd = "python3"; PrefixArgs = @() }
        )

        foreach ($cand in $pathCandidates) {
            $cmdInfo = Get-Command $cand.Cmd -ErrorAction SilentlyContinue
            if (-not $cmdInfo) {
                continue
            }
            $resolved = Test-PythonCandidate -Exe $cand.Cmd -PrefixArgs $cand.PrefixArgs -TooOldRef ([ref]$tooOldVersion)
            if ($resolved) {
                return $resolved
            }
        }

        $launcherCandidates = @()
        if ($env:LOCALAPPDATA) {
            $launcherCandidates += (Join-Paths $env:LOCALAPPDATA @("Programs", "Python", "Launcher", "py.exe"))
        }
        if ($env:WINDIR) {
            $launcherCandidates += (Join-Path $env:WINDIR "py.exe")
        }
        foreach ($launcher in $launcherCandidates) {
            if (Test-Path -LiteralPath $launcher -PathType Leaf) {
                $resolved = Test-PythonCandidate -Exe $launcher -PrefixArgs @("-3") -TooOldRef ([ref]$tooOldVersion)
                if ($resolved) {
                    return $resolved
                }
            }
        }

        $searchRoots = @()
        if ($env:LOCALAPPDATA) {
            $searchRoots += (Join-Paths $env:LOCALAPPDATA @("Programs", "Python"))
        }
        if ($env:ProgramFiles) {
            $searchRoots += $env:ProgramFiles
        }
        $searchRoots += "C:\"

        foreach ($root in $searchRoots) {
            if (-not $root -or -not (Test-Path -LiteralPath $root -PathType Container)) {
                continue
            }
            $pyDirs = Get-ChildItem -LiteralPath $root -Directory -Filter "Python3*" -ErrorAction SilentlyContinue | Sort-Object Name -Descending
            foreach ($dir in $pyDirs) {
                $exe = Join-Path $dir.FullName "python.exe"
                if (Test-Path -LiteralPath $exe -PathType Leaf) {
                    $resolved = Test-PythonCandidate -Exe $exe -TooOldRef ([ref]$tooOldVersion)
                    if ($resolved) {
                        return $resolved
                    }
                }
            }
        }
    }
    finally {
        $ErrorActionPreference = $prevPref
    }

    if ($tooOldVersion) {
        Fail "Python 3.10+ is required (found: $tooOldVersion). Install Python 3.12 with: winget install -e --id Python.Python.3.12"
    }
    Fail "Python 3.10+ not found. If you just installed Python, open a new PowerShell window or pass -Python <path\to\python.exe>. Otherwise install it with: winget install -e --id Python.Python.3.12"
}

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][string]$Exe,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [string]$FailureMessage = "Command failed"
    )
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) {
        Fail "$FailureMessage (exit code $LASTEXITCODE)"
    }
}

if ($Help) {
    Show-Usage
    exit 0
}

$SourceDir = Normalize-Path (Split-Path -Parent $MyInvocation.MyCommand.Path)

# Without -Plugin only the IDE extension is installed; what follows is for the plugin.
if (-not $Plugin) {
    if ($Workspace -or $Python -or $SystemPython -or $Uninstall) {
        Fail "-Workspace, -Python, -SystemPython and -Uninstall are plugin options: add -Plugin (run with -Help for usage)."
    }
    $ExtensionInstaller = Join-Paths $SourceDir @("extension", "install.ps1")
    if (-not (Test-Path -LiteralPath $ExtensionInstaller -PathType Leaf)) {
        Fail "Missing $ExtensionInstaller"
    }
    $ErrorActionPreference = "Continue"
    & $ExtensionInstaller -IdeFolder $IdeFolder
    exit $LASTEXITCODE
}

if ($Workspace -and $Workspace.Trim()) {
    if (-not (Test-Path -LiteralPath $Workspace -PathType Container)) {
        Fail "Workspace directory does not exist: $Workspace"
    }
    $WorkspaceAbs = Normalize-Path (Resolve-Path -LiteralPath $Workspace).Path
    $TargetDir = Join-Paths $WorkspaceAbs @(".agents", "plugins", $PluginName)
}
else {
    $UserHome = Normalize-Path (Get-UserHome)
    $TargetDir = Join-Paths $UserHome @(".gemini", "config", "plugins", $PluginName)
}

$TargetNorm = Normalize-Path $TargetDir
$SameDir = [string]::Equals($TargetNorm, $SourceDir, [System.StringComparison]::OrdinalIgnoreCase)

if ($Uninstall) {
    if (-not (Test-Path -LiteralPath $TargetNorm -PathType Container)) {
        Write-Log "Plugin is not installed at $TargetNorm."
        exit 0
    }
    if ($SameDir) {
        Fail "Refusing to delete $TargetNorm because you are running install.ps1 from inside it. Remove it manually if intended."
    }
    Remove-Item -LiteralPath $TargetNorm -Recurse -Force
    Write-Log "Uninstalled $PluginName from $TargetNorm."
    Write-Log "If the MCP server was running, refresh MCP Servers in Antigravity IDE."
    exit 0
}

$RequiredFiles = @(
    @("plugin.json"),
    @("server.py"),
    @("chat_card_hook.py"),
    @("hooks.json"),
    @("mcp_config.json"),
    @("ui", "index.html"),
    @("ui", "vendor", "mermaid.min.js"),
    @("skills", "session-usage", "SKILL.md")
)
foreach ($parts in $RequiredFiles) {
    $reqPath = Join-Paths $SourceDir $parts
    if (-not (Test-Path -LiteralPath $reqPath -PathType Leaf)) {
        Fail "Missing required plugin file: $reqPath"
    }
}

$HostPython = Find-Python -ExplicitPython $Python
Write-Log "Using Python: $HostPython"

$TargetPluginJson = Join-Path $TargetNorm "plugin.json"
$IsUpgrade = Test-Path -LiteralPath $TargetPluginJson -PathType Leaf

if (-not $SameDir) {
    Write-Log "Installing plugin files to $TargetNorm..."
    $DirsToCreate = @(
        $TargetNorm,
        (Join-Path $TargetNorm "assets"),
        (Join-Paths $TargetNorm @("skills", "session-usage")),
        (Join-Path $TargetNorm "ui"),
        (Join-Paths $TargetNorm @("ui", "vendor")),
        (Join-Path $TargetNorm "extension")
    )
    foreach ($dir in $DirsToCreate) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
    }

    $FilesToCopy = @(
        @("plugin.json"),
        @("server.py"),
        @("chat_card_hook.py"),
        @("hooks.json"),
        @("README.md"),
        @("mcp_config.json"),
        @("ui", "index.html"),
        @("ui", "vendor", "mermaid.min.js"),
        @("ui", "vendor", "mermaid.LICENSE"),
        @("skills", "session-usage", "SKILL.md"),
        @("extension", "session-usage.vsix"),
        @("extension", "install.sh"),
        @("extension", "install.ps1"),
        @("extension", "install.cmd")
    )
    foreach ($parts in $FilesToCopy) {
        $srcFile = Join-Paths $SourceDir $parts
        $dstFile = Join-Paths $TargetNorm $parts
        if (Test-Path -LiteralPath $srcFile -PathType Leaf) {
            Copy-Item -LiteralPath $srcFile -Destination $dstFile -Force
        }
    }

    $LogoSrc = Join-Paths $SourceDir @("assets", "logo.svg")
    if (Test-Path -LiteralPath $LogoSrc -PathType Leaf) {
        Copy-Item -LiteralPath $LogoSrc -Destination (Join-Paths $TargetNorm @("assets", "logo.svg")) -Force
    }
}
else {
    Write-Log "Source directory is already $TargetNorm; configuring in place..."
}

$TargetReal = Normalize-Path (Resolve-Path -LiteralPath $TargetNorm).Path

if (-not $SystemPython) {
    $VenvDir = Join-Path $TargetReal ".venv"
    $PythonBin = Join-Paths $VenvDir @("Scripts", "python.exe")

    if (-not (Test-Path -LiteralPath $PythonBin -PathType Leaf)) {
        Write-Log "Creating isolated virtual environment at $VenvDir..."
        Invoke-Checked -Exe $HostPython -Arguments @("-m", "venv", $VenvDir) -FailureMessage "Failed to create virtual environment"
    }
    else {
        Write-Log "Reusing existing virtual environment at $VenvDir..."
    }

    if (-not (Test-Path -LiteralPath $PythonBin -PathType Leaf)) {
        Fail "Virtual environment Python not found at $PythonBin"
    }

    Write-Log "Installing $McpSpec into virtual environment..."
    Invoke-Checked -Exe $PythonBin -Arguments @("-m", "pip", "install", "--upgrade", $McpSpec) -FailureMessage "Failed to install $McpSpec into virtual environment"
}
else {
    $PythonBin = $HostPython
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & $PythonBin -m pip --version >$null 2>$null
    $pipOk = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prevPref
    if (-not $pipOk) {
        Fail "pip not found for $PythonBin. Reinstall Python with pip enabled."
    }

    Write-Log "Installing $McpSpec into user site-packages..."
    Invoke-Checked -Exe $PythonBin -Arguments @("-m", "pip", "install", "--user", "--upgrade", $McpSpec) -FailureMessage "Failed to install $McpSpec into user site-packages"
}

$McpConfigPath = Join-Path $TargetReal "mcp_config.json"
Write-Log "Updating $McpConfigPath to use $PythonBin..."
$PyUpdateScript = @'
import json
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
py_bin = sys.argv[2]

data = json.loads(cfg_path.read_text(encoding='utf-8'))
data.setdefault('mcpServers', {}).setdefault('usage', {})
data['mcpServers']['usage']['command'] = py_bin
data['mcpServers']['usage']['args'] = ['${PLUGIN_ROOT}/server.py', '--data-dir', '${PLUGIN_DATA}']

cfg_path.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')

# The hook runs with the same Python.
hooks_path = cfg_path.with_name('hooks.json')
hooks = json.loads(hooks_path.read_text(encoding='utf-8'))
hooks['chat-export-buttons']['PreInvocation'][0]['command'] = chr(34) + py_bin + chr(34) + ' chat_card_hook.py'
hooks_path.write_text(json.dumps(hooks, indent=2) + '\n', encoding='utf-8')
'@
Invoke-Checked -Exe $PythonBin -Arguments @("-c", $PyUpdateScript, $McpConfigPath, $PythonBin) -FailureMessage "Failed to update mcp_config.json"

Write-Log "Verifying MCP SDK imports and server syntax..."
Invoke-Checked -Exe $PythonBin -Arguments @("-c", "from mcp.server.apps import Apps; from mcp.server.mcpserver import MCPServer; print('MCP SDK OK')") -FailureMessage "MCP SDK verification failed"
Invoke-Checked -Exe $PythonBin -Arguments @("-m", "py_compile", (Join-Path $TargetReal "server.py")) -FailureMessage "server.py compilation check failed"

Write-Log "Installation complete!"
Write-Host ""
Write-Host "Installed at: $TargetReal"
Write-Host "Python used:  $PythonBin"
Write-Host ""
Write-Host "Next steps in Antigravity IDE:"
Write-Host "  1. Antigravity discovers new plugins automatically (no IDE restart required)."
Write-Host "  2. Check Skills & Customizations -> Session Usage & Telemetry is enabled."
if ($IsUpgrade) {
    Write-Host "  3. Because this was an update, open Additional Options (...) > MCP Servers"
    Write-Host "     and refresh/restart 'session-usage_usage' to load the new version."
}
else {
    Write-Host "  3. Open Additional Options (...) > MCP Servers and verify 'session-usage_usage' is connected."
}
Write-Host "  4. Click '+' in the side pane -> Session Usage, or ask the agent:"
Write-Host '     "Open the Session Usage & Telemetry dashboard"'

