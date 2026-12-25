---
name: session-usage
description: Inspect Antigravity session telemetry, context window health, dual-layer turn timelines, codebase impact, subagent trees, and configurable quota budgets. Use when the user asks how many tokens, context, disk space, or quota a session or recent sessions have used, wants to export a conversation, or attaches an exported chat folder (one with a 00-SUMMARY.md) to read, summarize or continue.
---

# Session Usage & Telemetry

Use the `session-usage_usage` MCP tools to inspect context window utilization, codebase impact, token counts, and quota usage:

- Call `open_usage_dashboard` to display the interactive **Session Usage & Telemetry** dashboard in the side pane (or pass `conversation_id` to inspect a specific session).
- Call `show_chat_actions` with the current chat's `conversation_id` to show export buttons right in the chat (Markdown, tables to Excel, diagrams to PNG, clear exports) and a button to pin or unpin it. Use it when the user asks for export actions or buttons or a pin button, wants to export without saying what, or wants diagrams exported. Don't also export the chat yourself: the user presses the button. A hook also asks for it once in every chat.
- Call `get_quota_summary` to retrieve a cross-session summary of token usage (today, 7-day, 30-day, all-time) and configured quota limits without opening the UI.
- Call `export_conversation` with a `conversation_id` to export that conversation's transcript to a file: `format` is `html` (self-contained page styled like the chat view), `markdown` (only the user's questions and the agent's replies — no models, tokens or tool calls; files mentioned in the chat and an overview, `00-SUMMARY.md`, go into the same folder; `path` is that folder and `paths` lists every file; the default), `json` (raw transcript JSONL) or `xlsx` (every Markdown table in the user's questions and the agent's replies, each in its own Excel file, for Excel or Google Sheets; fails with a message if the conversation has no tables); pass `output_dir` to choose where it is written, otherwise it goes to the plugin's `exports/` data folder, in a folder named after the chat with one subfolder per kind (`Markdown/`, `Excel/`, `Diagrams/`, `HTML/`, `JSON/`). The result includes the file path. This tool can't export Mermaid diagrams: call `show_chat_actions` and point the user to its **Export diagrams** button, which saves each one as a full-size PNG file.
  - For Markdown, also pass `summary` when you know the conversation (it is the current one, or you have read it): a short Markdown summary, in the user's language, of the goal, decisions, results and open points. Don't include passwords or tokens, and don't guess at a conversation you haven't read.

## Reading an exported chat folder

When the user attaches or points to a folder that contains `00-SUMMARY.md`, read that file first. Then open only the files it lists that the task needs: the full chat for exact wording, the copied files for their content at export time. If a copied file's original still exists, check the original before changing code. If `00-SUMMARY.md` has a **Summary** section covering fewer requests than the chat has, read the later requests too.

Token, context, and file activity metrics are measured directly from local session transcripts (`transcript.jsonl` / `transcript_full.jsonl`) and local SQLite metadata (`conversation_summaries.db`, `conversations/<id>.db`), while quota/budget limits are user-configured in the dashboard settings.
