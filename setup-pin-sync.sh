#!/usr/bin/env bash
set -euo pipefail

# Sets up pin sync for the Session Usage plugin on Linux (Fedora first): connects Google Drive with
# rclone, mounts one Drive folder at login with a systemd user service, and points the plugin at it.

PLUGIN_NAME="session-usage"
REMOTE="gdrive"
FOLDER_NAME="Antigravity"
LOCAL_FOLDER=""
TURN_OFF=0
UNIT_NAME="session-usage-pin-sync-mount.service"

SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

usage() {
  cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Sets up pin sync for the Session Usage plugin through Google Drive on Linux:
  1. installs rclone (dnf) if it is missing,
  2. connects your Google account (a browser window opens once),
  3. creates "My Drive/${FOLDER_NAME}" and mounts only that folder at login,
  4. turns pin sync on in the plugin.
Run the matching script on your other devices (setup-pin-sync-macos.sh, setup-pin-sync.ps1)
with the same folder name.

Options:
  --folder-name <name>  Drive folder to sync through (default: ${FOLDER_NAME})
  --remote <name>       rclone remote name for Google Drive (default: ${REMOTE})
  --local-folder <dir>  Skip Google Drive: use a folder that is already synced (Dropbox, Syncthing...)
  --off                 Turn pin sync off and remove the mount service (Drive files are kept)
  -h, --help            Show this help message

Examples:
  bash setup-pin-sync.sh
  bash setup-pin-sync.sh --folder-name "Antigravity Pins"
  bash setup-pin-sync.sh --local-folder ~/Dropbox/antigravity
  bash setup-pin-sync.sh --off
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
    --remote)
      [[ $# -ge 2 && -n "$2" ]] || die "--remote requires a name"
      REMOTE="$2"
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
[[ "$(uname -s)" == "Linux" ]] || die "This script is for Linux. On macOS run setup-pin-sync-macos.sh; on Windows run setup-pin-sync.ps1."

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
  die "Session Usage plugin not found. Install it first (bash install.sh)."
}

set_plugin_folder() {
  "$PLUGIN_PY" "${PLUGIN_DIR}/server.py" --set-pin-sync-folder "$1" | sed 's/^/[session-usage] /'
  return "${PIPESTATUS[0]}"
}

UNIT_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
UNIT_FILE="${UNIT_DIR}/${UNIT_NAME}"

find_plugin

if [[ "$TURN_OFF" -eq 1 ]]; then
  set_plugin_folder ""
  if [[ -f "$UNIT_FILE" ]]; then
    log "Stopping and removing the Drive mount service..."
    systemctl --user disable --now "$UNIT_NAME" >/dev/null 2>&1 || true
    rm -f "$UNIT_FILE"
    systemctl --user daemon-reload
  fi
  log "Pin sync is off. Your Drive folder, its files and the rclone remote '${REMOTE}' were left as they are."
  exit 0
fi

if [[ -n "$LOCAL_FOLDER" ]]; then
  LOCAL_FOLDER="${LOCAL_FOLDER/#\~/$HOME}"
  mkdir -p "$LOCAL_FOLDER" || die "Can't create ${LOCAL_FOLDER}"
  set_plugin_folder "$(cd "$LOCAL_FOLDER" && pwd -P)" || die "The plugin did not accept ${LOCAL_FOLDER}."
  log "Done. Use the same synced folder on your other devices."
  exit 0
fi

# ---------- 1. rclone + FUSE ----------
if ! command -v rclone >/dev/null 2>&1 || ! command -v fusermount3 >/dev/null 2>&1; then
  if command -v dnf >/dev/null 2>&1; then
    log "Installing rclone and fuse3 (sudo asks for your password)..."
    sudo dnf install -y rclone fuse3
  else
    die "Install rclone and fuse3 with your package manager, then run this script again."
  fi
fi
command -v systemctl >/dev/null 2>&1 || die "systemd is required to mount the Drive folder at login."

# ---------- 2. Google account ----------
if rclone listremotes | grep -qx "${REMOTE}:"; then
  log "Using the existing rclone remote '${REMOTE}'."
else
  log "Connecting Google Drive: a browser window opens; sign in with the account to sync through."
  rclone config create "$REMOTE" drive scope=drive
fi
rclone lsd "${REMOTE}:" --max-depth 1 >/dev/null 2>&1 \
  || die "Can't reach Google Drive through '${REMOTE}'. Run 'rclone config reconnect ${REMOTE}:' and try again."

# The remote's token opens the whole Drive: only you may read the config file.
RCLONE_CONF="$(rclone config file | tail -n 1)"
[[ -f "$RCLONE_CONF" ]] && chmod 600 "$RCLONE_CONF"

# ---------- 3. Drive folder + mount at login ----------
MATCHES="$(rclone lsf "${REMOTE}:" --dirs-only | grep -Fxc "${FOLDER_NAME}/" || true)"
if [[ "$MATCHES" -gt 1 ]]; then
  die "My Drive has ${MATCHES} folders named '${FOLDER_NAME}'. Keep one (or run 'rclone dedupe ${REMOTE}:') and try again."
elif [[ "$MATCHES" -eq 0 ]]; then
  log "Creating 'My Drive/${FOLDER_NAME}'..."
  rclone mkdir "${REMOTE}:${FOLDER_NAME}"
else
  log "Using the existing folder 'My Drive/${FOLDER_NAME}'."
fi

MOUNT_DIR="${HOME}/GoogleDrive-${FOLDER_NAME// /-}"
mkdir -p "$MOUNT_DIR" "$UNIT_DIR"
systemctl --user stop "$UNIT_NAME" >/dev/null 2>&1 || true
# A mount whose rclone died ("Transport endpoint is not connected") can't even be listed: detach it lazily.
if mountpoint -q "$MOUNT_DIR" || ! ls "$MOUNT_DIR" >/dev/null 2>&1; then
  fusermount3 -uz "$MOUNT_DIR" || die "${MOUNT_DIR} is mounted by something else. Unmount it and try again."
fi
[[ -z "$(ls -A "$MOUNT_DIR")" ]] || die "${MOUNT_DIR} is not empty. Empty or move it and try again."

RCLONE_BIN="$(command -v rclone)"
FUSERMOUNT_BIN="$(command -v fusermount3)"
log "Mounting 'My Drive/${FOLDER_NAME}' at ${MOUNT_DIR} (starts at every login)..."
cat > "$UNIT_FILE" <<EOF
[Unit]
Description=Google Drive folder "${FOLDER_NAME}" for Session Usage pin sync
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
# A lazy unmount (-z) never fails on a busy folder, so a stop or a crash can't leave a dead mount behind.
ExecStartPre=-${FUSERMOUNT_BIN} -uz "${MOUNT_DIR}"
ExecStart=${RCLONE_BIN} mount "${REMOTE}:${FOLDER_NAME}" "${MOUNT_DIR}" --vfs-cache-mode writes --poll-interval 15s --dir-cache-time 5m
ExecStop=-${FUSERMOUNT_BIN} -uz "${MOUNT_DIR}"
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now "$UNIT_NAME" >/dev/null 2>&1 || true

for _ in $(seq 1 30); do
  mountpoint -q "$MOUNT_DIR" && break
  sleep 1
done
mountpoint -q "$MOUNT_DIR" \
  || die "The Drive folder did not mount. See: journalctl --user -u ${UNIT_NAME} -n 50"

# ---------- 4. Plugin ----------
set_plugin_folder "$MOUNT_DIR" || die "The plugin did not accept ${MOUNT_DIR}."

echo
log "Pin sync is set up."
echo "Drive folder:  My Drive/${FOLDER_NAME}"
echo "Local folder:  ${MOUNT_DIR}"
echo "Mount service: systemctl --user status ${UNIT_NAME}"
echo
echo "On your other devices, run setup-pin-sync-macos.sh or setup-pin-sync.ps1"
echo "with the same Google account and folder name (\"${FOLDER_NAME}\")."
