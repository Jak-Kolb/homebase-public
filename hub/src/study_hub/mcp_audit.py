"""Opt-in audit log of MCP tool calls: one JSON object per line, mode 0600, size-capped.

The main hub log records only the tool name, caller, outcome and duration. This file
also keeps the arguments (search terms, note paths), result counts, and the door and
client IP of each call, for the owner to read if he wants. Requests from outside an
agent's binding get an "outside_binding" entry too (allowed on honor, or refused). Turn
it on with STUDY_HUB_MCP_AUDIT_LOG=<path>; it rotates to <path>.1 .. <path>.<backups>
when it passes max_bytes.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("study_hub.mcp")

MAX_ARG_CHARS = 500


def _clip(value):
    if isinstance(value, str):
        return value if len(value) <= MAX_ARG_CHARS else value[:MAX_ARG_CHARS] + "..."
    if isinstance(value, dict):
        return {str(k)[:64]: _clip(v) for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        return [_clip(v) for v in value[:20]]
    return value if isinstance(value, (int, float, bool)) or value is None else str(value)[:MAX_ARG_CHARS]


class AuditLog:
    def __init__(self, path: Path, max_bytes: int = 5 * 1024 * 1024, backups: int = 3) -> None:
        self.path = path.expanduser()
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()

    def record(
        self, *, caller: str, door: str, ip: str, tool: str, args: dict, status: str, duration_ms: float,
        results=None,
    ) -> None:
        self._write({
            "caller": caller,
            "door": door,
            "ip": ip,
            "tool": tool,
            "args": _clip(args),
            "status": status,
            "duration_ms": round(duration_ms, 1),
            "results": results,
        })

    def outside_binding(self, *, caller: str, door: str, ip: str, problem: str, allowed: bool) -> None:
        """A request from outside the caller's binding: allowed (honor on) or refused."""
        self._write({
            "caller": caller,
            "door": door,
            "ip": ip,
            "event": "outside_binding",
            "problem": problem,
            "outcome": "allowed (honor)" if allowed else "refused",
        })

    def _write(self, entry: dict) -> None:
        entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **entry}
        line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._lock:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                self._rotate_if_needed(len(line))
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                try:
                    os.write(fd, line)
                finally:
                    os.close(fd)
        except OSError as exc:  # never fail a tool call over the audit log
            log.warning("could not write MCP audit log: %s", exc)

    def _rotate_if_needed(self, incoming: int) -> None:
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            return
        if size + incoming <= self.max_bytes:
            return
        for i in range(self.backups - 1, 0, -1):
            src = self.path.with_name(f"{self.path.name}.{i}")
            if src.exists():
                src.replace(self.path.with_name(f"{self.path.name}.{i + 1}"))
        if self.backups > 0:
            self.path.replace(self.path.with_name(f"{self.path.name}.1"))
        else:
            self.path.unlink()
