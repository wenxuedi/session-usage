---
name: session-usage
description: Inspect Antigravity session telemetry, context window health, dual-layer turn timelines, codebase impact, subagent trees, and configurable quota budgets. Use when the user asks how many tokens, context, disk space, or quota a session or recent sessions have used.
---

# Session Usage & Telemetry

Use the `session-usage_usage` MCP tools to inspect context window utilization, codebase impact, token counts, and quota usage:

- Call `open_usage_dashboard` to display the interactive **Session Usage & Telemetry** dashboard in the side pane (or pass `conversation_id` to inspect a specific session).
- Call `get_quota_summary` to retrieve a cross-session summary of token usage (today, 7-day, 30-day, all-time) and configured quota limits without opening the UI.
- Call `export_conversation` with a `conversation_id` to export that conversation's transcript to a file: `format` is `html` (self-contained page styled like the chat view), `markdown` (only the user's questions and the agent's replies — no models, tokens or tool calls; the default) `json` (raw transcript JSONL) or `xlsx` (every Markdown table in the user's questions and the agent's replies, each in its own Excel file, for Excel or Google Sheets; fails with a message if the conversation has no tables); pass `output_dir` to choose where it is written, otherwise it goes to the plugin's `exports/` data folder, in a folder named after the chat with one subfolder per kind (`Markdown/`, `Excel/`, `Diagrams/`, `HTML/`, `JSON/`). The result includes the file path. Mermaid diagrams can't be exported from chat: they are drawn in the dashboard, so point the user to its **Export diagrams** button, which saves each one as a full-size PNG file.

Token, context, and file activity metrics are measured directly from local session transcripts (`transcript.jsonl` / `transcript_full.jsonl`) and local SQLite metadata (`conversation_summaries.db`, `conversations/<id>.db`), while quota/budget limits are user-configured in the dashboard settings.
