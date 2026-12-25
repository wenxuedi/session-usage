#!/usr/bin/env python3
"""MCP server & MCP App for inspecting Antigravity session telemetry, context health, and quotas."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

APP_URI = "ui://session-usage/dashboard.html"
CHAT_APP_URI = "ui://session-usage/chat-actions.html"
PLUGIN_ROOT = Path(__file__).resolve().parent
DEFAULT_HTML_PATH = PLUGIN_ROOT / "ui" / "index.html"
MERMAID_JS_PATH = PLUGIN_ROOT / "ui" / "vendor" / "mermaid.min.js"

DEFAULT_CONTEXT_CEILING = 256_000

DEFAULT_SETTINGS: dict[str, int] = {
    "daily_token_quota": 5_000_000,
    "monthly_token_quota": 100_000_000,
    "session_token_budget": 2_000_000,
    "context_limit_override": 0,
}

# Approximate context window sizes (tokens) by model family prefix/substring.
MODEL_CONTEXT_LIMITS: list[tuple[str, int]] = [
    ("gemini-4", 1_000_000),
    ("gemini-3", 1_000_000),
    ("gemini-2.5", 1_000_000),
    ("gemini-2", 1_000_000),
    ("gemini", 1_000_000),
    ("claude", 200_000),
    ("gpt-5", 400_000),
    ("gpt-4", 128_000),
    ("o3", 200_000),
    ("o4", 200_000),
]

_DATA_DIR: Path = Path.home() / ".gemini" / "antigravity" / "plugin_data" / "session-usage"
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_FILE_PATH_ARG_KEYS = ("Path", "AbsolutePath", "TargetFile", "filePath", "file_path", "target_file", "path")
_READ_TOOLS = {"read_file", "view_file", "read_document"}
_WRITE_TOOLS = {"write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "write_to_file"}
_WEB_TOOLS = {"search_web", "read_url_content"}


def _get_app_data_dir() -> Path:
    return Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR", Path.home() / ".gemini" / "antigravity"))


def _get_roots() -> list[tuple[str, Path]]:
    """Return (source_label, root_path) pairs for IDE and CLI data roots."""
    ide_dir = _get_app_data_dir()
    roots: list[tuple[str, Path]] = [("ide", ide_dir)]
    cli_dir = ide_dir.parent / "antigravity-cli"
    if cli_dir.is_dir():
        roots.append(("cli", cli_dir))
    return roots


def _settings_path() -> Path:
    return _DATA_DIR / "settings.json"


def load_settings() -> dict[str, int]:
    settings = dict(DEFAULT_SETTINGS)
    path = _settings_path()
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            for key in DEFAULT_SETTINGS:
                if key in raw and isinstance(raw[key], (int, float)):
                    settings[key] = max(0, int(raw[key]))
        except (OSError, ValueError):
            pass
    return settings


def save_settings(new_settings: dict[str, int]) -> dict[str, int]:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    merged = load_settings()
    for key in DEFAULT_SETTINGS:
        if key in new_settings:
            merged[key] = max(0, int(new_settings[key]))
    _settings_path().write_text(json.dumps(merged, indent=2), encoding="utf-8")
    return merged


def _pins_path() -> Path:
    return _DATA_DIR / "pins.json"


def load_pins() -> set[str]:
    """Pinned conversation ids. Pinned sessions are skipped by batch delete."""
    path = _pins_path()
    if not path.is_file():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(raw, list):
        return set()
    return {str(x) for x in raw if isinstance(x, str) and _UUID_RE.match(x)}


def save_pins(pins: set[str]) -> None:
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    _pins_path().write_text(json.dumps(sorted(pins), indent=2), encoding="utf-8")


def all_pinned_ids() -> set[str]:
    """Plugin pins plus conversations pinned in Antigravity itself (read fresh from ConversationService)."""
    native = {cid for cid, meta in fetch_conversation_metadata().items() if meta.get("pinned")}
    return load_pins() | native


def _conversation_annotations(conversation_id: str) -> dict[str, Any] | None:
    """Current annotations (title, pinned, ...) of one conversation from ConversationService, or None."""
    page_token = ""
    for _ in range(10):
        body: dict[str, Any] = {"pageSize": 100, "includeArchived": True}
        if page_token:
            body["pageToken"] = page_token
        payload = _call_conversation_service("ListConversations", body, timeout=2.0)
        if not payload:
            return None
        for conv in payload.get("conversations", []):
            if conv.get("id") == conversation_id:
                return dict(conv.get("annotations") or {})
        page_token = payload.get("nextPageToken") or ""
        if not page_token:
            return None
    return None


def _set_native_pin(conversation_id: str, pinned: bool) -> bool:
    """Pin/unpin in Antigravity itself. Sends the full current annotations so the title etc. are kept."""
    annotations = _conversation_annotations(conversation_id)
    if annotations is None:
        return False
    annotations["pinned"] = pinned
    res = _call_conversation_service(
        "UpdateConversation", {"conversationId": conversation_id, "annotations": annotations}, timeout=3.0
    )
    return bool(res) and bool((res.get("annotations") or {}).get("pinned")) == pinned


def _discard_local_pin(conversation_id: str) -> None:
    pins = load_pins()
    if conversation_id in pins:
        pins.discard(conversation_id)
        save_pins(pins)


def set_pinned(conversation_id: str, pinned: bool) -> tuple[bool, str]:
    """Pin state lives in Antigravity; pins.json is only a fallback when Antigravity can't be reached."""
    if not _UUID_RE.match(conversation_id or ""):
        return False, "Invalid conversation ID."
    native_ok = _set_native_pin(conversation_id, pinned)
    if not pinned:
        _discard_local_pin(conversation_id)
        if native_ok:
            return True, "Unpinned."
        # Still pinned in Antigravity if we couldn't reach it.
        meta = fetch_conversation_metadata().get(conversation_id, {})
        if meta.get("pinned"):
            return False, "Couldn't unpin: Antigravity didn't respond. Try again or unpin it in Antigravity."
        return True, "Unpinned."
    if native_ok:
        _discard_local_pin(conversation_id)
        return True, "Pinned."
    pins = load_pins()
    pins.add(conversation_id)
    save_pins(pins)
    return True, "Pinned in this plugin only (Antigravity didn't respond)."


def infer_context_limit(model_name: str, override: int = 0) -> int:
    if override > 0:
        return override
    # Antigravity compacts around 256k by default; use 256k as working ceiling unless overridden
    lower = (model_name or "").lower()
    if not lower:
        return DEFAULT_CONTEXT_CEILING
    for pattern, limit in MODEL_CONTEXT_LIMITS:
        if pattern in lower:
            return min(limit, DEFAULT_CONTEXT_CEILING) if limit > DEFAULT_CONTEXT_CEILING else limit
    return DEFAULT_CONTEXT_CEILING


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _extract_user_title(content: str) -> str:
    match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
    text = (match.group(1) if match else content).strip()
    text = re.sub(r"\s+", " ", text)
    if not text:
        return ""
    return text[:80] + ("…" if len(text) > 80 else "")


def _read_varint(buf: bytes, offset: int) -> tuple[int, int]:
    val = 0
    shift = 0
    length = len(buf)
    while offset < length:
        b = buf[offset]
        offset += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, offset
        shift += 7
        if shift > 63:
            break
    return val, offset


def _parse_proto(buf: bytes) -> list[tuple[int, int, Any]]:
    """Minimal protobuf wire decoder returning [(tag, wire_type, value), ...]."""
    fields: list[tuple[int, int, Any]] = []
    offset = 0
    length = len(buf)
    while offset < length:
        key, offset = _read_varint(buf, offset)
        tag = key >> 3
        wire = key & 0x07
        if tag == 0:
            break
        if wire == 0:
            val, offset = _read_varint(buf, offset)
            fields.append((tag, wire, val))
        elif wire == 1:
            if offset + 8 > length:
                break
            fields.append((tag, wire, buf[offset : offset + 8]))
            offset += 8
        elif wire == 2:
            size, offset = _read_varint(buf, offset)
            if size < 0 or offset + size > length:
                break
            fields.append((tag, wire, buf[offset : offset + size]))
            offset += size
        elif wire == 5:
            if offset + 4 > length:
                break
            fields.append((tag, wire, buf[offset : offset + 4]))
            offset += 4
        else:
            break
    return fields


def _as_printable_str(data: bytes) -> str:
    try:
        s = data.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    if any(ord(c) < 32 and c not in "\t\n\r" for c in s):
        return ""
    return s.strip()


def _parse_workspace_uris(raw_uris: list[str]) -> tuple[str, str]:
    """Return (workspace_name, workspace_path) from file:// URIs or paths."""
    for raw in raw_uris:
        if not raw:
            continue
        cleaned = raw.strip()
        if cleaned.lower().startswith("file://"):
            parsed = urllib.parse.urlparse(cleaned)
            path = urllib.parse.unquote(parsed.path)
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                cleaned = f"//{parsed.netloc}{path}"
            elif re.match(r"^/[A-Za-z]:", path):
                cleaned = path[1:]
            else:
                cleaned = path
            if os.name == "nt" and cleaned:
                cleaned = os.path.normpath(cleaned)
        cleaned = cleaned.rstrip("/\\")
        if not cleaned:
            continue
        parts = [p for p in re.split(r"[/\\]", cleaned) if p]
        name = parts[-1] if parts else cleaned
        return name, cleaned
    return "", ""


def _sqlite_ro_uri(db_path: Path) -> str:
    """Build a cross-platform SQLite read-only URI (handles Windows drive letters, spaces, #, ?)."""
    return f"{db_path.resolve().as_uri()}?mode=ro"


def _read_sqlite_summaries(root_dir: Path) -> dict[str, dict[str, Any]]:
    """Read conversation_summaries.db for title, parent_id (subagent), workspaces, and mtime."""
    db_path = root_dir / "conversation_summaries.db"
    if not db_path.is_file():
        return {}
    result: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=1.0)
        try:
            cur = conn.execute("SELECT id, summary FROM conversation_summaries")
            for cid, blob in cur.fetchall():
                if not cid or not isinstance(blob, (bytes, bytearray)):
                    continue
                fields = _parse_proto(bytes(blob))
                title = ""
                parent_id = ""
                step_count = 0
                mtime_iso = ""
                raw_uris: list[str] = []

                for tag, wire, val in fields:
                    if tag == 1 and wire == 2:
                        s = _as_printable_str(val)
                        if s:
                            title = s
                    elif tag == 2 and wire == 0:
                        step_count = int(val)
                    elif tag == 3 and wire == 2:
                        # Timestamp protobuf { seconds: tag 1 }
                        for st_tag, st_wire, st_val in _parse_proto(val):
                            if st_tag == 1 and st_wire == 0 and st_val > 1_000_000_000:
                                mtime_iso = datetime.fromtimestamp(st_val, tz=timezone.utc).isoformat()
                    elif tag in (9, 17, 21) and wire == 2:
                        for sub_tag, sub_wire, sub_val in _parse_proto(val):
                            if sub_tag in (1, 2) and sub_wire == 2:
                                u = _as_printable_str(sub_val)
                                if u:
                                    raw_uris.append(u)
                    elif tag == 23 and wire == 2:
                        # Parent conversation UUID
                        cand = _as_printable_str(val)
                        if _UUID_RE.match(cand):
                            parent_id = cand
                        else:
                            for sub_tag, sub_wire, sub_val in _parse_proto(val):
                                if sub_wire == 2:
                                    c2 = _as_printable_str(sub_val)
                                    if _UUID_RE.match(c2):
                                        parent_id = c2
                                        break

                ws_name, ws_path = _parse_workspace_uris(raw_uris)
                result[str(cid)] = {
                    "title": title,
                    "parent_id": parent_id,
                    "step_count": step_count,
                    "updated_at": mtime_iso,
                    "workspace": ws_name,
                    "workspace_path": ws_path,
                }
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return result


def _read_indb_metadata(db_path: Path) -> dict[str, Any]:
    """Fallback metadata from <id>.db (workspace paths + initial user prompt + subagent role)."""
    if not db_path.is_file():
        return {}
    info: dict[str, Any] = {}
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=0.8)
        try:
            # Workspace paths from trajectory_metadata_blob
            try:
                row = conn.execute(
                    "SELECT data FROM trajectory_metadata_blob WHERE id = 'main' LIMIT 1"
                ).fetchone()
                if row and isinstance(row[0], (bytes, bytearray)):
                    raw_uris: list[str] = []
                    for t1, w1, v1 in _parse_proto(bytes(row[0])):
                        if t1 == 1 and w1 == 2:
                            for t7, w7, v7 in _parse_proto(v1):
                                if t7 == 7 and w7 == 2:
                                    for t2, w2, v2 in _parse_proto(v7):
                                        if t2 == 2 and w2 == 2:
                                            s = _as_printable_str(v2)
                                            if s:
                                                raw_uris.append(s)
                    ws_name, ws_path = _parse_workspace_uris(raw_uris)
                    if ws_name:
                        info["workspace"] = ws_name
                        info["workspace_path"] = ws_path
            except sqlite3.Error:
                pass

            # Role / parent from steps idx=0 or task_details
            try:
                rows = conn.execute(
                    "SELECT step_type, task_details, step_payload FROM steps WHERE idx <= 2 ORDER BY idx ASC"
                ).fetchall()
                for step_type, task_details, step_payload in rows:
                    if isinstance(task_details, (bytes, bytearray)) and task_details:
                        # Look for printable role string
                        for _, w, v in _parse_proto(bytes(task_details)):
                            if w == 2:
                                s = _as_printable_str(v)
                                if s and 2 <= len(s) <= 48 and not _UUID_RE.match(s):
                                    info["subagent_role"] = s
                                    break
                    if step_type == 14 and isinstance(step_payload, (bytes, bytearray)) and not info.get("prompt_title"):
                        for t19, w19, v19 in _parse_proto(bytes(step_payload)):
                            if t19 == 19 and w19 == 2:
                                for t2, w2, v2 in _parse_proto(v19):
                                    if t2 == 2 and w2 == 2:
                                        s = _as_printable_str(v2)
                                        if s:
                                            info["prompt_title"] = _extract_user_title(s)
                                            break
            except sqlite3.Error:
                pass
        finally:
            conn.close()
    except sqlite3.Error:
        return {}
    return info


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int

            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_uint32(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return False
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _discover_ls_connections() -> list[tuple[str, str]]:
    """Return candidate (addr, csrf_token) pairs from env or daemon hub_*.json files."""
    candidates: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    env_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    env_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if env_addr and env_csrf:
        pair = (env_addr, env_csrf)
        candidates.append(pair)
        seen.add(pair)

    daemon_dir = _get_app_data_dir() / "daemon"
    if daemon_dir.is_dir():
        hub_files = sorted(
            daemon_dir.glob("hub_*.json"),
            key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
            reverse=True,
        )
        for hub_file in hub_files:
            try:
                data = json.loads(hub_file.read_text(encoding="utf-8"))
                pid = int(data.get("pid", 0))
                http_port = int(data.get("httpPort", 0))
                csrf = str(data.get("csrfToken", "")).strip()
                if http_port > 0 and csrf and _is_pid_alive(pid):
                    pair = (f"127.0.0.1:{http_port}", csrf)
                    if pair not in seen:
                        candidates.append(pair)
                        seen.add(pair)
            except (OSError, ValueError, TypeError):
                continue

    return candidates


def _call_conversation_service(method: str, body: dict[str, Any], timeout: float = 2.0) -> dict[str, Any] | None:
    """Best-effort POST to ConversationService over Connect HTTP+JSON."""
    payload_bytes = json.dumps(body).encode("utf-8")
    for addr, csrf in _discover_ls_connections():
        url = f"http://{addr}/product.v1.ConversationService/{method}"
        req = urllib.request.Request(
            url,
            data=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": csrf,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            continue
    return None


def fetch_conversation_metadata() -> dict[str, dict[str, Any]]:
    """Best-effort fetch of conversation titles and run states from ConversationService."""
    result: dict[str, dict[str, Any]] = {}
    page_token = ""
    for _ in range(10):
        body: dict[str, Any] = {"pageSize": 100, "includeArchived": True}
        if page_token:
            body["pageToken"] = page_token
        payload = _call_conversation_service("ListConversations", body, timeout=1.5)
        if not payload:
            break
        for conv in payload.get("conversations", []):
            cid = conv.get("id")
            if not cid:
                continue
            ann = conv.get("annotations") or {}
            state = conv.get("state") or {}
            meta = conv.get("metadata") or {}
            title = (ann.get("title") or "").strip() or (state.get("summary") or "").strip()
            result[cid] = {
                "title": title,
                "run_state": state.get("runState", ""),
                "update_time": state.get("updateTime", ""),
                "create_time": meta.get("createTime", ""),
                "project_id": meta.get("projectId", ""),
                # Pinned from Antigravity's own conversation list.
                "pinned": bool(ann.get("pinned")),
            }
        page_token = payload.get("nextPageToken") or ""
        if not page_token:
            break
    return result


def _dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    try:
        for root, _, files in os.walk(path):
            for fname in files:
                try:
                    total += (Path(root) / fname).stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _conversation_disk_bytes(root_dir: Path, cid: str) -> int:
    total = _dir_size_bytes(root_dir / "brain" / cid)
    for suffix in (".db", ".db-wal", ".db-shm"):
        total += _dir_size_bytes(root_dir / "conversations" / f"{cid}{suffix}")
    total += _dir_size_bytes(root_dir / "annotations" / f"{cid}.pbtxt")
    total += _dir_size_bytes(root_dir / "implicit" / f"{cid}.pb")
    total += _dir_size_bytes(root_dir / "browser_recordings" / cid)
    return total


def _extract_file_path_from_args(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in _FILE_PATH_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return os.path.normpath(val.strip())
    return ""


def parse_transcript(
    transcript_path: Path,
    full_transcript_path: Path | None = None,
    brain_dir: Path | None = None,
    context_limit_override: int = 0,
) -> dict[str, Any]:
    """Parse transcript.jsonl (enriched with transcript_full.jsonl if present) into telemetry metrics."""
    total_input = 0
    total_cache_read = 0
    total_output = 0
    user_turns = 0
    tool_calls_count = 0
    commands_executed = 0
    subagents_invoked = 0
    web_requests = 0
    images_analyzed = 0
    cache_hits = 0
    cache_misses = 0
    compactions_count = 0
    peak_context = 0
    min_context: int | None = None
    first_context: int | None = None
    prev_context = 0
    first_ts: str | None = None
    last_ts: str | None = None
    fallback_title = ""
    latest_model = ""

    files_read_set: set[str] = set()
    files_modified_set: set[str] = set()
    models: dict[str, dict[str, Any]] = {}
    steps: list[dict[str, Any]] = []

    # Prefer transcript_full.jsonl for tool call arguments if available and not huge (>25MB)
    source_path = transcript_path
    if full_transcript_path and full_transcript_path.is_file():
        try:
            if full_transcript_path.stat().st_size <= 25 * 1024 * 1024:
                source_path = full_transcript_path
        except OSError:
            pass

    try:
        raw_lines = source_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        raw_lines = []

    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue

        created_at = entry.get("created_at")
        if created_at:
            if first_ts is None:
                first_ts = created_at
            last_ts = created_at

        entry_type = entry.get("type")
        if entry_type == "USER_INPUT":
            user_turns += 1
            if not fallback_title:
                fallback_title = _extract_user_title(entry.get("content", ""))
            continue

        if entry_type == "PLANNER_RESPONSE":
            in_tok = int(entry.get("input_tokens") or 0)
            cache_tok = int(entry.get("cache_read_tokens") or 0)
            out_tok = int(entry.get("output_tokens") or 0)
            model = str(entry.get("model") or "unknown")
            latest_model = model

            prompt_tok = in_tok + cache_tok
            turn_total = prompt_tok + out_tok

            if cache_tok > 0:
                cache_hits += 1
            else:
                cache_misses += 1

            compacted = False
            if prev_context > 20_000 and prompt_tok < prev_context * 0.65:
                compacted = True
                compactions_count += 1
            prev_context = prompt_tok

            if prompt_tok > peak_context:
                peak_context = prompt_tok
            if prompt_tok > 0:
                if min_context is None or prompt_tok < min_context:
                    min_context = prompt_tok
                if first_context is None:
                    first_context = prompt_tok

            total_input += in_tok
            total_cache_read += cache_tok
            total_output += out_tok

            tcalls = entry.get("tool_calls") or []
            tool_names: list[str] = []
            if isinstance(tcalls, list):
                tool_calls_count += len(tcalls)
                for tc in tcalls:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name", ""))
                    if tname:
                        tool_names.append(tname)
                    if tname == "run_command":
                        commands_executed += 1
                    elif tname == "invoke_subagent":
                        subagents_invoked += 1
                    elif tname in _WEB_TOOLS:
                        web_requests += 1
                    elif tname in _READ_TOOLS:
                        fpath = _extract_file_path_from_args(tc.get("args") or tc.get("arguments"))
                        if fpath:
                            files_read_set.add(fpath)
                    elif tname in _WRITE_TOOLS:
                        fpath = _extract_file_path_from_args(tc.get("args") or tc.get("arguments"))
                        if fpath:
                            files_modified_set.add(fpath)
                    if "screenshot" in tname.lower() or "image" in tname.lower():
                        images_analyzed += 1

            if model not in models:
                models[model] = {
                    "model": model,
                    "calls": 0,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "context_limit": infer_context_limit(model, context_limit_override),
                }
            m = models[model]
            m["calls"] += 1
            m["input_tokens"] += in_tok
            m["cache_read_tokens"] += cache_tok
            m["output_tokens"] += out_tok
            m["total_tokens"] += turn_total

            steps.append(
                {
                    "step_index": int(entry.get("step_index") or 0),
                    "created_at": created_at or "",
                    "model": model,
                    "input_tokens": in_tok,
                    "cache_read_tokens": cache_tok,
                    "output_tokens": out_tok,
                    "prompt_tokens": prompt_tok,
                    "turn_total_tokens": turn_total,
                    "compacted": compacted,
                    "tool_count": len(tool_names),
                    "tool_names": tool_names[:6],
                }
            )

    # Count uploaded images in brain/<cid>/.user_uploaded
    if brain_dir is not None:
        uploaded_dir = brain_dir / ".user_uploaded"
        if uploaded_dir.is_dir():
            try:
                images_analyzed += sum(1 for f in uploaded_dir.iterdir() if f.is_file())
            except OSError:
                pass

    total_prompt = total_input + total_cache_read
    total_tokens = total_prompt + total_output
    cache_hit_rate_pct = round((total_cache_read / total_prompt) * 100, 1) if total_prompt > 0 else 0.0

    latest_step = steps[-1] if steps else None
    current_context_tokens = latest_step["prompt_tokens"] if latest_step else 0
    latest_prompt_tokens = latest_step["prompt_tokens"] if latest_step else 0
    latest_fresh_tokens = latest_step["input_tokens"] if latest_step else 0
    latest_output_tokens = latest_step["output_tokens"] if latest_step else 0
    active_limit = infer_context_limit(latest_model, context_limit_override)
    context_utilization_pct = (
        round((current_context_tokens / active_limit) * 100, 2) if active_limit > 0 else 0.0
    )

    avg_context = round(sum(s["prompt_tokens"] for s in steps) / len(steps)) if steps else 0
    avg_cached = round(total_cache_read / cache_hits) if cache_hits > 0 else 0
    net_growth = (current_context_tokens - first_context) if first_context is not None else 0
    # Cache speedup heuristic: uncached prefill vs cached prefill
    cache_speedup = round(1.0 + (cache_hit_rate_pct / 100.0) * 5.0, 1) if cache_hits > 0 else 1.0

    mtime_iso = ""
    try:
        mtime_iso = datetime.fromtimestamp(transcript_path.stat().st_mtime, tz=timezone.utc).isoformat()
    except OSError:
        pass

    files_read = sorted(files_read_set)
    files_modified = sorted(files_modified_set)

    # Heuristic token allocation breakdown for the Context Health bar (sums <= current_context_tokens)
    est_prompts = min(current_context_tokens, user_turns * 450)
    est_replies = min(max(0, current_context_tokens - est_prompts), total_output)
    est_files = min(
        max(0, current_context_tokens - est_prompts - est_replies),
        (len(files_read) + len(files_modified)) * 1800,
    )
    est_commands = min(
        max(0, current_context_tokens - est_prompts - est_replies - est_files),
        commands_executed * 900,
    )
    est_media = min(
        max(0, current_context_tokens - est_prompts - est_replies - est_files - est_commands),
        web_requests * 1500 + images_analyzed * 1200,
    )
    est_other = max(0, current_context_tokens - est_prompts - est_replies - est_files - est_commands - est_media)

    return {
        "fallback_title": fallback_title,
        "model": latest_model or "unknown",
        "context_limit": active_limit,
        "current_context_tokens": current_context_tokens,
        "latest_prompt_tokens": latest_prompt_tokens,
        "latest_fresh_tokens": latest_fresh_tokens,
        "latest_output_tokens": latest_output_tokens,
        "latest_compacted": bool(latest_step["compacted"]) if latest_step else False,
        "peak_context_tokens": peak_context,
        "min_context_tokens": min_context or 0,
        "avg_context_tokens": avg_context,
        "net_growth_tokens": net_growth,
        "compactions_count": compactions_count,
        "context_utilization_pct": context_utilization_pct,
        "total_input_tokens": total_input,
        "total_cache_read_tokens": total_cache_read,
        "total_output_tokens": total_output,
        "total_tokens": total_tokens,
        "cache_hit_rate_pct": cache_hit_rate_pct,
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "avg_cached_tokens": avg_cached,
        "cache_speedup": cache_speedup,
        "user_turns": user_turns,
        "llm_calls": len(steps),
        "tool_calls_count": tool_calls_count,
        "commands_executed": commands_executed,
        "subagents_invoked": subagents_invoked,
        "web_requests": web_requests,
        "images_analyzed": images_analyzed,
        "files_read": files_read,
        "files_modified": files_modified,
        "context_breakdown": {
            "prompts": est_prompts,
            "replies": est_replies,
            "files": est_files,
            "commands": est_commands,
            "media": est_media,
            "other": est_other,
        },
        "first_ts": first_ts or mtime_iso,
        "last_ts": last_ts or mtime_iso,
        "models": sorted(models.values(), key=lambda x: x["total_tokens"], reverse=True),
        "steps": steps[-250:],
        "total_steps_recorded": len(steps),
    }


def collect_all_sessions(settings: dict[str, int]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    conv_meta = fetch_conversation_metadata()
    current_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    override = settings.get("context_limit_override", 0)

    sessions: list[dict[str, Any]] = []
    seen_cids: set[str] = set()

    now = datetime.now(timezone.utc)
    start_of_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff_7d = now - timedelta(days=7)
    cutoff_30d = now - timedelta(days=30)

    today_tokens = 0
    last_7d_tokens = 0
    last_30d_tokens = 0
    all_time_tokens = 0
    all_time_input = 0
    all_time_cache = 0
    all_time_output = 0

    for source_label, root_dir in _get_roots():
        brain_root = root_dir / "brain"
        if not brain_root.is_dir():
            continue
        sqlite_summaries = _read_sqlite_summaries(root_dir)

        for child in brain_root.iterdir():
            if not child.is_dir():
                continue
            cid = child.name
            if cid in seen_cids:
                continue
            transcript = child / ".system_generated" / "logs" / "transcript.jsonl"
            if not transcript.is_file():
                continue
            seen_cids.add(cid)

            full_transcript = child / ".system_generated" / "logs" / "transcript_full.jsonl"
            parsed = parse_transcript(transcript, full_transcript, child, override)

            meta = conv_meta.get(cid, {})
            sql_meta = sqlite_summaries.get(cid, {})
            indb_meta = _read_indb_metadata(root_dir / "conversations" / f"{cid}.db")

            parent_id = sql_meta.get("parent_id", "")
            subagent_role = indb_meta.get("subagent_role", "")
            is_subagent = bool(parent_id or subagent_role)

            title = (
                meta.get("title")
                or sql_meta.get("title")
                or indb_meta.get("prompt_title")
                or parsed["fallback_title"]
                or (f"Subagent: {subagent_role}" if subagent_role else f"Session {cid[:8]}")
            )
            updated = meta.get("update_time") or sql_meta.get("updated_at") or parsed["last_ts"] or ""
            workspace = sql_meta.get("workspace") or indb_meta.get("workspace") or ""
            workspace_path = sql_meta.get("workspace_path") or indb_meta.get("workspace_path") or ""
            disk_bytes = _conversation_disk_bytes(root_dir, cid)

            for st in parsed["steps"]:
                dt = _parse_iso(st["created_at"]) or _parse_iso(updated)
                tok = st["turn_total_tokens"]
                if dt is not None:
                    if dt >= start_of_today:
                        today_tokens += tok
                    if dt >= cutoff_7d:
                        last_7d_tokens += tok
                    if dt >= cutoff_30d:
                        last_30d_tokens += tok

            all_time_tokens += parsed["total_tokens"]
            all_time_input += parsed["total_input_tokens"]
            all_time_cache += parsed["total_cache_read_tokens"]
            all_time_output += parsed["total_output_tokens"]

            sessions.append(
                {
                    "conversation_id": cid,
                    "title": title,
                    "source": source_label,
                    "workspace": workspace,
                    "workspace_path": workspace_path,
                    "parent_id": parent_id,
                    "is_subagent": is_subagent,
                    "subagent_role": subagent_role or ("subagent" if is_subagent else ""),
                    "disk_bytes": disk_bytes,
                    "is_current": (cid == current_id) or (meta.get("run_state") == "RUN_STATE_RUNNING"),
                    "run_state": meta.get("run_state", ""),
                    "project_id": meta.get("project_id", ""),
                    "pinned_in_ide": bool(meta.get("pinned")),
                    "updated_at": updated,
                    **parsed,
                }
            )

    # Also include conversations reported by ConversationService that lack local brain/ transcripts
    # (e.g., empty conversations or entries whose brain/ directory was previously deleted on disk).
    ide_root = _get_app_data_dir()
    for cid, meta in conv_meta.items():
        if cid in seen_cids or not _UUID_RE.match(cid):
            continue
        seen_cids.add(cid)
        disk_bytes = sum(_conversation_disk_bytes(root_dir, cid) for _, root_dir in _get_roots())
        sessions.append(
            {
                "conversation_id": cid,
                "title": meta.get("title") or f"Session {cid[:8]}",
                "source": "ide",
                "workspace": "",
                "workspace_path": "",
                "parent_id": "",
                "is_subagent": False,
                "subagent_role": "",
                "disk_bytes": disk_bytes,
                "is_current": (cid == current_id) or (meta.get("run_state") == "RUN_STATE_RUNNING"),
                "run_state": meta.get("run_state", ""),
                "project_id": meta.get("project_id", ""),
                "pinned_in_ide": bool(meta.get("pinned")),
                "updated_at": meta.get("update_time") or meta.get("create_time") or "",
                "fallback_title": "",
                "model": "unknown",
                "context_limit": infer_context_limit("unknown", override),
                "current_context_tokens": 0,
                "latest_prompt_tokens": 0,
                "latest_fresh_tokens": 0,
                "latest_output_tokens": 0,
                "latest_compacted": False,
                "peak_context_tokens": 0,
                "min_context_tokens": 0,
                "avg_context_tokens": 0,
                "net_growth_tokens": 0,
                "compactions_count": 0,
                "context_utilization_pct": 0.0,
                "total_input_tokens": 0,
                "total_cache_read_tokens": 0,
                "total_output_tokens": 0,
                "total_tokens": 0,
                "cache_hit_rate_pct": 0.0,
                "cache_hits": 0,
                "cache_misses": 0,
                "avg_cached_tokens": 0,
                "cache_speedup": 1.0,
                "user_turns": 0,
                "llm_calls": 0,
                "tool_calls_count": 0,
                "commands_executed": 0,
                "subagents_invoked": 0,
                "web_requests": 0,
                "images_analyzed": 0,
                "files_read": [],
                "files_modified": [],
                "context_breakdown": {
                    "prompts": 0,
                    "replies": 0,
                    "files": 0,
                    "commands": 0,
                    "media": 0,
                    "other": 0,
                },
                "first_ts": meta.get("create_time") or "",
                "last_ts": meta.get("update_time") or "",
                "models": [],
                "steps": [],
                "total_steps_recorded": 0,
            }
        )

    # Build child subagent summary list for each parent
    children_map: dict[str, list[dict[str, Any]]] = {}
    for s in sessions:
        pid = s.get("parent_id")
        if pid:
            children_map.setdefault(pid, []).append(
                {
                    "conversation_id": s["conversation_id"],
                    "title": s["title"],
                    "subagent_role": s["subagent_role"],
                    "model": s["model"],
                    "total_tokens": s["total_tokens"],
                    "current_context_tokens": s["current_context_tokens"],
                    "llm_calls": s["llm_calls"],
                    "disk_bytes": s["disk_bytes"],
                    "updated_at": s["updated_at"],
                }
            )

    by_id = {s["conversation_id"]: s for s in sessions}
    for s in sessions:
        children = children_map.get(s["conversation_id"], [])
        s["subagents"] = children
        s["subagents_total_tokens"] = sum(c["total_tokens"] for c in children)
        pid = s.get("parent_id")
        s["parent_title"] = by_id[pid]["title"] if pid and pid in by_id else ""

    sessions.sort(key=lambda s: (1 if s["is_current"] else 0, s["updated_at"]), reverse=True)

    quotas = {
        "today_tokens": today_tokens,
        "last_7d_tokens": last_7d_tokens,
        "last_30d_tokens": last_30d_tokens,
        "all_time_tokens": all_time_tokens,
        "all_time_input_tokens": all_time_input,
        "all_time_cache_read_tokens": all_time_cache,
        "all_time_output_tokens": all_time_output,
        "session_count": len(sessions),
        "daily_quota_pct": (
            round((today_tokens / settings["daily_token_quota"]) * 100, 1)
            if settings["daily_token_quota"] > 0
            else None
        ),
        "monthly_quota_pct": (
            round((last_30d_tokens / settings["monthly_token_quota"]) * 100, 1)
            if settings["monthly_token_quota"] > 0
            else None
        ),
    }
    return sessions, quotas


def build_dashboard_payload(conversation_id: str | None = None) -> dict[str, Any]:
    settings = load_settings()
    sessions, quotas = collect_all_sessions(settings)
    pins = load_pins()
    for s in sessions:
        s["pinned"] = s["pinned_in_ide"] or s["conversation_id"] in pins

    selected = None
    if conversation_id:
        for s in sessions:
            if s["conversation_id"] == conversation_id:
                selected = s
                break
    if selected is None and sessions:
        # Prefer current or non-subagent human session
        for s in sessions:
            if s["is_current"]:
                selected = s
                break
        if selected is None:
            for s in sessions:
                if not s["is_subagent"]:
                    selected = s
                    break
        if selected is None:
            selected = sessions[0]

    session_summaries = [
        {
            "conversation_id": s["conversation_id"],
            "title": s["title"],
            "source": s["source"],
            "workspace": s["workspace"],
            "parent_id": s["parent_id"],
            "is_subagent": s["is_subagent"],
            "subagent_role": s["subagent_role"],
            "disk_bytes": s["disk_bytes"],
            "is_current": s["is_current"],
            "run_state": s["run_state"],
            "model": s["model"],
            "total_tokens": s["total_tokens"],
            "total_input_tokens": s["total_input_tokens"],
            "total_cache_read_tokens": s["total_cache_read_tokens"],
            "total_output_tokens": s["total_output_tokens"],
            "current_context_tokens": s["current_context_tokens"],
            "context_limit": s["context_limit"],
            "context_utilization_pct": s["context_utilization_pct"],
            "llm_calls": s["llm_calls"],
            "user_turns": s["user_turns"],
            "updated_at": s["updated_at"],
            "pinned": s["pinned"],
            "pinned_in_ide": s["pinned_in_ide"],
        }
        for s in sessions[:120]
    ]

    return {
        "selected_session": selected,
        "sessions": session_summaries,
        "quotas": quotas,
        "settings": settings,
        "exportables": conversation_exportables(selected["conversation_id"]) if selected else None,
        "exported_files": ({"conversation_id": selected["conversation_id"],
                            "files": count_exports(selected["conversation_id"]),
                            "all_files": count_exports(None)} if selected else None),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _handle_readonly_remove(func: Any, path: str, _exc: Any) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _remove_target(target: Path) -> None:
    if target.is_dir():
        if sys.version_info >= (3, 12):
            shutil.rmtree(target, onexc=_handle_readonly_remove)
        else:
            shutil.rmtree(target, onerror=_handle_readonly_remove)
        return

    for attempt in range(3):
        try:
            target.unlink()
            return
        except FileNotFoundError:
            return
        except (PermissionError, OSError):
            try:
                os.chmod(target, stat.S_IWRITE)
            except OSError:
                pass
            if attempt == 2:
                raise
            time.sleep(0.1)


def _delete_conversation_storage(conversation_id: str, delete_conversation: bool = False) -> tuple[bool, str]:
    if not _UUID_RE.match(conversation_id):
        return False, "Invalid conversation ID format."
    rpc_deleted = False
    if delete_conversation:
        rpc_deleted = _call_conversation_service(
            "DeleteConversation",
            {"conversationId": conversation_id},
            timeout=3.0,
        ) is not None
    removed = 0
    errors: list[str] = []
    for _, root_dir in _get_roots():
        targets = [
            root_dir / "brain" / conversation_id,
            root_dir / "browser_recordings" / conversation_id,
            root_dir / "annotations" / f"{conversation_id}.pbtxt",
            root_dir / "implicit" / f"{conversation_id}.pb",
            root_dir / "conversations" / f"{conversation_id}.db",
            root_dir / "conversations" / f"{conversation_id}.db-wal",
            root_dir / "conversations" / f"{conversation_id}.db-shm",
        ]
        for t in targets:
            if not t.exists():
                continue
            try:
                _remove_target(t)
                removed += 1
            except OSError as exc:
                errors.append(f"{t.name}: {exc}")

        db_path = root_dir / "conversation_summaries.db"
        if db_path.is_file():
            try:
                conn = sqlite3.connect(str(db_path), timeout=2.0)
                try:
                    conn.execute("DELETE FROM conversation_summaries WHERE id = ?", (conversation_id,))
                    conn.commit()
                finally:
                    conn.close()
            except sqlite3.Error:
                pass
    if rpc_deleted and removed > 0:
        msg = f"Deleted conversation and removed {removed} storage item(s)."
        if errors:
            msg += f" ({len(errors)} locked item(s) skipped)"
        return True, msg
    if rpc_deleted:
        msg = "Deleted conversation."
        if errors:
            msg += f" ({len(errors)} locked item(s) skipped)"
        return True, msg
    if removed > 0:
        msg = f"Removed {removed} storage item(s)."
        if errors:
            msg += f" ({len(errors)} locked item(s) skipped)"
        return True, msg
    if errors:
        return False, f"Failed to remove {errors[0]}"
    return False, "No storage artifacts found for this conversation."


_EXPORT_FORMATS = {"html": ".html", "markdown": ".md", "json": ".jsonl", "xlsx": ".xlsx"}
_EXPORT_TEXT_KEYS = ("content", "text", "response", "message", "output", "result")
_EXPORT_SKIP_KEYS = {
    "type", "created_at", "step_index", "model", "input_tokens", "cache_read_tokens",
    "output_tokens", "tool_calls", "source", "status", *_EXPORT_TEXT_KEYS,
}


def _find_transcript(conversation_id: str) -> tuple[Path | None, str]:
    """Return (transcript_path, source_label), preferring transcript_full.jsonl."""
    for source_label, root_dir in _get_roots():
        logs = root_dir / "brain" / conversation_id / ".system_generated" / "logs"
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            if (logs / name).is_file():
                return logs / name, source_label
    return None, ""


def _md_fence(text: str, lang: str = "") -> str:
    """Wrap text in a code fence longer than any backtick run inside it."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{lang}\n{text.rstrip()}\n{fence}"


def _entry_text(entry: dict[str, Any]) -> str:
    for key in _EXPORT_TEXT_KEYS:
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, (dict, list)) and val:
            return _md_fence(json.dumps(val, indent=2, ensure_ascii=False), "json")
    return ""


def _md_inline_args(args: Any) -> str | None:
    """Render small flat argument dicts on one line (key `value`); None when a code block reads better."""
    if not isinstance(args, dict) or not args or len(args) > 3:
        return None
    parts = []
    for key, val in args.items():
        if isinstance(val, (dict, list)):
            val = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
        if len(str(val)) > 90 or "\n" in str(val) or "`" in str(val):
            return None
        parts.append(f"{key} `{val}`")
    return " · ".join(parts)


_TOOL_RESULT_BOILERPLATE = re.compile(r"^(Created At|Completed At): \S+$|^Showing lines \d+-\d+ of \d+$")


def _preview_text(text: str, max_lines: int = 8, max_chars: int = 600) -> str:
    """Start of a long tool output without its boilerplate header, noting how much was left out."""
    lines = [ln for ln in text.strip().splitlines() if not _TOOL_RESULT_BOILERPLATE.match(ln)]
    shown = "\n".join(lines[:max_lines])
    cut_chars = len(shown) > max_chars
    if cut_chars:
        shown = shown[:max_chars].rstrip()
    hidden = len(lines) - max_lines
    if hidden > 0:
        shown += f"\n… {hidden} more line{'s' if hidden != 1 else ''}"
    elif cut_chars:
        shown += " …"
    return shown


def _md_preview_fence(text: str, lang: str = "", max_lines: int = 8, max_chars: int = 600) -> str:
    """Code-fence the start of a long output, noting how much was left out."""
    return _md_fence(_preview_text(text, max_lines, max_chars), lang)


def _fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"


def _render_transcript_markdown(conversation_id: str, title: str, entries: list[dict[str, Any]]) -> str:
    """Render only the conversation: each user question as a heading, followed by the agent's reply.
    No models, tokens, timestamps or tool calls. With several questions, a linked list of them comes first."""
    title = title or f"Conversation {conversation_id[:8]}"
    turns = [t for t in _collect_turns(entries) if t["user"] is not None or t["answer"]]

    def question_text(turn: dict[str, Any]) -> str:
        user = turn["user"]
        raw = next((user[k] for k in _EXPORT_TEXT_KEYS if isinstance(user.get(k), str)), "")
        return _user_request_text(raw).strip()

    def first_line(text: str, limit: int) -> str:
        line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "(empty message)")
        return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"

    questions = [t for t in turns if t["user"] is not None]
    lines = [f"# {title}", ""]
    if len(questions) > 1:
        for qno, turn in enumerate(questions, 1):
            label = first_line(question_text(turn), 100).replace("[", "\\[").replace("]", "\\]")
            lines.append(f"{qno}. [{label}](#q{qno})")
        lines += ["", "---", ""]

    qno = 0
    for turn in turns:
        if turn["user"] is not None:
            qno += 1
            q = question_text(turn)
            head = first_line(q, 120)
            lines += [f'<a id="q{qno}"></a>', "", f"## {head}", ""]
            if q and (q != head or "\n" in q):
                lines += ["\n".join("> " + ln.rstrip() + "  " if ln.strip() else ">" for ln in q.splitlines()), ""]
        lines += ["\n\n".join(turn["answer"]) if turn["answer"] else "_No reply._", "", "---", ""]

    while lines and lines[-1] in ("", "---"):
        lines.pop()
    return "\n".join(lines) + "\n"


def _user_request_text(text: str) -> str:
    match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", text, re.DOTALL)
    return match.group(1) if match else text


def _md_inline_html(text: str) -> str:
    """Escape text and render inline Markdown (code, bold, italic, links)."""
    # Swap code spans for placeholders first so bold/italic can wrap them (e.g. **`name`:**).
    codes: list[str] = []

    def stash(m: re.Match[str]) -> str:
        codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00{len(codes) - 1}\x00"

    s = html.escape(re.sub(r"`([^`\n]+)`", stash, text), quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", s)
    s = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s\"]+)\)",
        r'<a href="\2" target="_blank" rel="noopener noreferrer">\1</a>',
        s,
    )
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], s)


_MD_LIST_ITEM = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")


def _md_list_to_html(lines: list[str], i: int) -> tuple[str, int]:
    """Render a (possibly nested) list starting at lines[i]; returns (html, next index)."""
    first = _MD_LIST_ITEM.match(lines[i])
    assert first
    base = len(first.group(1).expandtabs(4))
    tag = "ol" if first.group(2)[0].isdigit() else "ul"
    items: list[list[str]] = []  # each item: [inline text, nested html...]
    while i < len(lines):
        line = lines[i]
        m = _MD_LIST_ITEM.match(line)
        indent = len(line) - len(line.lstrip()) if line.strip() else -1
        if m and len(m.group(1).expandtabs(4)) == base:
            if ("ol" if m.group(2)[0].isdigit() else "ul") != tag:
                break
            items.append([_md_inline_html(m.group(3))])
            i += 1
        elif m and len(m.group(1).expandtabs(4)) > base and items:
            nested, i = _md_list_to_html(lines, i)
            items[-1].append(nested)
        elif indent > base and items:
            items[-1][0] += " " + _md_inline_html(line.strip())
            i += 1
        elif not line.strip():
            # A blank line continues the list only if more items (or nested content) follow.
            j = i
            while j < len(lines) and not lines[j].strip():
                j += 1
            nxt = _MD_LIST_ITEM.match(lines[j]) if j < len(lines) else None
            if nxt and len(nxt.group(1).expandtabs(4)) >= base:
                i = j
            else:
                break
        else:
            break
    return f"<{tag}>" + "".join(f"<li>{''.join(it)}</li>" for it in items) + f"</{tag}>", i


def _md_to_html(text: str) -> str:
    """Small, safe Markdown renderer: fenced code, headings, lists, quotes, paragraphs."""
    blocks: list[str] = []
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    para: list[str] = []

    def flush_para() -> None:
        if para:
            blocks.append("<p>" + "<br>".join(_md_inline_html(p) for p in para) + "</p>")
            para.clear()

    while i < len(lines):
        line = lines[i]
        fence = re.match(r"^\s*(`{3,}|~{3,})\s*([\w+-]*)", line)
        if fence:
            flush_para()
            marker, lang = fence.group(1), fence.group(2)
            code: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(marker):
                code.append(lines[i])
                i += 1
            i += 1
            cls = f' class="lang-{html.escape(lang)}"' if lang else ""
            blocks.append(f"<pre><code{cls}>{html.escape(chr(10).join(code))}</code></pre>")
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            flush_para()
            level = min(len(heading.group(1)) + 2, 6)
            blocks.append(f"<h{level}>{_md_inline_html(heading.group(2))}</h{level}>")
            i += 1
            continue
        if _MD_LIST_ITEM.match(line):
            flush_para()
            html_list, i = _md_list_to_html(lines, i)
            blocks.append(html_list)
            continue
        if line.startswith(">"):
            flush_para()
            quote: list[str] = []
            while i < len(lines) and lines[i].startswith(">"):
                quote.append(lines[i][1:].lstrip())
                i += 1
            blocks.append(f"<blockquote>{_md_to_html(chr(10).join(quote))}</blockquote>")
            continue
        if not line.strip():
            flush_para()
        else:
            para.append(line)
        i += 1
    flush_para()
    return "\n".join(blocks)


def _fmt_clock(ts: str) -> str:
    dt = _parse_iso(ts)
    if dt is None:
        return ts or ""
    return dt.astimezone().strftime("%b %d, %Y %H:%M")


_HTML_EXPORT_CSS = """
:root {
  --side:#f2f2f1; --panel:#f8f8f7; --surface:#ffffff; --fg:#2a2a2b; --fg2:#4a4a4d; --muted:#8a8a8e;
  --border:#e6e6e4; --code-bg:#efefed; --accent:#3b63e0; --hover:rgba(0,0,0,.04);
}
@media (prefers-color-scheme: dark) {
  :root { --side:#1b1b1c; --panel:#202022; --surface:#2a2a2d; --fg:#ececee; --fg2:#c6c6ca; --muted:#8e8e93;
          --border:#323235; --code-bg:#2e2e31; --accent:#8aa4ff; --hover:rgba(255,255,255,.05); }
}
* { box-sizing:border-box; }
html, body { height:100%; }
body { margin:0; background:var(--side); color:var(--fg);
  font:15px/1.65 "Noto Sans","Inter",-apple-system,"Segoe UI",Roboto,sans-serif; -webkit-font-smoothing:antialiased; }
.app { display:flex; height:100vh; }

/* Sidebar */
.side { width:300px; flex-shrink:0; display:flex; flex-direction:column; padding:18px 10px 14px; overflow:hidden; }
.brand { padding:0 12px; font-size:16px; font-weight:700; letter-spacing:-.01em; }
.brand-sub { padding:2px 12px 0; font-size:12.5px; color:var(--muted); }
.side-stats { display:flex; gap:16px; padding:16px 12px 4px; }
.side-stats div { display:flex; flex-direction:column; }
.side-stats b { font-size:15px; font-weight:650; font-variant-numeric:tabular-nums; }
.side-stats span { font-size:11.5px; color:var(--muted); }
.side-label { display:flex; justify-content:space-between; padding:20px 12px 6px; font-size:13px; color:var(--muted); }
.qlist { flex:1; overflow-y:auto; display:flex; flex-direction:column; gap:2px; padding-bottom:8px; }
.qlink { display:flex; align-items:center; gap:10px; padding:9px 12px; border-radius:10px; color:var(--fg2);
  text-decoration:none; font-size:14.5px; border:1px solid transparent; }
.qlink:hover { background:var(--hover); color:var(--fg); }
.qlink.active { background:var(--surface); color:var(--fg); border-color:var(--border); box-shadow:0 1px 2px rgba(0,0,0,.06); }
.qlink .qt { flex:1; min-width:0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.qlink .qtime { flex-shrink:0; font-size:12.5px; color:var(--muted); font-variant-numeric:tabular-nums; }
.side-foot { padding:10px 12px 0; font-size:11.5px; color:var(--muted); border-top:1px solid var(--border); }
.side-foot code { font-size:10.5px; overflow-wrap:anywhere; }

/* Main */
.main { flex:1; min-width:0; display:flex; flex-direction:column; padding:0 14px 14px 0; }
.topbar { display:flex; align-items:center; justify-content:space-between; gap:16px; height:56px; padding:0 14px; }
.topbar .t { font-size:16px; color:var(--fg2); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
.topbar .m { font-size:12.5px; color:var(--muted); white-space:nowrap; }
.panel { flex:1; min-height:0; overflow-y:auto; background:var(--panel); border:1px solid var(--border); border-radius:16px; }
.chat { max-width:860px; margin:0 auto; padding:32px 40px 30vh; }

/* Turns */
.turn { scroll-margin-top:20px; padding-bottom:30px; }
.turn + .turn { padding-top:30px; border-top:1px solid var(--border); }
.urow { display:flex; justify-content:flex-end; }
.bubble { background:var(--surface); border:1px solid var(--border); border-radius:16px; padding:9px 16px; max-width:78%;
  transition:box-shadow .3s, border-color .3s; }
.turn.flash .bubble { border-color:var(--accent); box-shadow:0 0 0 4px color-mix(in srgb, var(--accent) 16%, transparent); }
.answer { padding-top:22px; }
.answer > :first-child { margin-top:0; }
.ameta { display:flex; flex-wrap:wrap; gap:4px 14px; margin-top:14px; font-size:12.5px; color:var(--muted);
  font-variant-numeric:tabular-nums; }
.ameta .q { font-weight:600; color:var(--fg2); }

/* Prose */
p { margin:0 0 12px; }
h3,h4,h5,h6 { margin:18px 0 8px; line-height:1.35; }
ul,ol { margin:0 0 12px; padding-left:22px; } li { margin:3px 0; } li > ul, li > ol { margin:4px 0 6px; }
blockquote { margin:0 0 12px; padding-left:12px; border-left:3px solid var(--border); color:var(--fg2); }
a { color:var(--accent); text-decoration:none; } a:hover { text-decoration:underline; }
code { font-family:"JetBrains Mono",ui-monospace,Menlo,Consolas,monospace; font-size:.86em; background:var(--code-bg);
  border-radius:5px; padding:1.5px 5px; }
pre { background:var(--code-bg); border-radius:10px; padding:12px 14px; overflow-x:auto; margin:0 0 12px; }
pre code { background:none; padding:0; font-size:12.5px; line-height:1.55; }
.bubble p:last-child, .answer p:last-child { margin-bottom:0; }

/* Tool calls */
details.tools { margin:14px 0 0; border:1px solid var(--border); border-radius:12px; background:var(--surface); }
details.tools > summary { cursor:pointer; padding:8px 14px; font-size:12.5px; color:var(--fg2); list-style:none;
  display:flex; gap:8px; align-items:center; }
details.tools > summary::-webkit-details-marker { display:none; }
details.tools > summary .chev { transition:transform .15s; color:var(--muted); }
details.tools[open] > summary .chev { transform:rotate(90deg); }
.call { border-top:1px solid var(--border); padding:10px 14px; font-size:13px; }
.call .head { display:flex; gap:10px; align-items:baseline; flex-wrap:wrap; }
.call .n { color:var(--muted); font-variant-numeric:tabular-nums; width:22px; flex-shrink:0; text-align:right; }
.call .name { font-family:"JetBrains Mono",ui-monospace,Menlo,monospace; font-size:12.5px; font-weight:600; }
.call .args { color:var(--fg2); font-size:12.5px; overflow-wrap:anywhere; }
.call .args code { font-size:11.5px; }
.call pre { margin:8px 0 0 32px; font-size:12px; white-space:pre-wrap; overflow-wrap:anywhere; }
.call .rl { margin:8px 0 0 32px; font-size:11.5px; color:var(--muted); }
.call .rl + pre { margin-top:4px; }

@media (max-width: 760px) {
  .app { flex-direction:column; height:auto; }
  .side { width:auto; max-height:45vh; }
  .main { padding:0 8px 8px; }
  .panel { overflow:visible; }
  .chat { padding:24px 18px 40px; }
}
"""

_HTML_EXPORT_JS = """
const panel = document.querySelector('.panel');
const links = [...document.querySelectorAll('.qlink')];
function activate(id) {
  links.forEach(l => l.classList.toggle('active', l.dataset.target === id));
  const a = links.find(l => l.dataset.target === id);
  if (a) a.scrollIntoView({ block: 'nearest' });
}
links.forEach(l => l.addEventListener('click', e => {
  e.preventDefault();
  const t = document.getElementById(l.dataset.target);
  if (!t) return;
  const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const top = panel.scrollTop + t.getBoundingClientRect().top - panel.getBoundingClientRect().top - 16;
  panel.scrollTo({ top, behavior: reduce ? 'auto' : 'smooth' });
  history.replaceState(null, '', '#' + l.dataset.target);
  activate(l.dataset.target);
  t.classList.remove('flash'); void t.offsetWidth; t.classList.add('flash');
  setTimeout(() => t.classList.remove('flash'), 1400);
}));
const turns = [...document.querySelectorAll('.turn[id]')];
const spy = () => {
  const top = panel.getBoundingClientRect().top + 80;
  let cur = turns[0];
  for (const t of turns) { if (t.getBoundingClientRect().top <= top) cur = t; }
  if (cur) activate(cur.id);
};
panel.addEventListener('scroll', () => requestAnimationFrame(spy), { passive: true });
if (location.hash && document.getElementById(location.hash.slice(1))) {
  document.getElementById(location.hash.slice(1)).scrollIntoView();
}
spy();
"""

_CHEVRON_RIGHT = '<svg class="chev" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6l6 6l-6 6"/></svg>'


def _collect_turns(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group entries into question turns, pairing each tool result with the tool call it answers."""
    turns: list[dict[str, Any]] = []

    def new_turn(user: dict[str, Any] | None) -> dict[str, Any]:
        turn = {"user": user, "answer": [], "calls": [], "pending": [], "models": [], "tok": [0, 0, 0]}
        turns.append(turn)
        return turn

    for e in entries:
        etype = str(e.get("type") or "ENTRY")
        if etype == "USER_INPUT":
            new_turn(e)
            continue
        turn = turns[-1] if turns else new_turn(None)
        if etype == "PLANNER_RESPONSE":
            text = e.get("content") if isinstance(e.get("content"), str) else ""
            if text.strip():
                turn["answer"].append(text.strip())
            for tc in e.get("tool_calls") or []:
                if isinstance(tc, dict):
                    args = tc.get("args") if tc.get("args") is not None else tc.get("arguments")
                    turn["pending"].append(len(turn["calls"]))
                    turn["calls"].append({"name": str(tc.get("name") or "unknown"), "args": args, "results": []})
            turn["models"].append(str(e.get("model") or "unknown"))
            turn["tok"][0] += int(e.get("input_tokens") or 0)
            turn["tok"][1] += int(e.get("cache_read_tokens") or 0)
            turn["tok"][2] += int(e.get("output_tokens") or 0)
            continue
        raw = next((e[k] for k in _EXPORT_TEXT_KEYS if isinstance(e.get(k), str) and e[k].strip()), "")
        if not raw:
            extra = {k: v for k, v in e.items() if k not in _EXPORT_SKIP_KEYS}
            raw = json.dumps(extra, indent=2, ensure_ascii=False) if extra else ""
        result = {"label": etype.replace("_", " ").title(), "text": raw, "created_at": e.get("created_at") or ""}
        if turn["pending"]:
            turn["calls"][turn["pending"].pop(0)]["results"].append(result)
        else:
            turn["calls"].append({"name": "", "args": None, "results": [result]})
    return turns


def _html_args(args: Any) -> str:
    if args in (None, "", {}, []):
        return ""
    if isinstance(args, dict):
        parts = []
        for key, val in args.items():
            if isinstance(val, (dict, list)):
                val = json.dumps(val, ensure_ascii=False, separators=(",", ":"))
            val = str(val)
            if len(val) > 160:
                val = val[:159] + "…"
            parts.append(f"{html.escape(str(key))} <code>{html.escape(val)}</code>")
        return " · ".join(parts)
    text = str(args)
    return f"<code>{html.escape(text[:240] + ('…' if len(text) > 240 else ''))}</code>"


def _render_transcript_html(conversation_id: str, title: str, entries: list[dict[str, Any]]) -> str:
    """Self-contained two-pane page: a sidebar listing the questions, each linking to its turn in the chat pane."""
    title = title or f"Conversation {conversation_id[:8]}"
    turns = _collect_turns(entries)
    stamps = [e.get("created_at") for e in entries if e.get("created_at")]
    models = sorted({m for t in turns for m in t["models"] if m})
    total_tokens = sum(sum(t["tok"]) for t in turns)
    questions = sum(1 for t in turns if t["user"] is not None)
    tool_calls = sum(1 for t in turns for c in t["calls"] if c["name"])
    start_dt, end_dt = (_parse_iso(stamps[0]), _parse_iso(stamps[-1])) if stamps else (None, None)
    duration = _fmt_duration((end_dt - start_dt).total_seconds()) if start_dt and end_dt else "—"

    def clock(ts: str) -> str:
        dt = _parse_iso(ts)
        return dt.astimezone().strftime("%H:%M") if dt else ""

    side_items: list[str] = []
    body: list[str] = []
    qno = 0
    for turn in turns:
        user = turn["user"]
        if user is not None:
            qno += 1
            anchor = f"q{qno}"
            raw_q = _user_request_text(
                next((user[k] for k in _EXPORT_TEXT_KEYS if isinstance(user.get(k), str)), "")
            ).strip()
            first_line = next((ln.strip() for ln in raw_q.splitlines() if ln.strip()), "(empty message)")
            when = clock(str(user.get("created_at") or ""))
            side_items.append(
                f'<a class="qlink" href="#{anchor}" data-target="{anchor}" title="{html.escape(first_line)}">'
                f'<span class="qt">{html.escape(first_line)}</span><span class="qtime">{when}</span></a>'
            )
            question_html = _md_to_html(raw_q) or "<p><em>(empty message)</em></p>"
            head = f'<div class="urow"><div class="bubble">{question_html}</div></div>'
        else:
            anchor, when, head = "start", "", ""

        answer = "".join(_md_to_html(x) for x in turn["answer"]) or '<p style="color:var(--muted)"><em>No reply recorded.</em></p>'

        tools_html = ""
        if turn["calls"]:
            rows = []
            n = 0
            for call in turn["calls"]:
                row = ""
                if call["name"]:
                    n += 1
                    row = (f'<div class="head"><span class="n">{n}</span><span class="name">{html.escape(call["name"])}</span>'
                           f'<span class="args">{_html_args(call["args"])}</span></div>')
                for res in call["results"]:
                    label = "result" if call["name"] else res["label"]
                    rt = clock(res["created_at"])
                    row += f'<div class="rl">→ {html.escape(label)}{" · " + rt if rt else ""}</div>'
                    if res["text"]:
                        row += f"<pre><code>{html.escape(_preview_text(res['text']))}</code></pre>"
                rows.append(f'<div class="call">{row}</div>')
            label = f"{n} tool call{'s' if n != 1 else ''}" if n else "Details"
            tools_html = f'<details class="tools"><summary>{_CHEVRON_RIGHT}{label}</summary>{"".join(rows)}</details>'

        meta = [f'<span class="q">Q{qno}</span>'] if user is not None else []
        if turn["models"]:
            meta.append(html.escape(", ".join(dict.fromkeys(turn["models"]))))
        if when:
            meta.append(when)
        ti, tc, to = turn["tok"]
        if ti or tc or to:
            meta.append(f"in {ti:,} · cache {tc:,} · out {to:,}")
        meta_html = f'<div class="ameta">{"".join(f"<span>{m}</span>" for m in meta)}</div>'

        body.append(f'<section class="turn" id="{anchor}">{head}<div class="answer">{answer}{tools_html}{meta_html}</div></section>')

    side_stats = [
        (str(questions), "questions" if questions != 1 else "question"),
        (_fmt_num(total_tokens), "tokens"),
        (str(tool_calls), "tool calls" if tool_calls != 1 else "tool call"),
        (duration, "duration"),
    ]
    sidebar = (
        '<aside class="side">'
        f'<div class="brand">{html.escape(title)}</div>'
        f'<div class="brand-sub">{html.escape(", ".join(models) or "Conversation")}'
        + (f" · {html.escape(_fmt_clock(stamps[0]))}" if stamps else "")
        + "</div>"
        + '<div class="side-stats">' + "".join(f"<div><b>{html.escape(v)}</b><span>{l}</span></div>" for v, l in side_stats) + "</div>"
        + f'<div class="side-label"><span>Questions</span><span>{questions}</span></div>'
        + '<nav class="qlist">' + "".join(side_items) + "</nav>"
        + '<div class="side-foot">Exported '
        + html.escape(datetime.now().astimezone().strftime("%b %d, %Y %H:%M"))
        + f"<br><code>{html.escape(conversation_id)}</code></div>"
        "</aside>"
    )
    topbar = (
        f'<div class="topbar"><span class="t">{html.escape(title)}</span>'
        f'<span class="m">{_fmt_num(total_tokens)} tokens · {duration}</span></div>'
    )
    return (
        "<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{html.escape(title)}</title>\n<style>{_HTML_EXPORT_CSS}</style>\n</head>\n<body>\n"
        f'<div class="app">{sidebar}<section class="main">{topbar}<div class="panel"><div class="chat">\n'
        + "\n".join(body)
        + "\n</div></div></section></div>\n"
        f"<script>{_HTML_EXPORT_JS}</script>\n</body>\n</html>\n"
    )


def _split_md_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def _is_md_table_separator(line: str) -> bool:
    # Needs a pipe, so a "---" horizontal rule under a line that happens to contain "|" is not a table.
    if "-" not in line or "|" not in line:
        return False
    cells = _split_md_row(line)
    return bool(cells) and all(re.fullmatch(r":?-+:?", c) for c in cells)


def _extract_md_tables(text: str) -> list[list[list[str]]]:
    """Find the Markdown pipe tables in text (outside code fences). Each table is a list of rows, header first."""
    tables: list[list[list[str]]] = []
    lines = text.splitlines()
    fence = ""
    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        marker = re.match(r"(`{3,}|~{3,})", stripped)
        if marker and (not fence or marker.group(1).startswith(fence)):
            fence = "" if fence else marker.group(1)
            i += 1
            continue
        if not fence and "|" in stripped and i + 1 < len(lines) and _is_md_table_separator(lines[i + 1]):
            header = _split_md_row(stripped)
            width = len(header)
            if width == len(_split_md_row(lines[i + 1])):
                rows = [header]
                i += 2
                while i < len(lines) and "|" in lines[i] and lines[i].strip():
                    row = _split_md_row(lines[i])
                    rows.append((row + [""] * width)[:width])
                    i += 1
                tables.append(rows)
                continue
        i += 1
    return tables


_MD_INLINE_RE = re.compile(r"(`[^`]+`|\*\*.+?\*\*|__.+?__|~~.+?~~|(?<![\w*])\*(?!\s).+?(?<!\s)\*(?![\w*]))")


def _md_cell_runs(cell: str) -> list[tuple[str, str]]:
    """A Markdown table cell as (text, style) runs, style one of "", "b", "i", "s", "code": the way the
    chat shows it. Line breaks kept, links as "text (url)"."""
    s = re.sub(r"<br\s*/?>", "\n", cell, flags=re.IGNORECASE)
    s = re.sub(r"!?\[([^\]]*)\]\(([^)\s]*)[^)]*\)",
               lambda m: m.group(2) if m.group(1) in ("", m.group(2)) else f"{m.group(1)} ({m.group(2)})", s)

    def unescape(text: str) -> str:
        return re.sub(r"\\([\\`*_{}\[\]()#+\-.!|<>~])", r"\1", text)

    runs: list[tuple[str, str]] = []
    for part in _MD_INLINE_RE.split(s.strip()):
        if not part:
            continue
        if part.startswith("`"):
            runs.append((part[1:-1], "code"))
        elif part.startswith(("**", "__")):
            runs.append((unescape(part[2:-2]), "b"))
        elif part.startswith("~~"):
            runs.append((unescape(part[2:-2]), "s"))
        elif part.startswith("*") and len(part) > 2:
            runs.append((unescape(part[1:-1]), "i"))
        else:
            runs.append((unescape(part), ""))
    return runs


def _md_cell_text(cell: str) -> str:
    """Plain text of a Markdown table cell: line breaks kept, links as "text (url)", emphasis and code marks removed."""
    return "".join(text for text, _ in _md_cell_runs(cell)).strip()


def _xlsx_number(text: str) -> str | None:
    """The cell's value as a number, or None to keep it as text (leading zeros, IDs and phone numbers stay text)."""
    plain = text.replace(",", "") if re.fullmatch(r"-?[1-9]\d{0,2}(,\d{3})+(\.\d+)?", text) else text
    return plain if re.fullmatch(r"-?(0|[1-9]\d{0,14})(\.\d+)?", plain) else None


def _xlsx_col(n: int) -> str:
    name = ""
    while n:
        n, r = divmod(n - 1, 26)
        name = chr(65 + r) + name
    return name


def _xml_text(text: str) -> str:
    return html.escape(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)[:32767], quote=False)


_XLSX_DECIMAL_FMT_BASE = 164  # custom number formats 164.. = "#,##0.0" .. "#,##0.000000"


def _xlsx_styles() -> str:
    """Workbook styles. cellXfs indices are fixed and used by _XS below."""
    decimal_fmts = "".join(
        f'<numFmt numFmtId="{_XLSX_DECIMAL_FMT_BASE + d - 1}" formatCode="#,##0.{"0" * d}"/>' for d in range(1, 7)
    )
    font = '<font><sz val="{sz}"/><color rgb="{color}"/><name val="Calibri"/><family val="2"/>{extra}</font>'
    fonts = [
        font.format(sz=11, color="FF1F2937", extra=""),                       # 0 body
        font.format(sz=11, color="FFFFFFFF", extra="<b/>"),                   # 1 header
    ]
    fills = (
        '<fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF1F4E79"/><bgColor indexed="64"/></patternFill></fill>'  # 2 header
        '<fill><patternFill patternType="solid"><fgColor rgb="FFF1F5FB"/><bgColor indexed="64"/></patternFill></fill>'  # 3 zebra
    )
    thin = '<{side} style="thin"><color rgb="FFD5DDE8"/></{side}>'
    borders = (
        '<border><left/><right/><top/><bottom/><diagonal/></border>'
        "<border>" + "".join(thin.format(side=s) for s in ("left", "right", "top", "bottom")) + "<diagonal/></border>"
    )

    def xf(num=0, font_id=0, fill=0, border=0, h="", v="center", wrap=False):
        # Table cells (those with a border) get a one-step indent, so text doesn't touch the cell edges.
        attrs = f'vertical="{v}"'
        if border:
            attrs += f' horizontal="{h or "left"}" indent="1"'
        elif h:
            attrs += f' horizontal="{h}"'
        if wrap:
            attrs += ' wrapText="1"'
        align = f"<alignment {attrs}/>"
        return (f'<xf numFmtId="{num}" fontId="{font_id}" fillId="{fill}" borderId="{border}" xfId="0" applyNumberFormat="1" '
                f'applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">{align}</xf>')

    xfs = [
        xf(),                                                  # 0 default
        xf(font_id=1, fill=2, border=1, h="left", wrap=True),  # 1 header, text column
        xf(font_id=1, fill=2, border=1, h="right", wrap=True), # 2 header, number column
    ]
    for zebra in (0, 3):                                       # 3.. plain rows, then shaded rows
        xfs.append(xf(border=1, v="top", wrap=True, fill=zebra))                      # text
        xfs.append(xf(num=3, border=1, v="top", h="right", fill=zebra))               # integer  #,##0
        xfs += [xf(num=_XLSX_DECIMAL_FMT_BASE + d - 1, border=1, v="top", h="right", fill=zebra) for d in range(1, 7)]
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<numFmts count="6">{decimal_fmts}</numFmts>'
        f'<fonts count="{len(fonts)}">{"".join(fonts)}</fonts>'
        f'<fills count="4">{fills}</fills>'
        f'<borders count="2">{borders}</borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        f'<cellXfs count="{len(xfs)}">{"".join(xfs)}</cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        "</styleSheet>"
    )


class _XS:
    """cellXfs indices from _xlsx_styles(). Body styles: base + (BAND if shaded row)."""
    HEAD_TEXT, HEAD_NUM = 1, 2
    TEXT, INT, DEC1 = 3, 4, 5   # DEC1..DEC6 = 5..10
    BAND = 8


def _xlsx_text_width(text: str) -> float:
    """Rough column width of text in Excel character units (wide scripts count double)."""
    return max((sum(2 if ord(ch) > 0x2E7F else 1 for ch in line) for line in text.splitlines()), default=0)


def _xlsx_cell(ref: str, value: str, style: int, number: str | None = None) -> str:
    if number is not None:
        return f'<c r="{ref}" s="{style}"><v>{number}</v></c>'
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{_xml_text(value)}</t></is></c>'


def _xlsx_sheet_xml(rows: list[list[str]]) -> str:
    """One styled sheet holding the table from A1: a dark header row, borders, banded rows and number formats,
    with the header frozen. Plain cells, not an Excel table or filter, and the sheet's gridlines stay on."""
    ncols = len(rows[0])
    header, body = rows[0], rows[1:]
    numbers = [[_xlsx_number(v) for v in row] for row in body]
    numeric_col = [bool(body) and all(numbers[r][c] is not None or not body[r][c] for r in range(len(body)))
                   and any(numbers[r][c] is not None for r in range(len(body))) for c in range(ncols)]
    # One decimal count per column (the most any of its numbers has), so 79 and 249.5 show as 79.00 and 249.50.
    col_decimals = [min(6, max([len(n.split(".")[1]) for row in numbers for n in [row[c]] if n and "." in n], default=0))
                    for c in range(ncols)]

    widths = []
    for c in range(ncols):
        longest = max([_xlsx_text_width(header[c]) * 1.15 + 4] +
                      [_xlsx_text_width(f"{float(n):,.{col_decimals[c]}f}" if n else row[c]) + 4
                       for row, nrow in zip(body, numbers) for n in [nrow[c]]])
        widths.append(round(min(55.0, max(10.0, longest)), 1))
    cols = "".join(f'<col min="{c}" max="{c}" width="{w}" customWidth="1"/>' for c, w in enumerate(widths, 1))

    first, last = 1, 1 + len(body)
    out = [
        f'<row r="{first}" ht="24" customHeight="1">'
        + "".join(_xlsx_cell(f"{_xlsx_col(c)}{first}", v, _XS.HEAD_NUM if numeric_col[c - 1] else _XS.HEAD_TEXT)
                  for c, v in enumerate(header, 1))
        + "</row>",
    ]
    for i, (row, nrow) in enumerate(zip(body, numbers)):
        r = first + 1 + i
        band = _XS.BAND if i % 2 else 0
        cells = []
        for c, (value, number) in enumerate(zip(row, nrow), 1):
            ref = f"{_xlsx_col(c)}{r}"
            if number is not None and numeric_col[c - 1]:
                decimals = col_decimals[c - 1]
                cells.append(_xlsx_cell(ref, value, (_XS.DEC1 + decimals - 1 if decimals else _XS.INT) + band, number))
            elif number is not None:
                # A number in a text column (e.g. "10" among "true" / "US_GOMO"): still a number, but shown
                # as written and left-aligned like the rest of its column.
                cells.append(_xlsx_cell(ref, value, _XS.TEXT + band, number))
            else:
                cells.append(_xlsx_cell(ref, value, _XS.TEXT + band))
        out.append(f'<row r="{r}">{"".join(cells)}</row>')

    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheetPr><tabColor rgb="FF1F4E79"/><pageSetUpPr fitToPage="1"/></sheetPr>'
        f'<dimension ref="A1:{_xlsx_col(ncols)}{last}"/>'
        '<sheetViews><sheetView workbookViewId="0">'
        f'<pane ySplit="{first}" topLeftCell="A{first + 1}" activePane="bottomLeft" state="frozen"/>'
        f'<selection pane="bottomLeft" activeCell="A{first + 1}" sqref="A{first + 1}"/></sheetView></sheetViews>'
        '<sheetFormatPr defaultRowHeight="18" customHeight="1"/>'
        f'<cols>{cols}</cols><sheetData>{"".join(out)}</sheetData>'
        '<printOptions horizontalCentered="1"/>'
        '<pageMargins left="0.5" right="0.5" top="0.6" bottom="0.6" header="0.3" footer="0.3"/>'
        '<pageSetup orientation="landscape" fitToWidth="1" fitToHeight="0"/>'
        "</worksheet>"
    )


def _build_xlsx(sheet: dict[str, Any], chat_title: str = "") -> bytes:
    """A styled .xlsx workbook (Excel, Google Sheets, LibreOffice), built with the standard library, holding
    one table from A1: a dark header row, borders, banded rows and number formats, without filters."""
    import io

    # The sheet holds plain text: emphasis and code marks removed, links as "text (url)".
    rows = [[_md_cell_text(c) for c in row] for row in sheet["rows"]]
    parts = [(sheet["name"], _xlsx_sheet_xml(rows))]

    ns_rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ct_sheet = "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
            + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="{ct_sheet}"/>' for i in range(1, len(parts) + 1))
            + "</Types>")
        z.writestr("_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{ns_rel}/officeDocument" Target="xl/workbook.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
            "</Relationships>")
        z.writestr("docProps/core.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            f"<dc:title>{_xml_text(chat_title or 'Conversation tables')}</dc:title><dc:creator>Session Usage &amp; Telemetry</dc:creator>"
            f'<dcterms:created xsi:type="dcterms:W3CDTF">{datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}</dcterms:created>'
            "</cp:coreProperties>")
        z.writestr("xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="{ns_rel}">'
            '<bookViews><workbookView activeTab="0"/></bookViews><sheets>'
            + "".join(f'<sheet name="{html.escape(name)}" sheetId="{i}" r:id="rId{i}"/>' for i, (name, _) in enumerate(parts, 1))
            + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="rId{i}" Type="{ns_rel}/worksheet" Target="worksheets/sheet{i}.xml"/>'
                      for i in range(1, len(parts) + 1))
            + f'<Relationship Id="rId{len(parts) + 1}" Type="{ns_rel}/styles" Target="styles.xml"/></Relationships>')
        z.writestr("xl/styles.xml", _xlsx_styles())
        for i, (_, xml) in enumerate(parts, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", xml)
    return buf.getvalue()


def _conversation_table_sheets(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every Markdown table in the user's questions and the agent's replies: {name, question, rows},
    rows holding the Markdown cells, named after the question it belongs to."""
    sheets: list[dict[str, Any]] = []
    qno = 0
    for turn in _collect_turns(entries):
        texts = list(turn["answer"])
        question = ""
        if turn["user"] is not None:
            qno += 1
            user = turn["user"]
            raw = _user_request_text(next((user[k] for k in _EXPORT_TEXT_KEYS if isinstance(user.get(k), str)), ""))
            texts.insert(0, raw)
            question = next((ln.strip() for ln in raw.splitlines() if ln.strip() and "|" not in ln), "")
            question = question if len(question) <= 120 else question[:119].rstrip() + "…"
        tables = [t for text in texts for t in _extract_md_tables(text)]
        for k, rows in enumerate(tables, 1):
            name = f"Q{qno} table {k}" if qno else f"Table {k}"
            sheets.append({"name": name if len(tables) > 1 or not qno else f"Q{qno} table", "question": question, "rows": rows})
    return sheets


def _read_transcript_entries(transcript: Path) -> list[dict[str, Any]] | str:
    """The JSON entries of a transcript file, or an error message."""
    try:
        raw = transcript.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"Failed to read transcript: {exc}"

    entries: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            entries.append(obj)
    return entries


def _load_conversation_for_export(conversation_id: str) -> tuple[list[dict[str, Any]], str] | str:
    """The transcript entries and title of a conversation, or an error message."""
    transcript, _ = _find_transcript(conversation_id)
    if transcript is None:
        return "No local transcript found for this conversation."

    entries = _read_transcript_entries(transcript)
    if isinstance(entries, str):
        return entries

    meta = fetch_conversation_metadata().get(conversation_id, {})
    title = meta.get("title", "")
    if not title:
        for _, root_dir in _get_roots():
            title = _read_sqlite_summaries(root_dir).get(conversation_id, {}).get("title", "")
            if title:
                break
    if not title:
        for e in entries:
            if e.get("type") == "USER_INPUT":
                title = _extract_user_title(str(e.get("content") or ""))
                break
    return entries, title


_EXPORTABLE_CACHE: dict[str, tuple[tuple[str, int, int], dict[str, Any]]] = {}


def conversation_exportables(conversation_id: str) -> dict[str, Any]:
    """What the export buttons would find in a conversation: {markdown, tables, diagrams, reason}.
    Cached until the transcript file changes, so dashboard refreshes don't re-read it."""
    none = {"conversation_id": conversation_id, "markdown": False, "tables": 0, "diagrams": 0}
    transcript, _ = _find_transcript(conversation_id) if _UUID_RE.match(conversation_id or "") else (None, "")
    if transcript is None:
        return {**none, "reason": "No local transcript found for this conversation."}
    try:
        st = transcript.stat()
    except OSError as exc:
        return {**none, "reason": f"Failed to read transcript: {exc}"}
    key = (str(transcript), st.st_mtime_ns, st.st_size)
    cached = _EXPORTABLE_CACHE.get(conversation_id)
    if cached and cached[0] == key:
        return cached[1]
    entries = _read_transcript_entries(transcript)
    if isinstance(entries, str):
        return {**none, "reason": entries}
    result = {
        **none,
        "markdown": any(t["user"] is not None or t["answer"] for t in _collect_turns(entries)),
        "tables": len(_conversation_table_sheets(entries)),
        "diagrams": len(_conversation_diagrams(entries)),
        "reason": "",
    }
    _EXPORTABLE_CACHE[conversation_id] = (key, result)
    return result


def _chat_export_name(conversation_id: str, title: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-").lower()[:50]
    return f"{slug + '-' if slug else ''}{conversation_id[:8]}"


def _export_basename(conversation_id: str, title: str) -> str:
    return f"{_chat_export_name(conversation_id, title)}-{_export_stamp()}"


def _export_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _title_filename(conversation_id: str, title: str) -> str:
    """The chat title as a file name that is valid on Windows, macOS and Linux."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", title)
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")[:80].rstrip(". ")
    return name or _chat_export_name(conversation_id, title)


# Each chat gets its own folder in exports/, with one subfolder per kind of export.
_EXPORT_SUBFOLDERS = {"markdown": "Markdown", "xlsx": "Excel", "png": "Diagrams", "html": "HTML", "json": "JSON"}


def _chat_export_dir(conversation_id: str, title: str, kind: str) -> Path:
    """exports/<chat name>/<Markdown|Excel|Diagrams|HTML|JSON>/"""
    return _DATA_DIR / "exports" / _chat_export_name(conversation_id, title) / _EXPORT_SUBFOLDERS[kind]


def _extract_mermaid_blocks(text: str) -> list[str]:
    """The source of every ```mermaid (or ~~~mermaid) fenced block in text."""
    blocks: list[str] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        m = re.match(r"\s*(`{3,}|~{3,})\s*mermaid\b", lines[i], re.IGNORECASE)
        if not m:
            i += 1
            continue
        fence = m.group(1)
        body: list[str] = []
        i += 1
        while i < len(lines) and not re.match(rf"\s*{re.escape(fence[0])}{{{len(fence)},}}\s*$", lines[i]):
            body.append(lines[i])
            i += 1
        i += 1
        source = "\n".join(body).strip()
        if source:
            blocks.append(source)
    return blocks


def _conversation_diagrams(entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Every Mermaid diagram in the user's questions and the agent's replies, named after the question it belongs to."""
    diagrams: list[dict[str, str]] = []
    qno = 0
    for turn in _collect_turns(entries):
        texts = list(turn["answer"])
        if turn["user"] is not None:
            qno += 1
            user = turn["user"]
            texts.insert(0, _user_request_text(next((user[k] for k in _EXPORT_TEXT_KEYS if isinstance(user.get(k), str)), "")))
        blocks = [b for text in texts for b in _extract_mermaid_blocks(text)]
        for k, source in enumerate(blocks, 1):
            name = f"Q{qno} diagram {k}" if qno else f"Diagram {k}"
            diagrams.append({"name": name if len(blocks) > 1 or not qno else f"Q{qno} diagram", "source": source})
    return diagrams


def get_conversation_diagrams(conversation_id: str) -> dict[str, Any]:
    if not _UUID_RE.match(conversation_id or ""):
        return {"ok": False, "message": "Invalid conversation ID format."}
    loaded = _load_conversation_for_export(conversation_id)
    if isinstance(loaded, str):
        return {"ok": False, "message": loaded, "conversation_id": conversation_id}
    diagrams = _conversation_diagrams(loaded[0])
    if not diagrams:
        return {"ok": False, "message": "No diagrams found in this conversation.", "conversation_id": conversation_id}
    return {"ok": True, "message": f"Found {len(diagrams)} diagram(s).", "diagrams": diagrams, "conversation_id": conversation_id}


_MAX_DIAGRAM_IMAGES = 100
_MAX_DIAGRAM_BYTES = 40 * 1024 * 1024


def save_diagram_images(conversation_id: str, images: list[dict[str, Any]]) -> dict[str, Any]:
    """Write the diagrams the dashboard drew as PNG files in the exports folder, one file per diagram.
    Returns {ok, message, path (the file, or the exports folder when there are several), paths, ...}."""
    import base64
    import binascii

    if not _UUID_RE.match(conversation_id or ""):
        return {"ok": False, "message": "Invalid conversation ID format."}
    if not isinstance(images, list) or not images:
        return {"ok": False, "message": "No diagrams to save.", "conversation_id": conversation_id}
    if len(images) > _MAX_DIAGRAM_IMAGES:
        return {"ok": False, "message": f"Too many diagrams (max {_MAX_DIAGRAM_IMAGES}).", "conversation_id": conversation_id}

    pngs: list[tuple[str, bytes]] = []
    for image in images:
        if not isinstance(image, dict) or not isinstance(image.get("png_base64"), str):
            continue
        try:
            png = base64.b64decode(image["png_base64"], validate=True)
        except (binascii.Error, ValueError):
            continue
        if png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) <= _MAX_DIAGRAM_BYTES:
            name = re.sub(r"[^A-Za-z0-9]+", "-", str(image.get("name") or "diagram")).strip("-").lower()[:60]
            pngs.append((name or "diagram", png))
    if not pngs:
        return {"ok": False, "message": "None of the diagrams could be saved.", "conversation_id": conversation_id}

    loaded = _load_conversation_for_export(conversation_id)
    title = loaded[1] if not isinstance(loaded, str) else ""
    stamp = _export_stamp()
    exports_dir = _chat_export_dir(conversation_id, title, "png")
    paths: list[str] = []
    try:
        exports_dir.mkdir(parents=True, exist_ok=True)
        for name, data in pngs:
            out_path = exports_dir / f"{name}-{stamp}.png"
            out_path.write_bytes(data)
            paths.append(str(out_path))
    except OSError as exc:
        return {"ok": False, "message": f"Failed to write diagrams: {exc}", "conversation_id": conversation_id}

    return {
        "ok": True,
        "message": (f"Saved the diagram to {paths[0]}" if len(paths) == 1
                    else f"Saved {len(paths)} diagrams as PNG files in {exports_dir}"),
        "path": paths[0] if len(paths) == 1 else str(exports_dir),
        "paths": paths,
        "format": "png",
        "conversation_id": conversation_id,
    }


def _export_tables_to_files(
    conversation_id: str, title: str, entries: list[dict[str, Any]], output_dir: str | None
) -> dict[str, Any]:
    """Write each table in the conversation to its own .xlsx file. Returns {ok, message, path (the file,
    or the folder when there are several), paths, ...}."""
    sheets = _conversation_table_sheets(entries)
    if not sheets:
        return {"ok": False, "message": "No tables found in this conversation.", "conversation_id": conversation_id}
    target_dir = Path(output_dir).expanduser() if output_dir else _chat_export_dir(conversation_id, title, "xlsx")
    stamp = _export_stamp()
    paths: list[str] = []
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        for sheet in sheets:
            name = re.sub(r"[^A-Za-z0-9]+", "-", sheet["name"]).strip("-").lower()
            out_path = target_dir / f"{name}-{stamp}.xlsx"
            out_path.write_bytes(_build_xlsx(sheet, title))
            paths.append(str(out_path))
    except OSError as exc:
        return {"ok": False, "message": f"Failed to write export: {exc}", "conversation_id": conversation_id}
    return {
        "ok": True,
        "message": (f"Exported the table to {paths[0]}" if len(paths) == 1
                    else f"Exported {len(paths)} tables, one Excel file each, to {target_dir}"),
        "path": paths[0] if len(paths) == 1 else str(target_dir),
        "paths": paths,
        "format": "xlsx",
        "conversation_id": conversation_id,
    }


_MAX_MENTIONED_FILE_BYTES = 50 * 1024 * 1024
_MD_LINK_TARGET = re.compile(r"(\]\()(<[^>\n]+>|[^)\s]+)(\))")
_LINE_SUFFIX = re.compile(r":\d+(?:[-:]\d+)?$")


def _mention_to_path(mention: str, tool_paths: list[str]) -> Path | None:
    """The absolute path a link target or a word of the chat stands for, or None. A relative path or a bare
    file name counts only when it matches exactly one file the agent's tools used in this conversation."""
    text = mention.strip().strip("<>")
    if text.lower().startswith("file://"):
        text = urllib.parse.unquote(text[len("file://"):].split("#", 1)[0])
        if re.match(r"/[A-Za-z]:", text):  # file:///C:/...
            text = text[1:]
    text = _LINE_SUFFIX.sub("", text.split("#L", 1)[0])
    if not text or "\x00" in text:
        return None
    try:
        path = Path(text).expanduser()
    except (RuntimeError, ValueError):
        return None
    if path.is_absolute():
        return Path(os.path.normpath(path))
    name = text.replace("\\", "/")
    name = name[2:] if name.startswith("./") else name
    if not re.search(r"\w\.\w+$", name):
        return None
    matches = {p for p in tool_paths if p.replace("\\", "/").endswith("/" + name)}
    return Path(matches.pop()) if len(matches) == 1 else None


def _conversation_files(entries: list[dict[str, Any]]) -> tuple[dict[Path, int], list[str]]:
    """The existing files mentioned in the user's questions (attachments included) and the agent's replies, in
    order, with the number of the question they first appear in, and the paths the agent's tools used. Files that only tools touched are not mentions."""
    turns = _collect_turns(entries)
    tool_paths = [p for t in turns for c in t["calls"] if (p := _extract_file_path_from_args(c["args"]))]
    found: dict[Path, int] = {}
    qno = 0

    def add(mention: str) -> None:
        path = _mention_to_path(mention, tool_paths)
        try:
            if path is not None and path not in found and path.is_file():
                found[path] = qno
        except (OSError, ValueError):
            pass

    for turn in turns:
        texts = list(turn["answer"])
        if turn["user"] is not None:
            qno += 1
            user = turn["user"]
            raw = next((user[k] for k in _EXPORT_TEXT_KEYS if isinstance(user.get(k), str)), "")
            texts.insert(0, _user_request_text(raw))
            for media in user.get("media") or []:
                if isinstance(media, dict) and isinstance(media.get("uri"), str):
                    add(media["uri"])
            # Files picked with @ are listed after the request, next to slash commands (which are not files).
            picked = re.search(r"mentioned some items in the form @\[ITEM\](.*?)</ADDITIONAL_METADATA>", raw, re.DOTALL)
            if picked:
                items = re.split(r"\n(?=\S.* is an? \[)", picked.group(1))
                texts += [item for item in items[1:] if " is a [Slash Command]" not in item]
        for text in texts:
            for m in _MD_LINK_TARGET.finditer(text):
                add(m.group(2))
            for span in re.findall(r"`([^`\n]+)`", text):  # may contain spaces
                add(span)
            for word in re.findall(r"[^\s`'\"<>()\[\]|*,;]+", text):
                add(word.rstrip(".:!?"))
    return found, tool_paths


def _copy_mentioned_files(files: dict[Path, int], target_dir: Path, md_name: str) -> tuple[dict[Path, str], list[str]]:
    """Copy files next to the exported Markdown. Returns ({source: name in target_dir}, [why a file was skipped])."""
    copied: dict[Path, str] = {}
    skipped: list[str] = []
    used = {md_name.lower(), _SUMMARY_NAME.lower()}
    for src in files:
        if src.parent.resolve() == target_dir.resolve():
            continue  # an earlier export, already in the folder
        # Same file name twice: add the parent folder, then a number.
        name, n = src.name, 1
        while name.lower() in used:
            name = f"{src.stem} ({src.parent.name or 'root'}{f' {n}' if n > 1 else ''}){src.suffix}"
            n += 1
        used.add(name.lower())
        try:
            if src.stat().st_size > _MAX_MENTIONED_FILE_BYTES:
                skipped.append(f"{src} (over {_MAX_MENTIONED_FILE_BYTES // (1024 * 1024)} MB)")
                continue
            shutil.copyfile(src, target_dir / name)
        except OSError as exc:
            skipped.append(f"{src} ({exc.strerror or exc})")
            continue
        copied[src] = name
    return copied, skipped


def _link_to_copies(content: str, copied: dict[Path, str], tool_paths: list[str]) -> str:
    """Point the Markdown links to copied files at the copies, so the folder can be moved or shared."""
    def relink(m: re.Match[str]) -> str:
        path = _mention_to_path(m.group(2), tool_paths)
        if path not in copied:
            return m.group(0)
        line = re.search(r"#L[^>]*", m.group(2))
        return m.group(1) + urllib.parse.quote(copied[path]) + (line.group(0) if line else "") + m.group(3)

    return _MD_LINK_TARGET.sub(relink, content)


_SUMMARY_NAME = "00-SUMMARY.md"  # sorts first in the exported folder
_AGENT_SUMMARY_RE = re.compile(r"<!-- agent-summary -->\n(.*?)\n<!-- /agent-summary -->", re.DOTALL)
_SUMMARY_MAX_REPLIES = 40
_SUMMARY_MAX_LAST_REPLY = 4000


def _reply_gist(answers: list[str], limit: int = 300) -> str:
    """The first sentence or paragraph of a turn's final reply: no headings, tables, code or links."""
    text = re.sub(r"(?ms)^\s*(`{3,}|~{3,}).*?^\s*\1\s*$", "", answers[-1]) if answers else ""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    line = next((ln.strip() for ln in text.splitlines() if ln.strip() and not re.match(r"\s*(#|\||>|-{3,}|<)", ln)), "")
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _render_summary_markdown(
    conversation_id: str, title: str, entries: list[dict[str, Any]], md_name: str,
    files: dict[Path, int], copied: dict[Path, str], skipped: list[str], agent_summary: str,
) -> str:
    """The short file an AI (or a person) reads first in an exported folder. Built from the transcript only;
    agent_summary is the part an agent wrote, if any."""
    md_link = urllib.parse.quote(md_name)
    turns = [t for t in _collect_turns(entries) if t["user"] is not None]
    times = [t for t in (_parse_iso(e.get("created_at")) for e in entries) if t]
    lines = [
        f"# Summary: {title or f'Conversation {conversation_id[:8]}'}", "",
        "> **Read this file first.** It is the overview of an exported chat. Open the other files only when you need "
        f"their details: [{md_name}]({md_link}) is the full chat, and the files it mentions are listed below. "
        "Files in this folder that are not listed here come from earlier exports.", "",
        f"- **Conversation:** `{conversation_id}`",
    ]
    if times:
        lines.append(f"- **Active:** {min(times).astimezone():%Y-%m-%d %H:%M} to {max(times).astimezone():%Y-%m-%d %H:%M}")
    lines += [f"- **Exported:** {datetime.now():%Y-%m-%d %H:%M} (files are copies from this moment)",
              f"- **Requests:** {len(turns)}", ""]
    if agent_summary:
        lines += ["## Summary", "", "<!-- agent-summary -->", agent_summary, "<!-- /agent-summary -->", ""]

    lines += ["## Requests and replies", ""]
    if len(turns) > _SUMMARY_MAX_REPLIES:
        lines += [f"Replies are shown for the last {_SUMMARY_MAX_REPLIES} requests only.", ""]
    for qno, turn in enumerate(turns, 1):
        user = turn["user"]
        raw = _user_request_text(next((user[k] for k in _EXPORT_TEXT_KEYS if isinstance(user.get(k), str)), ""))
        ask = " ".join(raw.split()) or "(empty message)"
        ask = (ask if len(ask) <= 200 else ask[:199].rstrip() + "…").replace("[", "\\[").replace("]", "\\]")
        lines.append(f"{qno}. [{ask}]({md_link}#q{qno})")
        if qno > len(turns) - _SUMMARY_MAX_REPLIES:
            gist = _reply_gist(turn["answer"])
            lines.append(f"   - {gist or ('(see the full chat)' if turn['answer'] else '(no reply)')}")
    lines.append("")

    if copied or skipped:
        lines += ["## Files", ""]
        for src, name in copied.items():
            where = f"first mentioned in request {files[src]}" if files[src] else "mentioned before the first request"
            lines.append(f"- [{name}]({urllib.parse.quote(name)}): {where}; original `{src}`")
        lines += [f"- Not copied: {why}" for why in skipped]
        lines.append("")

    if turns and turns[-1]["answer"]:
        last = turns[-1]["answer"][-1]
        cut = len(last) > _SUMMARY_MAX_LAST_REPLY
        if cut:
            last = last[:_SUMMARY_MAX_LAST_REPLY].rsplit("\n", 1)[0]
        lines += ["## Last reply", "", *("> " + ln if ln.strip() else ">" for ln in last.splitlines()), ""]
        if cut:
            lines += [f"(Cut here; the rest is in [the full chat]({md_link}#q{len(turns)}).)", ""]
    return "\n".join(lines).rstrip() + "\n"


def _agent_summary_block(summary: str | None, summary_path: Path, requests: int) -> str:
    """The agent-written part of the summary: the new one, else the one already in the folder."""
    text = (summary or "").replace("<!--", "").replace("-->", "").strip()
    if text:
        return f"_Written by an agent on {datetime.now():%Y-%m-%d %H:%M}, covering requests 1 to {requests}._\n\n{text}"
    try:
        found = _AGENT_SUMMARY_RE.search(summary_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return ""
    return found.group(1).strip() if found else ""


def export_conversation_to_file(
    conversation_id: str, export_format: str = "markdown", output_dir: str | None = None, summary: str | None = None
) -> dict[str, Any]:
    """Export one conversation transcript to a file. Returns {ok, message, path?, ...}. Markdown comes with
    00-SUMMARY.md and copies of the files mentioned in the chat; path is then the folder and paths lists the files."""
    if not _UUID_RE.match(conversation_id or ""):
        return {"ok": False, "message": "Invalid conversation ID format."}
    export_format = (export_format or "markdown").lower()
    if export_format not in _EXPORT_FORMATS:
        return {"ok": False, "message": f"Unsupported format '{export_format}'. Use: {', '.join(_EXPORT_FORMATS)}."}

    loaded = _load_conversation_for_export(conversation_id)
    if isinstance(loaded, str):
        return {"ok": False, "message": loaded}
    entries, title = loaded

    if export_format == "xlsx":
        return _export_tables_to_files(conversation_id, title, entries, output_dir)
    if export_format == "json":
        content = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
    elif export_format == "html":
        content = _render_transcript_html(conversation_id, title, entries)
    else:
        content = _render_transcript_markdown(conversation_id, title, entries)

    target_dir = Path(output_dir).expanduser() if output_dir else _chat_export_dir(conversation_id, title, export_format)
    # Markdown is named after the chat title (a new export replaces the last one); other formats are stamped.
    stem = _title_filename(conversation_id, title) if export_format == "markdown" else _export_basename(conversation_id, title)
    filename = stem + _EXPORT_FORMATS[export_format]
    is_markdown = export_format == "markdown"
    if is_markdown and output_dir:
        target_dir = target_dir / stem  # keep the files together instead of loose in the chosen folder
    copied: dict[Path, str] = {}
    skipped: list[str] = []
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        if is_markdown:
            files, tool_paths = _conversation_files(entries)
            copied, skipped = _copy_mentioned_files(files, target_dir, filename)
            content = _link_to_copies(content, copied, tool_paths)
            head, _, rest = content.partition("\n")
            content = f"{head}\n\n> Overview: [{_SUMMARY_NAME}]({_SUMMARY_NAME}). Read it first.\n{rest}"
            requests = sum(e.get("type") == "USER_INPUT" for e in entries)
            summary_path = target_dir / _SUMMARY_NAME
            overview = _render_summary_markdown(
                conversation_id, title, entries, filename, files, copied, skipped,
                _agent_summary_block(summary, summary_path, requests))
            summary_path.write_text(_link_to_copies(overview, copied, tool_paths), encoding="utf-8")
        out_path = target_dir / filename
        out_path.write_text(content, encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "message": f"Failed to write export: {exc}"}

    message = f"Exported {len(entries)} transcript entries to {out_path}"
    if is_markdown:
        message = f"Exported the conversation, {_SUMMARY_NAME} and {len(copied)} mentioned file(s) to {target_dir}"
    if skipped:
        message += f". Not copied: {'; '.join(skipped)}"
    return {
        "ok": True,
        "message": message,
        "path": str(target_dir if is_markdown else out_path),
        "paths": [str(out_path), *([str(target_dir / _SUMMARY_NAME)] if is_markdown else []), *(str(target_dir / name) for name in copied.values())],
        "format": export_format,
        "entries": len(entries),
        "conversation_id": conversation_id,
    }


# Run with the system Python (python3-gobject): it owns the X11 clipboard and offers the file the way
# file managers copy one, then exits as soon as anything else is copied.
_CLIPBOARD_FILE_HELPER = r"""
import sys
from pathlib import Path
import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gtk, Gdk
uris = [Path(p).as_uri() for p in sys.argv[1:]]
payloads = [
    ("x-special/gnome-copied-files", "\n".join(["copy"] + uris).encode()),
    ("text/uri-list", "".join(u + "\r\n" for u in uris).encode()),
]
w = Gtk.Invisible()
sel = Gdk.Atom.intern("CLIPBOARD", False)
for i, (name, _) in enumerate(payloads):
    Gtk.selection_add_target(w, sel, Gdk.Atom.intern(name, False), i)
w.connect("selection-get", lambda _w, data, info, _t: data.set(data.get_target(), 8, payloads[info][1]))
w.connect("selection-clear-event", lambda *_: Gtk.main_quit())
if not Gtk.selection_owner_set(w, sel, Gdk.CURRENT_TIME):
    sys.exit(1)
print("ok", flush=True)
Gtk.main()
"""


# Run with macOS's osascript (JavaScript for Automation): puts file URLs on the general pasteboard,
# like Cmd+C in Finder. The paths come in through the environment, one per line.
_MAC_COPY_FILES_JXA = """
ObjC.import('AppKit');
var raw = ObjC.unwrap($.NSProcessInfo.processInfo.environment.objectForKey('SESSION_USAGE_COPY_PATHS'));
var urls = raw.split('\\n').filter(function (p) { return p.length > 0; })
  .map(function (p) { return $.NSURL.fileURLWithPath(p); });
var pb = $.NSPasteboard.generalPasteboard;
pb.clearContents;
if (!pb.writeObjects(urls)) { throw new Error('The pasteboard refused the files.'); }
'ok';
"""


def copy_files_to_clipboard(paths: list[str]) -> dict[str, Any]:
    """Put exported files on the OS clipboard as files, so they can be pasted into a folder or a chat."""
    exports_dir = (_DATA_DIR / "exports").resolve()
    files: list[Path] = []
    for path in paths or []:
        try:
            file_path = Path(path).expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            return {"ok": False, "message": "The exported file no longer exists."}
        if exports_dir not in file_path.parents or not file_path.is_file():
            return {"ok": False, "message": "Only files in the plugin's exports folder can be copied."}
        files.append(file_path)
    if not files:
        return {"ok": False, "message": "No file to copy."}
    copied = {"ok": True, "message": f"Copied {files[0].name if len(files) == 1 else f'{len(files)} files'} to the clipboard."}

    try:
        if sys.platform == "win32":
            # Windows PowerShell 5.1 (always installed): its Set-Clipboard -LiteralPath copies files as a
            # file drop list, like Ctrl+C in Explorer. PowerShell 7's Set-Clipboard has no -LiteralPath.
            powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
            # The paths go in through the environment, one per line, so quotes or non-ASCII characters can't break the command.
            env = dict(os.environ, SESSION_USAGE_COPY_PATHS="\n".join(str(f) for f in files))
            done = subprocess.run(
                [str(powershell) if powershell.is_file() else "powershell.exe", "-NoProfile", "-NonInteractive", "-STA",
                 "-Command", "Set-Clipboard -LiteralPath ($env:SESSION_USAGE_COPY_PATHS -split \"`n\") -ErrorAction Stop"],
                capture_output=True, text=True, timeout=15, env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if done.returncode != 0:
                detail = (done.stderr or done.stdout or "").strip().splitlines()
                return {"ok": False, "message": f"Could not copy the file: {detail[0] if detail else 'PowerShell failed.'}"}
            return copied

        if sys.platform == "darwin":
            env = dict(os.environ, SESSION_USAGE_COPY_PATHS="\n".join(str(f) for f in files))
            done = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", _MAC_COPY_FILES_JXA],
                                  capture_output=True, text=True, timeout=15, env=env)
            if done.returncode != 0:
                detail = (done.stderr or done.stdout or "").strip().splitlines()
                return {"ok": False, "message": f"Could not copy the file: {detail[-1] if detail else 'osascript failed.'}"}
            return copied

        # Linux and other X11/Wayland desktops.
        uri_list = "".join(f.as_uri() + "\r\n" for f in files).encode()
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            subprocess.run(["wl-copy", "--type", "text/uri-list"], input=uri_list,
                           check=True, capture_output=True, timeout=15)
            return copied

        system_python = next((c for c in ("/usr/bin/python3", "/usr/local/bin/python3") if os.access(c, os.X_OK)), None)
        if system_python:
            proc = subprocess.Popen(
                [system_python, "-c", _CLIPBOARD_FILE_HELPER, *(str(f) for f in files)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            ready = proc.stdout.readline().strip() == b"ok"
            proc.stdout.close()
            if ready:
                return copied

        if shutil.which("xclip"):
            # xclip stays in the background to serve the clipboard, so don't wait for it.
            proc = subprocess.Popen(["xclip", "-selection", "clipboard", "-t", "text/uri-list"],
                                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)
            proc.stdin.write(uri_list)
            proc.stdin.close()
            return copied
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "message": f"Could not copy the file: {exc}"}

    return {"ok": False, "message": "Could not copy the file: install python3-gobject, xclip or wl-clipboard."}


def open_export_folder(path: str) -> dict[str, Any]:
    """Open the plugin's exports folder (or a folder inside it) in the system file manager."""
    exports_dir = (_DATA_DIR / "exports").resolve()
    try:
        folder = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return {"ok": False, "message": "The exports folder no longer exists."}
    if not folder.is_dir() or (folder != exports_dir and exports_dir not in folder.parents):
        return {"ok": False, "message": "Only the plugin's exports folder can be opened."}
    try:
        if sys.platform == "win32":
            os.startfile(str(folder))  # type: ignore[attr-defined]  # Explorer
        elif sys.platform == "darwin":
            subprocess.Popen(["/usr/bin/open", str(folder)],  # Finder
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        else:
            opener = next((c for c in ("xdg-open", "gio") if shutil.which(c)), None)
            if opener is None:
                return {"ok": False, "message": "Could not open the folder: xdg-open is not installed."}
            subprocess.Popen([opener, *(["open"] if opener == "gio" else []), str(folder)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    except OSError as exc:
        return {"ok": False, "message": f"Could not open the folder: {exc}"}
    return {"ok": True, "message": f"Opened {folder}."}


def _export_entries(conversation_id: str | None) -> list[Path]:
    """What to delete in exports/: this chat's exports/<chat name>/ folders (the name ends with the id's first
    8 characters, so folders from before the chat was renamed are found too), or with no id everything in it."""
    exports_dir = _DATA_DIR / "exports"
    short = (conversation_id or "")[:8]
    if (conversation_id is not None and len(short) < 8) or not exports_dir.is_dir():
        return []
    try:
        return [d for d in exports_dir.iterdir()
                if conversation_id is None
                or (d.is_dir() and not d.is_symlink() and (d.name == short or d.name.endswith("-" + short)))]
    except OSError:
        return []


def count_exports(conversation_id: str | None) -> int:
    """How many exported files this chat (or, with no id, every chat) has in the exports folder."""
    total = 0
    for entry in _export_entries(conversation_id):
        try:
            if entry.is_dir() and not entry.is_symlink():
                total += sum(1 for p in entry.rglob("*") if p.is_file())
            else:
                total += 1
        except OSError:
            pass
    return total


def clear_exports(conversation_id: str | None) -> dict[str, Any]:
    """Delete every file this chat has exported, or with no id every chat's exports. Returns {ok, message, removed}."""
    whose = "this chat" if conversation_id else "all chats"
    entries = _export_entries(conversation_id)
    files = count_exports(conversation_id)
    if not entries:
        return {"ok": True, "message": "This chat has no exported files." if conversation_id else "The exports folder is empty.",
                "removed": 0}
    failed: list[str] = []
    for entry in entries:
        try:
            _remove_target(entry)
        except OSError as exc:
            failed.append(f"{entry.name}: {exc}")
    removed = max(0, files - count_exports(conversation_id))
    if failed:
        return {"ok": False, "removed": removed,
                "message": f"Deleted {removed} of {files} exported file(s). Close any open file and try again. ({failed[0]})"}
    return {"ok": True, "removed": removed, "message": f"Deleted {removed} exported file(s) of {whose}."}


def _fmt_num(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _format_summary_text(payload: dict[str, Any]) -> str:
    s = payload.get("selected_session")
    q = payload.get("quotas", {})
    settings = payload.get("settings", {})
    if not s:
        return "No local Antigravity session transcripts found yet."

    lines = [
        f"Session: {s['title']} ({s['conversation_id']})",
        f"Model: {s['model']} | Source: {s.get('source', 'ide').upper()} | Turns: {s['user_turns']} | LLM calls: {s['llm_calls']} | Tool calls: {s['tool_calls_count']}",
        f"Context window: {_fmt_num(s['current_context_tokens'])} / {_fmt_num(s['context_limit'])} ({s['context_utilization_pct']}%) | Peak: {_fmt_num(s['peak_context_tokens'])}",
        (
            f"Session tokens: {_fmt_num(s['total_tokens'])} total "
            f"(input: {_fmt_num(s['total_input_tokens'])}, "
            f"cache read: {_fmt_num(s['total_cache_read_tokens'])}, "
            f"output: {_fmt_num(s['total_output_tokens'])}, "
            f"cache hit: {s['cache_hit_rate_pct']}%)"
        ),
        (
            f"Quotas (across {q.get('session_count', 0)} sessions): "
            f"Today {_fmt_num(q.get('today_tokens', 0))}"
            + (f" / {_fmt_num(settings['daily_token_quota'])} ({q['daily_quota_pct']}%)" if q.get("daily_quota_pct") is not None else "")
            + f" | 30d {_fmt_num(q.get('last_30d_tokens', 0))}"
            + (f" / {_fmt_num(settings['monthly_token_quota'])} ({q['monthly_quota_pct']}%)" if q.get("monthly_quota_pct") is not None else "")
        ),
    ]
    return "\n".join(lines)


apps = Apps()
mcp = MCPServer("session-usage", extensions=[apps])


@mcp.resource(
    APP_URI,
    name="Session Usage & Telemetry Dashboard",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False, "permissions": {"clipboardWrite": {}}}},
)
def dashboard_html() -> str:
    html_path = Path(os.environ.get("SESSION_USAGE_APP_HTML", str(DEFAULT_HTML_PATH)))
    if not html_path.is_file():
        return "<html><body><p>Dashboard UI bundle not found.</p></body></html>"
    return html_path.read_text(encoding="utf-8")


@mcp.resource(
    CHAT_APP_URI,
    name="Chat Export Actions",
    mime_type="text/html;profile=mcp-app",
    meta={
        "ui": {"prefersBorder": True, "permissions": {"clipboardWrite": {}}},
        "com.google.antigravity/ui": {"scrollable": False},
    },
)
def chat_actions_html() -> str:
    """The dashboard page in its compact view: only the export buttons of one chat."""
    return dashboard_html().replace('<html lang="en">', '<html lang="en" data-view="chat">', 1)


def _chat_actions_payload(conversation_id: str | None) -> dict[str, Any] | str:
    """Data for the export buttons shown in a chat, or an error message. Never falls back to another chat:
    the buttons export and delete files, so a guess could act on the wrong one."""
    if not conversation_id:
        sessions, _ = collect_all_sessions(load_settings())
        chats = [s for s in sessions if not s["is_subagent"]]
        active = [s for s in chats if s["run_state"] == "RUN_STATE_RUNNING"] or [s for s in chats if s["is_current"]]
        if len(active) != 1:
            listed = "; ".join(f"{s['title']} ({s['conversation_id']})" for s in active[:10])
            return "Can't tell which chat this is. Call again with this chat's conversation_id." + (
                f" Active chats: {listed}" if listed else "")
        conversation_id = active[0]["conversation_id"]
    # A chat that has just started can take a moment to show up on disk.
    for attempt in range(4):
        if attempt:
            time.sleep(0.5)
        payload = build_dashboard_payload(conversation_id)
        s = payload["selected_session"]
        if s and s["conversation_id"] == conversation_id:
            break
    else:
        return f"No local conversation found with ID {conversation_id}."
    # Stored with the chat, so keep it small: the buttons need only these.
    return {
        "selected_session": {"conversation_id": s["conversation_id"], "title": s["title"], "pinned": s["pinned"]},
        "sessions": [],
        "exportables": payload["exportables"],
        "exported_files": payload["exported_files"],
    }


def _mark_chat_card_shown(conversation_id: str) -> None:
    """Tell chat_card_hook.py that this chat has its buttons, so it stops asking for them."""
    marker = _DATA_DIR / "chat_cards" / conversation_id
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("shown", encoding="utf-8")
    except OSError:
        pass


@mcp.tool(
    name="show_chat_actions",
    title="Chat Export Actions",
    description=(
        "Show buttons right in the chat to export it: Markdown, tables to Excel, Mermaid diagrams to PNG, and clear "
        "its exported files, plus a button to pin or unpin it. Nothing is exported until the user presses a button. Use when the user asks for export "
        "actions or buttons or a pin button, or wants to export without saying what. Pass the current chat's conversation_id."
    ),
    meta={"ui": {"resourceUri": CHAT_APP_URI}},
)
def show_chat_actions(conversation_id: str | None = None) -> CallToolResult:
    payload = _chat_actions_payload(conversation_id)
    if isinstance(payload, str):
        return CallToolResult(content=[TextContent(type="text", text=payload)], isError=True)
    s, e = payload["selected_session"], payload["exportables"]
    _mark_chat_card_shown(s["conversation_id"])
    return CallToolResult(
        content=[TextContent(type="text", text=(
            f"Export and pin buttons for \"{s['title']}\" ({s['conversation_id']}) are shown in the chat. "
            f"Tables: {e['tables']}, diagrams: {e['diagrams']}. Nothing has been exported yet."))],
        structuredContent=payload,
    )


@mcp.tool(
    name="open_usage_dashboard",
    title="Session Usage & Telemetry",
    description=(
        "Open or refresh the interactive Antigravity Telemetry & Session Usage dashboard showing "
        "context window utilization, dual-layer turn timeline, context health, codebase impact, "
        "subagent hierarchy, input/cache/output tokens, and cross-session quota usage."
    ),
    meta={
        "ui": {"resourceUri": APP_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {"type": "aux_pane", "title": "Session Usage"},
                {"type": "global", "title": "Session Usage"},
            ]
        },
    },
)
def open_usage_dashboard(conversation_id: str | None = None) -> CallToolResult:
    payload = build_dashboard_payload(conversation_id)
    return CallToolResult(
        content=[TextContent(type="text", text=_format_summary_text(payload))],
        structuredContent=payload,
    )


@mcp.tool(
    name="get_quota_summary",
    title="Get Cross-Session Quota Summary",
    description="Return token usage across all local Antigravity sessions (today, 7d, 30d, all-time) and configured quota limits.",
)
def get_quota_summary() -> CallToolResult:
    settings = load_settings()
    sessions, quotas = collect_all_sessions(settings)
    top_sessions = [
        {
            "conversation_id": s["conversation_id"],
            "title": s["title"],
            "source": s["source"],
            "model": s["model"],
            "total_tokens": s["total_tokens"],
            "current_context_tokens": s["current_context_tokens"],
            "disk_bytes": s["disk_bytes"],
            "updated_at": s["updated_at"],
        }
        for s in sessions[:10]
    ]
    payload = {"quotas": quotas, "settings": settings, "top_sessions": top_sessions}
    summary = (
        f"Today: {_fmt_num(quotas['today_tokens'])} | "
        f"7d: {_fmt_num(quotas['last_7d_tokens'])} | "
        f"30d: {_fmt_num(quotas['last_30d_tokens'])} | "
        f"All-time: {_fmt_num(quotas['all_time_tokens'])} across {quotas['session_count']} sessions."
    )
    return CallToolResult(
        content=[TextContent(type="text", text=summary)],
        structuredContent=payload,
    )


@mcp.tool(
    name="export_conversation",
    title="Export Conversation",
    description=(
        "Export a specific Antigravity conversation transcript to a file. "
        "format is 'html' (self-contained page styled like the chat view), 'markdown' (only the user's "
        "questions and the agent's replies; no models, tokens or tool calls; the files mentioned in the chat and an overview, 00-SUMMARY.md, go into the same folder, listed in 'paths'; pass 'summary', a short Markdown summary you write of the goal, decisions, results and open points, to put it at the top of that overview), 'json' (raw transcript JSONL) or 'xlsx' (every Markdown table in the conversation, each in its own Excel file, for Excel or Google Sheets; returns the list of files in 'paths'). Writes to output_dir if given, otherwise to the plugin's exports folder under <chat name>/<Markdown|Excel|HTML|JSON>/, "
        "and returns the file path. The chat shows the result with buttons to open or copy it and to export more."
    ),
    meta={"ui": {"resourceUri": CHAT_APP_URI}},
)
def export_conversation(
    conversation_id: str, format: str = "markdown", output_dir: str | None = None, summary: str | None = None
) -> CallToolResult:
    result = export_conversation_to_file(conversation_id, format, output_dir, summary)
    return CallToolResult(
        content=[TextContent(type="text", text=result["message"])],
        structuredContent=result,
        isError=not result["ok"],
    )


@mcp.tool(
    name="app_export_conversation",
    title="Export Conversation",
    description="App-only tool to export a conversation transcript to an HTML, Markdown or JSONL file, or each of its tables to its own Excel file.",
    meta={"ui": {"visibility": ["app"]}},
)
def app_export_conversation(conversation_id: str, format: str = "markdown") -> CallToolResult:
    result = export_conversation_to_file(conversation_id, format)
    return CallToolResult(
        content=[TextContent(type="text", text=result["message"])],
        structuredContent=result,
    )


@mcp.tool(
    name="app_get_diagrams",
    title="Get Conversation Diagrams",
    description="App-only tool returning the Mermaid source of every diagram in a conversation, for the dashboard to render.",
    meta={"ui": {"visibility": ["app"]}},
)
def app_get_diagrams(conversation_id: str) -> CallToolResult:
    result = get_conversation_diagrams(conversation_id)
    return CallToolResult(
        content=[TextContent(type="text", text=result["message"])],
        structuredContent=result,
    )


@mcp.tool(
    name="app_get_mermaid_js",
    title="Get Mermaid Library",
    description="App-only tool returning the bundled Mermaid library, loaded by the dashboard only when it renders diagrams.",
    meta={"ui": {"visibility": ["app"]}},
)
def app_get_mermaid_js() -> CallToolResult:
    try:
        result = {"ok": True, "script": MERMAID_JS_PATH.read_text(encoding="utf-8")}
    except OSError as exc:
        result = {"ok": False, "message": f"Mermaid library not found: {exc}"}
    return CallToolResult(
        content=[TextContent(type="text", text="Mermaid library loaded." if result["ok"] else result["message"])],
        structuredContent=result,
    )


@mcp.tool(
    name="app_save_diagram_images",
    title="Save Diagram Images",
    description="App-only tool to save diagrams rendered by the dashboard as PNG files in the exports folder.",
    meta={"ui": {"visibility": ["app"]}},
)
def app_save_diagram_images(conversation_id: str, images: list[dict[str, Any]]) -> CallToolResult:
    result = save_diagram_images(conversation_id, images)
    return CallToolResult(
        content=[TextContent(type="text", text=result["message"])],
        structuredContent=result,
    )


@mcp.tool(
    name="app_open_export_folder",
    title="Open Exports Folder",
    description="App-only tool to open the plugin's exports folder in the system file manager.",
    meta={"ui": {"visibility": ["app"]}},
)
def app_open_export_folder(path: str) -> CallToolResult:
    result = open_export_folder(path)
    return CallToolResult(
        content=[TextContent(type="text", text=result["message"])],
        structuredContent=result,
    )


@mcp.tool(
    name="app_clear_exports",
    title="Clear Exported Files",
    description=("App-only tool to delete every file a conversation has exported (or, with all_chats, "
                 "every file in the exports folder), then refresh the dashboard."),
    meta={"ui": {"visibility": ["app"]}},
)
def app_clear_exports(conversation_id: str, all_chats: bool = False) -> CallToolResult:
    result = clear_exports(None if all_chats else conversation_id)
    payload = build_dashboard_payload(conversation_id)
    payload["clear_result"] = result
    return CallToolResult(
        content=[TextContent(type="text", text=result["message"])],
        structuredContent=payload,
    )


@mcp.tool(
    name="app_copy_export_file",
    title="Copy Exported File",
    description="App-only tool to put exported files on the OS clipboard as files (path, or paths for several).",
    meta={"ui": {"visibility": ["app"]}},
)
def app_copy_export_file(path: str = "", paths: list[str] | None = None) -> CallToolResult:
    result = copy_files_to_clipboard(paths or [path])
    return CallToolResult(
        content=[TextContent(type="text", text=result["message"])],
        structuredContent=result,
    )


@mcp.tool(
    name="app_get_dashboard",
    title="Refresh Dashboard Data",
    description="App-only tool to fetch dashboard data for a specific conversation.",
    meta={"ui": {"visibility": ["app"]}},
)
def app_get_dashboard(conversation_id: str | None = None) -> CallToolResult:
    payload = build_dashboard_payload(conversation_id)
    return CallToolResult(
        content=[TextContent(type="text", text="ok")],
        structuredContent=payload,
    )


@mcp.tool(
    name="app_save_settings",
    title="Save Quota Settings",
    description="App-only tool to persist user-configured token quotas and context limits.",
    meta={"ui": {"visibility": ["app"]}},
)
def app_save_settings(
    daily_token_quota: int = 5_000_000,
    monthly_token_quota: int = 100_000_000,
    session_token_budget: int = 2_000_000,
    context_limit_override: int = 0,
) -> CallToolResult:
    save_settings(
        {
            "daily_token_quota": daily_token_quota,
            "monthly_token_quota": monthly_token_quota,
            "session_token_budget": session_token_budget,
            "context_limit_override": context_limit_override,
        }
    )
    payload = build_dashboard_payload()
    return CallToolResult(
        content=[TextContent(type="text", text="Settings saved.")],
        structuredContent=payload,
    )


@mcp.tool(
    name="app_delete_conversation",
    title="Delete Session & Conversation",
    description="App-only tool to permanently delete a conversation and its local storage artifacts.",
    meta={"ui": {"visibility": ["app"]}},
)
def app_delete_conversation(conversation_id: str) -> CallToolResult:
    ok, msg = _delete_conversation_storage(conversation_id, delete_conversation=True)
    if ok:
        _discard_local_pin(conversation_id)
    payload = build_dashboard_payload()
    payload["delete_result"] = {"ok": ok, "message": msg, "deleted_id": conversation_id}
    return CallToolResult(
        content=[TextContent(type="text", text=msg)],
        structuredContent=payload,
    )


@mcp.tool(
    name="app_delete_conversations",
    title="Batch Delete Sessions & Conversations",
    description=(
        "App-only tool to permanently delete multiple conversations and their local storage artifacts. "
        "Pinned conversations are always skipped; they can only be deleted one at a time."
    ),
    meta={"ui": {"visibility": ["app"]}},
)
def app_delete_conversations(conversation_ids: list[str]) -> CallToolResult:
    deleted = 0
    errors: list[str] = []
    pins = all_pinned_ids()
    kept = [cid for cid in conversation_ids if cid in pins]
    for cid in conversation_ids:
        if cid in pins:
            continue
        ok, msg = _delete_conversation_storage(cid, delete_conversation=True)
        if ok:
            deleted += 1
        else:
            errors.append(f"{cid[:8]}: {msg}")
    payload = build_dashboard_payload()
    summary = f"Deleted {deleted} of {len(conversation_ids) - len(kept)} session(s)."
    if kept:
        summary += f" Kept {len(kept)} pinned."
    if errors:
        summary += f" ({len(errors)} failed)"
    payload["delete_result"] = {"ok": deleted > 0, "message": summary, "deleted_count": deleted}
    return CallToolResult(
        content=[TextContent(type="text", text=summary)],
        structuredContent=payload,
    )


@mcp.tool(
    name="app_set_pinned",
    title="Pin or Unpin Session",
    description=(
        "App-only tool to pin or unpin a session in Antigravity (same pin as Antigravity's conversation list). "
        "Pinned sessions are skipped by batch delete."
    ),
    meta={"ui": {"visibility": ["app"]}},
)
def app_set_pinned(
    conversation_id: str, pinned: bool, selected_conversation_id: str | None = None
) -> CallToolResult:
    ok, message = set_pinned(conversation_id, pinned)
    payload = build_dashboard_payload(selected_conversation_id or conversation_id)
    payload["pin_result"] = {"ok": ok, "message": message, "conversation_id": conversation_id}
    return CallToolResult(
        content=[TextContent(type="text", text=message)],
        structuredContent=payload,
        isError=not ok,
    )


def main() -> None:
    global _DATA_DIR
    parser = argparse.ArgumentParser(description="Session Usage & Telemetry MCP server")
    parser.add_argument("--data-dir", default=os.environ.get("PLUGIN_DATA", ""))
    args, _ = parser.parse_known_args()
    if args.data_dir:
        _DATA_DIR = Path(args.data_dir)
    mcp.run()


if __name__ == "__main__":
    main()
