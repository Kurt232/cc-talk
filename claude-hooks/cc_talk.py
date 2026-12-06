#!/usr/bin/env python3
"""
cc_talk.py — Event-driven bridge to converse with an interactive Claude Code
session running inside tmux.

Architecture (Control/Data plane split + Hook-driven wakeup):
- Send: Pre-flight safety checks (busy / unsent draft / modal dialog), writes
  rich prompts to /tmp/cc-bridge/msgs/<tag>.md and delivers a single-line
  bracketed-paste pointer into tmux.
- Receive (Primary — Hooks): Listens on Unix datagram socket
  /tmp/cc-bridge/notify/<session_id>.sock + reads durable event log
  /tmp/cc-bridge/events/<session_id>.jsonl written by cc_bridge_hook.py:
    * UserPromptSubmit  -> instant ACK
    * PermissionRequest -> instant needs_input alert (with tool info)
    * Notification      -> instant permission_prompt / elicitation_dialog alert
    * Stop              -> instant completion with last_assistant_message
- Receive (Fallback — Transcript JSONL): Lazy 2s check on
  ~/.claude/projects/<project>/<session_id>.jsonl (`system / turn_duration`)
  so it still works seamlessly if a live session hasn't reloaded hooks yet,
  and enriches Stop responses with tool-call summaries.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import select
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CLAUDE_HOME = Path.home() / ".claude"
BRIDGE_ROOT = Path("/tmp/cc-bridge")
MSGS_DIR = BRIDGE_ROOT / "msgs"
EVENTS_DIR = BRIDGE_ROOT / "events"
NOTIFY_DIR = BRIDGE_ROOT / "notify"
TURNS_DIR = BRIDGE_ROOT / "turns"


def safe_session_id(session_id: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in session_id)


def run_cmd(cmd: list[str], *, check: bool = True, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        input=input_text,
        text=True,
        capture_output=True,
        check=check,
    )


def tmux_capture(target: str, lines: int = 40, *, ansi: bool = False) -> str:
    cmd = ["tmux", "capture-pane", "-t", target, "-p", "-S", f"-{lines}"]
    if ansi:
        cmd.insert(2, "-e")
    res = run_cmd(cmd)
    return res.stdout


def tmux_pane_info(target: str) -> dict[str, str]:
    fmt = "#{session_name}\t#{window_id}\t#{pane_id}\t#{pane_pid}\t#{pane_current_command}"
    res = run_cmd(["tmux", "display-message", "-p", "-t", target, fmt])
    parts = res.stdout.rstrip("\n").split("\t")
    if len(parts) != 5:
        raise RuntimeError(f"Unexpected tmux display-message output: {res.stdout!r}")
    return {
        "session_name": parts[0],
        "window_id": parts[1],
        "pane_id": parts[2],
        "pane_pid": parts[3],
        "pane_command": parts[4],
    }


def pid_descendants(root_pid: int) -> set[int]:
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
                stat = f.read()
            rparen = stat.rfind(")")
            if rparen == -1:
                continue
            fields = stat[rparen + 2 :].split()
            ppid = int(fields[1])
            children.setdefault(ppid, []).append(pid)
        except OSError:
            continue

    seen: set[int] = set()
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(children.get(cur, []))
    return seen


def encode_project_dir(cwd: str) -> str:
    return re.sub(r"[^A-Za-z0-9-]", "-", cwd)


@dataclass
class ClaudeSession:
    pid: int
    session_id: str
    cwd: str
    name: str
    bg_status: str
    tmux_ref: str
    transcript_path: Path
    meta_path: Path

    @property
    def event_log_path(self) -> Path:
        return EVENTS_DIR / f"{safe_session_id(self.session_id)}.jsonl"

    @property
    def notify_sock_path(self) -> Path:
        return NOTIFY_DIR / f"{safe_session_id(self.session_id)}.sock"


def discover_session(target: str) -> ClaudeSession:
    pane = tmux_pane_info(target)
    pane_pid = int(pane["pane_pid"])
    descendants = pid_descendants(pane_pid)
    expected_tmux = f"{pane['session_name']}:{pane['window_id']}.{pane['pane_id']}"

    sessions_dir = CLAUDE_HOME / "sessions"
    candidates: list[tuple[int, dict[str, Any], Path]] = []
    for path_str in glob.glob(str(sessions_dir / "*.json")):
        p = Path(path_str)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        pid = data.get("pid")
        if not isinstance(pid, int) or not Path(f"/proc/{pid}").exists():
            continue
        score = 0
        if data.get("tmux") == expected_tmux:
            score += 10
        if pid in descendants:
            score += 5
        if score > 0:
            candidates.append((score, data, p))

    if not candidates:
        raise RuntimeError(
            f"No live Claude Code session found in tmux target {target!r} "
            f"(pane {expected_tmux}, pane_pid={pane_pid})."
        )

    candidates.sort(key=lambda x: (x[0], x[1].get("updatedAt", 0)), reverse=True)
    _, meta, meta_path = candidates[0]

    session_id = meta["sessionId"]
    cwd = meta["cwd"]
    proj_dir = CLAUDE_HOME / "projects" / encode_project_dir(cwd)
    transcript = proj_dir / f"{session_id}.jsonl"
    if not transcript.exists():
        matches = list((CLAUDE_HOME / "projects").glob(f"*/{session_id}.jsonl"))
        if not matches:
            raise RuntimeError(f"Transcript JSONL not found for session {session_id}")
        transcript = matches[0]

    return ClaudeSession(
        pid=meta["pid"],
        session_id=session_id,
        cwd=cwd,
        name=meta.get("name", ""),
        bg_status=meta.get("status", "unknown"),
        tmux_ref=meta.get("tmux", expected_tmux),
        transcript_path=transcript,
        meta_path=meta_path,
    )


ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
# Match dim-styled ghost prompt suggestions like `\x1b[2m...\x1b[0m` or `\x1b[2m...\x1b[22m`
ANSI_DIM_SPAN_RE = re.compile(r"\x1b\[(?:[0-9;]*;)?2(?:;[0-9;]*)?m.*?(?=\x1b\[(?:0|22|;)*m|$)")


def strip_ansi(s: str) -> str:
    return ANSI_SGR_RE.sub("", s)


def parse_pane_ui(pane_text_ansi: str) -> dict[str, Any]:
    raw_lines = [ln.rstrip() for ln in pane_text_ansi.splitlines()]
    lines = [strip_ansi(ln) for ln in raw_lines]
    prompt_idx = None
    draft = ""
    ghost = ""
    for i in range(len(lines) - 1, -1, -1):
        stripped_plain = lines[i].lstrip()
        if stripped_plain.startswith("❯"):
            prompt_idx = i
            raw_line = raw_lines[i]
            pos = raw_line.find("❯")
            after_raw = raw_line[pos + 1 :] if pos != -1 else ""
            # Extract dim ghost text (prompt suggestions) vs real user-typed draft
            ghost_parts = [strip_ansi(m.group(0)) for m in ANSI_DIM_SPAN_RE.finditer(after_raw)]
            ghost = "".join(ghost_parts).replace("\xa0", " ").strip()
            without_dim = ANSI_DIM_SPAN_RE.sub("", after_raw)
            draft = strip_ansi(without_dim).replace("\xa0", " ").strip()
            break

    tail_window = "\n".join(lines[-15:])
    approval_patterns = [
        r"Do you want to proceed\?",
        r"Allow once",
        r"Yes, allow",
        r"Esc to cancel",
        r"Enter to select",
        r"Type something\.\.\.",
        r"Waiting for.*approval",
    ]
    needs_input_hit = None
    for pat in approval_patterns:
        if re.search(pat, tail_window, re.IGNORECASE):
            needs_input_hit = pat
            break

    spinner_active = bool(re.search(r"^[✢✳✶✻✽·⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏].*(…|\.\.\.|esc to interrupt)", tail_window, re.MULTILINE))

    return {
        "prompt_found": prompt_idx is not None,
        "draft_text": draft,
        "ghost_suggestion": ghost,
        "needs_input_pattern": needs_input_hit,
        "spinner_active": spinner_active,
        "tail_lines": lines[-12:],
    }


def extract_text_from_message(msg: dict[str, Any] | None) -> str:
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                t = item.get("text", "")
                if t:
                    parts.append(t)
        return "\n".join(parts).strip()
    return ""


def is_real_user_prompt(event: dict[str, Any]) -> bool:
    if event.get("type") != "user" or event.get("isSidechain") or event.get("isMeta"):
        return False
    txt = extract_text_from_message(event.get("message"))
    if not txt:
        return False
    # Ignore synthetic Claude Code task/system notifications recorded as user messages
    if txt.startswith(("<task-notification>", "<system-reminder>")):
        return False
    content = (event.get("message") or {}).get("content")
    if isinstance(content, list):
        has_tool_result = any(isinstance(x, dict) and x.get("type") == "tool_result" for x in content)
        if has_tool_result:
            return False
    return True


def inspect_transcript_state(transcript_path: Path) -> dict[str, Any]:
    size = transcript_path.stat().st_size
    read_bytes = min(size, 512 * 1024)
    with open(transcript_path, "rb") as f:
        f.seek(size - read_bytes)
        chunk = f.read().decode("utf-8", errors="replace")
    lines = chunk.splitlines()
    if size > read_bytes and lines:
        lines = lines[1:]

    last_user_idx = -1
    last_user_ts = None
    last_turn_done_idx = -1
    last_turn_done_ts = None
    last_duration_ms = None

    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("isSidechain"):
            continue
        if is_real_user_prompt(d):
            last_user_idx = idx
            last_user_ts = d.get("timestamp")
        elif d.get("type") == "system" and d.get("subtype") == "turn_duration":
            last_turn_done_idx = idx
            last_turn_done_ts = d.get("timestamp")
            last_duration_ms = d.get("durationMs")

    return {
        "file_size": size,
        "turn_in_progress": last_user_idx > last_turn_done_idx,
        "last_user_ts": last_user_ts,
        "last_turn_done_ts": last_turn_done_ts,
        "last_duration_ms": last_duration_ms,
    }


def hooks_configured_in_settings() -> list[str]:
    settings_path = CLAUDE_HOME / "settings.json"
    if not settings_path.exists():
        return []
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    hooks = data.get("hooks") or {}
    found: list[str] = []
    for ev, entries in hooks.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            for h in (entry.get("hooks") or []) if isinstance(entry, dict) else []:
                if isinstance(h, dict) and "cc_bridge_hook.py" in str(h.get("command", "")):
                    found.append(ev)
                    break
    return sorted(set(found))


def read_last_hook_event(event_log: Path) -> dict[str, Any] | None:
    if not event_log.exists() or event_log.stat().st_size == 0:
        return None
    try:
        lines = event_log.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in reversed(lines):
            if line.strip():
                rec = json.loads(line)
                return {
                    "event": rec.get("event"),
                    "received_at": rec.get("received_at"),
                }
    except Exception:
        pass
    return None


def cmd_status(args: argparse.Namespace) -> int:
    sess = discover_session(args.target)
    pane = parse_pane_ui(tmux_capture(args.target, lines=35, ansi=True))
    tr = inspect_transcript_state(sess.transcript_path)

    if pane["needs_input_pattern"]:
        state = "needs_input"
    elif tr["turn_in_progress"] or pane["spinner_active"]:
        state = "busy"
    elif pane["draft_text"]:
        state = "has_draft"
    else:
        state = "idle"

    out = {
        "target": args.target,
        "state": state,
        "pid": sess.pid,
        "session_id": sess.session_id,
        "name": sess.name,
        "cwd": sess.cwd,
        "bg_status": sess.bg_status,
        "hooks_configured": hooks_configured_in_settings(),
        "last_hook_event": read_last_hook_event(sess.event_log_path),
        "transcript_path": str(sess.transcript_path),
        "turn_in_progress": tr["turn_in_progress"],
        "spinner_active": pane["spinner_active"],
        "draft_text": pane["draft_text"],
        "ghost_suggestion": pane["ghost_suggestion"],
        "needs_input_pattern": pane["needs_input_pattern"],
        "last_turn_done_ts": tr["last_turn_done_ts"],
        "last_duration_ms": tr["last_duration_ms"],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    sess = discover_session(args.target)
    if not sess.event_log_path.exists():
        print("[]")
        return 0
    lines = sess.event_log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    recs = []
    for ln in lines[-args.num :]:
        if ln.strip():
            try:
                recs.append(json.loads(ln))
            except json.JSONDecodeError:
                pass
    print(json.dumps(recs, ensure_ascii=False, indent=2))
    return 0


def cmd_tail(args: argparse.Namespace) -> int:
    sess = discover_session(args.target)
    turns: list[dict[str, Any]] = []
    with open(sess.transcript_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("isSidechain"):
                continue
            t = d.get("type")
            if is_real_user_prompt(d):
                txt = extract_text_from_message(d.get("message"))
                turns.append({"role": "user", "ts": d.get("timestamp", ""), "text": txt, "tools": []})
            elif t == "assistant":
                msg = d.get("message") or {}
                txt = extract_text_from_message(msg)
                tools = []
                content = msg.get("content")
                if isinstance(content, list):
                    for c in content:
                        if isinstance(c, dict) and c.get("type") == "tool_use":
                            tools.append(c.get("name", "?"))
                if txt or tools:
                    if turns and turns[-1]["role"] == "assistant":
                        if txt:
                            turns[-1]["text"] = (turns[-1]["text"] + "\n\n" + txt).strip()
                        turns[-1]["tools"].extend(tools)
                        turns[-1]["ts"] = d.get("timestamp", turns[-1]["ts"])
                    else:
                        turns.append({"role": "assistant", "ts": d.get("timestamp", ""), "text": txt, "tools": tools})

    selected = turns[-args.num :]
    if args.json:
        print(json.dumps(selected, ensure_ascii=False, indent=2))
        return 0

    for item in selected:
        header = f"=== {item['role'].upper()} ({item['ts']}) ==="
        if item["tools"]:
            header += f"  [tools: {len(item['tools'])}]"
        print(header)
        txt = item["text"]
        if args.max_chars and len(txt) > args.max_chars:
            txt = txt[: args.max_chars] + f"\n... [truncated {len(item['text']) - args.max_chars} chars]"
        print(txt or "(tool calls only)")
        print()
    return 0


def tmux_paste_and_submit(target: str, text: str) -> None:
    buf_name = f"cc_bridge_{os.getpid()}"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as tf:
        tf.write(text)
        tmp_path = tf.name
    try:
        run_cmd(["tmux", "load-buffer", "-b", buf_name, tmp_path])
        run_cmd(["tmux", "paste-buffer", "-b", buf_name, "-p", "-t", target])
        # Multi-line bracketed pastes in Claude Code TUI need slightly longer to settle before Enter
        settle = 0.45 if ("\n" in text or len(text) > 300) else 0.25
        time.sleep(settle)
        run_cmd(["tmux", "send-keys", "-t", target, "Enter"])
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        run_cmd(["tmux", "delete-buffer", "-b", buf_name], check=False)


def tmux_clear_draft(target: str) -> None:
    for _ in range(2):
        run_cmd(["tmux", "send-keys", "-t", target, "C-e"])
        time.sleep(0.05)
        run_cmd(["tmux", "send-keys", "-t", target, "C-u"])
        time.sleep(0.08)


def read_incremental_jsonl(path: Path, offset: int, partial: str) -> tuple[list[dict[str, Any]], int, str]:
    if not path.exists():
        return [], offset, partial
    try:
        cur_size = path.stat().st_size
    except OSError:
        return [], offset, partial
    if cur_size <= offset:
        return [], offset, partial
    with open(path, "rb") as f:
        f.seek(offset)
        raw = f.read(cur_size - offset)
    new_offset = cur_size
    chunk = partial + raw.decode("utf-8", errors="replace")
    if chunk.endswith("\n"):
        lines = chunk.splitlines()
        new_partial = ""
    else:
        parts = chunk.splitlines()
        lines = parts[:-1]
        new_partial = parts[-1] if parts else ""
    objs: list[dict[str, Any]] = []
    for ln in lines:
        if not ln.strip():
            continue
        try:
            objs.append(json.loads(ln))
        except json.JSONDecodeError:
            pass
    return objs, new_offset, new_partial


def _compact_str(s: str, max_len: int = 42) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    if len(s) <= max_len:
        return s
    return s[: max_len - 1] + "…"


def _short_path(p: str) -> str:
    if not p:
        return ""
    parts = [x for x in p.rstrip("/").split("/") if x]
    if len(parts) <= 2:
        return "/".join(parts)
    return "/".join(parts[-2:])


def summarize_tool_use(block: dict[str, Any]) -> str:
    """Return a concise one-line action label like `Write(proto/14_render_v3.py)` or `Bash(python3 17_scorecard.py)`."""
    name = str(block.get("name") or "?")
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    display_name = name
    if name.startswith("mcp__"):
        parts = name.split("__")
        if len(parts) >= 3:
            display_name = f"{parts[1]}:{parts[-1]}"

    arg = ""
    if name == "Bash":
        desc = str(inp.get("description") or "").strip()
        cmd = str(inp.get("command") or "").strip()
        first_line = next((ln.strip() for ln in cmd.splitlines() if ln.strip() and not ln.strip().startswith("#")), "")
        # Strip noisy leading `cd ... && `
        first_line = re.sub(r"^cd\s+\S+\s*&&\s*", "", first_line)
        arg = desc if (desc and len(desc) <= 42) else (first_line or desc)
    elif name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit"):
        fp = str(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "")
        arg = _short_path(fp)
    elif name in ("Grep", "Glob"):
        pat = str(inp.get("pattern") or "")
        p = _short_path(str(inp.get("path") or ""))
        arg = f"{pat} in {p}" if (pat and p) else (pat or p)
    elif name in ("Agent", "Task"):
        arg = str(inp.get("description") or inp.get("subagent_type") or "")
    elif name in ("WebSearch", "WebFetch"):
        arg = str(inp.get("query") or inp.get("url") or "")
    elif name.startswith("mcp__"):
        for k in ("title", "name", "path", "file", "files", "query", "url"):
            v = inp.get(k)
            if isinstance(v, str) and v.strip():
                arg = _short_path(v) if "/" in v else v
                break
            if isinstance(v, list) and v:
                first = v[0]
                if isinstance(first, dict):
                    first = first.get("path") or first.get("file_path") or first.get("name") or next((str(x) for x in first.values() if isinstance(x, str)), "")
                s_first = str(first)
                arg = _short_path(s_first) if "/" in s_first else s_first
                break
    else:
        for v in inp.values():
            if isinstance(v, str) and v.strip():
                arg = v
                break

    if arg:
        return f"{display_name}({_compact_str(arg, 42)})"
    return display_name


def _tool_result_info(block: dict[str, Any], max_lines: int = 3, max_chars: int = 240) -> dict[str, Any]:
    content = block.get("content")
    if isinstance(content, str):
        txt = content
    elif isinstance(content, list):
        txt = "\n".join(
            str(it.get("text") or "")
            for it in content
            if isinstance(it, dict) and it.get("type") == "text"
        )
    else:
        txt = ""
    raw_lines = txt.splitlines()
    non_empty = [ln.rstrip() for ln in raw_lines if ln.strip()]
    is_err = bool(block.get("is_error"))
    head = _compact_str(non_empty[0], 52) if non_empty else ""
    preview = " | ".join(non_empty[:max_lines])
    if len(preview) > max_chars:
        preview = preview[: max_chars - 1] + "…"
    return {
        "lines": len(raw_lines),
        "chars": len(txt),
        "is_error": is_err,
        "head": head,
        "preview": preview,
    }


def pick_compact_reply(texts: list[str], hook_reply: str) -> str:
    """Return final closing reply only; if final message is a tiny trailer (e.g. commit hash), include the preceding text."""
    final = (hook_reply or (texts[-1] if texts else "")).strip()
    if not texts:
        return final
    if not final:
        return texts[-1].strip()
    if len(final) < 120 and len(texts) >= 2:
        # Avoid losing the real summary if Claude ended with a 1-line commit note after a tool call
        prev = texts[-2].strip() if texts[-1].strip() == final else texts[-1].strip()
        if prev and prev != final:
            return f"{prev}\n\n{final}"
    return final


def write_turn_archive(
    tag: str,
    *,
    transcript_path: Path,
    start_offset: int,
    end_offset: int,
    texts: list[str],
    tool_events: list[dict[str, Any]],
    subagent_notes: list[str],
    duration_ms: int | None,
) -> str | None:
    try:
        BRIDGE_ROOT.mkdir(parents=True, exist_ok=True)
        TURNS_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(BRIDGE_ROOT, 0o700)
        os.chmod(TURNS_DIR, 0o700)
        safe_tag = safe_session_id(tag or f"turn-{int(time.time())}")
        out_path = TURNS_DIR / f"{safe_tag}.md"
        idx_path = TURNS_DIR / f"{safe_tag}.json"
        lines = [f"# Claude Turn Archive: {tag}", ""]
        if duration_ms is not None:
            lines.append(f"- duration_ms: {duration_ms}")
        lines.append(f"- tool_calls: {len(tool_events)}")
        lines.append(f"- assistant_blocks: {len(texts)}")
        if subagent_notes:
            lines.append(f"- subagent_events: {len(subagent_notes)}")
        lines.append("")
        if subagent_notes:
            lines.append("## Subagent / Background Notices")
            for note in subagent_notes:
                lines.append(f"- {note}")
            lines.append("")
        if tool_events:
            lines.append("## Tool Calls Directory")
            for idx, ev in enumerate(tool_events, 1):
                err_s = " [ERR]" if ev.get("is_error") else ""
                meta = f"{ev.get('lines', 0)}L/{ev.get('chars', 0)}c{err_s}"
                lines.append(f"{idx}. `{ev['summary']}` ({meta})")
                if ev.get("result_preview"):
                    lines.append(f"   - out: {ev['result_preview']}")
            lines.append("")
        lines.append("## Full Assistant Messages")
        for idx, t in enumerate(texts, 1):
            lines.append(f"### Block {idx}")
            lines.append(t)
            lines.append("")
        out_path.write_text("\n".join(lines), encoding="utf-8")
        os.chmod(out_path, 0o600)

        idx_data = {
            "tag": tag,
            "transcript_path": str(transcript_path),
            "start_offset": start_offset,
            "end_offset": end_offset,
            "steps": [
                {
                    "step": idx,
                    "tool_use_id": ev.get("tool_use_id", ""),
                    "summary": ev.get("summary", ""),
                    "lines": ev.get("lines", 0),
                    "chars": ev.get("chars", 0),
                    "is_error": ev.get("is_error", False),
                }
                for idx, ev in enumerate(tool_events, 1)
            ],
            "subagent_notes": subagent_notes,
        }
        idx_path.write_text(json.dumps(idx_data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(idx_path, 0o600)
        return str(out_path)
    except OSError:
        return None


def collect_transcript_turn_summary(transcript_path: Path, start_offset: int, tag: str | None) -> dict[str, Any]:
    """Pull non-sidechain assistant texts, concise tool TOC, and subagent notices after `[tag]`."""
    objs, end_offset, _ = read_incremental_jsonl(transcript_path, start_offset, "")
    seen_tag = tag is None
    texts: list[str] = []
    tools: list[str] = []
    tool_events: list[dict[str, Any]] = []
    tool_by_id: dict[str, dict[str, Any]] = {}
    subagent_notes: list[str] = []
    duration_ms: int | None = None
    for d in objs:
        if d.get("isSidechain"):
            continue
        if not seen_tag:
            if is_real_user_prompt(d) and f"[{tag}]" in extract_text_from_message(d.get("message")):
                seen_tag = True
            continue
        if tag is not None and is_real_user_prompt(d):
            break
        t = d.get("type")
        if t == "assistant":
            msg = d.get("message") or {}
            txt = extract_text_from_message(msg)
            if txt:
                texts.append(txt)
            content = msg.get("content")
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_use":
                        s = summarize_tool_use(c)
                        tools.append(s)
                        tid = str(c.get("id") or "")
                        ev: dict[str, Any] = {
                            "tool_use_id": tid,
                            "summary": s,
                            "lines": 0,
                            "chars": 0,
                            "is_error": False,
                            "head": "",
                            "result_preview": "",
                        }
                        tool_events.append(ev)
                        if tid:
                            tool_by_id[tid] = ev
                        if c.get("name") in ("Agent", "Task"):
                            subagent_notes.append(f"launched {s}")
        elif t == "user":
            raw_txt = extract_text_from_message(d.get("message"))
            if raw_txt.startswith("<task-notification>"):
                m_sum = re.search(r"<summary>(.*?)</summary>", raw_txt, re.S)
                m_st = re.search(r"<status>(.*?)</status>", raw_txt, re.S)
                m_out = re.search(r"<output-file>(.*?)</output-file>", raw_txt, re.S)
                parts = []
                if m_st:
                    parts.append(m_st.group(1).strip())
                if m_sum:
                    parts.append(_compact_str(m_sum.group(1), 60))
                if m_out:
                    parts.append(f"out={m_out.group(1).strip()}")
                if parts:
                    subagent_notes.append(" | ".join(parts))
            content = (d.get("message") or {}).get("content")
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_result":
                        tid = c.get("tool_use_id")
                        if isinstance(tid, str) and tid in tool_by_id:
                            info = _tool_result_info(c)
                            tool_by_id[tid]["lines"] = info["lines"]
                            tool_by_id[tid]["chars"] = info["chars"]
                            tool_by_id[tid]["is_error"] = info["is_error"]
                            tool_by_id[tid]["head"] = info["head"]
                            tool_by_id[tid]["result_preview"] = info["preview"]
        elif t == "system" and d.get("subtype") == "turn_duration":
            duration_ms = d.get("durationMs")
    return {
        "seen_tag": seen_tag,
        "end_offset": end_offset,
        "texts": texts,
        "tools": tools,
        "tool_events": tool_events,
        "subagent_notes": subagent_notes,
        "duration_ms": duration_ms,
    }


def format_and_print_reply(result: dict[str, Any], raw_json: bool) -> None:
    if raw_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    tools = result.get("tools_called") or []
    tool_events = result.get("tool_events") or []
    subagent_notes = result.get("subagent_notes") or []
    hdr = (
        f"[cc_talk done | via={result.get('via')} | ack={result.get('ack_via')} | "
        f"tag={result.get('tag')} | {result.get('elapsed_sec')}s | tools={len(tools)}"
    )
    if result.get("archive_path"):
        hdr += f" | archive={result['archive_path']}"
    hdr += "]"
    print(hdr)
    if tool_events:
        print(f"TOC (on-demand: `cc-talk inspect {result.get('tag')} <step>`):")
        max_show = 20
        for idx, ev in enumerate(tool_events[:max_show], 1):
            err_s = " ERR" if ev.get("is_error") else ""
            meta = f"{ev.get('lines', 0)}L{err_s}"
            head = ev.get("head") or ""
            tail = f' "{head}"' if head else ""
            print(f"  #{idx} {ev['summary']} -> {meta}{tail}")
        if len(tool_events) > max_show:
            print(f"  ... (+{len(tool_events) - max_show} more steps in archive)")
    elif tools:
        print("Tools:", ", ".join(tools))
    if subagent_notes:
        print("Subagents:")
        for note in subagent_notes[:8]:
            print(f"  - {note}")
    print("---")
    print(result.get("reply", ""))


def bind_notify_socket(sock_path: Path) -> socket.socket:
    BRIDGE_ROOT.mkdir(parents=True, exist_ok=True)
    NOTIFY_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(BRIDGE_ROOT, 0o700)
    os.chmod(NOTIFY_DIR, 0o700)
    if sock_path.exists():
        try:
            sock_path.unlink()
        except OSError:
            pass
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    s.bind(str(sock_path))
    os.chmod(sock_path, 0o600)
    s.setblocking(False)
    return s


def cmd_send(args: argparse.Namespace) -> int:
    if args.msg_file:
        body = Path(args.msg_file).read_text(encoding="utf-8").strip()
    elif args.msg:
        body = args.msg.strip()
    else:
        body = sys.stdin.read().strip()

    if not body:
        print("Error: empty message.", file=sys.stderr)
        return 1

    sess = discover_session(args.target)
    pane = parse_pane_ui(tmux_capture(args.target, lines=35, ansi=True))
    tr = inspect_transcript_state(sess.transcript_path)

    if pane["needs_input_pattern"] and not args.force:
        print(json.dumps({
            "error": "needs_input",
            "detail": f"Claude pane appears blocked on interactive prompt ({pane['needs_input_pattern']}).",
            "tail": pane["tail_lines"],
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 4

    if (tr["turn_in_progress"] or pane["spinner_active"]) and not args.force:
        print(json.dumps({
            "error": "busy",
            "detail": "Claude is currently executing a turn. Wait or pass --force.",
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    if pane["draft_text"]:
        if not args.clear_draft:
            print(json.dumps({
                "error": "has_draft",
                "draft_text": pane["draft_text"],
                "detail": "Input box has unsent draft text. Re-run with --clear-draft to discard it.",
            }, ensure_ascii=False, indent=2), file=sys.stderr)
            return 3
        tmux_clear_draft(args.target)
        pane_after = parse_pane_ui(tmux_capture(args.target, lines=20, ansi=True))
        if pane_after["draft_text"]:
            print(json.dumps({
                "error": "clear_draft_failed",
                "draft_text": pane_after["draft_text"],
            }, ensure_ascii=False, indent=2), file=sys.stderr)
            return 3

    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    tag = f"agy-{ts_slug}-{uuid.uuid4().hex[:4]}"

    msg_dir = Path(args.bridge_dir)
    msg_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(msg_dir, 0o700)

    msg_file_path = msg_dir / f"{tag}.md"
    msg_file_path.write_text(body + "\n", encoding="utf-8")
    os.chmod(msg_file_path, 0o600)

    use_pointer = args.pointer or (len(body) > 20000)
    if use_pointer:
        wire_text = f"[{tag}] 请阅读 {msg_file_path} 并按其中的要求执行和回复。"
    elif "\n" in body:
        wire_text = f"[{tag}]\n{body}"
    else:
        wire_text = f"[{tag}] {body}"

    tr_start_offset = sess.transcript_path.stat().st_size
    ev_start_offset = sess.event_log_path.stat().st_size if sess.event_log_path.exists() else 0

    notify_sock: socket.socket | None = None
    if args.wait:
        notify_sock = bind_notify_socket(sess.notify_sock_path)

    try:
        tmux_paste_and_submit(args.target, wire_text)
        if not args.wait:
            print(json.dumps({
                "status": "sent",
                "tag": tag,
                "msg_file": str(msg_file_path) if msg_file_path else None,
                "transcript_offset": tr_start_offset,
                "event_offset": ev_start_offset,
                "transcript_path": str(sess.transcript_path),
                "event_log_path": str(sess.event_log_path),
            }, ensure_ascii=False, indent=2))
            return 0

        assert notify_sock is not None
        return wait_for_reply(
            target=args.target,
            sess=sess,
            notify_sock=notify_sock,
            tr_start_offset=tr_start_offset,
            ev_start_offset=ev_start_offset,
            tag=tag,
            msg_file=str(msg_file_path) if msg_file_path else None,
            timeout=args.timeout,
            raw_json=args.raw_json,
            full_reply=args.full,
        )
    finally:
        if notify_sock is not None:
            notify_sock.close()
            try:
                sess.notify_sock_path.unlink()
            except OSError:
                pass


def wait_for_reply(
    *,
    target: str,
    sess: ClaudeSession,
    notify_sock: socket.socket,
    tr_start_offset: int,
    ev_start_offset: int,
    tag: str,
    msg_file: str | None,
    timeout: int,
    raw_json: bool,
    full_reply: bool = False,
) -> int:
    t0 = time.monotonic()
    acked = False
    ack_via: str | None = None
    retried_enter = False

    ev_offset = ev_start_offset
    ev_partial = ""

    tr_offset = tr_start_offset
    tr_partial = ""
    tr_texts: list[str] = []
    tr_tools: list[str] = []

    last_fallback_check = 0.0
    last_ui_check = 0.0

    while True:
        elapsed = time.monotonic() - t0
        if elapsed > timeout:
            result = {
                "status": "timeout",
                "tag": tag,
                "acked": acked,
                "ack_via": ack_via,
                "elapsed_sec": round(elapsed, 1),
                "tools_called": tr_tools,
                "partial_reply": "\n\n".join(tr_texts).strip(),
            }
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 124

        # Wait up to 1.0s before ACK (fast retry), 2.0s after ACK (zero busy polling)
        select_timeout = min(1.0 if not acked else 2.0, max(0.05, timeout - elapsed))
        readable, _, _ = select.select([notify_sock], [], [], select_timeout)
        if readable:
            while True:
                try:
                    notify_sock.recv(1024)
                except BlockingIOError:
                    break
                except OSError:
                    break

        # 1. Primary path: process any new hook events
        ev_objs, ev_offset, ev_partial = read_incremental_jsonl(sess.event_log_path, ev_offset, ev_partial)
        for rec in ev_objs:
            ev_name = rec.get("event")
            payload = rec.get("payload") or {}
            if ev_name == "UserPromptSubmit":
                prompt_text = str(payload.get("prompt") or "")
                if f"[{tag}]" in prompt_text:
                    acked = True
                    ack_via = "hook"
            elif ev_name == "PermissionRequest" and acked:
                result = {
                    "status": "needs_input",
                    "via": "hook",
                    "event": "PermissionRequest",
                    "tag": tag,
                    "tool_name": payload.get("tool_name"),
                    "tool_input": payload.get("tool_input"),
                    "elapsed_sec": round(time.monotonic() - t0, 1),
                }
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 4
            elif ev_name == "Notification" and acked:
                ntype = str(payload.get("notification_type") or "")
                if ntype in ("permission_prompt", "elicitation_dialog"):
                    result = {
                        "status": "needs_input",
                        "via": "hook",
                        "event": "Notification",
                        "notification_type": ntype,
                        "tag": tag,
                        "title": payload.get("title"),
                        "message": payload.get("message"),
                        "elapsed_sec": round(time.monotonic() - t0, 1),
                    }
                    print(json.dumps(result, ensure_ascii=False, indent=2))
                    return 4
            elif ev_name == "Stop":
                # Give transcript a brief moment (<=100ms) to flush if needed, then enrich
                time.sleep(0.08)
                summary = collect_transcript_turn_summary(sess.transcript_path, tr_start_offset, tag)
                if not acked and not summary["seen_tag"]:
                    # Stale Stop from a previous unrelated turn; ignore
                    continue
                if not acked:
                    acked = True
                    ack_via = "transcript"
                hook_reply = str(payload.get("last_assistant_message") or "").strip()
                tr_reply = "\n\n".join(summary["texts"]).strip()
                archive_path = write_turn_archive(
                    tag,
                    transcript_path=sess.transcript_path,
                    start_offset=tr_start_offset,
                    end_offset=summary["end_offset"],
                    texts=summary["texts"] or ([hook_reply] if hook_reply else []),
                    tool_events=summary["tool_events"],
                    subagent_notes=summary["subagent_notes"],
                    duration_ms=summary["duration_ms"],
                )
                reply_text = (
                    (tr_reply if len(tr_reply) >= len(hook_reply) else hook_reply)
                    if full_reply
                    else pick_compact_reply(summary["texts"], hook_reply)
                )
                result = {
                    "status": "done",
                    "via": "hook",
                    "ack_via": ack_via,
                    "tag": tag,
                    "msg_file": msg_file,
                    "archive_path": archive_path,
                    "duration_ms": summary["duration_ms"],
                    "elapsed_sec": round(time.monotonic() - t0, 1),
                    "tools_called": summary["tools"],
                    "tool_events": summary["tool_events"],
                    "subagent_notes": summary["subagent_notes"],
                    "last_assistant_message": hook_reply,
                    "reply": reply_text,
                }
                format_and_print_reply(result, raw_json)
                return 0

        # 2. Fallback path: transcript JSONL (handles live sessions that haven't reloaded hooks yet)
        now = time.monotonic()
        if (now - last_fallback_check) >= (0.8 if not acked else 2.0):
            last_fallback_check = now
            tr_objs, tr_offset, tr_partial = read_incremental_jsonl(sess.transcript_path, tr_offset, tr_partial)
            for d in tr_objs:
                if d.get("isSidechain"):
                    continue
                if not acked:
                    if is_real_user_prompt(d) and f"[{tag}]" in extract_text_from_message(d.get("message")):
                        acked = True
                        ack_via = "transcript_fallback"
                    continue
                t = d.get("type")
                if t == "assistant":
                    msg = d.get("message") or {}
                    txt = extract_text_from_message(msg)
                    if txt:
                        tr_texts.append(txt)
                    content = msg.get("content")
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict) and c.get("type") == "tool_use":
                                tr_tools.append(summarize_tool_use(c))
                elif t == "system" and d.get("subtype") == "turn_duration":
                    summary = collect_transcript_turn_summary(sess.transcript_path, tr_start_offset, tag)
                    archive_path = write_turn_archive(
                        tag,
                        transcript_path=sess.transcript_path,
                        start_offset=tr_start_offset,
                        end_offset=summary["end_offset"],
                        texts=summary["texts"] or tr_texts,
                        tool_events=summary["tool_events"],
                        subagent_notes=summary["subagent_notes"],
                        duration_ms=d.get("durationMs"),
                    )
                    texts_src = summary["texts"] or tr_texts
                    reply_text = "\n\n".join(texts_src).strip() if full_reply else pick_compact_reply(texts_src, "")
                    result = {
                        "status": "done",
                        "via": "transcript_fallback",
                        "ack_via": ack_via,
                        "tag": tag,
                        "msg_file": msg_file,
                        "archive_path": archive_path,
                        "duration_ms": d.get("durationMs"),
                        "elapsed_sec": round(time.monotonic() - t0, 1),
                        "tools_called": summary["tools"] or tr_tools,
                        "tool_events": summary["tool_events"],
                        "subagent_notes": summary["subagent_notes"],
                        "reply": reply_text,
                    }
                    format_and_print_reply(result, raw_json)
                    return 0

        # 3. Retry Enter once if paste landed in input box without submitting
        elapsed = time.monotonic() - t0
        if not acked and elapsed > 3.0 and not retried_enter:
            pane = parse_pane_ui(tmux_capture(target, lines=20, ansi=True))
            draft = pane["draft_text"]
            if draft and (tag in draft or "Pasted text" in draft or len(draft) > 0):
                run_cmd(["tmux", "send-keys", "-t", target, "Enter"])
                retried_enter = True
        elif not acked and elapsed > 18.0:
            pane = parse_pane_ui(tmux_capture(target, lines=20, ansi=True))
            print(json.dumps({
                "status": "ack_timeout",
                "tag": tag,
                "detail": "Sent message never appeared in hook events or transcript JSONL.",
                "pane_tail": pane["tail_lines"],
            }, ensure_ascii=False, indent=2), file=sys.stderr)
            return 5

        # 4. Fallback UI prompt check (only needed if hooks aren't active)
        if acked and ack_via != "hook" and (now - last_ui_check) > 6.0:
            last_ui_check = now
            pane = parse_pane_ui(tmux_capture(target, lines=25, ansi=True))
            if pane["needs_input_pattern"]:
                result = {
                    "status": "needs_input",
                    "via": "pane_fallback",
                    "tag": tag,
                    "pattern": pane["needs_input_pattern"],
                    "elapsed_sec": round(time.monotonic() - t0, 1),
                    "tools_called": tr_tools,
                    "partial_reply": "\n\n".join(tr_texts).strip(),
                    "pane_tail": pane["tail_lines"],
                }
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 4


def cmd_wait(args: argparse.Namespace) -> int:
    """Wait passively for the next Stop (or needs_input) event without sending a prompt."""
    sess = discover_session(args.target)
    ev_start_offset = sess.event_log_path.stat().st_size if sess.event_log_path.exists() else 0
    tr_start_offset = sess.transcript_path.stat().st_size
    notify_sock = bind_notify_socket(sess.notify_sock_path)
    t0 = time.monotonic()
    ev_offset = ev_start_offset
    ev_partial = ""
    tr_offset = tr_start_offset
    tr_partial = ""
    tr_texts: list[str] = []
    tr_tools: list[str] = []
    last_fallback_check = 0.0

    try:
        while True:
            elapsed = time.monotonic() - t0
            if elapsed > args.timeout:
                print(json.dumps({
                    "status": "timeout",
                    "elapsed_sec": round(elapsed, 1),
                    "tools_called": tr_tools,
                    "partial_reply": "\n\n".join(tr_texts).strip(),
                }, ensure_ascii=False, indent=2))
                return 124

            select_timeout = min(2.0, max(0.05, args.timeout - elapsed))
            readable, _, _ = select.select([notify_sock], [], [], select_timeout)
            if readable:
                while True:
                    try:
                        notify_sock.recv(1024)
                    except OSError:
                        break

            ev_objs, ev_offset, ev_partial = read_incremental_jsonl(sess.event_log_path, ev_offset, ev_partial)
            for rec in ev_objs:
                ev_name = rec.get("event")
                payload = rec.get("payload") or {}
                if ev_name == "PermissionRequest":
                    print(json.dumps({
                        "status": "needs_input",
                        "via": "hook",
                        "event": "PermissionRequest",
                        "tool_name": payload.get("tool_name"),
                        "tool_input": payload.get("tool_input"),
                        "elapsed_sec": round(time.monotonic() - t0, 1),
                    }, ensure_ascii=False, indent=2))
                    return 4
                elif ev_name == "Notification":
                    ntype = str(payload.get("notification_type") or "")
                    if ntype in ("permission_prompt", "elicitation_dialog"):
                        print(json.dumps({
                            "status": "needs_input",
                            "via": "hook",
                            "event": "Notification",
                            "notification_type": ntype,
                            "title": payload.get("title"),
                            "message": payload.get("message"),
                            "elapsed_sec": round(time.monotonic() - t0, 1),
                        }, ensure_ascii=False, indent=2))
                        return 4
                elif ev_name == "Stop":
                    time.sleep(0.08)
                    summary = collect_transcript_turn_summary(sess.transcript_path, tr_start_offset, None)
                    hook_reply = str(payload.get("last_assistant_message") or "").strip()
                    wait_tag = f"wait-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
                    archive_path = write_turn_archive(
                        wait_tag,
                        transcript_path=sess.transcript_path,
                        start_offset=tr_start_offset,
                        end_offset=summary["end_offset"],
                        texts=summary["texts"] or ([hook_reply] if hook_reply else []),
                        tool_events=summary["tool_events"],
                        subagent_notes=summary["subagent_notes"],
                        duration_ms=summary["duration_ms"],
                    )
                    tr_reply = "\n\n".join(summary["texts"]).strip()
                    reply_text = (
                        (tr_reply if len(tr_reply) >= len(hook_reply) else hook_reply)
                        if args.full
                        else pick_compact_reply(summary["texts"], hook_reply)
                    )
                    result = {
                        "status": "done",
                        "via": "hook",
                        "ack_via": "wait",
                        "tag": wait_tag,
                        "archive_path": archive_path,
                        "duration_ms": summary["duration_ms"],
                        "elapsed_sec": round(time.monotonic() - t0, 1),
                        "tools_called": summary["tools"],
                        "tool_events": summary["tool_events"],
                        "subagent_notes": summary["subagent_notes"],
                        "last_assistant_message": hook_reply,
                        "reply": reply_text,
                    }
                    format_and_print_reply(result, args.raw_json)
                    return 0

            now = time.monotonic()
            if (now - last_fallback_check) >= 2.0:
                last_fallback_check = now
                tr_objs, tr_offset, tr_partial = read_incremental_jsonl(sess.transcript_path, tr_offset, tr_partial)
                for d in tr_objs:
                    if d.get("isSidechain"):
                        continue
                    if d.get("type") == "assistant":
                        msg = d.get("message") or {}
                        txt = extract_text_from_message(msg)
                        if txt:
                            tr_texts.append(txt)
                        for c in (msg.get("content") or []) if isinstance(msg.get("content"), list) else []:
                            if isinstance(c, dict) and c.get("type") == "tool_use":
                                tr_tools.append(summarize_tool_use(c))
                    elif d.get("type") == "system" and d.get("subtype") == "turn_duration":
                        summary = collect_transcript_turn_summary(sess.transcript_path, tr_start_offset, None)
                        wait_tag = f"wait-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
                        archive_path = write_turn_archive(
                            wait_tag,
                            transcript_path=sess.transcript_path,
                            start_offset=tr_start_offset,
                            end_offset=summary["end_offset"],
                            texts=summary["texts"] or tr_texts,
                            tool_events=summary["tool_events"],
                            subagent_notes=summary["subagent_notes"],
                            duration_ms=d.get("durationMs"),
                        )
                        texts_src = summary["texts"] or tr_texts
                        reply_text = "\n\n".join(texts_src).strip() if args.full else pick_compact_reply(texts_src, "")
                        result = {
                            "status": "done",
                            "via": "transcript_fallback",
                            "ack_via": "wait",
                            "tag": wait_tag,
                            "archive_path": archive_path,
                            "duration_ms": d.get("durationMs"),
                            "elapsed_sec": round(time.monotonic() - t0, 1),
                            "tools_called": summary["tools"] or tr_tools,
                            "tool_events": summary["tool_events"],
                            "subagent_notes": summary["subagent_notes"],
                            "reply": reply_text,
                        }
                        format_and_print_reply(result, args.raw_json)
                        return 0
    finally:
        notify_sock.close()
        try:
            sess.notify_sock_path.unlink()
        except OSError:
            pass


def cmd_inspect(args: argparse.Namespace) -> int:
    """Inspect a specific tool step (input + full output) or the TOC from a saved turn archive."""
    safe_tag = safe_session_id(args.tag)
    idx_path = TURNS_DIR / f"{safe_tag}.json"
    if not idx_path.exists():
        print(f"Error: turn index not found: {idx_path}", file=sys.stderr)
        return 1
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    steps = idx.get("steps") or []
    if args.step is None:
        md_path = TURNS_DIR / f"{safe_tag}.md"
        if md_path.exists():
            print(md_path.read_text(encoding="utf-8", errors="replace"))
        else:
            print(json.dumps(idx, ensure_ascii=False, indent=2))
        return 0

    target_step = next((s for s in steps if s.get("step") == args.step), None)
    if not target_step:
        print(f"Error: step #{args.step} not found (available: 1..{len(steps)}).", file=sys.stderr)
        return 1
    tid = target_step.get("tool_use_id")
    tr_path = Path(idx["transcript_path"])
    start_off = int(idx.get("start_offset") or 0)
    end_off = int(idx.get("end_offset") or tr_path.stat().st_size)
    with open(tr_path, "rb") as f:
        f.seek(start_off)
        raw = f.read(max(0, end_off - start_off)).decode("utf-8", errors="replace")

    tool_in = None
    tool_out = None
    for ln in raw.splitlines():
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
        except json.JSONDecodeError:
            continue
        content = (d.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for c in content:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and c.get("id") == tid:
                tool_in = c
            elif c.get("type") == "tool_result" and c.get("tool_use_id") == tid:
                tool_out = c

    print(f"=== Step #{args.step}: {target_step.get('summary')} ===")
    if tool_in:
        print("--- INPUT ---")
        print(json.dumps(tool_in.get("input"), ensure_ascii=False, indent=2))
    if tool_out:
        print("--- OUTPUT ---")
        out_c = tool_out.get("content")
        if isinstance(out_c, str):
            out_txt = out_c
        elif isinstance(out_c, list):
            out_txt = "\n".join(str(x.get("text") or "") for x in out_c if isinstance(x, dict))
        else:
            out_txt = json.dumps(out_c, ensure_ascii=False, indent=2)
        if args.max_chars and len(out_txt) > args.max_chars:
            out_txt = out_txt[: args.max_chars] + f"\n... [truncated {len(out_txt) - args.max_chars} chars]"
        print(out_txt)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Event-driven bridge to Claude Code in tmux.")
    parser.add_argument("--target", default="main:0.0", help="tmux target pane (default: main:0.0)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="Inspect Claude session, hooks & tmux pane state")
    p_status.set_defaults(func=cmd_status)

    p_events = sub.add_parser("events", help="Print recent hook events recorded for this session")
    p_events.add_argument("-n", "--num", type=int, default=10)
    p_events.set_defaults(func=cmd_events)

    p_tail = sub.add_parser("tail", help="Read recent conversation turns from transcript JSONL")
    p_tail.add_argument("-n", "--num", type=int, default=6)
    p_tail.add_argument("--max-chars", type=int, default=0)
    p_tail.add_argument("--json", action="store_true")
    p_tail.set_defaults(func=cmd_tail)

    p_send = sub.add_parser("send", help="Send a message to Claude Code and optionally wait for reply")
    p_send.add_argument("--msg", help="Message text (otherwise --msg-file or stdin)")
    p_send.add_argument("--msg-file", help="Path to markdown/text file containing the message")
    p_send.add_argument("--direct", action="store_true", help="(Default) Paste full message body directly into tmux via bracketed paste")
    p_send.add_argument("--pointer", action="store_true", help="Send a 1-line file pointer instead of pasting full body (auto-used above 20k chars)")
    p_send.add_argument("--clear-draft", action="store_true", help="Clear existing unsent draft in Claude's input box")
    p_send.add_argument("--force", action="store_true", help="Send even if pre-flight flags busy/needs_input")
    p_send.add_argument("--wait", action="store_true", help="Block until Claude finishes the turn and print reply")
    p_send.add_argument("--timeout", type=int, default=1800, help="Max wait seconds (default: 1800)")
    p_send.add_argument("--raw-json", action="store_true", help="Emit JSON output when --wait completes")
    p_send.add_argument("--full", action="store_true", help="Print all intermediate assistant blocks instead of final reply only")
    p_send.add_argument("--bridge-dir", default=str(MSGS_DIR), help="Directory for pointer message files")
    p_send.set_defaults(func=cmd_send)

    p_wait = sub.add_parser("wait", help="Wait passively for the next Stop/needs_input event (e.g. after async subagent)")
    p_wait.add_argument("--timeout", type=int, default=1800, help="Max wait seconds (default: 1800)")
    p_wait.add_argument("--raw-json", action="store_true", help="Emit JSON output")
    p_wait.add_argument("--full", action="store_true", help="Print all intermediate assistant blocks instead of final reply only")
    p_wait.set_defaults(func=cmd_wait)

    p_inspect = sub.add_parser("inspect", help="Inspect a saved turn archive or drill into a specific tool step")
    p_inspect.add_argument("tag", help="Turn tag printed in cc_talk header")
    p_inspect.add_argument("step", type=int, nargs="?", help="Optional 1-based step number from TOC to print full tool input/output")
    p_inspect.add_argument("--max-chars", type=int, default=8000, help="Truncate step output after N chars (0 = unlimited)")
    p_inspect.set_defaults(func=cmd_inspect)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
