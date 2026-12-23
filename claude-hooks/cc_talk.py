#!/usr/bin/env python3
"""
cc_talk.py — Event-driven bridge to converse with an interactive Claude Code
session running inside tmux, OR a Claude Code background session (`claude --bg`)
directly without tmux (macOS & Linux compatible).

Architecture (Control/Data plane split + Hook-driven wakeup):
- Target modes:
  * `--name <name|id>`: Claude Code native background session (`claude agents --json`
    + `claude logs` + PTY-wrapped `claude attach` for delivery, no tmux needed).
  * `--target <session:win.pane>`: tmux pane (`tmux capture-pane` / `paste-buffer`).
- Send: Pre-flight safety checks (busy / unsent draft / modal dialog), writes
  rich prompts to /tmp/cc-bridge/msgs/<tag>.md and delivers via bracketed paste.
- Receive (Primary — Hooks): Listens on per-PID Unix datagram socket
  /tmp/cc-bridge/notify/<session_id>.<pid>.sock + reads durable event log
  /tmp/cc-bridge/events/<session_id>.jsonl written by cc_bridge_hook.py, with
  atomic per-session cursors (/tmp/cc-bridge/wait_cursors.json) supporting
  multi-session `cc-talk wait` queuing (`--target a,b` or `--name a,b`):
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
import fcntl
import glob
import json
import os
import pty
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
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
CURSORS_FILE = BRIDGE_ROOT / "wait_cursors.json"
CURSORS_LOCK = BRIDGE_ROOT / ".wait_cursors.lock"


def _load_wait_cursors() -> dict[str, dict[str, Any]]:
    if not CURSORS_FILE.exists():
        return {}
    try:
        data = json.loads(CURSORS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def update_wait_cursors(updates: dict[str, dict[str, Any]], *, only_if_missing: bool = False) -> None:
    """Atomically update per-session wait cursors under flock so concurrent waiters never drop events."""
    if not updates:
        return
    BRIDGE_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(BRIDGE_ROOT, 0o700)
    with open(CURSORS_LOCK, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            cur = _load_wait_cursors()
            now = time.time()
            # Prune entries older than 6 hours
            cur = {
                k: v for k, v in cur.items()
                if isinstance(v, dict) and (now - float(v.get("updated_at") or 0)) < 21600
            }
            for sid, info in updates.items():
                if only_if_missing and sid in cur:
                    continue
                cur[sid] = {
                    "ev_offset": int(info["ev_offset"]),
                    "tr_offset": int(info["tr_offset"]),
                    "updated_at": now,
                }
            tmp = CURSORS_FILE.with_suffix(f".json.tmp.{os.getpid()}")
            tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, CURSORS_FILE)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def get_saved_cursor(session_id: str, cur_ev_size: int, cur_tr_size: int, max_age_sec: float = 3600.0) -> tuple[int, int] | None:
    cur = _load_wait_cursors()
    rec = cur.get(session_id)
    if not isinstance(rec, dict):
        return None
    if (time.time() - float(rec.get("updated_at") or 0)) > max_age_sec:
        return None
    ev_off = int(rec.get("ev_offset") or 0)
    tr_off = int(rec.get("tr_offset") or 0)
    # Guard against file truncation/rotation
    if ev_off > cur_ev_size or tr_off > cur_tr_size:
        return None
    return ev_off, tr_off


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


def pid_is_alive(pid: int) -> bool:
    if pid <= 0:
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


def pid_descendants(root_pid: int) -> set[int]:
    children: dict[int, list[int]] = {}
    if Path("/proc").is_dir():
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
    else:
        res = run_cmd(["ps", "-eo", "pid=,ppid="], check=False)
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                children.setdefault(int(parts[1]), []).append(int(parts[0]))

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


def _find_transcript_path(cwd: str, session_id: str) -> Path:
    proj_dir = CLAUDE_HOME / "projects" / encode_project_dir(cwd)
    transcript = proj_dir / f"{session_id}.jsonl"
    if transcript.exists():
        return transcript
    matches = list((CLAUDE_HOME / "projects").glob(f"*/{session_id}.jsonl"))
    if matches:
        return matches[0]
    return transcript


def _load_session_meta_by_pid(pid: int) -> tuple[dict[str, Any], Path | None]:
    p = CLAUDE_HOME / "sessions" / f"{pid}.json"
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data, p
        except Exception:
            pass
    return {}, None


def list_claude_agents() -> list[dict[str, Any]]:
    claude_bin = shutil.which("claude")
    if not claude_bin:
        raise RuntimeError("`claude` CLI not found in PATH.")
    res = run_cmd([claude_bin, "agents", "--json"], check=False)
    if res.returncode != 0:
        raise RuntimeError(f"`claude agents --json` failed (rc={res.returncode}): {res.stderr.strip()}")
    try:
        items = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Failed to parse `claude agents --json` output: {exc}") from exc
    return [it for it in items if isinstance(it, dict) and pid_is_alive(int(it.get("pid") or 0))]


def bg_logs_capture(job_id_or_name: str, lines: int = 40) -> str:
    claude_bin = shutil.which("claude")
    if not claude_bin:
        return ""
    res = run_cmd([claude_bin, "logs", job_id_or_name], check=False)
    if res.returncode != 0:
        return ""
    out_lines = res.stdout.splitlines()
    return "\n".join(out_lines[-lines:])


@dataclass
class ClaudeSession:
    pid: int
    session_id: str
    cwd: str
    name: str
    bg_status: str
    tmux_ref: str
    transcript_path: Path
    meta_path: Path | None
    backend: str = "tmux"  # "tmux" or "bg"
    kind: str = "interactive"  # "background" or "interactive"
    job_id: str = ""
    agent_state: str = ""

    @property
    def event_log_path(self) -> Path:
        return EVENTS_DIR / f"{safe_session_id(self.session_id)}.jsonl"

    @property
    def notify_sock_path(self) -> Path:
        return NOTIFY_DIR / f"{safe_session_id(self.session_id)}.{os.getpid()}.sock"

    @property
    def bg_ref(self) -> str:
        return self.job_id or self.name

    @property
    def display_target(self) -> str:
        return self.tmux_ref if self.backend == "tmux" else (self.name or self.bg_ref)


def discover_bg_session(name_or_id: str | None) -> ClaudeSession:
    agents = list_claude_agents()
    if not agents:
        raise RuntimeError("No active Claude Code sessions found via `claude agents --json`.")

    matched: list[tuple[int, dict[str, Any]]] = []
    cwd_now = os.getcwd()

    if name_or_id:
        needle = name_or_id.strip()
        needle_l = needle.lower()
        for a in agents:
            name = str(a.get("name") or "")
            jid = str(a.get("id") or "")
            sid = str(a.get("sessionId") or "")
            is_bg = a.get("kind") == "background"
            score = 0
            if name == needle or jid == needle or sid == needle:
                score = 100
            elif name.lower() == needle_l or jid.lower() == needle_l:
                score = 90
            elif needle_l and (needle_l in name.lower() or jid.lower().startswith(needle_l) or sid.lower().startswith(needle_l)):
                score = 50
            if score > 0:
                matched.append((score + (10 if is_bg else 0), a))
        if not matched:
            avail = ", ".join(
                f"{a.get('name') or a.get('id')} ({a.get('kind')}, id={a.get('id') or '-'})"
                for a in agents
            )
            raise RuntimeError(f"No live Claude session matching {name_or_id!r}. Available: {avail}")
    else:
        bg_agents = [a for a in agents if a.get("kind") == "background"]
        cwd_bg = [a for a in bg_agents if a.get("cwd") == cwd_now]
        if len(cwd_bg) == 1:
            matched.append((100, cwd_bg[0]))
        elif len(bg_agents) == 1:
            matched.append((80, bg_agents[0]))
        else:
            avail = ", ".join(
                f"{a.get('name') or a.get('id')} ({a.get('kind')}, cwd={a.get('cwd')})"
                for a in agents
            )
            raise RuntimeError(
                f"Ambiguous or missing background session (pass `--name <name>`). Available: {avail}"
            )

    matched.sort(key=lambda x: (x[0], x[1].get("startedAt", 0)), reverse=True)
    agent = matched[0][1]
    pid = int(agent["pid"])
    meta, meta_path = _load_session_meta_by_pid(pid)
    session_id = str(agent.get("sessionId") or meta.get("sessionId") or "")
    cwd = str(agent.get("cwd") or meta.get("cwd") or cwd_now)
    transcript = _find_transcript_path(cwd, session_id)
    if not transcript.exists():
        raise RuntimeError(f"Transcript JSONL not found for session {session_id} (expected {transcript})")

    return ClaudeSession(
        pid=pid,
        session_id=session_id,
        cwd=cwd,
        name=str(agent.get("name") or meta.get("name") or ""),
        bg_status=str(agent.get("status") or meta.get("status") or "unknown"),
        tmux_ref="",
        transcript_path=transcript,
        meta_path=meta_path,
        backend="bg",
        kind=str(agent.get("kind") or meta.get("kind") or "unknown"),
        job_id=str(agent.get("id") or meta.get("jobId") or ""),
        agent_state=str(agent.get("state") or ""),
    )


def discover_tmux_session(target: str) -> ClaudeSession:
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
        if not isinstance(pid, int) or not pid_is_alive(pid):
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
    transcript = _find_transcript_path(cwd, session_id)
    if not transcript.exists():
        raise RuntimeError(f"Transcript JSONL not found for session {session_id}")

    return ClaudeSession(
        pid=meta["pid"],
        session_id=session_id,
        cwd=cwd,
        name=meta.get("name", ""),
        bg_status=meta.get("status", "unknown"),
        tmux_ref=meta.get("tmux", expected_tmux),
        transcript_path=transcript,
        meta_path=meta_path,
        backend="tmux",
        kind=str(meta.get("kind") or "interactive"),
    )


def _split_csv_arg(raw: str | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for part in raw.split(","):
        item = part.strip()
        if item and item not in out:
            out.append(item)
    return out


def discover_wait_sessions(args: argparse.Namespace) -> list[tuple[str, ClaudeSession]]:
    """Resolve 1 or more comma-separated `--name` or `--target` sessions, deduplicated by session_id."""
    cli_name = getattr(args, "name", None)
    cli_target = getattr(args, "target", None)
    env_name = os.environ.get("CC_TALK_NAME")
    env_target = os.environ.get("CC_TALK_TARGET")

    raw_pairs: list[tuple[str, ClaudeSession]] = []
    if cli_name:
        items = _split_csv_arg(cli_name)
        if not items:
            raise RuntimeError("No valid session names specified.")
        for item in items:
            sess = discover_bg_session(item)
            raw_pairs.append((item, sess))
    elif cli_target:
        items = _split_csv_arg(cli_target)
        if not items:
            raise RuntimeError("No valid tmux targets specified.")
        for item in items:
            sess = discover_tmux_session(item)
            raw_pairs.append((item, sess))
    elif env_name:
        for item in _split_csv_arg(env_name):
            sess = discover_bg_session(item)
            raw_pairs.append((item, sess))
    elif env_target:
        for item in _split_csv_arg(env_target):
            sess = discover_tmux_session(item)
            raw_pairs.append((item, sess))
    else:
        sess = discover_session(args)
        raw_pairs.append((sess.display_target, sess))

    deduped: list[tuple[str, ClaudeSession]] = []
    seen_sids: set[str] = set()
    for label, sess in raw_pairs:
        if sess.session_id in seen_sids:
            continue
        seen_sids.add(sess.session_id)
        deduped.append((label, sess))
    if not deduped:
        raise RuntimeError("No live Claude Code sessions resolved for wait.")
    return deduped


def discover_session(args: argparse.Namespace) -> ClaudeSession:
    cli_name = getattr(args, "name", None)
    cli_target = getattr(args, "target", None)
    if cli_name:
        return discover_bg_session(cli_name)
    if cli_target:
        return discover_tmux_session(cli_target)
    env_name = os.environ.get("CC_TALK_NAME")
    env_target = os.environ.get("CC_TALK_TARGET")
    if env_name:
        return discover_bg_session(env_name)
    if env_target:
        return discover_tmux_session(env_target)
    # Auto-detect: prefer background session when tmux is unavailable
    if not shutil.which("tmux"):
        return discover_bg_session(None)
    try:
        return discover_tmux_session("main:0.0")
    except Exception:
        return discover_bg_session(None)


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

    spinner_active = bool(re.search(r"^[✢✳✶✻✽·*⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏].*(…|\.\.\.|esc to interrupt)", tail_window, re.MULTILINE))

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
    if (
        event.get("type") != "user"
        or event.get("isSidechain")
        or event.get("isMeta")
        or event.get("isCompactSummary")
        or event.get("isVisibleInTranscriptOnly")
    ):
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


def inspect_ui_state(sess: ClaudeSession) -> dict[str, Any]:
    if sess.backend == "tmux":
        return parse_pane_ui(tmux_capture(sess.tmux_ref, lines=35, ansi=True))

    # Background / non-tmux mode: inspect `claude agents --json` + recent `claude logs` tail
    tail_lines: list[str] = []
    needs_input_hit: str | None = None
    spinner_active = sess.bg_status == "busy" or sess.agent_state == "working"
    if sess.kind == "background" and sess.bg_ref:
        raw_logs = bg_logs_capture(sess.bg_ref, lines=25)
        if raw_logs:
            cleaned = [strip_ansi(ln).rstrip() for ln in raw_logs.splitlines() if strip_ansi(ln).strip()]
            tail_lines = cleaned[-12:]
            # Check only very recent non-empty lines when not idle/done to avoid matching old answered prompts
            if sess.bg_status != "idle" or sess.agent_state not in ("", "idle", "done", "completed"):
                tail_window = "\n".join(tail_lines[-8:])
                for pat in (
                    r"Do you want to proceed\?",
                    r"Allow once",
                    r"Yes, allow",
                    r"Enter to select",
                    r"Waiting for.*approval",
                ):
                    if re.search(pat, tail_window, re.IGNORECASE):
                        needs_input_hit = pat
                        break
    return {
        "prompt_found": True,
        "draft_text": "",
        "ghost_suggestion": "",
        "needs_input_pattern": needs_input_hit,
        "spinner_active": spinner_active,
        "tail_lines": tail_lines,
    }


def cmd_list(args: argparse.Namespace) -> int:
    agents = list_claude_agents()
    if getattr(args, "json", False):
        print(json.dumps(agents, ensure_ascii=False, indent=2))
        return 0
    if not agents:
        print("No active Claude Code sessions found.")
        return 0
    for a in agents:
        kind = a.get("kind", "?")
        connectable = "yes (--name)" if kind == "background" else "read-only (interactive; use `claude --bg --resume` to send)"
        jid = a.get("id") or "-"
        name = a.get("name") or jid
        status = a.get("state") or a.get("status") or "?"
        print(f"- {name}  [kind={kind} | id={jid} | pid={a.get('pid')} | status={status} | send={connectable}]")
        print(f"    cwd={a.get('cwd')}  sessionId={a.get('sessionId')}")
    return 0


def compute_session_busy(sess: ClaudeSession, pane: dict[str, Any], tr: dict[str, Any]) -> bool:
    """Determine authoritative busy state using Claude's own bg_status + UI spinner + transcript."""
    if pane["spinner_active"]:
        return True
    if sess.bg_status == "busy" or sess.agent_state == "working":
        return True
    if sess.bg_status == "idle" and sess.agent_state in ("", "idle", "done", "completed"):
        # Claude explicitly marks status=idle once a turn finishes (even after idle auto-compact
        # where transcript has no turn_duration); trust it unless spinner is visibly active.
        return False
    return bool(tr["turn_in_progress"])


def cmd_status(args: argparse.Namespace) -> int:
    sess = discover_session(args)
    pane = inspect_ui_state(sess)
    tr = inspect_transcript_state(sess.transcript_path)
    is_busy = compute_session_busy(sess, pane, tr)

    if pane["needs_input_pattern"]:
        state = "needs_input"
    elif is_busy:
        state = "busy"
    elif pane["draft_text"]:
        state = "has_draft"
    else:
        state = "idle"

    out = {
        "backend": sess.backend,
        "kind": sess.kind,
        "target": sess.tmux_ref if sess.backend == "tmux" else sess.bg_ref,
        "job_id": sess.job_id or None,
        "state": state,
        "agent_state": sess.agent_state or None,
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
    sess = discover_session(args)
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
    sess = discover_session(args)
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


def _check_tag_acked(
    sess: ClaudeSession,
    tag: str,
    ev_offset: int,
    tr_offset: int,
) -> tuple[bool, str | None]:
    ev_objs, _, _ = read_incremental_jsonl(sess.event_log_path, ev_offset, "")
    for rec in ev_objs:
        if rec.get("event") == "UserPromptSubmit":
            prompt_text = str((rec.get("payload") or {}).get("prompt") or "")
            if f"[{tag}]" in prompt_text:
                return True, "hook"
    tr_objs, _, _ = read_incremental_jsonl(sess.transcript_path, tr_offset, "")
    for d in tr_objs:
        if d.get("isSidechain"):
            continue
        if is_real_user_prompt(d) and f"[{tag}]" in extract_text_from_message(d.get("message")):
            return True, "transcript_fallback"
    return False, None


def bg_pty_paste_and_submit(
    sess: ClaudeSession,
    text: str,
    *,
    tag: str,
    ev_start_offset: int,
    tr_start_offset: int,
    clear_draft: bool = False,
) -> tuple[bool, str | None]:
    """Attach briefly to a Claude background session via PTY, bracketed-paste text + Enter,
    verify ACK in hook/transcript, then cleanly detach with Ctrl+Z (leaving bg session running)."""
    claude_bin = shutil.which("claude")
    if not claude_bin:
        raise RuntimeError("`claude` CLI not found in PATH.")

    master_fd, slave_fd = pty.openpty()
    # Give Claude's TUI a comfortable virtual terminal size
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    env = dict(os.environ)
    env["TERM"] = "xterm-256color"

    proc = subprocess.Popen(
        [claude_bin, "attach", sess.bg_ref],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
        start_new_session=True,
        env=env,
    )
    os.close(slave_fd)
    master_closed = False

    captured = bytearray()

    def _drain(max_wait: float, quiet_gap: float | None = None) -> None:
        t_start = time.monotonic()
        last_rx = t_start
        saw_any = False
        while True:
            now = time.monotonic()
            rem = max_wait - (now - t_start)
            if rem <= 0:
                break
            if quiet_gap is not None and saw_any and (now - last_rx) >= quiet_gap:
                break
            r, _, _ = select.select([master_fd], [], [], min(0.08, rem))
            if r:
                try:
                    chunk = os.read(master_fd, 8192)
                except OSError:
                    break
                if not chunk:
                    break
                saw_any = True
                last_rx = time.monotonic()
                captured.extend(chunk)
                # Respond to terminal cursor-position probe (DSR) if TUI asks
                if b"\x1b[6n" in chunk:
                    try:
                        os.write(master_fd, b"\x1b[1;1R")
                    except OSError:
                        pass

    def _write_all(data: bytes) -> None:
        mv = memoryview(data)
        pos = 0
        while pos < len(mv):
            end = min(pos + 2048, len(mv))
            written = os.write(master_fd, mv[pos:end])
            pos += written
            _drain(0.04)

    acked = False
    ack_via: str | None = None
    try:
        # 1. Wait for `claude attach` to render the initial TUI frame
        _drain(max_wait=3.0, quiet_gap=0.45)
        if proc.poll() is not None:
            snippet = strip_ansi(captured.decode("utf-8", errors="replace")).strip()
            raise RuntimeError(
                f"`claude attach {sess.bg_ref}` exited early (rc={proc.returncode}): {snippet[:400]}"
            )

        # 2. Optionally clear any draft text in input box
        if clear_draft:
            for _ in range(2):
                _write_all(b"\x05\x15")  # Ctrl+E, Ctrl+U
                _drain(0.08)

        # 3. Bracketed paste the payload
        payload = b"\x1b[200~" + text.encode("utf-8") + b"\x1b[201~"
        _write_all(payload)
        settle = 0.65 if ("\n" in text or len(text) > 300) else 0.35
        _drain(max_wait=settle)

        # 4. Submit with Enter (CR)
        _write_all(b"\r")

        # 5. Wait briefly while attached for ACK, retrying Enter once if needed
        t_submit = time.monotonic()
        retried_enter = False
        while time.monotonic() - t_submit < 7.0:
            _drain(max_wait=0.25)
            acked, ack_via = _check_tag_acked(sess, tag, ev_start_offset, tr_start_offset)
            if acked:
                break
            if not retried_enter and (time.monotonic() - t_submit) > 2.5:
                _write_all(b"\r")
                retried_enter = True
    finally:
        # 6. Cleanly detach the attach client (Ctrl+Z drops back to shell; bg session keeps running)
        if proc.poll() is None:
            try:
                os.write(master_fd, b"\x1a")  # Ctrl+Z
            except OSError:
                pass
            t_det = time.monotonic()
            while proc.poll() is None and (time.monotonic() - t_det) < 1.5:
                _drain(max_wait=0.1)
        if not master_closed:
            try:
                os.close(master_fd)
            except OSError:
                pass
            master_closed = True
        if proc.poll() is None:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                # Only terminates the thin `claude attach` client, NOT the background Claude process
                try:
                    proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    return acked, ack_via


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


def read_incremental_jsonl_with_offsets(path: Path, offset: int) -> tuple[list[tuple[dict[str, Any], int]], int]:
    """Read complete newline-terminated JSONL records from byte `offset` with exact per-line end offsets."""
    if not path.exists():
        return [], offset
    try:
        cur_size = path.stat().st_size
    except OSError:
        return [], offset
    if cur_size <= offset:
        return [], offset
    with open(path, "rb") as f:
        f.seek(offset)
        raw = f.read(cur_size - offset)
    last_nl = raw.rfind(b"\n")
    if last_nl < 0:
        return [], offset
    complete = raw[: last_nl + 1]
    new_offset = offset + len(complete)
    out: list[tuple[dict[str, Any], int]] = []
    pos = 0
    for line_bytes in complete.splitlines(keepends=True):
        pos += len(line_bytes)
        line_end = offset + pos
        ln = line_bytes.decode("utf-8", errors="replace").strip()
        if not ln:
            continue
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append((rec, line_end))
    return out, new_offset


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
    target_part = f"target={result['target']} | " if result.get("target") else ""
    hdr = (
        f"[cc_talk done | {target_part}via={result.get('via')} | ack={result.get('ack_via')} | "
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


def _cleanup_stale_notify_sockets() -> None:
    """Opportunistically unlink `<sid>.<dead_pid>.sock` files left behind by SIGKILLed waiters."""
    if not NOTIFY_DIR.exists():
        return
    for sp in NOTIFY_DIR.glob("*.*.sock"):
        parts = sp.name.rsplit(".", 2)
        if len(parts) != 3 or not parts[1].isdigit():
            continue
        pid = int(parts[1])
        if pid == os.getpid():
            continue
        if not pid_is_alive(pid):
            try:
                sp.unlink()
            except OSError:
                pass


def bind_notify_socket(sock_path: Path) -> socket.socket:
    BRIDGE_ROOT.mkdir(parents=True, exist_ok=True)
    NOTIFY_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(BRIDGE_ROOT, 0o700)
    os.chmod(NOTIFY_DIR, 0o700)
    _cleanup_stale_notify_sockets()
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

    sess = discover_session(args)
    if sess.backend == "bg" and sess.kind != "background":
        print(json.dumps({
            "error": "not_background_session",
            "name": sess.name,
            "kind": sess.kind,
            "session_id": sess.session_id,
            "detail": (
                f"Session {sess.name!r} is an interactive (non-background) session without tmux. "
                f"Exit it and resume in background mode with: "
                f"claude --bg --resume {sess.session_id} --name {sess.name or 'session'}"
            ),
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 6

    pane = inspect_ui_state(sess)
    tr = inspect_transcript_state(sess.transcript_path)

    if pane["needs_input_pattern"] and not args.force:
        print(json.dumps({
            "error": "needs_input",
            "detail": f"Claude pane appears blocked on interactive prompt ({pane['needs_input_pattern']}).",
            "tail": pane["tail_lines"],
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 4

    if compute_session_busy(sess, pane, tr) and not args.force:
        print(json.dumps({
            "error": "busy",
            "detail": "Claude is currently executing a turn. Wait or pass --force.",
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2

    if sess.backend == "tmux" and pane["draft_text"]:
        if not args.clear_draft:
            print(json.dumps({
                "error": "has_draft",
                "draft_text": pane["draft_text"],
                "detail": "Input box has unsent draft text. Re-run with --clear-draft to discard it.",
            }, ensure_ascii=False, indent=2), file=sys.stderr)
            return 3
        tmux_clear_draft(sess.tmux_ref)
        pane_after = parse_pane_ui(tmux_capture(sess.tmux_ref, lines=20, ansi=True))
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

    target_label = (
        (getattr(args, "target", None) or sess.tmux_ref)
        if sess.backend == "tmux"
        else (sess.name or sess.bg_ref)
    )

    try:
        initial_acked = False
        initial_ack_via: str | None = None
        if sess.backend == "tmux":
            tmux_paste_and_submit(sess.tmux_ref, wire_text)
        else:
            initial_acked, initial_ack_via = bg_pty_paste_and_submit(
                sess,
                wire_text,
                tag=tag,
                ev_start_offset=ev_start_offset,
                tr_start_offset=tr_start_offset,
                clear_draft=args.clear_draft,
            )

        # Always anchor cursor at pre-send offsets so a subsequent `cc-talk wait` (after no-wait,
        # timeout, needs_input, or interruption) catches the turn even if Claude finishes in the gap.
        update_wait_cursors({sess.session_id: {"ev_offset": ev_start_offset, "tr_offset": tr_start_offset}})

        if not args.wait:
            print(json.dumps({
                "status": "sent",
                "backend": sess.backend,
                "target": target_label,
                "tag": tag,
                "acked": initial_acked if sess.backend == "bg" else None,
                "ack_via": initial_ack_via,
                "msg_file": str(msg_file_path) if msg_file_path else None,
                "transcript_offset": tr_start_offset,
                "event_offset": ev_start_offset,
                "transcript_path": str(sess.transcript_path),
                "event_log_path": str(sess.event_log_path),
            }, ensure_ascii=False, indent=2))
            return 0

        assert notify_sock is not None
        return wait_for_reply(
            target=target_label,
            sess=sess,
            notify_sock=notify_sock,
            tr_start_offset=tr_start_offset,
            ev_start_offset=ev_start_offset,
            tag=tag,
            msg_file=str(msg_file_path) if msg_file_path else None,
            timeout=args.timeout,
            raw_json=args.raw_json,
            full_reply=args.full,
            initial_acked=initial_acked,
            initial_ack_via=initial_ack_via,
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
    initial_acked: bool = False,
    initial_ack_via: str | None = None,
) -> int:
    t0 = time.monotonic()
    acked = initial_acked
    ack_via: str | None = initial_ack_via
    retried_enter = False

    ev_offset = ev_start_offset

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
                "target": target,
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

        # 1. Primary path: process any new hook events (byte-exact offsets; Stop supersedes earlier needs_input)
        ev_items, ev_eof = read_incremental_jsonl_with_offsets(sess.event_log_path, ev_offset)
        pending_ni_kind: str | None = None
        pending_ni_payload: dict[str, Any] = {}
        pending_ni_end = ev_offset
        for rec, line_end in ev_items:
            ev_name = rec.get("event")
            payload = rec.get("payload") or {}
            if ev_name == "UserPromptSubmit":
                prompt_text = str(payload.get("prompt") or "")
                if f"[{tag}]" in prompt_text:
                    acked = True
                    ack_via = "hook"
                    pending_ni_kind = None
                    pending_ni_payload = {}
                    pending_ni_end = line_end
            elif ev_name == "PermissionRequest" and acked:
                pending_ni_kind = "PermissionRequest"
                pending_ni_payload = payload
                pending_ni_end = line_end
            elif ev_name == "Notification" and acked:
                ntype = str(payload.get("notification_type") or "")
                if ntype in ("permission_prompt", "elicitation_dialog"):
                    if pending_ni_kind != "PermissionRequest" or ntype == "elicitation_dialog":
                        pending_ni_kind = "Notification"
                        pending_ni_payload = payload
                    pending_ni_end = line_end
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
                    "target": target,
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
                update_wait_cursors({sess.session_id: {"ev_offset": line_end, "tr_offset": summary["end_offset"]}})
                format_and_print_reply(result, raw_json)
                return 0

        ev_offset = ev_eof
        if pending_ni_kind == "PermissionRequest":
            result = {
                "status": "needs_input",
                "target": target,
                "via": "hook",
                "event": "PermissionRequest",
                "tag": tag,
                "tool_name": pending_ni_payload.get("tool_name"),
                "tool_input": pending_ni_payload.get("tool_input"),
                "elapsed_sec": round(time.monotonic() - t0, 1),
            }
            update_wait_cursors({sess.session_id: {"ev_offset": pending_ni_end, "tr_offset": tr_start_offset}})
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 4
        if pending_ni_kind == "Notification":
            ntype = str(pending_ni_payload.get("notification_type") or "")
            result = {
                "status": "needs_input",
                "target": target,
                "via": "hook",
                "event": "Notification",
                "notification_type": ntype,
                "tag": tag,
                "title": pending_ni_payload.get("title"),
                "message": pending_ni_payload.get("message"),
                "elapsed_sec": round(time.monotonic() - t0, 1),
            }
            update_wait_cursors({sess.session_id: {"ev_offset": pending_ni_end, "tr_offset": tr_start_offset}})
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 4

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
                        "target": target,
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
                    cur_ev = sess.event_log_path.stat().st_size if sess.event_log_path.exists() else ev_offset
                    update_wait_cursors({sess.session_id: {"ev_offset": cur_ev, "tr_offset": summary["end_offset"]}})
                    format_and_print_reply(result, raw_json)
                    return 0

        # 3. Retry Enter once if paste landed in input box without submitting
        elapsed = time.monotonic() - t0
        if not acked and elapsed > 3.0 and not retried_enter:
            if sess.backend == "tmux":
                pane = parse_pane_ui(tmux_capture(sess.tmux_ref, lines=20, ansi=True))
                draft = pane["draft_text"]
                if draft and (tag in draft or "Pasted text" in draft or len(draft) > 0):
                    run_cmd(["tmux", "send-keys", "-t", sess.tmux_ref, "Enter"])
                    retried_enter = True
            else:
                retried_enter = True
        elif not acked and elapsed > 18.0:
            pane = inspect_ui_state(sess)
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
            pane = inspect_ui_state(sess)
            if pane["needs_input_pattern"]:
                result = {
                    "status": "needs_input",
                    "target": target,
                    "via": "pane_fallback" if sess.backend == "tmux" else "logs_fallback",
                    "tag": tag,
                    "pattern": pane["needs_input_pattern"],
                    "elapsed_sec": round(time.monotonic() - t0, 1),
                    "tools_called": tr_tools,
                    "partial_reply": "\n\n".join(tr_texts).strip(),
                    "pane_tail": pane["tail_lines"],
                }
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 4


def _build_wait_stop_result(
    *,
    target: str,
    sess: ClaudeSession,
    tr_start_offset: int,
    t0: float,
    via: str,
    hook_reply: str,
    full_reply: bool,
    tr_texts: list[str],
    tr_tools: list[str],
    fallback_duration_ms: int | None = None,
) -> tuple[dict[str, Any], int]:
    summary = collect_transcript_turn_summary(sess.transcript_path, tr_start_offset, None)
    safe_t = re.sub(r"[^A-Za-z0-9_-]+", "_", target)
    wait_tag = f"wait-{safe_t}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    texts_src = summary["texts"] or ([hook_reply] if hook_reply else tr_texts)
    dur_ms = summary["duration_ms"] if summary["duration_ms"] is not None else fallback_duration_ms
    archive_path = write_turn_archive(
        wait_tag,
        transcript_path=sess.transcript_path,
        start_offset=tr_start_offset,
        end_offset=summary["end_offset"],
        texts=texts_src,
        tool_events=summary["tool_events"],
        subagent_notes=summary["subagent_notes"],
        duration_ms=dur_ms,
    )
    tr_reply = "\n\n".join(texts_src).strip()
    if via == "hook":
        reply_text = (
            (tr_reply if len(tr_reply) >= len(hook_reply) else hook_reply)
            if full_reply
            else pick_compact_reply(summary["texts"], hook_reply)
        )
    else:
        reply_text = tr_reply if full_reply else pick_compact_reply(texts_src, "")
    result = {
        "status": "done",
        "target": target,
        "session_id": sess.session_id,
        "name": sess.name,
        "via": via,
        "ack_via": "wait",
        "tag": wait_tag,
        "archive_path": archive_path,
        "duration_ms": dur_ms,
        "elapsed_sec": round(time.monotonic() - t0, 1),
        "tools_called": summary["tools"] or tr_tools,
        "tool_events": summary["tool_events"],
        "subagent_notes": summary["subagent_notes"],
        "last_assistant_message": hook_reply,
        "reply": reply_text,
    }
    return result, int(summary["end_offset"])


def _consume_hook_events_for_wait(
    st: dict[str, Any],
    *,
    t0: float,
    full_reply: bool,
) -> tuple[int, dict[str, Any], dict[str, Any]] | None:
    """Read unread hook events for one watched session and resolve at most one actionable event.

    Rules:
      - `Stop` supersedes any earlier `PermissionRequest` / `Notification` in the same unread batch
        (meaning those prompts were already resolved for the turn to complete).
      - `UserPromptSubmit` clears any earlier stale `needs_input` candidate.
      - Companion `PermissionRequest` + `Notification(permission_prompt)` coalesce into one
        `needs_input` alert (preferring the richer `PermissionRequest` payload) with `ev_offset`
        advancing past the whole cluster, while `tr_offset` stays at `tr_start_offset` so the
        turn archive remains complete once the prompt is approved.
      - `ev_offset` advances strictly to the emitted event's byte end offset so events from
        subsequent turns are never swallowed.
    """
    sess: ClaudeSession = st["sess"]
    ev_items, ev_eof = read_incremental_jsonl_with_offsets(sess.event_log_path, st["ev_offset"])
    if not ev_items:
        return None

    pending_ni_kind: str | None = None
    pending_ni_payload: dict[str, Any] = {}
    pending_ni_end = st["ev_offset"]

    for rec, line_end in ev_items:
        ev_name = rec.get("event")
        payload = rec.get("payload") or {}
        if ev_name == "UserPromptSubmit":
            pending_ni_kind = None
            pending_ni_payload = {}
            pending_ni_end = line_end
        elif ev_name == "PermissionRequest":
            pending_ni_kind = "PermissionRequest"
            pending_ni_payload = payload
            pending_ni_end = line_end
        elif ev_name == "Notification":
            ntype = str(payload.get("notification_type") or "")
            if ntype in ("permission_prompt", "elicitation_dialog"):
                if pending_ni_kind != "PermissionRequest" or ntype == "elicitation_dialog":
                    pending_ni_kind = "Notification"
                    pending_ni_payload = payload
                pending_ni_end = line_end
        elif ev_name == "Stop":
            time.sleep(0.08)
            hook_reply = str(payload.get("last_assistant_message") or "").strip()
            res, end_tr = _build_wait_stop_result(
                target=st["target"],
                sess=sess,
                tr_start_offset=st["tr_start_offset"],
                t0=t0,
                via="hook",
                hook_reply=hook_reply,
                full_reply=full_reply,
                tr_texts=st["tr_texts"],
                tr_tools=st["tr_tools"],
            )
            st["ev_offset"] = line_end
            st["emitted"] = True
            return (0, res, {sess.session_id: {"ev_offset": line_end, "tr_offset": end_tr}})

    st["ev_offset"] = ev_eof
    if pending_ni_kind == "PermissionRequest":
        res = {
            "status": "needs_input",
            "target": st["target"],
            "session_id": sess.session_id,
            "name": sess.name,
            "via": "hook",
            "event": "PermissionRequest",
            "tool_name": pending_ni_payload.get("tool_name"),
            "tool_input": pending_ni_payload.get("tool_input"),
            "elapsed_sec": round(time.monotonic() - t0, 1),
        }
        st["ev_offset"] = pending_ni_end
        st["emitted"] = True
        return (4, res, {sess.session_id: {"ev_offset": pending_ni_end, "tr_offset": st["tr_start_offset"]}})
    if pending_ni_kind == "Notification":
        ntype = str(pending_ni_payload.get("notification_type") or "")
        res = {
            "status": "needs_input",
            "target": st["target"],
            "session_id": sess.session_id,
            "name": sess.name,
            "via": "hook",
            "event": "Notification",
            "notification_type": ntype,
            "title": pending_ni_payload.get("title"),
            "message": pending_ni_payload.get("message"),
            "elapsed_sec": round(time.monotonic() - t0, 1),
        }
        st["ev_offset"] = pending_ni_end
        st["emitted"] = True
        return (4, res, {sess.session_id: {"ev_offset": pending_ni_end, "tr_offset": st["tr_start_offset"]}})
    return None


def cmd_wait(args: argparse.Namespace) -> int:
    """Wait passively for Stop (or needs_input) across 1 or more comma-separated targets/names.

    Multi-session queue semantics:
      - Monitors all watched sessions in one `select()` loop via per-PID notify sockets.
      - Works with both `--target s1:0.0,s2:0.0` (tmux) and `--name a,b` (background sessions).
      - When ANY session completes, drains for `--drain-ms` (default 500ms for multi-target,
        0ms for single-target) to bundle near-simultaneous completions in arrival order.
      - Persists per-session cursors in /tmp/cc-bridge/wait_cursors.json: emitted sessions
        advance to post-Stop offset while un-emitted sessions stay at their watch-start offset,
        so a session finishing milliseconds after `wait` exits is popped immediately on the next
        `wait` call without losing its event.
    """
    fresh = bool(getattr(args, "fresh", False))
    states: list[dict[str, Any]] = []
    init_cursors: dict[str, dict[str, Any]] = {}
    try:
        pairs = discover_wait_sessions(args)
        for label, sess in pairs:
            cur_ev_size = sess.event_log_path.stat().st_size if sess.event_log_path.exists() else 0
            cur_tr_size = sess.transcript_path.stat().st_size
            saved = None if fresh else get_saved_cursor(sess.session_id, cur_ev_size, cur_tr_size)
            if saved is not None:
                ev_start, tr_start = saved
            else:
                ev_start, tr_start = cur_ev_size, cur_tr_size
                init_cursors[sess.session_id] = {"ev_offset": ev_start, "tr_offset": tr_start}
            sock = bind_notify_socket(sess.notify_sock_path)
            states.append({
                "target": label,
                "sess": sess,
                "sock": sock,
                "ev_offset": ev_start,
                "tr_start_offset": tr_start,
                "tr_offset": tr_start,
                "tr_partial": "",
                "tr_texts": [],
                "tr_tools": [],
                "emitted": False,
            })

        multi = len(states) > 1
        drain_sec = (max(0, int(args.drain_ms)) / 1000.0) if multi else 0.0

        if init_cursors:
            update_wait_cursors(init_cursors, only_if_missing=(not fresh))

        t0 = time.monotonic()
        last_fallback_check = 0.0
        queue: list[tuple[int, dict[str, Any], dict[str, Any]]] = []  # (exit_code, result, state_cursor_update)
        first_ready_ts: float | None = None

        while True:
            # 1. Check all non-emitted sessions' hook event logs first (catches unread queued events immediately!)
            for st in states:
                if st["emitted"]:
                    continue
                item = _consume_hook_events_for_wait(st, t0=t0, full_reply=args.full)
                if item is not None:
                    queue.append(item)
                    if first_ready_ts is None:
                        first_ready_ts = time.monotonic()

            # 2. Fallback transcript check every 2s (or immediately on first pass for unread turns)
            now = time.monotonic()
            if last_fallback_check == 0.0 or (now - last_fallback_check) >= 2.0:
                last_fallback_check = now
                for st in states:
                    if st["emitted"]:
                        continue
                    sess = st["sess"]
                    tr_objs, st["tr_offset"], st["tr_partial"] = read_incremental_jsonl(
                        sess.transcript_path, st["tr_offset"], st["tr_partial"]
                    )
                    for d in tr_objs:
                        if d.get("isSidechain"):
                            continue
                        if d.get("type") == "assistant":
                            msg = d.get("message") or {}
                            txt = extract_text_from_message(msg)
                            if txt:
                                st["tr_texts"].append(txt)
                            for c in (msg.get("content") or []) if isinstance(msg.get("content"), list) else []:
                                if isinstance(c, dict) and c.get("type") == "tool_use":
                                    st["tr_tools"].append(summarize_tool_use(c))
                        elif d.get("type") == "system" and d.get("subtype") == "turn_duration":
                            # If hooks are active, briefly re-check event log so a slightly delayed
                            # Stop hook is consumed here instead of firing as a duplicate next time.
                            if sess.event_log_path.exists():
                                time.sleep(0.08)
                                hook_item = _consume_hook_events_for_wait(st, t0=t0, full_reply=args.full)
                                if hook_item is not None:
                                    queue.append(hook_item)
                                    if first_ready_ts is None:
                                        first_ready_ts = time.monotonic()
                                    break
                            res, end_tr = _build_wait_stop_result(
                                target=st["target"],
                                sess=sess,
                                tr_start_offset=st["tr_start_offset"],
                                t0=t0,
                                via="transcript_fallback",
                                hook_reply="",
                                full_reply=args.full,
                                tr_texts=st["tr_texts"],
                                tr_tools=st["tr_tools"],
                                fallback_duration_ms=d.get("durationMs"),
                            )
                            st["emitted"] = True
                            cur_ev = sess.event_log_path.stat().st_size if sess.event_log_path.exists() else st["ev_offset"]
                            queue.append((0, res, {sess.session_id: {"ev_offset": cur_ev, "tr_offset": end_tr}}))
                            if first_ready_ts is None:
                                first_ready_ts = time.monotonic()
                            break

            # 3. Emit queued results once drain window expires, all targets are ready, or overall timeout hits
            now = time.monotonic()
            if queue:
                all_ready = all(st["emitted"] for st in states)
                drain_done = drain_sec <= 0.0 or (now - (first_ready_ts or 0.0)) >= drain_sec
                timed_out = (now - t0) >= args.timeout
                if all_ready or drain_done or timed_out:
                    cursor_updates: dict[str, dict[str, Any]] = {}
                    for _, _, upd in queue:
                        cursor_updates.update(upd)
                    update_wait_cursors(cursor_updates)

                    still_watching = [st["target"] for st in states if not st["emitted"]]
                    if args.raw_json:
                        if multi:
                            print(json.dumps({
                                "status": "multi_ready",
                                "count": len(queue),
                                "still_watching": still_watching,
                                "items": [r for _, r, _ in queue],
                            }, ensure_ascii=False, indent=2))
                        else:
                            print(json.dumps(queue[0][1], ensure_ascii=False, indent=2))
                    else:
                        if multi:
                            print(
                                f"[cc_talk multi-wait | ready={len(queue)}/{len(states)} | "
                                f"done={','.join(r['target'] for _, r, _ in queue)} | "
                                f"still_watching={','.join(still_watching) or 'none'}]"
                            )
                        for idx, (rc, res, _) in enumerate(queue):
                            if multi:
                                if idx > 0:
                                    print("\n" + "=" * 72)
                                print(f"=== [{idx + 1}/{len(queue)}] target={res['target']} ({res.get('name', '')}) ===")
                            if res.get("status") == "needs_input":
                                print(json.dumps(res, ensure_ascii=False, indent=2))
                            else:
                                format_and_print_reply(res, raw_json=False)
                    return 4 if any(rc == 4 for rc, _, _ in queue) else 0

            # 4. Timeout check (only reached when queue is empty)
            elapsed = now - t0
            if elapsed > args.timeout:
                print(json.dumps({
                    "status": "timeout",
                    "targets": [st["target"] for st in states],
                    "elapsed_sec": round(elapsed, 1),
                }, ensure_ascii=False, indent=2))
                return 124

            # 5. Block on all active notify sockets until event or next tick
            active_socks = [st["sock"] for st in states if not st["emitted"]]
            if first_ready_ts is not None:
                rem_drain = max(0.01, drain_sec - (time.monotonic() - first_ready_ts))
                select_timeout = min(rem_drain, max(0.01, args.timeout - elapsed))
            else:
                select_timeout = min(2.0, max(0.05, args.timeout - elapsed))
            readable, _, _ = select.select(active_socks, [], [], select_timeout)
            for sock in readable:
                while True:
                    try:
                        sock.recv(1024)
                    except OSError:
                        break
    finally:
        for st in states:
            st["sock"].close()
            try:
                st["sess"].notify_sock_path.unlink()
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


def _add_target_args(p: argparse.ArgumentParser, *, suppress_defaults: bool = False) -> None:
    d = argparse.SUPPRESS if suppress_defaults else None
    p.add_argument(
        "--name",
        default=d,
        help="Claude background session name or short id (no tmux needed; e.g. --name overcooked)",
    )
    p.add_argument(
        "--target",
        default=d,
        help="tmux target pane (e.g. main:0.0). If omitted and tmux is unavailable, auto-selects background session.",
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Event-driven bridge to Claude Code (background session via --name without tmux, or tmux via --target)."
    )
    _add_target_args(parser, suppress_defaults=False)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", aliases=["ls"], help="List active Claude Code sessions")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_status = sub.add_parser("status", help="Inspect Claude session, hooks & UI state")
    _add_target_args(p_status, suppress_defaults=True)
    p_status.set_defaults(func=cmd_status)

    p_events = sub.add_parser("events", help="Print recent hook events recorded for this session")
    _add_target_args(p_events, suppress_defaults=True)
    p_events.add_argument("-n", "--num", type=int, default=10)
    p_events.set_defaults(func=cmd_events)

    p_tail = sub.add_parser("tail", help="Read recent conversation turns from transcript JSONL")
    _add_target_args(p_tail, suppress_defaults=True)
    p_tail.add_argument("-n", "--num", type=int, default=6)
    p_tail.add_argument("--max-chars", type=int, default=0)
    p_tail.add_argument("--json", action="store_true")
    p_tail.set_defaults(func=cmd_tail)

    p_send = sub.add_parser("send", help="Send a message to Claude Code and optionally wait for reply")
    _add_target_args(p_send, suppress_defaults=True)
    p_send.add_argument("--msg", help="Message text (otherwise --msg-file or stdin)")
    p_send.add_argument("--msg-file", help="Path to markdown/text file containing the message")
    p_send.add_argument("--direct", action="store_true", help="(Default, recommended) Paste full message body directly into chat for human visibility while auto-archiving a backup to /tmp/cc-bridge/msgs/<tag>.md")
    p_send.add_argument("--pointer", action="store_true", help="(Fallback only; avoid for normal messages) Send a 1-line file pointer instead of inline body — hides message text from chat UI (auto-used only above 20k chars)")
    p_send.add_argument("--clear-draft", action="store_true", help="Clear existing unsent draft in Claude's input box")
    p_send.add_argument("--force", action="store_true", help="Send even if pre-flight flags busy/needs_input")
    p_send.add_argument("--wait", action="store_true", help="Block until Claude finishes the turn and print reply")
    p_send.add_argument("--timeout", type=int, default=1800, help="Max wait seconds (default: 1800)")
    p_send.add_argument("--raw-json", action="store_true", help="Emit JSON output when --wait completes")
    p_send.add_argument("--full", action="store_true", help="Print all intermediate assistant blocks instead of final reply only")
    p_send.add_argument("--bridge-dir", default=str(MSGS_DIR), help="Directory for pointer message files")
    p_send.set_defaults(func=cmd_send)

    p_wait = sub.add_parser("wait", help="Wait passively for Stop/needs_input across 1 or comma-separated targets/names")
    _add_target_args(p_wait, suppress_defaults=True)
    p_wait.add_argument("--timeout", type=int, default=1800, help="Max wait seconds (default: 1800)")
    p_wait.add_argument("--drain-ms", type=int, default=500, help="Grace window (ms) to queue near-simultaneous multi-session completions (default: 500)")
    p_wait.add_argument("--fresh", action="store_true", help="Ignore saved unread cursor offsets and wait only for new events")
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
