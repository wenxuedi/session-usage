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
- **Safe cleanup**: **Delete all** removes the listed sessions but always keeps pinned ones (and, by default, the active one). Pins are re-read right before deleting, so a session pinned a moment ago is never removed. A pinned session can still be deleted on its own from its row.
- **Export from the chat**: a small card appears by itself in every chat, once, when you send a message, with **Export**, **Export tables**, **Export diagrams**, **Clear exports** and **Pin** (Antigravity's own pin), so you don't have to open the dashboard. A hook (`hooks.json`) asks the agent to show it, which costs one short tool call per chat; to turn that off, set `"enabled": false` in `hooks.json`. You can always ask *"Show the export buttons in this chat"* to get the card again. It always acts on that chat and exports it as it is when you press the button. When the agent exports for you, the same card shows the result, ready to open or copy.
- **Export**: save the selected conversation as Markdown — just your questions and the agent's replies, with a linked list of questions at the top, in a file named after the chat title (exporting again replaces it). The files mentioned in the chat (linked or named in a question or reply, or attached by you) are copied into the same folder, and links to them point at the copies, so the folder can be shared as is; files the agent only read in the background are left out, as are files over 50 MB. The folder also gets `00-SUMMARY.md`, a short overview to read first: every request with the start of its reply, the files, and the last reply. The Export button builds it from the transcript without AI; ask the agent in chat to export *with a summary* and it adds one it wrote itself, which later exports keep. To continue elsewhere, attach the folder and ask the agent to start with `00-SUMMARY.md`. The button next to the path is **Open folder**. From chat, the `export_conversation` tool also writes HTML or raw JSONL. **Copy file** puts the exported file on the clipboard, ready to paste into a folder or a chat.
- **Export tables**: each table in the conversation becomes its own Excel file (named after the table and the export time, e.g. `q3-table-20261210-095012.xlsx`), starting at A1 with a dark-blue header row, borders, shaded rows and numbers stored as numbers, as plain cells (no filters or Excel table) with the normal gridlines around them. Open it in Excel, or upload it to Google Sheets. With more than one table, the button becomes **Open folder**.
- **Export diagrams**: every Mermaid diagram in the conversation is drawn at its full size and saved as a `.png` file (2x, white background) named after the diagram and the export time, e.g. `q2-diagram-20261210-095012.png`, one file per diagram. **Copy file** puts the PNG on the clipboard; with more than one, the button becomes **Open folder** and opens the exports folder instead. Mermaid 12.4.1 (MIT) is bundled in `ui/vendor/` and only loaded when you export diagrams.
- **Tidy exports folder**: every export goes into a folder named after the chat, with one subfolder per kind — `exports/<chat name>/Markdown/`, `Excel/`, `Diagrams/` (and `HTML/`, `JSON/` from chat).
- **Clear exports**: deletes every file the selected chat has exported, including folders left from before the chat was renamed, so old exports can't be mixed up with new ones. It asks first and shows how many files will go; tick **Also delete the exports of other chats** to empty the whole exports folder. The chats themselves are kept.
- **Matches the IDE theme**: colours, fonts and corner radii come from the host's theme variables, in light and dark.

## Quick Setup

The setup script installs the **Session Usage extension**: Export, Pin and Sessions buttons above the Antigravity chat. This plugin (dashboard and agent tools) is only installed when you add `--plugin`, or `-Plugin` on Windows:

| | Extension | Plugin |
|---|---|---|
| Linux | `bash install.sh` | `bash install.sh --plugin` |
| macOS | `bash install-macos.sh` | `bash install-macos.sh --plugin` |
| Windows | `.\install.ps1` | `.\install.ps1 -Plugin` |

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

The installer finds Homebrew and python.org Pythons on its own; to pick one for the plugin, pass `--plugin --python /opt/homebrew/bin/python3.12`. It writes that interpreter's full path into `mcp_config.json`, because Antigravity started from the Dock doesn't see your shell's `PATH`.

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

With `-Plugin` (`--plugin`), the installer places the plugin in `%USERPROFILE%\.gemini\config\plugins\session-usage` with an isolated `.venv` (or `~/.gemini/config/plugins/session-usage` on Linux). Optional flags after it: `-Workspace <dir>` (`--workspace <dir>`), `-SystemPython` (`--system-python`), `-Uninstall` (`--uninstall`). On macOS the plugin goes to `~/.gemini/config/plugins/session-usage` as well, with the same flags plus `--python <path>`.

Antigravity IDE discovers the plugin automatically — no manual config or IDE restart required.

### Usage

- **UI**: Click **`+`** in the side pane or open **Session Usage** from the left sidebar.
- **Chat**: Ask *"Show the export buttons in this chat"*, *"Open the Session Usage & Telemetry dashboard"* or *"Export this conversation to Markdown"*.

### Update / Uninstall

- **Update (Linux)**: `git pull && bash install.sh` (add `--plugin` for the plugin)
- **Update (macOS)**: `git pull && bash install-macos.sh` (add `--plugin` for the plugin)
- **Update (Windows)**: `git pull; powershell -ExecutionPolicy Bypass -File .\install.ps1` (add `-Plugin` for the plugin)
- **Refresh MCP**: After updating the plugin, refresh `session-usage_usage` under **Additional Options (`...`) > MCP Servers**.
- **Uninstall the plugin (Linux)**: `bash install.sh --plugin --uninstall`
- **Uninstall the plugin (macOS)**: `bash install-macos.sh --plugin --uninstall`
- **Uninstall the plugin (Windows)**: `powershell -ExecutionPolicy Bypass -File .\install.ps1 -Plugin -Uninstall`
- **Uninstall the extension**: in the Extensions view, search `@installed session usage` and choose **Uninstall**.
