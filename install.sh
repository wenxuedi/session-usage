#!/usr/bin/env bash
set -euo pipefail

PLUGIN_NAME="session-usage"
MIN_PY_MAJOR=3
MIN_PY_MINOR=10
MCP_SPEC="mcp>=2.0.0"

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
INSTALL_SCOPE="global"
WORKSPACE_DIR=""
USE_VENV=1
UNINSTALL=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [IDE folder]
       $(basename "$0") --plugin [PLUGIN OPTIONS]

Installs the Session Usage extension into Antigravity IDE.
With --plugin, installs the Session Usage & Telemetry plugin instead, globally to
~/.gemini/config/plugins/${PLUGIN_NAME} with an isolated Python virtual environment
(.venv) containing ${MCP_SPEC}.

Plugin options (after --plugin):
  --workspace <dir>   Install into <dir>/.agents/plugins/${PLUGIN_NAME} instead of global plugins
  --system-python     Use 'python3 -m pip install --user' instead of creating an isolated .venv
  --uninstall         Remove the installed plugin (honors --workspace if provided)
  -h, --help          Show this help message

Examples:
  bash install.sh
  bash install.sh --plugin
  bash install.sh --plugin --workspace ~/projects/my-app
  bash install.sh --plugin --uninstall
EOF
}

log() {
  printf '[session-usage] %s\n' "$*"
}

die() {
  printf '[session-usage] ERROR: %s\n' "$*" >&2
  exit 1
}

# Without --plugin only the IDE extension is installed; what follows is for the plugin.
case "${1:-}" in
  --plugin) shift ;;
  -h|--help) usage; exit 0 ;;
  -*) die "$1 is a plugin option: use --plugin $* (run with --help for usage)" ;;
  *)
    [[ -f "${SOURCE_DIR}/extension/install.sh" ]] || die "Missing ${SOURCE_DIR}/extension/install.sh"
    exec bash "${SOURCE_DIR}/extension/install.sh" "$@"
    ;;
esac

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workspace)
      [[ $# -ge 2 ]] || die "--workspace requires a directory path"
      INSTALL_SCOPE="workspace"
      WORKSPACE_DIR="$2"
      shift 2
      ;;
    --system-python)
      USE_VENV=0
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (run with --help for usage)"
      ;;
  esac
done

if [[ "$INSTALL_SCOPE" == "workspace" ]]; then
  [[ -d "$WORKSPACE_DIR" ]] || die "Workspace directory does not exist: $WORKSPACE_DIR"
  WORKSPACE_ABS="$(cd "$WORKSPACE_DIR" && pwd -P)"
  TARGET_DIR="${WORKSPACE_ABS}/.agents/plugins/${PLUGIN_NAME}"
else
  TARGET_DIR="${HOME}/.gemini/config/plugins/${PLUGIN_NAME}"
fi

# Resolve existing target directory cleanly if it already exists
TARGET_REAL=""
if [[ -d "$TARGET_DIR" ]]; then
  TARGET_REAL="$(cd "$TARGET_DIR" && pwd -P)"
fi

if [[ "$UNINSTALL" -eq 1 ]]; then
  if [[ ! -d "$TARGET_DIR" ]]; then
    log "Plugin is not installed at ${TARGET_DIR}."
    exit 0
  fi
  if [[ "$TARGET_REAL" == "$SOURCE_DIR" ]]; then
    die "Refusing to delete ${TARGET_DIR} because you are running install.sh from inside it. Remove it manually if intended."
  fi
  rm -rf "$TARGET_DIR"
  log "Uninstalled ${PLUGIN_NAME} from ${TARGET_DIR}."
  log "If the MCP server was running, refresh MCP Servers in Antigravity IDE."
  exit 0
fi

# Validate source directory looks like the plugin
for req in plugin.json server.py chat_card_hook.py hooks.json mcp_config.json ui/index.html ui/vendor/mermaid.min.js skills/session-usage/SKILL.md; do
  [[ -f "${SOURCE_DIR}/${req}" ]] || die "Missing required plugin file: ${SOURCE_DIR}/${req}"
done

IS_WINDOWS_BASH=0
case "$(uname -s 2>/dev/null || true)" in
  MINGW*|MSYS*|CYGWIN*) IS_WINDOWS_BASH=1 ;;
esac

# Check Python 3.10+ (skipping Windows Store stubs)
HOST_PY_CMD=()
TOO_OLD_VER=""
probe_python() {
  local -a cmd=("$@")
  command -v "${cmd[0]}" >/dev/null 2>&1 || return 1
  local ver
  ver="$("${cmd[@]}" -c "import sys; print('OK' if sys.version_info >= (${MIN_PY_MAJOR}, ${MIN_PY_MINOR}) else 'OLD:' + sys.version.split()[0])" 2>/dev/null || true)"
  if [[ "$ver" == "OK" ]]; then
    HOST_PY_CMD=("${cmd[@]}")
    return 0
  elif [[ "$ver" == OLD:* && -z "$TOO_OLD_VER" ]]; then
    TOO_OLD_VER="${ver#OLD:}"
  fi
  return 1
}

if ! probe_python python3 && ! probe_python python && { [[ "$IS_WINDOWS_BASH" -eq 0 ]] || ! probe_python py -3; }; then
  if [[ -n "$TOO_OLD_VER" ]]; then
    if [[ "$IS_WINDOWS_BASH" -eq 1 ]]; then
      die "Python ${MIN_PY_MAJOR}.${MIN_PY_MINOR}+ is required (found: ${TOO_OLD_VER}). On Windows, install Python 3.12 with: winget install -e --id Python.Python.3.12"
    fi
    die "Python ${MIN_PY_MAJOR}.${MIN_PY_MINOR}+ is required (found: ${TOO_OLD_VER}). On Fedora: sudo dnf install -y python3 python3-pip"
  fi
  if [[ "$IS_WINDOWS_BASH" -eq 1 ]]; then
    die "Python ${MIN_PY_MAJOR}.${MIN_PY_MINOR}+ not found. On Windows, run install.ps1 in PowerShell or install Python with: winget install -e --id Python.Python.3.12"
  fi
  die "python3 not found. On Fedora, install it with: sudo dnf install -y python3 python3-pip"
fi

UPGRADE=0
if [[ -f "${TARGET_DIR}/plugin.json" ]]; then
  UPGRADE=1
fi

# Copy plugin files when source and target differ
if [[ "$TARGET_REAL" != "$SOURCE_DIR" ]]; then
  log "Installing plugin files to ${TARGET_DIR}..."
  mkdir -p "${TARGET_DIR}/assets" "${TARGET_DIR}/skills/session-usage" "${TARGET_DIR}/ui/vendor" "${TARGET_DIR}/extension"
  cp -f "${SOURCE_DIR}/plugin.json" "${TARGET_DIR}/plugin.json"
  cp -f "${SOURCE_DIR}/server.py" "${TARGET_DIR}/server.py"
  cp -f "${SOURCE_DIR}/chat_card_hook.py" "${TARGET_DIR}/chat_card_hook.py"
  cp -f "${SOURCE_DIR}/hooks.json" "${TARGET_DIR}/hooks.json"
  cp -f "${SOURCE_DIR}/README.md" "${TARGET_DIR}/README.md"
  cp -f "${SOURCE_DIR}/mcp_config.json" "${TARGET_DIR}/mcp_config.json"
  cp -f "${SOURCE_DIR}/ui/index.html" "${TARGET_DIR}/ui/index.html"
  cp -f "${SOURCE_DIR}/ui/vendor/mermaid.min.js" "${TARGET_DIR}/ui/vendor/mermaid.min.js"
  cp -f "${SOURCE_DIR}/ui/vendor/mermaid.LICENSE" "${TARGET_DIR}/ui/vendor/mermaid.LICENSE"
  cp -f "${SOURCE_DIR}/skills/session-usage/SKILL.md" "${TARGET_DIR}/skills/session-usage/SKILL.md"
  cp -f "${SOURCE_DIR}/extension/"* "${TARGET_DIR}/extension/"
  if [[ -f "${SOURCE_DIR}/assets/logo.svg" ]]; then
    cp -f "${SOURCE_DIR}/assets/logo.svg" "${TARGET_DIR}/assets/logo.svg"
  fi
  TARGET_REAL="$(cd "$TARGET_DIR" && pwd -P)"
else
  log "Source directory is already ${TARGET_DIR}; configuring in place..."
fi

to_native_path() {
  local p="$1"
  if [[ "$IS_WINDOWS_BASH" -eq 1 ]] && command -v cygpath >/dev/null 2>&1; then
    cygpath -w "$p"
  else
    printf '%s\n' "$p"
  fi
}

update_mcp_config() {
  local cfg_native="$1"
  local cmd_native="$2"
  shift 2
  local -a py_runner=("$@")
  log "Updating ${TARGET_REAL}/mcp_config.json to use ${cmd_native}..."
  "${py_runner[@]}" - "$cfg_native" "$cmd_native" <<'PY'
import json
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
py_bin = sys.argv[2]

data = json.loads(cfg_path.read_text(encoding="utf-8"))
data.setdefault("mcpServers", {}).setdefault("usage", {})
data["mcpServers"]["usage"]["command"] = py_bin
data["mcpServers"]["usage"]["args"] = ["${PLUGIN_ROOT}/server.py", "--data-dir", "${PLUGIN_DATA}"]

cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

# The hook runs with the same Python.
hooks_path = cfg_path.with_name("hooks.json")
hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
hooks["chat-export-buttons"]["PreInvocation"][0]["command"] = chr(34) + py_bin + chr(34) + " chat_card_hook.py"
hooks_path.write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
PY
}

# Install Python MCP dependency
if [[ "$USE_VENV" -eq 1 ]]; then
  VENV_DIR="${TARGET_REAL}/.venv"
  if [[ "$IS_WINDOWS_BASH" -eq 1 ]]; then
    PYTHON_BIN="${VENV_DIR}/Scripts/python.exe"
  else
    PYTHON_BIN="${VENV_DIR}/bin/python3"
  fi

  if [[ ! -x "$PYTHON_BIN" ]]; then
    log "Creating isolated virtual environment at ${VENV_DIR}..."
    if ! "${HOST_PY_CMD[@]}" -m venv "$(to_native_path "$VENV_DIR")"; then
      if [[ "$IS_WINDOWS_BASH" -eq 1 ]]; then
        die "Failed to create virtual environment. Ensure Python 3.10+ with venv/pip is installed, or run install.ps1 in PowerShell."
      fi
      die "Failed to create virtual environment. On Fedora, ensure python3 and python3-pip are installed: sudo dnf install -y python3 python3-pip"
    fi
  else
    log "Reusing existing virtual environment at ${VENV_DIR}..."
  fi

  if [[ ! -x "$PYTHON_BIN" && -x "${VENV_DIR}/Scripts/python.exe" ]]; then
    PYTHON_BIN="${VENV_DIR}/Scripts/python.exe"
  elif [[ ! -x "$PYTHON_BIN" && -x "${VENV_DIR}/bin/python3" ]]; then
    PYTHON_BIN="${VENV_DIR}/bin/python3"
  fi

  log "Installing ${MCP_SPEC} into virtual environment..."
  "$PYTHON_BIN" -m pip install --upgrade "$MCP_SPEC"

  PYTHON_CFG_BIN="$(to_native_path "$PYTHON_BIN")"
  update_mcp_config "$(to_native_path "${TARGET_REAL}/mcp_config.json")" "$PYTHON_CFG_BIN" "$PYTHON_BIN"
  PY_VERIFY=("$PYTHON_BIN")
  PYTHON_DISPLAY="$PYTHON_CFG_BIN"
else
  if ! "${HOST_PY_CMD[@]}" -m pip --version >/dev/null 2>&1; then
    if [[ "$IS_WINDOWS_BASH" -eq 1 ]]; then
      die "pip not found for ${HOST_PY_CMD[*]}. Reinstall Python with pip enabled."
    fi
    die "pip not found for python3. On Fedora, install it with: sudo dnf install -y python3-pip"
  fi
  log "Installing ${MCP_SPEC} into user site-packages..."
  "${HOST_PY_CMD[@]}" -m pip install --user --upgrade "$MCP_SPEC"

  if [[ "$IS_WINDOWS_BASH" -eq 1 ]]; then
    PYTHON_CFG_BIN="$("${HOST_PY_CMD[@]}" -c "import os, sys; print(os.path.abspath(sys.executable))")"
    update_mcp_config "$(to_native_path "${TARGET_REAL}/mcp_config.json")" "$PYTHON_CFG_BIN" "${HOST_PY_CMD[@]}"
    PYTHON_DISPLAY="$PYTHON_CFG_BIN"
  else
    PYTHON_DISPLAY="$("${HOST_PY_CMD[@]}" -c "import os, sys; print(os.path.abspath(sys.executable))")"
  fi
  PY_VERIFY=("${HOST_PY_CMD[@]}")
fi

chmod -R u+rX "$TARGET_REAL"

# Verify installation
log "Verifying MCP SDK imports..."
"${PY_VERIFY[@]}" -c "from mcp.server.apps import Apps; from mcp.server.mcpserver import MCPServer; print('MCP SDK OK')"

log "Installation complete!"
echo ""
echo "Installed at: ${TARGET_REAL}"
echo "Python used:  ${PYTHON_DISPLAY}"
echo ""
echo "Next steps in Antigravity IDE:"
echo "  1. Antigravity discovers new plugins automatically (no IDE restart required)."
echo "  2. Check Skills & Customizations -> Session Usage & Telemetry is enabled."
if [[ "$UPGRADE" -eq 1 ]]; then
  echo "  3. Because this was an update, open Additional Options (...) > MCP Servers"
  echo "     and refresh/restart 'session-usage_usage' to load the new version."
else
  echo "  3. Open Additional Options (...) > MCP Servers and verify 'session-usage_usage' is connected."
fi
echo "  4. Click '+' in the side pane -> Session Usage, or ask the agent:"
echo "     \"Open the Session Usage & Telemetry dashboard\""

