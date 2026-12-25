#!/usr/bin/env bash
# Installs Session Usage into Antigravity IDE on Linux and macOS.
#   ./install.sh                finds the IDE by itself
#   ./install.sh <IDE folder>   for an IDE in an unusual place (on macOS, the .app)
# Also works when started as "sh install.sh".
if [ -z "${BASH_VERSION:-}" ] || shopt -qo posix; then exec bash "$0" "$@"; fi
set -euo pipefail

vsix="$(cd "$(dirname "$0")" && pwd)/session-usage.vsix"
fail() { echo "Error: $*" >&2; exit 1; }
[ -f "$vsix" ] || fail "session-usage.vsix is missing next to this script."
[ "$(id -u)" != 0 ] || fail "run this as yourself, without sudo."

# The antigravity-ide command inside an IDE folder or macOS app, if it is there.
command_in() {
	local file
	for file in "$1/bin/antigravity-ide" "$1/Contents/Resources/app/bin/antigravity-ide"; do
		if [ -f "$file" ] && [ -x "$file" ]; then echo "$file"; return 0; fi
	done
	return 1
}

find_ide() {
	local dir entry
	if command -v antigravity-ide; then return 0; fi
	if [ "$(uname -s)" = Darwin ]; then
		for dir in "/Applications/Antigravity IDE.app" "$HOME/Applications/Antigravity IDE.app"; do
			if command_in "$dir"; then return 0; fi
		done
		while IFS= read -r dir; do
			if command_in "$dir"; then return 0; fi
		done < <(mdfind "kMDItemCFBundleIdentifier == 'com.google.antigravity-ide'" 2>/dev/null || true)
		return 1
	fi
	# The menu entry knows where an unpacked download lives.
	for entry in "${XDG_DATA_HOME:-$HOME/.local/share}/applications/"*.desktop /usr/share/applications/*.desktop; do
		[ -f "$entry" ] || continue
		dir="$(sed -nE 's/^Exec="?([^"%]*)\/antigravity-ide("| |$).*/\1/p' "$entry" | head -n 1)"
		if [ -n "$dir" ] && command_in "${dir%/bin}"; then return 0; fi
	done
	for dir in /usr/share/antigravity-ide /opt/antigravity-ide "/opt/Antigravity IDE"; do
		if command_in "$dir"; then return 0; fi
	done
	return 1
}

if [ $# -gt 0 ]; then
	ide="$(command_in "${1%/}")" || fail "Antigravity IDE is not in $1"
else
	ide="$(find_ide)" || fail "Antigravity IDE was not found. Give its folder: ./install.sh /path/to/AntigravityIDE"
fi

echo "Installing into $ide"
"$ide" --install-extension "$vsix" --force || fail "the IDE could not install the extension."

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
	echo
	echo "Python 3.10 or newer is also needed, and python3 is missing or older."
	echo "Install it (python.org, Homebrew or your package manager), or set \"sessionUsage.pythonPath\" in the IDE."
fi
echo
echo "Done. If the buttons are not above the chat yet, run \"Developer: Reload Window\" in the IDE."
