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
- **Export**: save the selected conversation as Markdown — just your questions and the agent's replies, with a linked list of questions at the top. From chat, the `export_conversation` tool also writes HTML or raw JSONL.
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

By default, the installer places the plugin in `%USERPROFILE%\.gemini\config\plugins\session-usage` with an isolated `.venv` (or `~/.gemini/config/plugins/session-usage` on Linux). Optional flags: `-Workspace <dir>` (`--workspace <dir>`), `-SystemPython` (`--system-python`), `-Uninstall` (`--uninstall`).

Antigravity IDE discovers the plugin automatically — no manual config or IDE restart required.

### Usage

- **UI**: Click **`+`** in the side pane or open **Session Usage** from the left sidebar.
- **Chat**: Ask *"Open the Session Usage & Telemetry dashboard"* or *"Export this conversation to Markdown"*.

### Update / Uninstall

- **Update (Linux)**: `git pull && bash install.sh`
- **Update (Windows)**: `git pull; powershell -ExecutionPolicy Bypass -File .\install.ps1`
- **Refresh MCP**: After updating, refresh `session-usage_usage` under **Additional Options (`...`) > MCP Servers**.
- **Uninstall (Linux)**: `bash install.sh --uninstall`
- **Uninstall (Windows)**: `powershell -ExecutionPolicy Bypass -File .\install.ps1 -Uninstall`
