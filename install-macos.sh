#!/bin/bash
# Installer for macOS. Written for the Bash 3.2 that ships with macOS (no associative arrays,
# no empty arrays under `set -u`).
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
EXPLICIT_PYTHON=""

usage() {
  cat <<EOF
Usage: bash $(basename "$0") [IDE folder or .app]
       bash $(basename "$0") --plugin [PLUGIN OPTIONS]

Installs the Session Usage extension into Antigravity IDE.
With --plugin, installs the Session Usage & Telemetry plugin instead, globally to
~/.gemini/config/plugins/${PLUGIN_NAME} with an isolated Python virtual environment
(.venv) containing ${MCP_SPEC}.

Plugin options (after --plugin):
  --python <path>     Python 3.10+ executable to use (skips auto-discovery)
  --workspace <dir>   Install into <dir>/.agents/plugins/${PLUGIN_NAME} instead of global plugins
  --system-python     Use 'python3 -m pip install --user' instead of creating an isolated .venv
  --uninstall         Remove the installed plugin (honors --workspace if provided)
  -h, --help          Show this help message

Examples:
  bash install-macos.sh
  bash install-macos.sh --plugin
  bash install-macos.sh --plugin --python /opt/homebrew/bin/python3.12
  bash install-macos.sh --plugin --workspace ~/projects/my-app
  bash install-macos.sh --plugin --uninstall
EOF
}

log() {
  printf '[session-usage] %s\n' "$*"
}

die() {
  printf '[session-usage] ERROR: %s\n' "$*" >&2
  exit 1
}

[[ "$(uname -s)" == "Darwin" ]] || die "This installer is for macOS. On Linux use install.sh; on Windows use install.ps1."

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
    --python)
      [[ $# -ge 2 ]] || die "--python requires a path"
      EXPLICIT_PYTHON="$2"
      shift 2
      ;;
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
    die "Refusing to delete ${TARGET_DIR} because you are running the installer from inside it. Remove it manually if intended."
  fi
  rm -rf "$TARGET_DIR"
  log "Uninstalled ${PLUGIN_NAME} from ${TARGET_DIR}."
  log "If the MCP server was running, refresh MCP Servers in Antigravity IDE."
  exit 0
fi

for req in plugin.json server.py chat_card_hook.py hooks.json mcp_config.json ui/index.html ui/vendor/mermaid.min.js skills/session-usage/SKILL.md; do
  [[ -f "${SOURCE_DIR}/${req}" ]] || die "Missing required plugin file: ${SOURCE_DIR}/${req}"
done

# Find Python 3.10+. Homebrew and python.org installs first. /usr/bin/python3 only when the Xcode
# Command Line Tools are installed: otherwise it is a stub that opens an install dialog (and the
# Apple-provided Python is 3.9, too old anyway).
HOST_PY=""
TOO_OLD_VER=""
probe_python() {
  local cand="$1" ver
  [[ -n "$cand" && -x "$cand" ]] || return 1
  ver="$("$cand" -c "import sys; print('OK' if sys.version_info >= (${MIN_PY_MAJOR}, ${MIN_PY_MINOR}) else 'OLD:' + sys.version.split()[0])" 2>/dev/null || true)"
  if [[ "$ver" == "OK" ]]; then
    HOST_PY="$cand"
    return 0
  elif [[ "$ver" == OLD:* && -z "$TOO_OLD_VER" ]]; then
    TOO_OLD_VER="${ver#OLD:}"
  fi
  return 1
}

if [[ -n "$EXPLICIT_PYTHON" ]]; then
  probe_python "$EXPLICIT_PYTHON" || die "Not a working Python ${MIN_PY_MAJOR}.${MIN_PY_MINOR}+ executable: ${EXPLICIT_PYTHON}"
else
  for name in python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
    for dir in /opt/homebrew/bin /usr/local/bin; do
      probe_python "${dir}/${name}" && break 2
    done
  done
  if [[ -z "$HOST_PY" ]]; then
    for cand in /Library/Frameworks/Python.framework/Versions/3.*/bin/python3; do
      probe_python "$cand" && break
    done
  fi
  if [[ -z "$HOST_PY" ]]; then
    for name in python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
      cand="$(command -v "$name" 2>/dev/null || true)"
      if [[ "$cand" == "/usr/bin/python3" ]] && ! xcode-select -p >/dev/null 2>&1; then
        continue
      fi
      probe_python "$cand" && break
    done
  fi
fi

if [[ -z "$HOST_PY" ]]; then
  if [[ -n "$TOO_OLD_VER" ]]; then
    die "Python ${MIN_PY_MAJOR}.${MIN_PY_MINOR}+ is required (found: ${TOO_OLD_VER}). Install a newer one with Homebrew: brew install python@3.12 (or from https://www.python.org/downloads/macos/)"
  fi
  die "Python ${MIN_PY_MAJOR}.${MIN_PY_MINOR}+ not found. Install it with Homebrew: brew install python@3.12 (or from https://www.python.org/downloads/macos/)"
fi
log "Using Python: ${HOST_PY}"

UPGRADE=0
if [[ -f "${TARGET_DIR}/plugin.json" ]]; then
  UPGRADE=1
fi

if [[ "$TARGET_REAL" != "$SOURCE_DIR" ]]; then
  log "Installing plugin files to ${TARGET_DIR}..."
  mkdir -p "${TARGET_DIR}/assets" "${TARGET_DIR}/skills/session-usage" "${TARGET_DIR}/ui/vendor" "${TARGET_DIR}/extension"
  for f in plugin.json server.py chat_card_hook.py hooks.json README.md mcp_config.json ui/index.html ui/vendor/mermaid.min.js ui/vendor/mermaid.LICENSE skills/session-usage/SKILL.md assets/logo.svg extension/session-usage.vsix extension/install.sh extension/install.ps1 extension/install.cmd; do
    if [[ -f "${SOURCE_DIR}/${f}" ]]; then
      cp -f "${SOURCE_DIR}/${f}" "${TARGET_DIR}/${f}"
    fi
  done
  TARGET_REAL="$(cd "$TARGET_DIR" && pwd -P)"
else
  log "Source directory is already ${TARGET_DIR}; configuring in place..."
fi

update_mcp_config() {
  local runner="$1" py_bin="$2"
  log "Updating ${TARGET_REAL}/mcp_config.json to use ${py_bin}..."
  "$runner" - "${TARGET_REAL}/mcp_config.json" "$py_bin" <<'PY'
import json
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
data = json.loads(cfg_path.read_text(encoding="utf-8"))
data.setdefault("mcpServers", {}).setdefault("usage", {})
data["mcpServers"]["usage"]["command"] = sys.argv[2]
data["mcpServers"]["usage"]["args"] = ["${PLUGIN_ROOT}/server.py", "--data-dir", "${PLUGIN_DATA}"]
cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

# The hook runs with the same Python.
hooks_path = cfg_path.with_name("hooks.json")
hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
hooks["chat-export-buttons"]["PreInvocation"][0]["command"] = chr(34) + sys.argv[2] + chr(34) + " chat_card_hook.py"
hooks_path.write_text(json.dumps(hooks, indent=2) + "\n", encoding="utf-8")
PY
}

if [[ "$USE_VENV" -eq 1 ]]; then
  VENV_DIR="${TARGET_REAL}/.venv"
  PYTHON_BIN="${VENV_DIR}/bin/python3"
  if [[ ! -x "$PYTHON_BIN" ]]; then
    log "Creating isolated virtual environment at ${VENV_DIR}..."
    "$HOST_PY" -m venv "$VENV_DIR" || die "Failed to create the virtual environment with ${HOST_PY}."
  else
    log "Reusing existing virtual environment at ${VENV_DIR}..."
  fi
  log "Installing ${MCP_SPEC} into virtual environment..."
  "$PYTHON_BIN" -m pip install --upgrade "$MCP_SPEC"
else
  "$HOST_PY" -m pip --version >/dev/null 2>&1 || die "pip not found for ${HOST_PY}."
  log "Installing ${MCP_SPEC} into user site-packages..."
  # Homebrew Pythons refuse --user installs into their own site-packages (PEP 668) unless told otherwise.
  "$HOST_PY" -m pip install --user --upgrade --break-system-packages "$MCP_SPEC" 2>/dev/null \
    || "$HOST_PY" -m pip install --user --upgrade "$MCP_SPEC"
  PYTHON_BIN="$("$HOST_PY" -c "import os, sys; print(os.path.abspath(sys.executable))")"
fi

# Point mcp_config.json at the exact interpreter: Antigravity started from the Dock doesn't get the
# shell's PATH, so a bare "python3" could resolve to the wrong one (or the Xcode stub).
update_mcp_config "$PYTHON_BIN" "$PYTHON_BIN"

chmod -R u+rX "$TARGET_REAL"

log "Verifying MCP SDK imports..."
"$PYTHON_BIN" -c "from mcp.server.apps import Apps; from mcp.server.mcpserver import MCPServer; print('MCP SDK OK')"

log "Installation complete!"
echo ""
echo "Installed at: ${TARGET_REAL}"
echo "Python used:  ${PYTHON_BIN}"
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
