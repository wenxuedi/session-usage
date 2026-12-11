# Session Usage & Telemetry

An Antigravity IDE plugin and MCP App that shows, on one screen, how full the current session's context window is, what it has cost in tokens, and every local session — with pinning, export and cleanup.

![Session Usage — dark theme](assets/screenshots/session-dark.png)

## Screenshots

| Light theme | Delete all keeps pinned sessions |
| :---: | :---: |
| ![Session Usage — light theme](assets/screenshots/session-light.png) | ![Delete all dialog](assets/screenshots/delete-all.png) |

## Features

- **Context window**: tokens in context against Antigravity's `256K` working ceiling, with the percentage used and what is left. The bar turns amber above 85%, close to compaction.
- **Session tokens**: input, cached and output tokens for the selected session.
- **All sessions**: every IDE and CLI session in one searchable list — last active, context used and total tokens. Click a row to inspect it.
- **Pinning**: the pin button uses Antigravity's own pin, so it matches the conversation list in the IDE. Pinned sessions sit at the top.
- **Pin sync between devices**: click the cloud button and pick a folder that Google Drive, Dropbox, OneDrive, Syncthing or a git repo already keeps in step (the same folder on each device). Each device writes its own file in `session-usage-pins/`, and the most recent pin or unpin wins. Pins sync right away when you pin from the dashboard, and every 15 seconds in the background while Antigravity is open, including pins changed in Antigravity's own conversation list. Pinned chats are copied too, into `session-usage-chats/` in the same folder, so a chat pinned on one device opens on the others with its whole history; unpinning a chat deletes its copy from the folder (chats already on a device stay there). A chat continued on only one device updates the others; a chat continued on two devices keeps each device's own version and is never overwritten. Next to the cloud button the dashboard shows when the last sync ran (hover for what it last changed), each pinned chat shows whether its copy is in the folder (**Synced**, **Not synced yet** while the chat is still running, **Waiting for the folder**), and pinning or unpinning shows a notice once the change has reached the folder.
- **Safe cleanup**: **Delete all** removes the listed sessions but always keeps pinned ones (and, by default, the active one). Pins are re-read right before deleting, so a session pinned a moment ago is never removed. A pinned session can still be deleted on its own from its row.
- **Export**: save the selected conversation as Markdown — just your questions and the agent's replies, with a linked list of questions at the top, in a file named after the chat title (exporting again replaces it). From chat, the `export_conversation` tool also writes HTML or raw JSONL. **Copy file** puts the exported file on the clipboard, ready to paste into a folder or a chat.
- **Export tables**: each table in the conversation becomes its own Excel file (named after the table and the export time, e.g. `q3-table-20261210-095012.xlsx`), starting at A1 with a dark-blue header row, borders, shaded rows and numbers stored as numbers, as plain cells (no filters or Excel table) with the normal gridlines around them. Open it in Excel, or upload it to Google Sheets. With more than one table, the button becomes **Open folder**.
- **Export diagrams**: every Mermaid diagram in the conversation is drawn at its full size and saved as a `.png` file (2x, white background) named after the diagram and the export time, e.g. `q2-diagram-20261210-095012.png`, one file per diagram. **Copy file** puts the PNG on the clipboard; with more than one, the button becomes **Open folder** and opens the exports folder instead. Mermaid 12.4.1 (MIT) is bundled in `ui/vendor/` and only loaded when you export diagrams.
- **Tidy exports folder**: every export goes into a folder named after the chat, with one subfolder per kind — `exports/<chat name>/Markdown/`, `Excel/`, `Diagrams/` (and `HTML/`, `JSON/` from chat).
- **Matches the IDE theme**: colours, fonts and corner radii come from the host's theme variables, in light and dark.

## Quick Setup

### Linux (Fedora)

> **Requirements:** Fedora Linux, **Python 3.10+**, `git`, and **Antigravity IDE** (`sudo dnf install -y python3 python3-pip git`).

1. Open **Antigravity IDE**.
2. Clone the repository:
   ```bash
   git clone https://github.com/wenxuedi/session-usage.git
   ```
3. Go into the project directory:
   ```bash
   cd session-usage
   ```
4. Run the setup script:
   ```bash
   bash install.sh
   ```

### macOS

> **Requirements:** macOS 12+, **Python 3.10+** from Homebrew or python.org (the Python that comes with Xcode is too old), `git`, and **Antigravity IDE** (`brew install python@3.12 git`).

1. Open **Antigravity IDE**.
2. Clone the repository:
   ```bash
   git clone https://github.com/wenxuedi/session-usage.git
   ```
3. Go into the project directory:
   ```bash
   cd session-usage
   ```
4. Run the setup script:
   ```bash
   bash install-macos.sh
   ```

The installer finds Homebrew and python.org Pythons on its own; to pick one, pass `--python /opt/homebrew/bin/python3.12`. It writes that interpreter's full path into `mcp_config.json`, because Antigravity started from the Dock doesn't see your shell's `PATH`.

### Windows (PowerShell)

> **Requirements:** Windows 10/11, **Python 3.10+**, `git`, and **Antigravity IDE** (`winget install -e --id Python.Python.3.12 Git.Git`).

1. Open **Antigravity IDE**.
2. Clone the repository:
   ```powershell
   git clone https://github.com/wenxuedi/session-usage.git
   ```
3. Go into the project directory:
   ```powershell
   cd session-usage
   ```
4. Run the setup script:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```

By default, the installer places the plugin in `%USERPROFILE%\.gemini\config\plugins\session-usage` with an isolated `.venv` (or `~/.gemini/config/plugins/session-usage` on Linux). Optional flags: `-Workspace <dir>` (`--workspace <dir>`), `-SystemPython` (`--system-python`), `-Uninstall` (`--uninstall`). On macOS the plugin goes to `~/.gemini/config/plugins/session-usage` as well, with the same flags plus `--python <path>`.

Antigravity IDE discovers the plugin automatically — no manual config or IDE restart required.

### Usage

- **UI**: Click **`+`** in the side pane or open **Session Usage** from the left sidebar.
- **Chat**: Ask *"Open the Session Usage & Telemetry dashboard"* or *"Export this conversation to Markdown"*.

### Pin sync between devices

Run the script for each device's system, signed in to the same Google account. Every script syncs through **My Drive/Antigravity** and turns pin sync on in the plugin, so there is nothing to type in the dashboard.

| System | Command | What it sets up |
| :--- | :--- | :--- |
| Linux (Fedora) | `bash setup-pin-sync.sh` | Installs rclone, connects Google Drive in the browser once, and mounts only that folder at every login (systemd user service) |
| macOS | `bash setup-pin-sync-macos.sh` | Installs Google Drive for desktop (Homebrew) and waits for you to sign in |
| Windows | `powershell -ExecutionPolicy Bypass -File .\setup-pin-sync.ps1` | Installs Google Drive for desktop (winget) and waits for you to sign in |

- Another folder name: `--folder-name "Antigravity Pins"` (Windows: `-FolderName`). Use the same name on every device.
- Already syncing with Dropbox, OneDrive or Syncthing: `--local-folder <path>` (Windows: `-LocalFolder`).
- Turn sync off: `--off` (Windows: `-Off`). Drive files are kept.
- Run the script on one device first, so the Drive folder exists before the others look for it; two devices creating it at the same moment can leave two folders with the same name.

#### Passphrase encryption

Open the cloud button's panel and enter a passphrase (8+ characters) under **Encrypt**, or run `.venv/bin/python server.py --set-pin-sync-passphrase` (asks for it on the terminal). Then everything the plugin writes to the shared folder is encrypted with AES-256-GCM, with a key derived from the passphrase by scrypt: chat databases, brain files, annotations, chat titles and device names, and the pin files. Only chat ids, update times and a hash of each chat's rows stay readable. Each device keeps the derived key in its plugin data (`pin_sync_key.json`, readable only by you), never the passphrase.

- Turning encryption on deletes the copies already in the folder; they are uploaded again encrypted. Earlier plain copies may still be in your Drive's trash: empty it to remove them.
- On each other device, enter the same passphrase (**Unlock**). Until then that device stops syncing and never writes unencrypted copies.
- **Change** or **Remove encryption** (or **Reset** on a device that forgot the passphrase) deletes the copies in the folder and starts over; the other devices lock until they get the new passphrase. A forgotten passphrase can't be recovered, but chats on each device are kept.
- Update the plugin on every device first: an older pin-sync version doesn't know about encryption.
- Needs the Python package `cryptography`, which the install scripts add.

### Update / Uninstall

- **Update (Linux)**: `git pull && bash install.sh`
- **Update (macOS)**: `git pull && bash install-macos.sh`
- **Update (Windows)**: `git pull; powershell -ExecutionPolicy Bypass -File .\install.ps1`
- **Refresh MCP**: After updating, refresh `session-usage_usage` under **Additional Options (`...`) > MCP Servers**.
- **Uninstall (Linux)**: `bash install.sh --uninstall`
- **Uninstall (macOS)**: `bash install-macos.sh --uninstall`
- **Uninstall (Windows)**: `powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall`
