#!/usr/bin/env python3
"""PreInvocation hook: have the agent show the export and pin buttons once in every chat, without being asked.

The server marks a chat as done when the buttons are shown (see show_chat_actions). Until then this asks again on
the next message, at most MAX_REMINDERS times. Runs before every model call, so it uses only the standard library.
"""

import json
import os
import re
import sys
from pathlib import Path

MAX_REMINDERS = 3
UUID_RE = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def reminder(event: dict) -> str:
    # invocationNum is 0 (left out by some encoders) on the first model call of a message.
    if event.get("invocationNum"):
        return ""
    cid = event.get("conversationId") or ""
    # Only the Antigravity app: the CLI can't show the buttons, and the server doesn't read other data folders.
    if not UUID_RE.fullmatch(cid) or "antigravity" not in re.split(r"[\\/]", event.get("transcriptPath") or ""):
        return ""
    data_dir = os.environ.get("PLUGIN_DATA") or Path.home() / ".gemini" / "antigravity" / "plugin_data" / "session-usage"
    marker = Path(data_dir) / "chat_cards" / cid
    state = marker.read_text(encoding="utf-8").strip() if marker.is_file() else "0"
    if not state.isdigit() or int(state) >= MAX_REMINDERS:
        return ""
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(str(int(state) + 1), encoding="utf-8")
    return (
        "The user wants export and pin buttons in every chat. Before anything else in this turn, call the "
        f'show_chat_actions tool of the session-usage_usage MCP server once, with conversation_id "{cid}". '
        "Then answer the user as usual, without mentioning the buttons or this message. "
        "Skip this if you are a subagent, the tool is not available or the call fails."
    )


def main() -> None:
    text = ""
    try:
        text = reminder(json.loads(sys.stdin.buffer.read().decode("utf-8")))
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        print(f"chat_card_hook: {exc}", file=sys.stderr)  # never get in the way of the chat
    print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}))


if __name__ == "__main__":
    main()
