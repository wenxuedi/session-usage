#!/usr/bin/env bash
set -euo pipefail

# Sets up pin sync for the Session Usage plugin on macOS: installs Google Drive for desktop if needed,
# creates "My Drive/<folder>" and points the plugin at it.

PLUGIN_NAME="session-usage"
FOLDER_NAME="Antigravity"
ACCOUNT=""
LOCAL_FOLDER=""
TURN_OFF=0
WAIT_SECONDS=600

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
CLOUD_DIR="${HOME}/Library/CloudStorage"

usage() {
  cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Sets up pin sync for the Session Usage plugin through Google Drive on macOS:
  1. installs Google Drive for desktop (Homebrew) if it is missing,
  2. waits for you to sign in to Google Drive,
  3. creates "My Drive/${FOLDER_NAME}",
  4. turns pin sync on in the plugin.
Run the matching script on your other devices (setup-pin-sync.sh, setup-pin-sync.ps1)
with the same folder name.

Options:
  --folder-name <name>  Drive folder to sync through (default: ${FOLDER_NAME})
  --account <email>     Google account to use when several are signed in to Google Drive
  --local-folder <dir>  Skip Google Drive: use a folder that is already synced (Dropbox, iCloud...)
  --off                 Turn pin sync off (Drive files are kept)
  -h, --help            Show this help message

Examples:
  bash setup-pin-sync-macos.sh
  bash setup-pin-sync-macos.sh --account me@gmail.com
  bash setup-pin-sync-macos.sh --off
EOF
}

log() {
  printf '[session-usage] %s\n' "$*"
}

die() {
  printf '[session-usage] ERROR: %s\n' "$*" >&2
  exit 1
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --folder-name)
      [[ $# -ge 2 && -n "$2" ]] || die "--folder-name requires a name"
      FOLDER_NAME="$2"
      shift 2
      ;;
    --account)
      [[ $# -ge 2 && -n "$2" ]] || die "--account requires an email address"
      ACCOUNT="$2"
      shift 2
      ;;
    --local-folder)
      [[ $# -ge 2 && -n "$2" ]] || die "--local-folder requires a directory path"
      LOCAL_FOLDER="$2"
      shift 2
      ;;
    --off)
      TURN_OFF=1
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

[[ "$FOLDER_NAME" != */* ]] || die "--folder-name must be a single folder name, not a path"
[[ "$(uname -s)" == "Darwin" ]] || die "This script is for macOS. On Linux run setup-pin-sync.sh; on Windows run setup-pin-sync.ps1."

# The plugin's server sets the folder, so the path is checked the same way as in the dashboard.
# Prefer a copy with its own .venv (the installed plugin): a plain clone has no MCP SDK to import.
find_plugin() {
  local dir
  for dir in "${HOME}/.gemini/config/plugins/${PLUGIN_NAME}" "$SOURCE_DIR"; do
    if [[ -f "${dir}/server.py" && -x "${dir}/.venv/bin/python3" ]]; then
      PLUGIN_DIR="$dir"
      PLUGIN_PY="${dir}/.venv/bin/python3"
      return
    fi
  done
  for dir in "${HOME}/.gemini/config/plugins/${PLUGIN_NAME}" "$SOURCE_DIR"; do
    if [[ -f "${dir}/server.py" ]] && command -v python3 >/dev/null 2>&1; then
      PLUGIN_DIR="$dir"
      PLUGIN_PY="$(command -v python3)"
      return
    fi
  done
  die "Session Usage plugin not found. Install it first (bash install-macos.sh)."
}

set_plugin_folder() {
  "$PLUGIN_PY" "${PLUGIN_DIR}/server.py" --set-pin-sync-folder "$1" | sed 's/^/[session-usage] /'
  return "${PIPESTATUS[0]}"
}

find_plugin

if [[ "$TURN_OFF" -eq 1 ]]; then
  set_plugin_folder ""
  log "Pin sync is off. Your Drive folder and its files were left as they are."
  exit 0
fi

if [[ -n "$LOCAL_FOLDER" ]]; then
  LOCAL_FOLDER="${LOCAL_FOLDER/#\~/$HOME}"
  mkdir -p "$LOCAL_FOLDER" || die "Can't create ${LOCAL_FOLDER}"
  set_plugin_folder "$(cd "$LOCAL_FOLDER" && pwd -P)" || die "The plugin did not accept ${LOCAL_FOLDER}."
  log "Done. Use the same synced folder on your other devices."
  exit 0
fi

# ---------- 1. Google Drive for desktop ----------
APP=""
for candidate in "/Applications/Google Drive.app" "${HOME}/Applications/Google Drive.app"; do
  [[ -d "$candidate" ]] && APP="$candidate" && break
done
if [[ -z "$APP" ]]; then
  if command -v brew >/dev/null 2>&1; then
    log "Installing Google Drive for desktop with Homebrew..."
    brew install --cask google-drive
    APP="/Applications/Google Drive.app"
  else
    open "https://www.google.com/drive/download/"
    die "Install Google Drive for desktop from the page that just opened, then run this script again."
  fi
fi
open -a "$APP"

# ---------- 2. Signed-in account ----------
account_dirs() {
  find "$CLOUD_DIR" -maxdepth 1 -type d -name 'GoogleDrive-*' 2>/dev/null | sort
}

log "Waiting for Google Drive: sign in from its menu bar icon if it asks (up to $((WAIT_SECONDS / 60)) minutes)..."
for _ in $(seq 1 "$WAIT_SECONDS"); do
  [[ -n "$(account_dirs)" ]] && break
  sleep 1
done
ACCOUNTS=()
while IFS= read -r line; do ACCOUNTS+=("$line"); done < <(account_dirs)
[[ ${#ACCOUNTS[@]} -gt 0 ]] || die "Google Drive did not show up in ${CLOUD_DIR}. Sign in to Google Drive and run this script again."

ACCOUNT_DIR=""
if [[ -n "$ACCOUNT" ]]; then
  [[ -d "${CLOUD_DIR}/GoogleDrive-${ACCOUNT}" ]] || die "Google Drive is not signed in as ${ACCOUNT}."
  ACCOUNT_DIR="${CLOUD_DIR}/GoogleDrive-${ACCOUNT}"
elif [[ ${#ACCOUNTS[@]} -eq 1 ]]; then
  ACCOUNT_DIR="${ACCOUNTS[0]}"
else
  echo "Several Google accounts are signed in to Google Drive:"
  for i in "${!ACCOUNTS[@]}"; do echo "  $((i + 1)). ${ACCOUNTS[$i]##*/GoogleDrive-}"; done
  read -r -p "Account to sync through [1-${#ACCOUNTS[@]}]: " pick
  [[ "$pick" =~ ^[0-9]+$ && "$pick" -ge 1 && "$pick" -le ${#ACCOUNTS[@]} ]] || die "No account chosen."
  ACCOUNT_DIR="${ACCOUNTS[$((pick - 1))]}"
fi

# "My Drive" is translated to the language of Google Drive: take the one folder that isn't a known other.
MY_DRIVE="${ACCOUNT_DIR}/My Drive"
if [[ ! -d "$MY_DRIVE" ]]; then
  CANDIDATES=()
  while IFS= read -r line; do CANDIDATES+=("$line"); done < <(
    find "$ACCOUNT_DIR" -mindepth 1 -maxdepth 1 -type d ! -name '.*' ! -name 'Shared drives' ! -name 'Other computers' | sort
  )
  if [[ ${#CANDIDATES[@]} -eq 1 ]]; then
    MY_DRIVE="${CANDIDATES[0]}"
  else
    die "Can't tell which folder in ${ACCOUNT_DIR} is My Drive. Run again with --local-folder \"<My Drive path>/${FOLDER_NAME}\"."
  fi
fi

# ---------- 3. Drive folder ----------
TARGET="${MY_DRIVE}/${FOLDER_NAME}"
if [[ -d "$TARGET" ]]; then
  log "Using the existing folder '${TARGET}'."
else
  log "Creating '${TARGET}'..."
  mkdir -p "$TARGET"
fi

# ---------- 4. Plugin ----------
set_plugin_folder "$TARGET" || die "The plugin did not accept ${TARGET}."

echo
log "Pin sync is set up."
echo "Account:       ${ACCOUNT_DIR##*/GoogleDrive-}"
echo "Local folder:  ${TARGET}"
echo
echo "Keep Google Drive running (it starts at login by default)."
echo "On your other devices, run setup-pin-sync.sh or setup-pin-sync.ps1"
echo "with the same Google account and folder name (\"${FOLDER_NAME}\")."
