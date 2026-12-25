#!/usr/bin/env python3
"""The panel behind the icon in each chat's title bar: the chat card (export, clear exports, pin) of ../../server.py.

Antigravity starts this process, gives it a port and a token, and opens "/?token=...&conversationId=..." in the side
pane. Only this computer can connect, and every call needs the token.
"""

import hmac
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PLUGIN_ROOT))

import server  # noqa: E402

TOKEN = os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN", "")
MAX_BODY_BYTES = 64 * 1024 * 1024  # diagrams arrive as base64 PNG (server.py allows 40 MB of them)


def open_chat(conversation_id: str = "") -> dict:
    """What the card shows first. An error rather than another chat when this one isn't found."""
    payload = server._chat_actions_payload(conversation_id) if conversation_id else "Send a message in this chat first."
    if isinstance(payload, str):
        return {"content": [{"type": "text", "text": payload}], "isError": True}
    return {"content": [], "structuredContent": payload}


# Only what the card uses; deleting chats is left to the dashboard.
CALLS = {
    "open_chat": open_chat,
    **{name: getattr(server, name) for name in (
        "app_get_dashboard", "app_export_conversation", "app_get_diagrams", "app_get_mermaid_js",
        "app_save_diagram_images", "app_open_export_folder", "app_copy_export_file", "app_clear_exports",
        "app_set_pinned")},
}

BRIDGE = (Path(__file__).with_name("bridge.html")).read_text(encoding="utf-8")
APP_SCRIPT = "<script>\n(function() {\n  const app = window.__MCP_APP__;"


def page() -> str:
    html = server.chat_actions_html()
    if APP_SCRIPT not in html:
        raise RuntimeError("ui/index.html changed: the place for bridge.html was not found")
    return html.replace(APP_SCRIPT, BRIDGE + APP_SCRIPT, 1)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass  # request lines contain the token

    def _send(self, status: int, body: str, content_type: str = "application/json") -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path.split("?")[0] == "/":
            self._send(200, page(), "text/html")
        else:
            self._send(404, "{}")

    def do_POST(self) -> None:
        if not hmac.compare_digest(self.headers.get("X-Sidecar-Token", "").encode(), TOKEN.encode()):
            self.close_connection = True
            self._send(401, '{"error": "unauthorized"}')
            return
        try:
            size = int(self.headers.get("Content-Length", 0))
            if self.path.split("?")[0] != "/api/call" or not 0 < size <= MAX_BODY_BYTES:
                self.close_connection = True
                self._send(400, '{"error": "bad request"}')
                return
            call = json.loads(self.rfile.read(size))
            result = CALLS[call["name"]](**(call.get("arguments") or {}))
            if not isinstance(result, dict):
                result = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        except Exception as exc:  # shown in the card
            result = {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}], "isError": True}
        self._send(200, json.dumps(result))


def main() -> None:
    if not TOKEN:
        sys.exit("ANTIGRAVITY_SIDECAR_UI_TOKEN is not set: this is started by Antigravity, not by hand.")
    if os.environ.get("PLUGIN_DATA"):
        server._DATA_DIR = Path(os.environ["PLUGIN_DATA"])
    port = int(os.environ["ANTIGRAVITY_SIDECAR_WEB_PORT"])
    print(f"chat_actions listening on 127.0.0.1:{port}, data in {server._DATA_DIR}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
