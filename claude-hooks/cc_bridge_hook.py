#!/usr/bin/env python3
"""
Passive Claude Code lifecycle hook for cc_talk bridge.

Reads hook JSON payload from stdin, appends a normalized event record to
/tmp/cc-bridge/events/<session_id>.jsonl, and sends a non-blocking Unix
datagram wakeup to /tmp/cc-bridge/notify/<session_id>.sock if a waiter exists.

Always exits 0 so it never blocks or interferes with Claude Code.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

BRIDGE_ROOT = Path("/tmp/cc-bridge")
EVENTS_DIR = BRIDGE_ROOT / "events"
NOTIFY_DIR = BRIDGE_ROOT / "notify"


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0

        event_name = payload.get("hook_event_name") or (sys.argv[1] if len(sys.argv) > 1 else "unknown")
        session_id = str(payload.get("session_id") or "unknown")
        # Keep filename safe
        safe_sid = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in session_id)

        BRIDGE_ROOT.mkdir(parents=True, exist_ok=True)
        EVENTS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(BRIDGE_ROOT, 0o700)
            os.chmod(EVENTS_DIR, 0o700)
        except OSError:
            pass

        record = {
            "received_at": time.time(),
            "event": event_name,
            "session_id": session_id,
            "payload": payload,
        }
        line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

        event_file = EVENTS_DIR / f"{safe_sid}.jsonl"
        fd = os.open(str(event_file), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)

        sock_path = NOTIFY_DIR / f"{safe_sid}.sock"
        if sock_path.exists():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            try:
                s.setblocking(False)
                s.sendto(event_name.encode("utf-8", errors="ignore")[:256], str(sock_path))
            except OSError:
                pass
            finally:
                s.close()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
