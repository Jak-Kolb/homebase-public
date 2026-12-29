"""Idle prompt-cache compaction for local CLI bots. Linux, stdlib only.

Designed so both the owner's systemd user timer (owner-tmux mode, e.g. live codexbot)
and M8's `bot_runner.py` (private tmux socket + MCP socket probe) share `check_one()`.

Starts in `dry_run = true` by default; only the owner edits the config file to turn
`dry_run` off. Nothing in code, init, or timer setup flips `dry_run` to false.
"""
from __future__ import annotations

import argparse
import dataclasses
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("homebase.idle_compact")

TIMER_NAME = "homebase-idle-compact"
MARK = "# Written by `homebase idle-compact on`"
CONFIG_FILENAME = "idle-compact.toml"
STATE_FILENAME = "idle-compact-state.json"

DEFAULT_DRY_RUN = True
DEFAULT_MIN_CONTEXT_TOKENS = 200_000
DEFAULT_MIN_DELTA_TOKENS = 25_000
DEFAULT_MIN_BUFFER_SECONDS = 60
DEFAULT_QUIET_SECONDS = 5.0
DEFAULT_COMPACT_SETTLE_SECONDS = 150
DEFAULT_SKIP_IF_ATTACHED = True
DEFAULT_UPCOMING_WAKE_MARGIN_SECONDS = 600
DEFAULT_HANDOFF_SAVE = False
DEFAULT_HANDOFF_LEAD_EXTRA_SECONDS = 120
DEFAULT_HANDOFF_TIMEOUT_SECONDS = 180
# Unanswered Duet/channel messages and unread board replies only block compaction while younger than this.
DEFAULT_PENDING_WORK_MAX_AGE_SECONDS = 1200
CONFIRM_SECONDS = 3.0
CONFIRM_POLL = 0.25

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_PANE_ID_RE = re.compile(r"^%[0-9]+$")
_SOCKET_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_TARGET_RE = re.compile(r"^[=%A-Za-z0-9_.:-]+$")
_WINDOW_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")
_LINE_PROMPT = re.compile(r"^[│|\s]*([›❯>])(?:\s+(.*)|\s*)$")
_FROM_MARK = re.compile(r"\[from [\w.-]+ #\d+\]")
_PASTED = "[Pasted text"

_RATIO_RE = re.compile(
    r"(?<!\w)(\d[\d,]*(?:\.\d+)?)\s*([kKmM])?\s*/\s*(\d[\d,]*(?:\.\d+)?)\s*([kKmM])?(?:\s*tokens?\b)?",
)
_CUMULATIVE_RATIO_RE = re.compile(
    r"\b(?:total|curr)(?:\s*\([^)]*\))?\s*:\s*\d[\d,]*(?:\.\d+)?\s*[kKmM]?\s*/\s*\d[\d,]*(?:\.\d+)?\s*[kKmM]?",
    re.IGNORECASE,
)
_STATUS_LINE_RE = re.compile(r"\b(?:Ctx:|5H:|7D:|Total\s*(?:\([^)]*\))?:|Curr\s*\([^)]*\):)")
_TIMER_TOKEN_RE = re.compile(r"(?:\(\d+[dhm](?:\d+[hm])?\)|-\d+[ms]\b)")
_USED_TOKENS_RE = re.compile(
    r"(?:context|ctx)\s*[:=]?\s*(\d[\d,]*(?:\.\d+)?)\s*([kKmM])(?:\s*tokens?)?\b"
    r"|(?<!\w)(\d[\d,]*(?:\.\d+)?)\s*([kKmM])\s+tokens?\s+(?:used|in\s+context)\b",
    re.IGNORECASE,
)
_PCT_LEFT_RE = re.compile(r"(?<!5h\s)(?<!7d\s)(?<!weekly\s)(\d{1,3}(?:\.\d+)?)\s*%\s*(?:context\s+)?left\b", re.IGNORECASE)
_PCT_USED_RE = re.compile(
    r"(?:context|ctx)\s*[:=]?\s*(\d{1,3}(?:\.\d+)?)\s*%"
    r"|(\d{1,3}(?:\.\d+)?)\s*%\s*(?:context\s+)?used\b",
    re.IGNORECASE,
)

# TUI markers reused from duet.py so Enter never approves a dialog or interrupts active output.
PROMPT_MARKERS_BY_TUI: dict[str, tuple[str, ...]] = {
    "claude": (
        "Do you want to proceed?",
        "Do you want to make this edit",
        "Do you want to create",
        "❯ 1.",
        "Resume this conversation?",
        "Start a new conversation",
        "enter to confirm",
        "esc to close",
    ),
    "codex": ("Would you like to run", "Yes, proceed", "Press enter to confirm", "Allow Codex to", "1. Yes"),
    "agy": (
        "Allow", "Do you want to", "Do you trust", "I trust this folder", "Approve", "1. Yes", "(y/n)",
        "esc to dismiss", "Introducing Gemini Helium", "Conversation already open",
    ),
    "grok": ("Allow", "Approve", "Do you want to", "Press enter to confirm", "(y/n)", "1. Yes"),
}
BUSY_MARKERS_BY_TUI: dict[str, tuple[str, ...]] = {
    "claude": ("esc to interrupt", "Thinking", "Working", "Compacting"),
    "codex": ("Working (", "• Working", "esc to interrupt", "Esc to cancel", "Thinking", "Compacting"),
    "agy": ("Esc to cancel", "ctrl+c to interrupt", "Thinking", "Working", "Compacting"),
    "grok": ("Esc to cancel", "ctrl+c to interrupt", "Thinking", "Working", "Compacting"),
}
DEFAULT_PLACEHOLDERS_BY_TUI: dict[str, tuple[str, ...]] = {
    "claude": (),
    # Codex shows one of these at random in an idle composer (the ones known so far; any other hint skips).
    "codex": ("Ask Codex to do something", "Explain this codebase", "Summarize recent commits", "Implement {feature}",
              "Find and fix a bug in @filename", "Write tests for @filename", "Improve documentation in @filename",
              "Run /review on my current changes", "Use /skills to list available skills"),
    "agy": (),
    "grok": (),
}


@dataclass(frozen=True)
class AdapterSpec:
    name: str
    pane_commands: tuple[str, ...]
    compact_command: str
    enter_pause: float
    tui: str
    default_ttl_seconds: int
    default_lead_seconds: int


ADAPTERS: dict[str, AdapterSpec] = {
    "codex": AdapterSpec("codex", ("codex", "sudo"), "/compact", 1.0, "codex", 1800, 360),
    "claude": AdapterSpec("claude", ("claude", "sudo"), "/compact", 0.3, "claude", 3600, 360),
    "antigravity": AdapterSpec("antigravity", ("agy", "antigravity", "sudo"), "/compact", 1.0, "agy", 3600, 480),
    "grok": AdapterSpec("grok", ("grok", "sudo"), "/compact", 1.0, "grok", 300, 60),
}


@dataclass(frozen=True)
class BotConfig:
    name: str
    enabled: bool = True
    adapter: str = "codex"
    profile: str = ""
    handle: str = ""
    tmux_target: str = ""
    tmux_socket: str | None = None
    lock_path: Path | None = None
    ttl_seconds: int = 1800
    lead_seconds: int = 360
    min_buffer_seconds: int = DEFAULT_MIN_BUFFER_SECONDS
    min_context_tokens: int = DEFAULT_MIN_CONTEXT_TOKENS
    min_delta_tokens: int = DEFAULT_MIN_DELTA_TOKENS
    context_window_tokens: int | None = None
    transcript_path: Path | None = None
    quiet_seconds: float = DEFAULT_QUIET_SECONDS
    compact_settle_seconds: int = DEFAULT_COMPACT_SETTLE_SECONDS
    skip_if_attached: bool = DEFAULT_SKIP_IF_ATTACHED
    skip_before_cron: tuple[str, ...] = ()
    skip_windows: tuple[str, ...] = ()
    upcoming_wake_margin_seconds: int = DEFAULT_UPCOMING_WAKE_MARGIN_SECONDS
    handoff_save: bool = DEFAULT_HANDOFF_SAVE
    handoff: str = ""
    handoff_lead_extra_seconds: int = DEFAULT_HANDOFF_LEAD_EXTRA_SECONDS
    handoff_timeout_seconds: int = DEFAULT_HANDOFF_TIMEOUT_SECONDS
    dry_run: bool = False
    composer_placeholders: tuple[str, ...] = ()


@dataclass(frozen=True)
class IdleCompactConfig:
    dry_run: bool = DEFAULT_DRY_RUN
    bots: dict[str, BotConfig] = dataclasses.field(default_factory=dict)
    pending_work_max_age_seconds: int = DEFAULT_PENDING_WORK_MAX_AGE_SECONDS


@dataclass(frozen=True)
class HubSnapshot:
    pending_board: bool = False
    pending_channel: bool = False
    last_activity_ts: float | None = None
    handoff_writable: bool = False
    handoff_revision: int | None = None


@dataclass(frozen=True)
class PaneSnapshot:
    pane_id: str
    command: str
    activity_ts: float | None
    session_attached: int
    lines: tuple[str, ...]


@dataclass(frozen=True)
class Decision:
    bot: str
    action: str  # "compacted", "handoff_requested", "would_compact", "would_handoff_save", "skip"
    reason: str
    idle_seconds: int | None = None
    est_tokens: int | None = None
    handoff: str = ""
    note: str = ""


class IdleCompactError(Exception):
    pass


# ------------------------------------------------------------------ config & state


def _validate_target(target: str) -> str:
    if not isinstance(target, str) or not _TARGET_RE.fullmatch(target):
        raise ValueError(f"Invalid tmux target: {target!r}")
    session = target.lstrip("=").split(":", 1)[0]
    if session == "dev":
        raise ValueError("Refusing to target the interactive 'dev' tmux session.")
    return target


def _validate_socket(sock: str | None) -> str | None:
    if sock is None or sock == "":
        return None
    if not isinstance(sock, str) or not _SOCKET_PATH_RE.fullmatch(sock) or ".." in Path(sock).parts:
        raise ValueError(f"Invalid tmux socket path: {sock!r}")
    return sock


def _expand(raw: str | None) -> Path | None:
    if not raw:
        return None
    return Path(raw).expanduser()


def default_config_text(data_dir: Path | None = None) -> str:
    """Default template: codexbot only, 200k token floor, handoff_save off, dry_run = true."""
    lock = (data_dir / "duet" / "codexbot" / ".lock") if data_dir else Path("~/.local/share/homebase/duet/codexbot/.lock")
    return f"""# homebase idle-cache compaction configuration (0600).
# Only the owner switches dry_run to false; nothing in homebase flips it automatically.
# claudebot stays off (Claude Code uses its built-in idleCompaction); antigravitybot stays off.
dry_run = true

[bots.codexbot]
enabled = true
adapter = "codex"
profile = "codexbot"
handle = "codexbot"
tmux_target = "=codexbot:"
lock_path = "{lock}"
ttl_seconds = 1800                # 30 min conservative floor for GPT-5.6+/6
lead_seconds = 360                # fire when idle 24..29 min (never after expiry)
min_buffer_seconds = 60
min_context_tokens = 200000       # fail closed when size is unknown
min_delta_tokens = 25000
# Set context_window_tokens if Codex shows "% context left" in its footer (verify with /status):
# context_window_tokens = 400000
quiet_seconds = 5.0
skip_if_attached = true
skip_before_cron = []             # e.g. ["30 7 * * *"]
skip_windows = []                 # e.g. ["07:20-07:40"]
upcoming_wake_margin_seconds = 600
handoff_save = false              # opt-in: save to plan/session-handoff before /compact
handoff = ""                      # handoff slug when handoff_save = true
"""


def _parse_cron_field(field: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for part in field.split(","):
        step = 1
        if "/" in part:
            base, raw_step = part.split("/", 1)
            if not raw_step.isdigit() or int(raw_step) <= 0:
                raise ValueError(f"Invalid cron step: {field!r}")
            step = int(raw_step)
        else:
            base = part
        if base == "*":
            start, end = low, high
        elif "-" in base:
            a, b = base.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                raise ValueError(f"Invalid cron range: {field!r}")
            start, end = int(a), int(b)
        else:
            if not base.isdigit():
                raise ValueError(f"Invalid cron value: {field!r}")
            start = end = int(base)
        if not (low <= start <= end <= high):
            raise ValueError(f"Cron value out of range [{low}..{high}]: {field!r}")
        values.update(range(start, end + 1, step))
    return values


def parse_cron(expr: str) -> tuple[set[int], set[int], set[int], set[int], set[int]]:
    parts = expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Expected 5-field cron expression, got {expr!r}")
    minute = _parse_cron_field(parts[0], 0, 59)
    hour = _parse_cron_field(parts[1], 0, 23)
    dom = _parse_cron_field(parts[2], 1, 31)
    month = _parse_cron_field(parts[3], 1, 12)
    dow_raw = _parse_cron_field(parts[4], 0, 7)
    dow = {(0 if d == 7 else d) for d in dow_raw}
    return minute, hour, dom, month, dow


def next_cron_within(expressions: tuple[str, ...], now_dt: datetime, margin_seconds: int) -> bool:
    """True if any 5-field cron expression fires within [now_dt, now_dt + margin_seconds]."""
    if not expressions or margin_seconds <= 0:
        return False
    parsed = [parse_cron(expr) for expr in expressions]
    # Check each whole minute from the current minute through ceil(margin_seconds / 60).
    base = now_dt.replace(second=0, microsecond=0)
    end = now_dt + timedelta(seconds=margin_seconds)
    steps = int((end - base).total_seconds() // 60) + 1
    for offset in range(steps):
        cand = base + timedelta(minutes=offset)
        if cand < now_dt:
            continue
        if cand > end:
            break
        # Python weekday(): Mon=0..Sun=6; cron: Sun=0, Mon=1..Sat=6.
        cron_dow = (cand.weekday() + 1) % 7
        for minute, hour, dom, month, dow in parsed:
            if cand.minute in minute and cand.hour in hour and cand.day in dom and cand.month in month and cron_dow in dow:
                return True
    return False


def in_skip_window(windows: tuple[str, ...], now_dt: datetime) -> bool:
    """True if now_dt's HH:MM falls inside any configured 'HH:MM-HH:MM' window."""
    if not windows:
        return False
    cur = now_dt.hour * 60 + now_dt.minute
    for raw in windows:
        m = _WINDOW_RE.fullmatch(raw.strip())
        if not m:
            raise ValueError(f"Invalid skip window (expected HH:MM-HH:MM): {raw!r}")
        start = int(m.group(1)) * 60 + int(m.group(2))
        end = int(m.group(3)) * 60 + int(m.group(4))
        if start <= end:
            if start <= cur <= end:
                return True
        elif cur >= start or cur <= end:  # wraps midnight
            return True
    return False


def load_config(path: Path) -> IdleCompactConfig:
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    dry_run = raw.get("dry_run", DEFAULT_DRY_RUN)
    if not isinstance(dry_run, bool):
        raise ValueError("dry_run must be a boolean.")
    max_age = raw.get("pending_work_max_age_seconds", DEFAULT_PENDING_WORK_MAX_AGE_SECONDS)
    if isinstance(max_age, bool) or not isinstance(max_age, int) or max_age <= 0:
        raise ValueError("pending_work_max_age_seconds must be a positive integer.")
    raw_bots = raw.get("bots", {})
    if not isinstance(raw_bots, dict):
        raise ValueError("[bots] must be a table.")
    bots: dict[str, BotConfig] = {}
    for name, entry in raw_bots.items():
        if not isinstance(entry, dict):
            raise ValueError(f"bots.{name} must be a table.")
        adapter_name = entry.get("adapter", "codex")
        if adapter_name not in ADAPTERS:
            raise ValueError(f"bots.{name}: unsupported adapter {adapter_name!r}")
        spec = ADAPTERS[adapter_name]
        target = _validate_target(entry.get("tmux_target") or f"={name}:")
        sock = _validate_socket(entry.get("tmux_socket"))
        ttl = int(entry.get("ttl_seconds", spec.default_ttl_seconds))
        lead = int(entry.get("lead_seconds", spec.default_lead_seconds))
        buf = int(entry.get("min_buffer_seconds", DEFAULT_MIN_BUFFER_SECONDS))
        if ttl <= 0 or lead <= buf or lead >= ttl:
            raise ValueError(f"bots.{name}: invalid timing (require 0 <= min_buffer < lead < ttl).")
        min_ctx = int(entry.get("min_context_tokens", DEFAULT_MIN_CONTEXT_TOKENS))
        min_delta = int(entry.get("min_delta_tokens", DEFAULT_MIN_DELTA_TOKENS))
        if min_ctx <= 0 or min_delta < 0:
            raise ValueError(f"bots.{name}: token thresholds must be positive.")
        ctx_win_raw = entry.get("context_window_tokens")
        ctx_win = int(ctx_win_raw) if ctx_win_raw is not None else None
        if ctx_win is not None and ctx_win <= 0:
            raise ValueError(f"bots.{name}: context_window_tokens must be positive.")
        handoff_save = bool(entry.get("handoff_save", DEFAULT_HANDOFF_SAVE))
        handoff = str(entry.get("handoff", "") or "").strip()
        if handoff and not _SLUG_RE.fullmatch(handoff):
            raise ValueError(f"bots.{name}: invalid handoff slug {handoff!r}")
        if handoff_save and not handoff:
            raise ValueError(f"bots.{name}: handoff_save=true requires a non-empty handoff slug.")
        crons = tuple(str(c) for c in entry.get("skip_before_cron", ()))
        for expr in crons:
            parse_cron(expr)
        windows = tuple(str(w) for w in entry.get("skip_windows", ()))
        for win in windows:
            if not _WINDOW_RE.fullmatch(win.strip()):
                raise ValueError(f"bots.{name}: invalid skip window {win!r}")
        placeholders = tuple(str(p) for p in entry.get("composer_placeholders", ()))
        bots[name] = BotConfig(
            name=name,
            enabled=bool(entry.get("enabled", True)),
            adapter=adapter_name,
            profile=str(entry.get("profile", name)),
            handle=str(entry.get("handle", name)),
            tmux_target=target,
            tmux_socket=sock,
            lock_path=_expand(entry.get("lock_path")),
            ttl_seconds=ttl,
            lead_seconds=lead,
            min_buffer_seconds=buf,
            min_context_tokens=min_ctx,
            min_delta_tokens=min_delta,
            context_window_tokens=ctx_win,
            transcript_path=_expand(entry.get("transcript_path")),
            quiet_seconds=float(entry.get("quiet_seconds", DEFAULT_QUIET_SECONDS)),
            compact_settle_seconds=int(entry.get("compact_settle_seconds", DEFAULT_COMPACT_SETTLE_SECONDS)),
            skip_if_attached=bool(entry.get("skip_if_attached", DEFAULT_SKIP_IF_ATTACHED)),
            skip_before_cron=crons,
            skip_windows=windows,
            upcoming_wake_margin_seconds=int(entry.get("upcoming_wake_margin_seconds", DEFAULT_UPCOMING_WAKE_MARGIN_SECONDS)),
            handoff_save=handoff_save,
            handoff=handoff,
            handoff_lead_extra_seconds=int(entry.get("handoff_lead_extra_seconds", DEFAULT_HANDOFF_LEAD_EXTRA_SECONDS)),
            handoff_timeout_seconds=int(entry.get("handoff_timeout_seconds", DEFAULT_HANDOFF_TIMEOUT_SECONDS)),
            dry_run=bool(entry.get("dry_run", False)),
            composer_placeholders=placeholders,
        )
    return IdleCompactConfig(dry_run=dry_run, bots=bots, pending_work_max_age_seconds=max_age)


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".idle-compact-state.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        with suppress(OSError):
            os.unlink(tmp)
        raise


# ------------------------------------------------------------------ telemetry & screen parsing


def _scale_number(raw: str, suffix: str | None) -> int:
    val = float(raw.replace(",", ""))
    if suffix and suffix.lower() == "k":
        val *= 1_000
    elif suffix and suffix.lower() == "m":
        val *= 1_000_000
    return int(round(val))


def parse_context_tokens(lines: list[str] | tuple[str, ...], *, context_window_tokens: int | None = None) -> int | None:
    """Parse active context size from the bottom lines of a CLI TUI (footer first). Returns None if unknown."""
    for line in reversed(lines[-8:]):
        ratio_line = _CUMULATIVE_RATIO_RE.sub("", line)
        for m in _RATIO_RE.finditer(ratio_line):
            used = _scale_number(m.group(1), m.group(2))
            total = _scale_number(m.group(3), m.group(4))
            # Guard against dates or small counters like "1/3" by requiring total >= 10_000.
            if total >= 10_000 and 0 <= used <= total * 2:
                return used
        m = _USED_TOKENS_RE.search(line)
        if m:
            num, suf = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
            return _scale_number(num, suf)
        if context_window_tokens is not None:
            m = _PCT_USED_RE.search(line)
            if m:
                pct_used = float(m.group(1) or m.group(2))
                if 0.0 <= pct_used <= 100.0:
                    return int(round(context_window_tokens * pct_used / 100.0))
            m = _PCT_LEFT_RE.search(line)
            if m:
                pct_left = float(m.group(1))
                if 0.0 <= pct_left <= 100.0:
                    return int(round(context_window_tokens * (100.0 - pct_left) / 100.0))
    return None


def _parse_iso_ts(raw: str | int | float | None) -> float | None:
    if isinstance(raw, (int, float)):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _newest_file(path: Path, pattern: str) -> Path | None:
    if path.is_file():
        return path
    if not path.is_dir():
        return None
    candidates = [p for p in path.rglob(pattern) if p.is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def estimate_transcript_tokens(adapter: str, path: Path | None) -> tuple[int | None, float | None]:
    """Read (est_tokens, last_turn_ts) from a local CLI transcript/session file when readable."""
    if path is None or not path.exists():
        return None, None
    try:
        if adapter == "codex":
            target = _newest_file(path, "rollout-*.jsonl") or _newest_file(path, "*.jsonl")
            if target is None:
                return None, None
            mtime = target.stat().st_mtime
            tokens = None
            last_ts = mtime
            for line in target.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = _parse_iso_ts(ev.get("timestamp"))
                if ts is not None:
                    last_ts = max(last_ts, ts)
                payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
                info = payload.get("info") if isinstance(payload.get("info"), dict) else payload
                for key in ("last_token_usage", "total_token_usage"):
                    usage = info.get(key) if isinstance(info, dict) else None
                    if isinstance(usage, dict):
                        val = usage.get("input_tokens") or usage.get("total_tokens")
                        if isinstance(val, (int, float)) and val >= 0:
                            tokens = int(val)
                            break
            return tokens, last_ts
        if adapter == "claude":
            target = _newest_file(path, "*.jsonl")
            if target is None:
                return None, None
            mtime = target.stat().st_mtime
            tokens = None
            last_ts = mtime
            for line in target.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = _parse_iso_ts(ev.get("timestamp"))
                if ts is not None:
                    last_ts = max(last_ts, ts)
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
                usage = msg.get("usage") if isinstance(msg, dict) else None
                if isinstance(usage, dict):
                    total = (
                        int(usage.get("input_tokens", 0) or 0)
                        + int(usage.get("cache_read_input_tokens", 0) or 0)
                        + int(usage.get("cache_creation_input_tokens", 0) or 0)
                    )
                    if total > 0:
                        tokens = total
            return tokens, last_ts
        if adapter in ("antigravity", "grok"):
            target = _newest_file(path, "transcript.jsonl") or _newest_file(path, "*.jsonl")
            if target is None:
                return None, None
            raw = target.read_bytes()
            marker = b"<CONTEXT_SUMMARY>"
            idx = raw.rfind(marker)
            active_bytes = len(raw) - idx if idx >= 0 else len(raw)
            last_ts = target.stat().st_mtime
            for line in reversed(raw.decode("utf-8", errors="ignore").splitlines()):
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                    ts = _parse_iso_ts(ev.get("created_at") or ev.get("timestamp"))
                    if ts is not None:
                        last_ts = max(last_ts, ts)
                except json.JSONDecodeError:
                    pass
                break
            return active_bytes // 4, last_ts
    except OSError:
        return None, None
    return None, None


# ------------------------------------------------------------------ hub.db read-only probe


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _fresh(ts: float | None, now_ts: float, max_age_seconds: int | None) -> bool:
    """True when work at ts is recent enough to block compaction (unknown age counts as recent)."""
    if max_age_seconds is None or ts is None:
        return True
    return (now_ts - ts) <= max_age_seconds


def _pending_duet_file(
    duet_dir: Path, *, now_ts: float | None = None, max_age_seconds: int | None = None
) -> tuple[bool, float | None]:
    """Check legacy duet/<bot> messages.jsonl + inbox.json for an unanswered message.

    With max_age_seconds, an unanswered message only counts while the message or its latest
    reply is at most that old, so forgotten messages from days ago don't block forever."""
    now_ts = time.time() if now_ts is None else now_ts
    msgs_path = duet_dir / "messages.jsonl"
    if not msgs_path.is_file():
        return False, None
    last_ts = None
    msgs = []
    try:
        for line in msgs_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            msgs.append(item)
            ts = _parse_iso_ts(item.get("typed") or item.get("at"))
            if ts is not None:
                last_ts = ts if last_ts is None else max(last_ts, ts)
        inbox = {}
        inbox_path = duet_dir / "inbox.json"
        if inbox_path.is_file():
            inbox = json.loads(inbox_path.read_text(encoding="utf-8"))
            for replies in inbox.values():
                for r in replies:
                    ts = _parse_iso_ts(r.get("at"))
                    if ts is not None:
                        last_ts = ts if last_ts is None else max(last_ts, ts)
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        return True, last_ts  # fail closed: an unreadable mailbox may hold a message waiting for the bot
    for item in msgs:
        mid = str(item.get("id", ""))
        replies = inbox.get(mid, [])
        if not any(r.get("final") for r in replies):
            stamps = [_parse_iso_ts(item.get("typed") or item.get("confirmed") or item.get("at"))]
            stamps += [_parse_iso_ts(r.get("at")) for r in replies]
            known = [s for s in stamps if s is not None]
            if _fresh(max(known) if known else None, now_ts, max_age_seconds):
                return True, last_ts
    return False, last_ts


def probe_hub_db(
    db_path: Path | None,
    bot: BotConfig,
    *,
    duet_dir: Path | None = None,
    now_ts: float | None = None,
    pending_work_max_age_seconds: int | None = None,
) -> HubSnapshot:
    """Strictly read-only probe of hub.db (never mutates schema or takes write locks)."""
    pending_board = False
    pending_channel = False
    last_ts: float | None = None
    handoff_writable = False
    handoff_revision: int | None = None
    now_ts = time.time() if now_ts is None else now_ts
    max_age = pending_work_max_age_seconds

    if duet_dir is None and bot.lock_path is not None and (bot.lock_path.parent / "messages.jsonl").is_file():
        duet_dir = bot.lock_path.parent
    if duet_dir is not None:
        duet_pending, duet_ts = _pending_duet_file(duet_dir, now_ts=now_ts, max_age_seconds=max_age)
        pending_channel = pending_channel or duet_pending
        if duet_ts is not None:
            last_ts = duet_ts if last_ts is None else max(last_ts, duet_ts)

    if db_path is None or not db_path.is_file():
        return HubSnapshot(pending_board, pending_channel, last_ts, handoff_writable, handoff_revision)

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3.0)
    conn.row_factory = sqlite3.Row
    try:
        profile = bot.profile or bot.name
        handle = bot.handle or bot.name
        if _table_exists(conn, "mcp_agents"):
            row = conn.execute("SELECT scope, last_used_at FROM mcp_agents WHERE name = ?", (profile,)).fetchone()
            if row:
                ts = _parse_iso_ts(row["last_used_at"])
                if ts is not None:
                    last_ts = ts if last_ts is None else max(last_ts, ts)
                scopes = {s.strip() for s in (row["scope"] or "").split() if s.strip()}
                handoff_writable = "handoff:write" in scopes

        if _table_exists(conn, "channel_messages"):
            for open_row in conn.execute(
                "SELECT created FROM channel_messages WHERE target = ? AND closed IS NULL", (profile,)
            ).fetchall():
                created = _parse_iso_ts(open_row["created"])
                if _fresh(created, now_ts, max_age):
                    pending_channel = True
                    break
            row = conn.execute("SELECT MAX(created) AS m FROM channel_messages WHERE target = ?", (profile,)).fetchone()
            if row and row["m"] is not None:
                ts = float(row["m"])
                last_ts = ts if last_ts is None else max(last_ts, ts)
            if _table_exists(conn, "channel_replies"):
                row = conn.execute("SELECT MAX(at) AS m FROM channel_replies WHERE target = ?", (profile,)).fetchone()
                ts = _parse_iso_ts(row["m"]) if row else None
                if ts is not None:
                    last_ts = ts if last_ts is None else max(last_ts, ts)

        if _table_exists(conn, "board_posts") and _table_exists(conn, "board_seen"):
            names = {n.lower() for n in (profile, handle) if n}
            if _table_exists(conn, "bot_profiles"):
                brow = conn.execute("SELECT handle FROM bot_profiles WHERE profile = ?", (profile,)).fetchone()
                if brow and brow["handle"]:
                    names.add(str(brow["handle"]).lower())
            marks = ",".join("?" * len(names))
            patterns = [f"%@{n}%" for n in sorted(names)]
            likes = " OR ".join("lower(p.body) LIKE ?" for _ in patterns)
            cols = {c[1] for c in conn.execute("PRAGMA table_info(board_posts)")}
            created_col = "p.created_at" if "created_at" in cols else "NULL"
            sql = (
                f"SELECT p.id, lower(p.author) AS author, r.id AS root, {created_col} AS created_at,"
                f" (SELECT MAX(s.seen_upto) FROM board_seen s WHERE s.thread_id = r.id AND lower(s.handle) IN ({marks})) AS seen_upto"
                " FROM board_posts p JOIN board_posts r ON r.id = COALESCE(p.reply_to, p.id)"
                f" WHERE r.status = 'open' AND (({likes}) OR r.id IN"
                f" (SELECT COALESCE(reply_to, id) FROM board_posts WHERE lower(author) IN ({marks})))"
                " ORDER BY p.id"
            )
            posted: dict[int, int] = {}
            latest: dict[int, tuple[int, int, float | None]] = {}
            for row in conn.execute(sql, [*sorted(names), *patterns, *sorted(names)]):
                root = int(row["root"])
                pid = int(row["id"])
                if row["author"] in names:
                    posted[root] = max(posted.get(root, 0), pid)
                else:
                    latest[root] = (pid, int(row["seen_upto"] or 0), _parse_iso_ts(row["created_at"]))
            for root, (pid, seen_upto, created) in latest.items():
                if max(seen_upto, posted.get(root, 0)) < pid and _fresh(created, now_ts, max_age):
                    pending_board = True
                    break

        if bot.handoff and _table_exists(conn, "handoffs"):
            hrow = conn.execute("SELECT revision FROM handoffs WHERE name = ?", (bot.handoff,)).fetchone()
            if hrow is not None:
                handoff_revision = int(hrow["revision"])
        else:
            handoff_writable = False
    finally:
        conn.close()

    return HubSnapshot(pending_board, pending_channel, last_ts, handoff_writable, handoff_revision)


# ------------------------------------------------------------------ tmux inspection & delivery


def _default_tmux_run(argv: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=10, input=input_text, check=False)


def _tmux(
    bot: BotConfig,
    *args: str,
    tmux_run: Callable[..., subprocess.CompletedProcess] = _default_tmux_run,
    input_text: str | None = None,
) -> str:
    prefix = ["tmux", "-S", bot.tmux_socket] if bot.tmux_socket else ["tmux"]
    done = tmux_run([*prefix, *args], input_text=input_text)
    if done.returncode != 0:
        raise IdleCompactError(f"tmux failed ({args[0]}): {(done.stderr or '').strip() or 'unavailable'}")
    return done.stdout


def _capture_pane(
    bot: BotConfig,
    target: str,
    *,
    tmux_run: Callable[..., subprocess.CompletedProcess] = _default_tmux_run,
) -> tuple[str, ...]:
    out = _tmux(bot, "capture-pane", "-p", "-t", target, tmux_run=tmux_run)
    return tuple(out.rstrip().splitlines())


def _owner_client_count(
    bot: BotConfig,
    fallback: int,
    *,
    tmux_run: Callable[..., subprocess.CompletedProcess] = _default_tmux_run,
) -> int:
    """How many attached clients are the owner's live, writable terminal.

    session_attached also counts read-only clients, the hub's Show screen viewer, and stale
    clients, so ask list-clients and apply the same rule the runner uses for delivery.
    """
    from homebase import bot_runner

    prefix = ["tmux", "-S", bot.tmux_socket] if bot.tmux_socket else ["tmux"]
    argv = [*prefix, "list-clients", "-t", bot.tmux_target, "-F",
            "#{client_control_mode}\t#{client_readonly}\t#{client_pid}\t#{client_tty}"]
    try:
        done = tmux_run(argv)
    except (OSError, subprocess.SubprocessError):
        return fallback
    if done.returncode != 0:
        return fallback
    lines = [ln for ln in (done.stdout or "").splitlines() if ln.strip()]
    if any(ln.lstrip().startswith("%") for ln in lines):
        return fallback
    return sum(1 for ln in lines if bot_runner._client_is_owner(ln))


def _inspect_pane(
    bot: BotConfig,
    *,
    tmux_run: Callable[..., subprocess.CompletedProcess] = _default_tmux_run,
) -> PaneSnapshot:
    fmt = "#{pane_id}\t#{pane_current_command}\t#{pane_activity}\t#{session_attached}"
    out = _tmux(bot, "display-message", "-p", "-t", bot.tmux_target, fmt, tmux_run=tmux_run).strip()
    parts = out.split("\t")
    if len(parts) != 4 or not _PANE_ID_RE.fullmatch(parts[0]):
        raise IdleCompactError("Could not resolve tmux pane metadata.")
    pane_id, command, raw_act, raw_att = parts
    act_ts = float(raw_act) if raw_act.isdigit() else None
    attached = int(raw_att) if raw_att.isdigit() else 0
    if attached:
        attached = _owner_client_count(bot, attached, tmux_run=tmux_run)
    lines = _capture_pane(bot, pane_id, tmux_run=tmux_run)
    return PaneSnapshot(pane_id=pane_id, command=command.strip(), activity_ts=act_ts, session_attached=attached, lines=lines)


def _is_rule(line: str) -> bool:
    return line.strip().startswith("─" * 10)


def _composer_text(lines: tuple[str, ...] | list[str], tui: str) -> str | None:
    """Return text currently inside the TUI's composer, or None if composer is not showing."""
    if tui == "claude":
        for i in range(len(lines) - 1, 0, -1):
            line = lines[i]
            if line.startswith("❯") and (len(line) == 1 or line[1].isspace()) and _is_rule(lines[i - 1]):
                end = next((j for j in range(i + 1, len(lines)) if _is_rule(lines[j])), None)
                if end is None:
                    return None
                box = " ".join(lines[i:end])
                return box[1:].strip()
        return None
    for i in range(len(lines) - 1, max(len(lines) - 9, -1), -1):
        m = _LINE_PROMPT.match(lines[i])
        if m:
            return (m.group(2) or "").strip()
    return None


def _composer_is_empty(text: str, bot: BotConfig, tui: str) -> bool:
    if text == "":
        return True
    if _FROM_MARK.search(text) or _PASTED in text:
        return False
    placeholders = DEFAULT_PLACEHOLDERS_BY_TUI.get(tui, ()) + bot.composer_placeholders
    return text in placeholders


def _has_prompt_dialog(lines: tuple[str, ...] | list[str], tui: str) -> bool:
    tail = "\n".join(lines[-20:])
    return any(marker in tail for marker in PROMPT_MARKERS_BY_TUI.get(tui, ()))


def _has_busy_indicator(lines: tuple[str, ...] | list[str], tui: str) -> bool:
    tail = "\n".join(lines[-12:])
    return any(marker in tail for marker in BUSY_MARKERS_BY_TUI.get(tui, ()))


def _stable_screen_lines(lines: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Mask ticking countdowns on custom statusline footers so idle detection isn't reset."""
    out: list[str] = []
    for line in lines:
        if _STATUS_LINE_RE.search(line):
            out.append(_TIMER_TOKEN_RE.sub("<t>", line))
        else:
            out.append(line)
    return tuple(out)


def _screen_hash(lines: tuple[str, ...] | list[str]) -> str:
    return hashlib.sha256("\n".join(_stable_screen_lines(lines)).encode("utf-8", errors="ignore")).hexdigest()


@contextmanager
def _try_lock(lock_path: Path):
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _send_command(
    bot: BotConfig,
    pane_id: str,
    text: str,
    *,
    tmux_run: Callable[..., subprocess.CompletedProcess] = _default_tmux_run,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Type TEXT into a pinned pane, confirm it appears, pause, press Enter, with one guarded retry."""
    spec = ADAPTERS[bot.adapter]
    _tmux(bot, "send-keys", "-t", pane_id, "-l", text, tmux_run=tmux_run)
    head = text[:24]
    seen = False
    steps = max(1, int(CONFIRM_SECONDS / CONFIRM_POLL))
    for _ in range(steps):
        lines = _capture_pane(bot, pane_id, tmux_run=tmux_run)
        if _has_prompt_dialog(lines, spec.tui):
            return False
        comp = _composer_text(lines, spec.tui)
        if comp is not None and (head in comp or _PASTED in comp):
            seen = True
            break
        sleep(CONFIRM_POLL)
    if not seen:
        return False
    sleep(spec.enter_pause)
    lines = _capture_pane(bot, pane_id, tmux_run=tmux_run)
    if _has_prompt_dialog(lines, spec.tui):
        return False
    _tmux(bot, "send-keys", "-t", pane_id, "Enter", tmux_run=tmux_run)
    if spec.tui != "claude":
        sleep(spec.enter_pause)
        lines = _capture_pane(bot, pane_id, tmux_run=tmux_run)
        if not _has_prompt_dialog(lines, spec.tui):
            comp = _composer_text(lines, spec.tui)
            if comp is not None and head in comp:
                _tmux(bot, "send-keys", "-t", pane_id, "Enter", tmux_run=tmux_run)
    return True


def _handoff_prompt(slug: str) -> str:
    return (
        f'[homebase] Before idle compaction, save current state, decisions, and open items to handoff "{slug}" '
        "via save_handoff (follow the data rule: no secrets, neural data, or B2T sentences), then reply HANDOFF_SAVED."
    )


# ------------------------------------------------------------------ core decision engine


def _record(bot_state: dict, dec: Decision, now_ts: float, logger: logging.Logger) -> Decision:
    bot_state["last_decision"] = dec.action
    bot_state["last_reason"] = dec.reason
    bot_state["last_checked_at"] = round(now_ts, 3)
    if dec.est_tokens is not None:
        bot_state["last_est_tokens"] = dec.est_tokens
    if dec.idle_seconds is not None:
        bot_state["last_idle_seconds"] = dec.idle_seconds
    logger.info(
        "bot=%s action=%s reason=%s idle_s=%s est_tokens=%s handoff=%s%s",
        dec.bot,
        dec.action,
        dec.reason,
        dec.idle_seconds if dec.idle_seconds is not None else "unknown",
        dec.est_tokens if dec.est_tokens is not None else "unknown",
        dec.handoff or "-",
        f" note={dec.note}" if dec.note else "",
    )
    return dec


def check_one(
    bot: BotConfig,
    state: dict,
    *,
    global_dry_run: bool = DEFAULT_DRY_RUN,
    default_lock_dir: Path | None = None,
    now_ts: float | None = None,
    now_dt: datetime | None = None,
    tmux_run: Callable[..., subprocess.CompletedProcess] = _default_tmux_run,
    hub_probe: Callable[[BotConfig], HubSnapshot] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    logger: logging.Logger = log,
) -> Decision:
    """Evaluate one bot and (unless dry-run) send /compact when every safety gate passes.

    Reused by both the owner-tmux timer and future M8 `bot_runner.py`.
    """
    now_ts = time.time() if now_ts is None else float(now_ts)
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc).astimezone() if now_dt is None else now_dt
    bot_state = state.setdefault(bot.name, {})
    dry_run = bool(global_dry_run or bot.dry_run)
    spec = ADAPTERS[bot.adapter]

    if not bot.enabled:
        return _record(bot_state, Decision(bot.name, "skip", "disabled"), now_ts, logger)

    # 1. Inspect tmux pane first so screen-hash tracking stays accurate across ticks.
    try:
        pane = _inspect_pane(bot, tmux_run=tmux_run)
    except IdleCompactError as exc:
        return _record(bot_state, Decision(bot.name, "skip", "tmux_unavailable", note=str(exc)), now_ts, logger)

    screen_hash = _screen_hash(pane.lines)
    if bot_state.get("last_screen_hash") != screen_hash:
        bot_state["last_screen_hash"] = screen_hash
        bot_state["last_screen_change_ts"] = now_ts

    if pane.command not in spec.pane_commands:
        return _record(
            bot_state,
            Decision(bot.name, "skip", "wrong_pane_command", note=pane.command),
            now_ts,
            logger,
        )

    # 2. Estimate context tokens & transcript last-turn timestamp (fail closed if unknown).
    tx_tokens, tx_ts = estimate_transcript_tokens(bot.adapter, bot.transcript_path)
    footer_tokens = parse_context_tokens(pane.lines, context_window_tokens=bot.context_window_tokens)
    est_tokens = tx_tokens if tx_tokens is not None else footer_tokens

    # Track post-compact baseline once context drops after a prior compaction.
    last_compacted_at = bot_state.get("last_compacted_at")
    if (
        last_compacted_at is not None
        and est_tokens is not None
        and (bot_state.get("post_compact_tokens") is None or est_tokens < bot_state["post_compact_tokens"])
        and now_ts <= float(last_compacted_at) + bot.compact_settle_seconds * 2
    ):
        bot_state["post_compact_tokens"] = est_tokens

    # 3. Hub cross-check (unread board pings, open channel messages, hub activity, handoff status).
    hub = hub_probe(bot) if hub_probe is not None else HubSnapshot()

    # Determine effective last-turn timestamp: max of transcript / pane / screen-change / hub activity.
    local_ts = tx_ts
    if local_ts is None:
        pane_ts = pane.activity_ts
        change_ts = bot_state.get("last_screen_change_ts")
        if pane_ts is not None and change_ts is not None:
            # If TUI redraws keep pane_activity fresh while screen text is unchanged, trust screen-change ts.
            local_ts = min(pane_ts, float(change_ts)) if (pane_ts - float(change_ts)) > 120 else pane_ts
        else:
            local_ts = pane_ts if pane_ts is not None else (float(change_ts) if change_ts is not None else None)

    candidates = [ts for ts in (local_ts, hub.last_activity_ts) if ts is not None]
    if not candidates:
        return _record(bot_state, Decision(bot.name, "skip", "unknown_last_turn", est_tokens=est_tokens), now_ts, logger)
    last_turn_ts = max(candidates)
    idle_seconds = max(0, int(now_ts - last_turn_ts))

    # 4. Handle two-step pending handoff save (only when handoff_save was opted in and initiated on prior tick).
    pending_hf = bot_state.get("handoff_pending")
    handoff_ready_for_compact = False
    if isinstance(pending_hf, dict):
        orig_turn = float(pending_hf.get("orig_turn_ts", last_turn_ts))
        requested_at = float(pending_hf.get("requested_at", now_ts))
        base_rev = pending_hf.get("base_revision")
        elapsed_total = now_ts - orig_turn
        max_idle = bot.ttl_seconds - bot.min_buffer_seconds
        rev_advanced = hub.handoff_revision is not None and (base_rev is None or hub.handoff_revision > base_rev)
        timed_out = (now_ts - requested_at) >= bot.handoff_timeout_seconds
        if elapsed_total >= max_idle:
            bot_state.pop("handoff_pending", None)
            return _record(
                bot_state,
                Decision(bot.name, "skip", "cache_already_expired", idle_seconds=int(elapsed_total), est_tokens=est_tokens, handoff=bot.handoff),
                now_ts,
                logger,
            )
        if not rev_advanced and not timed_out:
            return _record(
                bot_state,
                Decision(bot.name, "skip", "handoff_save_in_progress", idle_seconds=idle_seconds, est_tokens=est_tokens, handoff=bot.handoff),
                now_ts,
                logger,
            )
        handoff_ready_for_compact = True

    # 5. Window check (strictly before cache expiry — never cold-compact an expired cache).
    use_handoff = bool(bot.handoff_save and bot.handoff and hub.handoff_writable)
    effective_lead = bot.lead_seconds + (bot.handoff_lead_extra_seconds if use_handoff else 0)
    min_idle = max(0, bot.ttl_seconds - effective_lead)
    max_idle = bot.ttl_seconds - bot.min_buffer_seconds
    if not handoff_ready_for_compact:
        if idle_seconds < min_idle:
            return _record(
                bot_state,
                Decision(bot.name, "skip", "too_soon", idle_seconds=idle_seconds, est_tokens=est_tokens),
                now_ts,
                logger,
            )
        if idle_seconds >= max_idle:
            return _record(
                bot_state,
                Decision(bot.name, "skip", "cache_already_expired", idle_seconds=idle_seconds, est_tokens=est_tokens),
                now_ts,
                logger,
            )

    # 6. No double-compact loop: require a non-compaction turn after the previous compact settled.
    if last_compacted_at is not None and not handoff_ready_for_compact:
        last_comp_turn = float(bot_state.get("last_compacted_turn_ts", 0.0))
        settle_until = float(last_compacted_at) + bot.compact_settle_seconds
        if last_turn_ts <= max(last_comp_turn, settle_until):
            return _record(
                bot_state,
                Decision(bot.name, "skip", "already_compacted", idle_seconds=idle_seconds, est_tokens=est_tokens),
                now_ts,
                logger,
            )

    # 7. Context floor (200k default, fail closed when unknown) and min delta since last compact.
    if est_tokens is None:
        return _record(
            bot_state,
            Decision(bot.name, "skip", "unknown_context_size", idle_seconds=idle_seconds),
            now_ts,
            logger,
        )
    if est_tokens < bot.min_context_tokens:
        return _record(
            bot_state,
            Decision(bot.name, "skip", "context_too_small", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )
    post_compact_tokens = bot_state.get("post_compact_tokens")
    if post_compact_tokens is not None and (est_tokens - int(post_compact_tokens)) < bot.min_delta_tokens:
        return _record(
            bot_state,
            Decision(bot.name, "skip", "delta_too_small", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )

    # 8. Pending hub work, attached owner, and upcoming scheduled wakes.
    if hub.pending_board:
        return _record(
            bot_state,
            Decision(bot.name, "skip", "pending_board_work", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )
    if hub.pending_channel:
        return _record(
            bot_state,
            Decision(bot.name, "skip", "pending_channel_work", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )
    if bot.skip_if_attached and pane.session_attached > 0:
        return _record(
            bot_state,
            Decision(bot.name, "skip", "owner_attached", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )
    if in_skip_window(bot.skip_windows, now_dt) or next_cron_within(
        bot.skip_before_cron, now_dt, bot.upcoming_wake_margin_seconds
    ):
        return _record(
            bot_state,
            Decision(bot.name, "skip", "upcoming_wake", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )

    # 9. Pane UI safety gates: no permission prompt, no active turn, empty composer.
    if _has_prompt_dialog(pane.lines, spec.tui):
        return _record(
            bot_state,
            Decision(bot.name, "skip", "permission_prompt", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )
    if _has_busy_indicator(pane.lines, spec.tui):
        return _record(
            bot_state,
            Decision(bot.name, "skip", "turn_active", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )
    comp = _composer_text(pane.lines, spec.tui)
    if comp is None:
        return _record(
            bot_state,
            Decision(bot.name, "skip", "composer_missing", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )
    if not _composer_is_empty(comp, bot, spec.tui):
        return _record(
            bot_state,
            Decision(bot.name, "skip", "composer_not_empty", idle_seconds=idle_seconds, est_tokens=est_tokens),
            now_ts,
            logger,
        )

    # 10. Non-blocking lock coordination (shared with duet.py when lock_path is set) + quiet-screen check.
    lock_file = bot.lock_path or ((default_lock_dir or Path(tempfile.gettempdir())) / f"{bot.name}.lock")
    with _try_lock(lock_file) as acquired:
        if not acquired:
            return _record(
                bot_state,
                Decision(bot.name, "skip", "locked", idle_seconds=idle_seconds, est_tokens=est_tokens),
                now_ts,
                logger,
            )

        if bot.quiet_seconds > 0:
            sleep(bot.quiet_seconds)
        try:
            pane2 = _inspect_pane(bot, tmux_run=tmux_run)  # again: the owner may have attached during the wait
        except IdleCompactError as exc:
            return _record(
                bot_state,
                Decision(bot.name, "skip", "tmux_unavailable", idle_seconds=idle_seconds, est_tokens=est_tokens, note=str(exc)),
                now_ts,
                logger,
            )
        if bot.skip_if_attached and pane2.session_attached > 0:
            return _record(
                bot_state,
                Decision(bot.name, "skip", "owner_attached", idle_seconds=idle_seconds, est_tokens=est_tokens),
                now_ts,
                logger,
            )
        pane2_lines = pane2.lines
        if pane2.pane_id != pane.pane_id or _stable_screen_lines(pane2_lines) != _stable_screen_lines(pane.lines):
            bot_state["last_screen_hash"] = _screen_hash(pane2_lines)
            bot_state["last_screen_change_ts"] = now_ts + bot.quiet_seconds
            return _record(
                bot_state,
                Decision(bot.name, "skip", "pane_active", idle_seconds=idle_seconds, est_tokens=est_tokens),
                now_ts,
                logger,
            )
        # Re-verify dialog & empty composer inside the lock right before sending.
        if _has_prompt_dialog(pane2_lines, spec.tui):
            return _record(
                bot_state,
                Decision(bot.name, "skip", "permission_prompt", idle_seconds=idle_seconds, est_tokens=est_tokens),
                now_ts,
                logger,
            )
        comp2 = _composer_text(pane2_lines, spec.tui)
        if comp2 is None or not _composer_is_empty(comp2, bot, spec.tui):
            return _record(
                bot_state,
                Decision(bot.name, "skip", "composer_not_empty", idle_seconds=idle_seconds, est_tokens=est_tokens),
                now_ts,
                logger,
            )

        handoff_note = ""
        if bot.handoff_save and bot.handoff and not hub.handoff_writable:
            handoff_note = "handoff_unavailable_fallback_plain_compact"

        # 11. Dry-run logs would-fire and never touches tmux.
        if dry_run:
            if use_handoff and not handoff_ready_for_compact:
                return _record(
                    bot_state,
                    Decision(bot.name, "would_handoff_save", "dry_run", idle_seconds=idle_seconds, est_tokens=est_tokens, handoff=bot.handoff),
                    now_ts,
                    logger,
                )
            return _record(
                bot_state,
                Decision(
                    bot.name,
                    "would_compact",
                    "dry_run",
                    idle_seconds=idle_seconds,
                    est_tokens=est_tokens,
                    handoff=bot.handoff if use_handoff else "",
                    note=handoff_note,
                ),
                now_ts,
                logger,
            )

        # 12. Live send: either step 1 (pre-compact handoff save) or /compact.
        if use_handoff and not handoff_ready_for_compact:
            ok = _send_command(bot, pane.pane_id, _handoff_prompt(bot.handoff), tmux_run=tmux_run, sleep=sleep)
            if not ok:
                return _record(
                    bot_state,
                    Decision(bot.name, "skip", "send_failed", idle_seconds=idle_seconds, est_tokens=est_tokens, handoff=bot.handoff),
                    now_ts,
                    logger,
                )
            bot_state["handoff_pending"] = {
                "slug": bot.handoff,
                "base_revision": hub.handoff_revision,
                "requested_at": now_ts,
                "orig_turn_ts": last_turn_ts,
            }
            return _record(
                bot_state,
                Decision(bot.name, "handoff_requested", "ok", idle_seconds=idle_seconds, est_tokens=est_tokens, handoff=bot.handoff),
                now_ts,
                logger,
            )

        ok = _send_command(bot, pane.pane_id, spec.compact_command, tmux_run=tmux_run, sleep=sleep)
        if not ok:
            return _record(
                bot_state,
                Decision(bot.name, "skip", "send_failed", idle_seconds=idle_seconds, est_tokens=est_tokens),
                now_ts,
                logger,
            )
        bot_state.pop("handoff_pending", None)
        bot_state["last_compacted_at"] = now_ts
        bot_state["last_compacted_turn_ts"] = last_turn_ts
        bot_state["last_compacted_tokens"] = est_tokens
        bot_state["post_compact_tokens"] = None
        return _record(
            bot_state,
            Decision(
                bot.name,
                "compacted",
                "ok",
                idle_seconds=idle_seconds,
                est_tokens=est_tokens,
                handoff=bot.handoff if handoff_ready_for_compact else "",
                note=handoff_note,
            ),
            now_ts,
            logger,
        )


def run_once(
    cfg: IdleCompactConfig,
    *,
    state_path: Path,
    db_path: Path | None = None,
    bot_filter: str | None = None,
    force_dry_run: bool = False,
    now_ts: float | None = None,
    now_dt: datetime | None = None,
    tmux_run: Callable[..., subprocess.CompletedProcess] = _default_tmux_run,
    hub_probe: Callable[[BotConfig], HubSnapshot] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    logger: logging.Logger = log,
) -> list[Decision]:
    state = load_state(state_path)
    probe = hub_probe or (
        lambda b: probe_hub_db(
            db_path, b, now_ts=now_ts, pending_work_max_age_seconds=cfg.pending_work_max_age_seconds
        )
    )
    lock_dir = state_path.parent / "idle-compact"
    decisions: list[Decision] = []
    targets = [cfg.bots[bot_filter]] if bot_filter else list(cfg.bots.values())
    for bot in targets:
        dec = check_one(
            bot,
            state,
            global_dry_run=(cfg.dry_run or force_dry_run),
            default_lock_dir=lock_dir,
            now_ts=now_ts,
            now_dt=now_dt,
            tmux_run=tmux_run,
            hub_probe=probe,
            sleep=sleep,
            logger=logger,
        )
        decisions.append(dec)
    save_state(state_path, state)
    return decisions


# ------------------------------------------------------------------ systemd user timer


def _stable_root(root: Path) -> Path:
    """Prefer a sibling current/<name> symlink over a dated releases/<ts>/<name> path."""
    try:
        resolved = root.resolve()
        if len(resolved.parents) >= 3 and resolved.parents[1].name == "releases":
            candidate = resolved.parents[2] / "current" / resolved.name
            if candidate.exists() and candidate.resolve() == resolved:
                return candidate
    except OSError:
        pass
    return root


def _default_env_file(root: Path) -> Path:
    explicit = os.environ.get("HOMEBASE_ENV_FILE")
    if explicit:
        return Path(explicit)
    direct = root / ".env"
    if direct.is_file():
        return direct
    for rel in ("homebase-cutover.env", "homebase.env"):
        cand = root.parent / "private" / "config" / rel
        if cand.is_file():
            return cand
    return direct


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "systemd" / "user"


def _systemctl(*args: str) -> int:
    if not shutil.which("systemctl"):
        return 127
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60, check=False).returncode


def timer_units(
    root: Path,
    *,
    config_path: Path | None = None,
    python_bin: Path | None = None,
    env_file: Path | None = None,
) -> dict[str, str]:
    extra = ""
    if config_path is not None:
        raw = str(config_path)
        if not _SOCKET_PATH_RE.fullmatch(raw) or ".." in Path(raw).parts:
            raise ValueError(f"Invalid config path for systemd unit: {raw!r}")
        extra = f" --config {raw}"
    root = _stable_root(root)
    py = python_bin or (root / "hub" / ".venv" / "bin" / "python")
    env_path = env_file or _default_env_file(root)
    service = f"""{MARK}; `homebase idle-compact off` removes it.
[Unit]
Description=homebase: idle prompt-cache compaction check for CLI bots

[Service]
Type=oneshot
WorkingDirectory={root}/hub
Environment=HOMEBASE_ENV_FILE={env_path}
ExecStart={py} -m homebase idle-compact run{extra}
"""
    timer = f"""{MARK}; `homebase idle-compact off` removes it.
[Unit]
Description=homebase: periodic idle prompt-cache compaction check

[Timer]
OnBootSec=2min
OnUnitActiveSec=2min
AccuracySec=15s
Persistent=false

[Install]
WantedBy=timers.target
"""
    return {f"{TIMER_NAME}.service": service, f"{TIMER_NAME}.timer": timer}


def _managed_state(folder: Path) -> str:
    """Return 'ours', 'other', or '' for our unit files."""
    found_any = False
    for suffix in (".service", ".timer"):
        path = folder / f"{TIMER_NAME}{suffix}"
        if path.exists():
            found_any = True
            try:
                if not path.read_text(encoding="utf-8").startswith(MARK):
                    return "other"
            except OSError:
                return "other"
    return "ours" if found_any else ""


def init_config(config_path: Path, data_dir: Path | None = None) -> bool:
    """Create default idle-compact.toml (0600, dry_run=true) if missing. Never overwrites."""
    if config_path.exists():
        return False
    config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(default_config_text(data_dir))
    return True


def timer_on(
    root: Path,
    config_path: Path,
    *,
    data_dir: Path | None = None,
    systemctl: Callable[..., int] = _systemctl,
    folder: Path | None = None,
    say: Callable[[str], None] = print,
) -> int:
    folder = folder or unit_dir()
    if _managed_state(folder) == "other":
        raise IdleCompactError(f"Refusing to overwrite unmanaged {TIMER_NAME} unit in {folder}.")
    if systemctl("show-environment") != 0:
        raise IdleCompactError("idle-compact timer needs systemd user services; run `homebase idle-compact run` from cron instead.")
    created = init_config(config_path, data_dir)
    cfg = load_config(config_path)
    folder.mkdir(parents=True, exist_ok=True)
    units = timer_units(root, config_path=config_path)
    for name, text in units.items():
        (folder / name).write_text(text, encoding="utf-8")
    if systemctl("daemon-reload") != 0 or systemctl("enable", "--now", f"{TIMER_NAME}.timer") != 0:
        for name in units:
            (folder / name).unlink(missing_ok=True)
        systemctl("daemon-reload")
        raise IdleCompactError(f"Could not enable {TIMER_NAME}.timer.")
    if created:
        say(f"Created default config (dry_run = true): {config_path}")
    say(f"idle-compact timer: on (every 2 min, Persistent=false, dry_run={str(cfg.dry_run).lower()}).")
    if cfg.dry_run:
        say(f"Dry run is active: review logs with `journalctl --user -u {TIMER_NAME}.service`, then edit `dry_run = false` in {config_path} when ready.")
    return 0


def timer_off(
    *,
    systemctl: Callable[..., int] = _systemctl,
    folder: Path | None = None,
    say: Callable[[str], None] = print,
) -> int:
    folder = folder or unit_dir()
    if _managed_state(folder) == "other":
        raise IdleCompactError(f"Refusing to remove unmanaged {TIMER_NAME} unit in {folder}.")
    systemctl("disable", "--now", f"{TIMER_NAME}.timer")
    for suffix in (".service", ".timer"):
        (folder / f"{TIMER_NAME}{suffix}").unlink(missing_ok=True)
    systemctl("daemon-reload")
    say("idle-compact timer: off")
    return 0


def timer_status(
    config_path: Path,
    state_path: Path,
    *,
    folder: Path | None = None,
    say: Callable[[str], None] = print,
) -> int:
    folder = folder or unit_dir()
    managed = _managed_state(folder)
    timer_label = "on" if managed == "ours" else ("external" if managed == "other" else "off")
    say(f"idle-compact timer: {timer_label}")
    if not config_path.exists():
        say(f"config: missing ({config_path}); run `homebase idle-compact init`")
        return 0
    cfg = load_config(config_path)
    state = load_state(state_path)
    say(f"config: {config_path} (dry_run={str(cfg.dry_run).lower()})")
    for name, bot in cfg.bots.items():
        st = state.get(name, {})
        say(
            f"  {name}: enabled={str(bot.enabled).lower()} adapter={bot.adapter} target={bot.tmux_target} "
            f"min_tokens={bot.min_context_tokens} handoff_save={str(bot.handoff_save).lower()} "
            f"last={st.get('last_decision', 'never')}/{st.get('last_reason', '-')}"
        )
    return 0


# ------------------------------------------------------------------ CLI


def _load_hub_config():
    import homebase
    from homebase import envfile
    from homebase.config import Config

    envfile.load()
    homebase._accept_legacy_env()
    return Config.from_env()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(
        prog="homebase idle-compact",
        description="Idle prompt-cache compaction for local CLI bots (dry_run = true by default).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("init", "status", "on", "off"):
        p = sub.add_parser(name)
        p.add_argument("--config", type=Path, default=None, help="override idle-compact.toml path")
    run_p = sub.add_parser("run", help="run one evaluation pass")
    run_p.add_argument("--config", type=Path, default=None, help="override idle-compact.toml path")
    run_p.add_argument("--dry-run", action="store_true", help="force dry run (never flips config dry_run off)")
    run_p.add_argument("--bot", default=None, help="evaluate only one configured bot")

    args = parser.parse_args(argv)
    cfg = _load_hub_config()
    config_path = args.config or (cfg.data_dir / CONFIG_FILENAME)
    state_path = cfg.data_dir / STATE_FILENAME
    root = _stable_root(Path(__file__).resolve().parents[3])

    try:
        if args.cmd == "init":
            created = init_config(config_path, cfg.data_dir)
            print(f"{'Created' if created else 'Already exists'}: {config_path}")
            return 0
        if args.cmd == "status":
            return timer_status(config_path, state_path)
        if args.cmd == "on":
            return timer_on(root, config_path, data_dir=cfg.data_dir)
        if args.cmd == "off":
            return timer_off()
        if args.cmd == "run":
            if not config_path.exists():
                print(f"No config at {config_path}; run `homebase idle-compact init` first.", file=sys.stderr)
                return 1
            ic_cfg = load_config(config_path)
            if args.bot and args.bot not in ic_cfg.bots:
                print(f"Unknown bot {args.bot!r} in {config_path}.", file=sys.stderr)
                return 1
            run_once(ic_cfg, state_path=state_path, db_path=cfg.db_path, bot_filter=args.bot, force_dry_run=args.dry_run)
            return 0
    except (IdleCompactError, ValueError) as exc:
        print(f"idle-compact: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
