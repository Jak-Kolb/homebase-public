"""Dedicated workspace and foreground supervisor for a local CLI. Linux, stdlib only."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import pwd
import re
import selectors
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from itertools import zip_longest
from pathlib import Path
from typing import Any, Callable

CONTEXT_FILES = {"codex": "AGENTS.md", "claude": "CLAUDE.md", "antigravity": "GEMINI.md",
                 "grok": "AGENT.md", "remote": None}
PROGRAMS = {"codex": "codex", "claude": "claude", "antigravity": "agy", "grok": "grok"}
# Fixed, validated per-adapter flags for a supervised tmux PTY session:
# - codex exits immediately without --no-daemon.
# - agy (1.5.23) stays alive in a tmux PTY with plain `agy` and inherits MCP socket env vars
#   directly into stdio MCP children (--remote-control is optional and not required).
PROGRAM_ARGS = {"codex": ("--no-daemon", "-c", "check_for_update_on_startup=false"), "claude": (), "antigravity": (), "grok": ()}
# Headless and unattended agy deny MCP tools that are not allowed. Pass a session-only allowlist
# (`--settings`, never saved) so the bot's own settings.json is left alone.
AGY_TOOLS = ("share_check_patch", "finish_patch_check", "allow_overlap", "summarize_chat", "create_project", "move_chat", "update_project_bots", "send_chat", "read_chat", "chat_delivery", "finish_project", "read_work_patch",
             "check_notifications", "archive_chat", "read_board", "get_post", "post_to_board", "mark_seen", "mark_done",
             "list_work", "claim_work", "update_work", "release_work", "receive_channel", "reply_on_channel",
             "list_work_handoffs", "get_work_handoff", "update_work_draft", "respond_work_handoff",
             "finish_step", "ask_job_owner", "get_board_job", "update_job_steps")
PAUSED = "Mailbox paused by the owner."
DEFAULT_SOCKET_PATH = "/run/homebase/mcp.sock"
DEFAULT_MCP_SERVER = "homebase"
DEFAULT_SOCKET_ENV = "HOMEBASE_MCP_SOCKET"
SHARED_ACCESS = "/usr/local/libexec/homebase-bot-access.py"  # bot_access.py, where all bots share one access list
_SOCKET_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_MCP_SERVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SOCKET_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,80}$")
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
WAKE_PROMPT = "Check your homebase mailbox (receive_channel) and board notifications (check_notifications)."
WAKE_COOLDOWN_SECONDS = 60.0
CHAT_HISTORY_LINES = 2000  # how far back to look for a chat message that was already typed
WAKE_HOURLY_CAP = 6
FAILED_TURN_PAUSE_SECONDS = 300.0  # before work whose turn failed gets its next wake; the hourly cap still holds
ENTER_PAUSE = {"claude": 0.3}  # seconds between the typed text showing and Enter; 1.0 for the other CLIs
KEY_IDLE_SECONDS = 3.0  # no key from an attached client in the last 3 seconds
SCREEN_OPEN = "its screen is open in a terminal"
TEXT_IN_BOX = "waiting for the text in its box"
UNSENT_IN_BOX = "message is sitting in the box and needs Enter"
RECENT_KEY = "recent key in its terminal"

NEEDS_OWNER = "needs owner"
# A dialog, sign-in screen or busy CLI means the composer is not an empty idle composer. These match the
# shape of a dialog line, not a word: the last answer above the composer may mention "Allow" or "/login".
_TUI_BY_ADAPTER = {"claude": "claude", "codex": "codex", "antigravity": "agy", "agy": "agy", "grok": "grok"}
_CHOICE = (r"(?:(?:allow|approve|reject|deny|cancel)(?:,? (?:once|always|all|for this session|edits?))?"
           r"|(?:yes|no)\b(?:, .*)?|i trust this folder)")
_DIALOG_LINE = re.compile("|".join((
    r"^(?:allow|approve|trust|do you want to|do you trust|would you like to|resume this)\b.*\?(?:\s*[\[(]y(?:es)?/n(?:o)?[\])])?$",
    r"[\[(]y(?:es)?/n(?:o)?[\])]\s*:?$",
    r"^(?:allow codex to|would you like to run|do you want to proceed|do you want to make this edit"
    r"|do you want to create|start a new conversation|settings error|introducing gemini helium"
    r"|conversation already open)\b",
    r"^[\u276f\u203a>]\s*\d+[.)]\s",  # a selected numbered option
    rf"^(?:[\u276f\u203a>\u25cf\u25cb]\s*)?\d+[.)]\s*{_CHOICE}$",
    rf"^(?:[\u276f\u203a>\u25cf\u25cb]\s*)?(?:allow|approve|reject|deny)(?: (?:once|always|all|for this session))?"
    r"(?:\s*[\u2502|]\s*(?:allow|approve|reject|deny|cancel)(?: (?:once|always|all|for this session))?)*$",
    r"\b(?:press )?enter to confirm\b|\besc to (?:close|dismiss)\b",
    # sign-in screens
    r"^(?:select login method|paste (?:the )?code|browser didn't open|use the url below|enter the code"
    r"|(?:sign|log) in (?:with|to continue)\b|login required|not logged in|you are not (?:logged|signed) in)",
)), re.IGNORECASE)
_BUSY_LINE = re.compile("|".join((
    r"esc to (?:interrupt|cancel)|ctrl\+c to interrupt",
    r"^\W*(?:working|thinking|compacting)(?:\s*\(|[^.\u2026(]{0,40}(?:\u2026|\.\.\.)|\W*$)",
    r"^[\u00b7\u2722\u2733\u2736\u273b\u273d*]\s+\w+\u2026",  # Claude Code's spinner line
    r"\bctrl\+c:cancel\b",  # Grok's footer during a turn
)), re.IGNORECASE)
_EMPTY_PLACEHOLDERS = {
    "claude": (),
    "codex": ("Ask Codex to do anything", "Ask Codex to do something", "Explain this codebase", "Summarize recent commits", "Implement {feature}",
              "Find and fix a bug in @filename", "Write tests for @filename", "Improve documentation in @filename",
              "Run /review on my current changes", "Use /skills to list available skills"),
    "agy": (),
    "grok": ("Build anything",),
}
_BOX_SIDES = "│┃|"  # left/right border characters of a boxed composer line
# How each CLI words a turn that failed, or that keeps retrying a connection: the first group that matched is its own
# line. Seen on Grok 2.0.25, Claude Code 2.1.358 and Codex 0.180.0; Antigravity's wording is not known here.
_TURN_ERROR = {
    "grok": re.compile(r"\u2503\s+(?=.*\b(?:denied|blocked|refused|failed|error|exceeded|exhausted|unavailable|limit)\b)(.+)"
                       r"|\W*(?=Connection (?:blocked|failed|stalled)\b|Proxy sign-in required\b)(.+?)(?:\s*\|\s*Retrying\b.*)?$",
                       re.IGNORECASE),
    "claude": re.compile(r"[\u2237\u23bf\s]*(API Error\b.*)|\S\s+(.+?) \u00b7 retrying in \d"),
    "codex": re.compile(r"\u25a0\s+(?!Conversation interrupted)(.+)|\W*Reconnecting\.\.\..*?\u2514\s+(.+?)(?:\s+\u2514.*)?$"),
}
_CLAUDE_RETRY_HINT = re.compile(r"(?:[\w' ]{1,30}, )?send a message\b.{0,60}", re.IGNORECASE)  # its placeholder after an error
_LINE_PROMPT = re.compile(r"^[\u2502|\s]*([\u203a\u276f>])(?:\s+(.*)|\s*)$")


def _is_rule(line):
    return line.strip().startswith("\u2500" * 10)


def composer_text(lines, adapter):
    """Text inside the CLI composer, or None when no composer is showing (e.g. a dialog replaced it)."""
    found = _composer(lines, adapter)
    return found and found[1]


def _strip_grok_box_line(raw):
    """Strip matching left/right box borders from one Grok composer line."""
    body = raw.lstrip()
    if len(body) > 1 and body[0] in _BOX_SIDES and body[-1] == body[0]:
        return body[1:-1].rstrip(), True
    return raw, False


def _is_grok_box_top(line):
    s = line.strip()
    return len(s) >= 2 and s[0] in "\u256d\u250c" and s[-1] in "\u256e\u2510"


def _is_grok_box_bottom(line):
    s = line.strip()
    return len(s) >= 2 and s[0] in "\u2570\u2514" and s[-1] in "\u256f\u2518"


def _box_bottom(line, tui):
    if tui == "grok":
        return _is_grok_box_bottom(line)
    return _is_rule(line)


def _box_top(line, tui):
    if tui == "grok":
        return _is_grok_box_top(line)
    return _is_rule(line)


def _composer_end(lines, start, tui):
    """Index after the last line inside an unboxed composer starting at START."""
    end = start + 1
    if tui == "agy":
        while end < len(lines):
            nxt = lines[end]
            s = nxt.strip()
            if not s or _is_rule(nxt) or s.startswith("?") or s[0] in "╰└" or set(s) <= set("╰╯└┘─ "):
                break
            end += 1
        return end
    if tui == "codex":
        while end < len(lines) and lines[end].startswith((" ", "	")) and lines[end].strip():
            end += 1
        return end
    return end


_STATUSLINE_DIR = re.compile(
    r"^(?:~(?:/\S*)?|/\S+|tree:\S+)(?:\s+\u2387\s+\S+(?:\s+(?:\u2713|\u25cf\d+))?)?"
    r"(?:\s+(?:auto|plan|accept-edits|manual))?$"
)
_STATUSLINE_TASKS = re.compile(r"^tasks:\s*\d+$", re.IGNORECASE)
_AGY_TASKS_LINE = re.compile(r"^\d+\s+task\(s\)\s*[\u00b7\u2022]\s*/tasks$", re.IGNORECASE)


def _footer_line(line):
    """A blank line or a known status/footer line that can sit below the composer."""
    s = line.strip()
    if not s:
        return True
    if set(s) <= set("─━═- "):
        return True
    if _STATUSLINE_DIR.fullmatch(s):
        return True
    low = s.lower()
    if _STATUSLINE_TASKS.fullmatch(low) or _AGY_TASKS_LINE.fullmatch(low):
        return True
    markers = (
        "? for shortcuts", "for shortcuts", "ctx:", "enter:send", "space:prompt",
        "alt+enter", "shift+tab", "ctrl+x:shortcuts", "context ", "5h:", "7d:",
        "weekly ", "gemini ", "total:", "curr (", "agents (", "auto mode",
        "warnings", "warning · f2 to view", " · ready", "for agents", "[unified]", "[bot]", " · ~/",
    )
    if low == "auto" or low.endswith(" auto"):
        return True
    # Codex draws a middle status line under the model line: "· Ready" when idle.
    # Leading spaces are stripped, so match the line itself rather than " · ready".
    if low in ("· ready", "· working", "~ · ready", "~ · working"):
        return True
    return any(mark in low for mark in markers)


def _only_footer_below(lines, end):
    return all(_footer_line(line) for line in lines[end:])


def _composer_span(lines, adapter):
    """(start, end, cleaned lines) for the composer, searched over the whole pane, or None.

    Find the lowest closed box and the lowest unboxed prompt, then take whichever is
    lowest. A candidate counts only when nothing but known footer, status or blank
    lines appear below it, so a sent message in the transcript is not the composer
    when a question or later transcript sits under it.
    """
    tui = _TUI_BY_ADAPTER.get(adapter)
    if tui is None or not lines:
        return None
    boxed = None
    for bot in range(len(lines) - 1, 0, -1):
        if not _box_bottom(lines[bot], tui):
            continue
        inner = []
        top = None
        for j in range(bot - 1, -1, -1):
            if _box_top(lines[j], tui):
                top = j
                break
            text_part = lines[j].rstrip()
            if tui == "grok":
                text_part, inside = _strip_grok_box_line(text_part)
                if not inside:
                    break
            inner.append(text_part)
        if top is None or not inner:
            continue
        inner.reverse()
        first = inner[0]
        candidate = None
        if tui == "claude":
            if first.startswith("❯") and (len(first) == 1 or first[1].isspace()):
                candidate = (top + 1, bot, [first[1:], *inner[1:]])
        else:
            match = _LINE_PROMPT.match(first.lstrip() if tui == "grok" else first)
            if match:
                candidate = (top + 1, bot, [match.group(2) or "", *inner[1:]])
        if candidate and _only_footer_below(lines, bot + 1):
            boxed = candidate
            break
    unboxed = None
    if tui != "claude":
        for i in range(len(lines) - 1, -1, -1):
            raw = lines[i].rstrip()
            if tui == "grok":
                body = raw.lstrip()
                if len(body) > 1 and body[0] in _BOX_SIDES and body[-1] == body[0]:
                    raw = body[:-1].rstrip()
            match = _LINE_PROMPT.match(raw)
            if not match:
                continue
            end = _composer_end(lines, i, tui)
            if not _only_footer_below(lines, end):
                continue
            cleaned = [match.group(2) or ""]
            for ln in lines[i + 1:end]:
                body = ln.rstrip()
                if tui == "grok":
                    body, _boxed = _strip_grok_box_line(body)
                cleaned.append(body)
            unboxed = (i, end, cleaned)
            break
    if boxed and unboxed:
        return boxed if boxed[0] >= unboxed[0] else unboxed
    return boxed or unboxed


def _composer(lines, adapter):
    """(its first line's number, its text), or None."""
    found = _composer_span(lines, adapter)
    if found is None:
        return None
    start, _end, cleaned = found
    parts = [part.strip() for part in cleaned if part.strip()]
    return start, " ".join(parts).strip()


def _any_line(pattern, lines):
    return any(pattern.search(line.strip(" \t\u2502\u2503|")) for line in lines)


_HELIUM_BANNER = re.compile(r"introducing gemini helium", re.IGNORECASE)
_HELIUM_DISMISS = re.compile(r"\besc to dismiss\b", re.IGNORECASE)
AGY_SURVEY = "Antigravity feedback survey showing"
_AGY_SURVEY_Q = re.compile(
    r"^How['\u2019]s the CLI experience so far\?(?:\s+Help us improve:?)?$",
    re.IGNORECASE,
)
_AGY_SURVEY_OPTS = re.compile(
    r"^\[1\]\s+Good(?:\s+|\s*[\u00b7|]\s*)\[2\]\s+Fine(?:\s+|\s*[\u00b7|]\s*)\[3\]\s+Bad(?:\s+|\s*[\u00b7|]\s*)\[0\]\s+Skip"
    r"(?:\s*(?:[\u00b7|]\s*)?\(?esc to dismiss\)?)?$",
    re.IGNORECASE,
)
_AGY_SURVEY_ONE_LINE = re.compile(
    r"^How['\u2019]s the CLI experience so far\?(?:\s+Help us improve:?)?\s+"
    r"\[1\]\s+Good(?:\s+|\s*[\u00b7|]\s*)\[2\]\s+Fine(?:\s+|\s*[\u00b7|]\s*)\[3\]\s+Bad(?:\s+|\s*[\u00b7|]\s*)\[0\]\s+Skip"
    r"(?:\s*(?:[\u00b7|]\s*)?\(?esc to dismiss\)?)?$",
    re.IGNORECASE,
)
_AGY_SURVEY_DISMISS = re.compile(r"^\(?esc to dismiss\)?$", re.IGNORECASE)


def _is_survey_border(line):
    s = line.strip()
    return (
        not s
        or _is_rule(line)
        or _is_grok_box_top(line)
        or _is_grok_box_bottom(line)
        or set(s) <= set("─━═╭╮╰╯┌┐└┘│┃|- ")
    )


def _agy_survey_span(lines, adapter):
    """Return (start, end) line indices of Antigravity's inline feedback survey widget, or None.

    Matches only the exact 'How's the CLI experience so far?' + '[1] Good [2] Fine [3] Bad [0] Skip'
    widget positioned directly adjacent to the composer or footer on an Antigravity screen.
    """
    if _TUI_BY_ADAPTER.get(adapter) != "agy" or not lines:
        return None
    base = max(0, len(lines) - 20)
    window = lines[base:]
    stripped = [line.strip(" \t\u2502\u2503|") for line in window]
    found = None
    for i in range(len(stripped) - 1, -1, -1):
        s = stripped[i]
        if _AGY_SURVEY_ONE_LINE.match(s):
            found = (base + i, base + i + 1)
            break
        if not _AGY_SURVEY_Q.match(s):
            continue
        j = i + 1
        while j < len(stripped) and _is_survey_border(window[j]):
            j += 1
        if j >= len(stripped):
            continue
        if _AGY_SURVEY_OPTS.match(stripped[j]):
            found = (base + i, base + j + 1)
            break
        if j + 1 < len(stripped) and stripped[j] and stripped[j + 1]:
            if _AGY_SURVEY_OPTS.match(f"{stripped[j]} {stripped[j + 1]}"):
                found = (base + i, base + j + 2)
                break
    if found is None:
        return None
    start, end = found
    if end < len(lines) and _AGY_SURVEY_DISMISS.match(lines[end].strip(" \t\u2502\u2503|")):
        end += 1
    if start > 0 and end < len(lines) and _is_grok_box_top(lines[start - 1]) and _is_grok_box_bottom(lines[end]):
        start -= 1
        end += 1
    without = lines[:start] + lines[end:]
    comp = _composer_span(without, adapter)
    if comp is not None:
        comp_start, comp_end, _cleaned = comp
        if start <= comp_start:
            if not all(_is_survey_border(ln) for ln in without[start:comp_start]):
                return None
        elif start < comp_end or not all(_is_survey_border(ln) or _footer_line(ln) for ln in without[comp_end:]):
            return None
    elif not all(_is_survey_border(ln) or _footer_line(ln) for ln in lines[end:]):
        return None
    return start, end


def _without_survey(screen, adapter):
    """SCREEN with the survey's lines taken out; unchanged when there are none."""
    lines = (screen or "").rstrip().splitlines()
    span = _agy_survey_span(lines, adapter)
    if span is None:
        return screen
    return "\n".join(lines[:span[0]] + lines[span[1]:]) + "\n"


def _shows_dialog(lines):
    """A permission, trust or sign-in prompt. Antigravity's Gemini Helium announcement is not one:
    it sits above an idle composer and says "esc to dismiss", which would otherwise block delivery."""
    window = lines[-20:]
    helium = any(_HELIUM_BANNER.search(line) for line in window)
    checked = []
    for line in window:
        if helium and (_HELIUM_BANNER.search(line) or _HELIUM_DISMISS.search(line)):
            continue
        checked.append(line)
    return _any_line(_DIALOG_LINE, checked)


def turn_error(text, adapter):
    """The CLI's own error line when its last turn failed or hangs on the network, else "". Only what stands right above
    the composer counts, in the CLI's own error shape, so an answer that talks about errors does not."""
    pattern = _TURN_ERROR.get(_TUI_BY_ADAPTER.get(adapter))
    if pattern is None or not isinstance(text, str):
        return ""
    lines = text.rstrip().splitlines()
    found = _composer(lines, adapter)
    if found is None or _shows_dialog(lines):
        return ""
    above, block = lines[:found[0]], []
    while above and not above[-1].strip(" \t\u2500\u256d\u256e"):  # blank lines and the composer's own border
        above.pop()
    while above and above[-1].strip():
        block.insert(0, above.pop().strip())
    line = " ".join(" ".join([*block[:1], *(part.lstrip("\u2503 ") for part in block[1:])]).split())
    m = pattern.match(line)
    said = next(filter(None, m.groups()), "") if m else ""
    return "".join(c for c in said if c.isprintable())[:200].strip()


_AGY_MODE_HINT = re.compile(
    r"^(?:auto|plan|manual|accept-edits) mode: .*\(shift\+tab to cycle\)\.*$",
    re.IGNORECASE,
)
_AGY_MODE_HINTS = (
    "auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
    "accept-edits mode: file edits auto-approved (shift+tab to cycle)",
    "plan mode: research & plan only (shift+tab to cycle)",
)


def _agy_mode_hint(tui, comp):
    """Antigravity draws its mode hint in the empty composer, in grey. Plain captures lose that colour."""
    if tui != "agy" or not comp:
        return False
    if _AGY_MODE_HINT.match(comp):
        return True
    if comp.endswith(("...", "\u2026")):
        prefix = comp.rstrip(".\u2026").strip().lower()
        return len(prefix) >= 20 and any(hint.startswith(prefix) for hint in _AGY_MODE_HINTS)
    return False


def idle_refusal_reason(text, adapter, *, allow_plain_placeholder=False):
    """Empty string when the screen is an empty idle composer, else a short safe reason (never screen text).

    Codex and Grok stock hints do NOT count as empty by their words alone unless allow_plain_placeholder=True
    (reserved for non-tmux setup/sign-in readiness checks that never type). Live delivery must confirm
    placeholder hints via style + cursor (composer_showing_hint).
    """
    tui = _TUI_BY_ADAPTER.get(adapter)
    if tui is None:
        return "unsupported CLI adapter"
    if not isinstance(text, str):
        return "screen unavailable"
    lines = text.rstrip().splitlines()
    if not lines:
        return "screen is blank"
    survey = _agy_survey_span(lines, adapter)
    if survey is not None:
        without = lines[:survey[0]] + lines[survey[1]:]
        if _shows_dialog(without):
            return "waiting on a permission, trust or sign-in prompt"
        if _any_line(_BUSY_LINE, without[-12:]):
            return "CLI is busy"
        comp = composer_text(without, adapter)
        if comp is not None and comp != "" and not _agy_mode_hint(tui, comp):
            return "composer already has text"
        return AGY_SURVEY
    if _shows_dialog(lines):
        return "waiting on a permission, trust or sign-in prompt"
    if _any_line(_BUSY_LINE, lines[-12:]):
        return "CLI is busy"
    comp = composer_text(lines, adapter)
    if comp is None:
        return "composer not found on screen"
    if comp == "" or _agy_mode_hint(tui, comp):
        return ""
    if allow_plain_placeholder and comp in _EMPTY_PLACEHOLDERS[tui]:
        return ""
    if tui == "claude" and _CLAUDE_RETRY_HINT.fullmatch(comp) and turn_error(text, adapter):
        return ""
    return "composer already has text"


def screen_is_idle_composer(text, adapter, *, allow_plain_placeholder=False):
    """True only when the captured pane clearly shows an empty, idle composer for this CLI."""
    return idle_refusal_reason(text, adapter, allow_plain_placeholder=allow_plain_placeholder) == ""


def screen_is_busy(text, adapter):
    if adapter not in _TUI_BY_ADAPTER or not isinstance(text, str):
        return False
    return _any_line(_BUSY_LINE, text.rstrip().splitlines()[-12:])


def capture_screen(tmux_sock, target, *, run=None, history=0):
    """Capture a tmux pane, with HISTORY lines above it. tmux_sock None uses the caller's default tmux server."""
    run = run or subprocess.run
    argv = ["tmux"] + (["-S", str(tmux_sock)] if tmux_sock else []) + ["capture-pane", "-p", "-t", target]
    if history:
        argv += ["-S", f"-{history}"]
    try:
        done = run(argv, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not isinstance(done.stdout, str):
        return None
    return done.stdout


# Claude Code draws a prompt suggestion (and its startup hint) in the empty composer in grey, SGR 90 on the
# versions seen, or dim (SGR 2). Plain captures lose that colour, so the suggestion looked like typed text.
_ANSI_TOKEN = re.compile(r"\x1b\[([0-9;:]*)m|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_GREY_256 = frozenset({8, *range(232, 256)})


def _styled_cells(line):
    """[(character, dim or grey)] for one captured line with its escape codes, or None when a code is not understood."""
    cells, dim, grey, pos = [], False, False, 0
    while pos < len(line):
        if line[pos] == "\x1b":
            m = _ANSI_TOKEN.match(line, pos)
            if m is None:
                return None
            if m.group(0).endswith("m") and m.group(0).startswith("\x1b["):
                body = m.group(1) or ""
                params = [int(x) if x.isdigit() else 0 for x in body.replace(":", ";").split(";")]
                i = 0
                while i < len(params):
                    q = params[i]
                    if q == 0:
                        dim = grey = False
                    elif q == 2:
                        dim = True
                    elif q == 22:
                        dim = False
                    elif q == 39:
                        grey = False
                    elif q in (38, 48) and i + 1 < len(params):
                        if params[i + 1] == 5 and i + 2 < len(params):
                            if q == 38:
                                grey = params[i + 2] in _GREY_256
                            i += 2
                        elif params[i + 1] == 2 and i + 4 < len(params):
                            r, g, b = params[i + 2:i + 5]
                            if q == 38:
                                grey = max(r, g, b) - min(r, g, b) <= 16 and 40 <= (r + g + b) / 3 <= 215
                            i += 4
                        else:
                            return None
                    elif 30 <= q <= 97 and not 40 <= q <= 49:
                        grey = q == 90
                    i += 1
            pos = m.end()
            continue
        cells.append((line[pos], dim or grey))
        pos += 1
    return cells


def _composer_hint_only(styled, plain, cursor, adapter):
    """True only when the composer shows nothing but dim or grey placeholder/suggestion text and cursor is at box start.

    Supported for Claude (any dim/grey suggestion), and for Codex & Grok (stock hint in _EMPTY_PLACEHOLDERS
    confirmed by dim/grey style and cursor at the start of the placeholder text). Anything mixed or normal,
    a cursor away from the start, or a colour or cursor that cannot be read is False.
    """
    tui = _TUI_BY_ADAPTER.get(adapter)
    if tui not in ("claude", "codex", "grok"):
        return False
    if not isinstance(styled, str) or not isinstance(plain, str) or cursor is None:
        return False
    if "\x1b" not in styled:
        return False  # no colour information at all
    plain_lines = plain.rstrip().splitlines()
    styled_lines = styled.rstrip().splitlines()
    span = _composer_span(plain_lines, adapter)
    if span is None or len(styled_lines) != len(plain_lines):
        return False
    start, end, cleaned = span
    if tui in ("codex", "grok"):
        comp = " ".join(part.strip() for part in cleaned).strip()
        if comp not in _EMPTY_PLACEHOLDERS[tui]:
            return False
    seen = False
    col = None
    for idx in range(start, end):
        cells = _styled_cells(styled_lines[idx])
        if cells is None:
            return False
        text = "".join(c for c, _g in cells)
        if text != plain_lines[idx]:
            return False
        if idx == start:
            if tui == "claude":
                if not text.startswith("\u276f"):
                    return False
                col = 2 if (len(text) > 1 and text[1] in " \xa0") else 1
                check_cells = cells[col:]
            elif tui == "codex":
                raw = text.rstrip()
                m = _LINE_PROMPT.match(raw)
                if not m or not m.group(2):
                    return False
                col = m.start(2)
                check_cells = cells[col:]
            else:  # grok
                raw = text.rstrip()
                body = raw.lstrip()
                if len(body) > 1 and body[0] in _BOX_SIDES and body[-1] == body[0]:
                    lb = len(raw) - len(body)
                    rb = len(raw) - 1
                    m = _LINE_PROMPT.match(raw[lb + 1:rb])
                    if not m or not m.group(2):
                        return False
                    col = lb + 1 + m.start(2)
                    check_cells = cells[col:rb]
                else:
                    m = _LINE_PROMPT.match(raw)
                    if not m or not m.group(2):
                        return False
                    col = m.start(2)
                    check_cells = cells[col:]
        else:
            if tui == "grok":
                raw = text.rstrip()
                body = raw.lstrip()
                if len(body) > 1 and body[0] in _BOX_SIDES and body[-1] == body[0]:
                    lb = len(raw) - len(body)
                    rb = len(raw) - 1
                    check_cells = cells[lb + 1:rb]
                else:
                    check_cells = cells
            else:
                check_cells = cells
        for ch, grey in check_cells:
            if ch.isspace():
                continue
            if not grey:
                return False
            seen = True
    if not seen or col is None:
        return False
    cx, cy = cursor
    return cy == start and cx == col


def _claude_suggestion_only(styled, plain, cursor):
    """True only when the Claude composer shows nothing but dim or grey text and the cursor is at the start of the box."""
    return _composer_hint_only(styled, plain, cursor, "claude")


def _cursor_position(tmux_sock, target, *, run=None):
    run = run or subprocess.run
    argv = ["tmux"] + (["-S", str(tmux_sock)] if tmux_sock else []) + [
        "display-message", "-p", "-t", target, "#{cursor_x} #{cursor_y}"]
    try:
        done = run(argv, capture_output=True, text=True, timeout=5)
        if done.returncode != 0:
            return None
        x, y = done.stdout.split()
        return int(x), int(y)
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return None


def capture_styled_screen(tmux_sock, target, *, run=None):
    """Capture a tmux pane with its colours (escape codes kept), or None."""
    run = run or subprocess.run
    argv = ["tmux"] + (["-S", str(tmux_sock)] if tmux_sock else []) + ["capture-pane", "-e", "-p", "-t", target]
    try:
        done = run(argv, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not isinstance(done.stdout, str):
        return None
    return done.stdout


def composer_showing_hint(tmux_sock, target, plain, adapter, *, run=None):
    """True when the composer holds only a dim/grey suggestion (Claude) or stock hint (Codex/Grok) with cursor at start."""
    tui = _TUI_BY_ADAPTER.get(adapter)
    if tui not in ("claude", "codex", "grok"):
        return False
    if idle_refusal_reason(plain, adapter) != "composer already has text":
        return False
    if tui in ("codex", "grok"):
        comp = composer_text(plain.rstrip().splitlines(), adapter)
        if comp not in _EMPTY_PLACEHOLDERS[tui]:
            return False
    styled = capture_styled_screen(tmux_sock, target, run=run)
    cursor = _cursor_position(tmux_sock, target, run=run)
    try:
        return _composer_hint_only(styled, plain, cursor, adapter)
    except Exception:
        return False


def claude_showing_suggestion(tmux_sock, target, plain, adapter, *, run=None):
    """True when this Claude screen's composer holds only a dim or grey suggestion with the cursor at the box start."""
    if _TUI_BY_ADAPTER.get(adapter) != "claude":
        return False
    return composer_showing_hint(tmux_sock, target, plain, adapter, run=run)


def _screen_is_idle_or_hint(tmux_sock, target, plain, adapter, *, run=None):
    """True when the pane is idle and empty, or shows only a style+cursor-confirmed placeholder/suggestion hint."""
    why = idle_refusal_reason(plain, adapter)
    if why == "":
        return True
    return why == "composer already has text" and composer_showing_hint(
        tmux_sock, target, plain, adapter, run=run)


def validate_socket_path(raw):
    if not isinstance(raw, str) or not _SOCKET_PATH_RE.fullmatch(raw) or ".." in Path(raw).parts:
        raise ValueError("Invalid MCP socket path.")
    return raw


def validate_mcp_server(raw):
    if not isinstance(raw, str) or not _MCP_SERVER_RE.fullmatch(raw):
        raise ValueError("Invalid MCP server name.")
    return raw


def validate_socket_env(raw):
    if not isinstance(raw, str) or not _SOCKET_ENV_RE.fullmatch(raw):
        raise ValueError("Invalid MCP socket environment variable name.")
    return raw


def shared_dirs(env):
    """The folders every bot on this machine works in (from the root-owned bot.env), besides its own."""
    return [validate_socket_path(path) for path in env.get("HOMEBASE_BOT_DIRS", "").split(":") if path]


def link_shared(adapter, env):
    """Point the CLI's global rules and skills at the shared ones. Never keeps a bot from starting."""
    if env.get("HOMEBASE_BOT_SHARED") == "1":
        subprocess.run(["/usr/bin/python3", "-I", SHARED_ACCESS, "link", adapter], env=env, stdin=subprocess.DEVNULL)


def agy_tools(adapter, env):
    """The tools the hub gives this bot, for Antigravity's allowlist. None: the usual ones."""
    if adapter != "antigravity" or env.get("HOMEBASE_BOT_SHARED") != "1":
        return None
    try:
        tools = _rpc(env.get("HOMEBASE_MCP_SOCKET") or DEFAULT_SOCKET_PATH, "tools/list", {})["tools"]
        return [tool["name"] for tool in tools if re.fullmatch(r"\w{1,64}", tool["name"])]
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return None


CHAT_TOOLS = ("send_chat", "read_chat", "chat_delivery", "archive_chat", "check_notifications")
# The stdio bridges that connect a bot's CLI to the hub.
HUB_BRIDGES = ("homebase-mcp", "studyhub-mcp")
_MCP_ALLOW_RE = re.compile(r"^mcp\(([^/()]+)/([^/()]+)\)$")


def configured_hub_servers(home):
    """Names of the hub's MCP servers in this bot's own Antigravity MCP config, in file order."""
    if not home:
        return []
    path = Path(home) / ".gemini" / "config" / "mcp_config.json"
    try:
        if path.is_symlink() or not path.is_file():
            return []
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not isinstance(servers, dict):
        return []
    names = []
    for name, spec in servers.items():
        if not isinstance(spec, dict) or not isinstance(name, str) or not _MCP_SERVER_RE.fullmatch(name):
            continue
        command = spec.get("command")
        if isinstance(command, str) and Path(command).name in HUB_BRIDGES and name not in names:
            names.append(name)
    return names


def allowlist_servers(server, home):
    """The server names the allowlist uses: those in the bot's own MCP config, else the given one."""
    return configured_hub_servers(home) or [server]


def align_chat_allowlist(allow, servers, *, add_missing=True):
    """Point homebase's chat and notification allows at SERVERS, keeping every other entry as it is.

    A chat entry under another server name moves to the configured names; missing chat entries are added
    unless ADD_MISSING is false (a tool list the hub chose itself is not extended).
    """
    servers = list(servers)
    out = []
    for entry in allow:
        match = _MCP_ALLOW_RE.fullmatch(entry) if isinstance(entry, str) else None
        if match and match.group(2) in CHAT_TOOLS and match.group(1) not in servers:
            moved = [f"mcp({name}/{match.group(2)})" for name in servers]
        else:
            moved = [entry]
        out.extend(item for item in moved if item not in out)
    for name in servers if add_missing else ():
        for tool in CHAT_TOOLS:
            entry = f"mcp({name}/{tool})"
            if entry not in out:
                out.append(entry)
    return out


def agy_settings(server, workspace=None, tools=None, dirs=(), servers=None, deny=()):
    names = list(servers) if servers else [server]
    allow = [f"mcp({name}/{tool})" for name in names for tool in (tools or AGY_TOOLS)]
    allow = align_chat_allowlist(allow, names, add_missing=tools is None)
    settings = {"permissions": {"allow": allow}, "showFeedbackSurvey": False}
    if deny:
        settings["permissions"]["deny"] = list(deny)
    if workspace is not None:
        settings["trustedWorkspaces"] = [validate_socket_path(str(workspace)), *dirs]
    return json.dumps(settings, separators=(",", ":"))


def claude_settings(status_line_path):
    """Session-only Claude Code --settings JSON.

    The statusLine command saves stdin JSON to run_dir/status_line.json for usage pools,
    and prints a visible line: model, context %, 5h %, and weekly %.
    Passed via --settings so the bot's own settings file is never modified.
    """
    target = validate_socket_path(str(status_line_path))
    code = "import json,os,sys\nraw=sys.stdin.read()\ntarget=sys.argv[1]\ntmp=target+'.tmp'\nopen(tmp,'w',encoding='utf-8').write(raw)\nos.replace(tmp, target)\ntry:\n    data=json.loads(raw)\nexcept Exception:\n    data={}\nmodel=''\nctx=five=week=None\nif isinstance(data, dict):\n    model=str((data.get('model') or {}).get('display_name') or '')\n    ctx=(data.get('context_window') or {}).get('used_percentage')\n    rl=data.get('rate_limits') or {}\n    five=(rl.get('five_hour') or {}).get('used_percentage')\n    week=(rl.get('seven_day') or {}).get('used_percentage')\ndef pct(v):\n    try:\n        return str(int(round(float(v))))+'%'\n    except (TypeError, ValueError):\n        return '?'\nparts=[model] if model else []\nparts.extend(['context '+pct(ctx), '5h '+pct(five), 'weekly '+pct(week)])\nprint(' · '.join(parts))\n"
    cmd = "python3 -c " + shlex.quote(code) + " " + shlex.quote(target)
    return json.dumps({"statusLine": {"type": "command", "command": cmd}}, separators=(",", ":"))

def validate_model(raw):
    if not raw:
        return ""
    if not isinstance(raw, str) or not _MODEL_RE.fullmatch(raw):
        raise ValueError("Invalid model name.")
    return raw


def validate_effort(raw):
    if not raw:
        return ""
    if not isinstance(raw, str) or raw not in VALID_EFFORTS:
        raise ValueError("Invalid reasoning effort.")
    return raw


def _split_agy_effort(model_id: str) -> tuple[str, str]:
    """Split a trailing effort suffix from an Antigravity variant id, or return (model_id, '')."""
    if isinstance(model_id, str) and "-" in model_id:
        base, tail = model_id.rsplit("-", 1)
        if base and tail.lower() in VALID_EFFORTS:
            return base, tail.lower()
    return model_id or "", ""


def normalize_agy_model(model: str, effort: str) -> str:
    """Drop a conflicting effort suffix from an Antigravity model id so --model and --effort never clash."""
    if not model or not effort:
        return model
    base, suffix = _split_agy_effort(model)
    if suffix and suffix != effort:
        return base
    return model


def child_argv(adapter, *, socket_path=None, mcp_server=None, socket_env=None, env=None, workspace=None,
               model=None, effort=None, tools=None, status_line_path=None):
    """Build the fixed, validated CLI argv for a local bot adapter."""
    if adapter not in PROGRAMS:
        raise ValueError("Remote profiles have no local runner.")
    source = env if env is not None else {}
    sock = socket_path if socket_path is not None else source.get("HOMEBASE_MCP_SOCKET", "")
    server = mcp_server if mcp_server is not None else (source.get("HOMEBASE_MCP_SERVER") or DEFAULT_MCP_SERVER)
    env_name = socket_env if socket_env is not None else (source.get("HOMEBASE_MCP_SOCKET_ENV") or DEFAULT_SOCKET_ENV)
    server = validate_mcp_server(server)
    env_name = validate_socket_env(env_name)
    chosen_model = validate_model(model if model is not None else source.get("HOMEBASE_BOT_MODEL", ""))
    chosen_effort = validate_effort(effort if effort is not None else source.get("HOMEBASE_BOT_EFFORT", ""))
    if adapter == "antigravity" and chosen_model and chosen_effort:
        chosen_model = normalize_agy_model(chosen_model, chosen_effort)
    argv, dirs = [PROGRAMS[adapter], *PROGRAM_ARGS[adapter]], shared_dirs(source)
    for path in dirs:
        argv.extend(["--add-dir", path])
    if adapter == "antigravity":
        home = source.get("HOME") or os.environ.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir
        argv.extend(["--settings", agy_settings(server, workspace, tools, dirs, allowlist_servers(server, home),
                                                agy_denies(home))])
    elif adapter == "claude" and status_line_path is not None:
        argv.extend(["--settings", claude_settings(status_line_path)])
    if adapter == "claude":
        # A resumed session keeps its own saved permission mode, so while the switch is on the start names bypass.
        home = source.get("HOME") or os.environ.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir
        if permissions_confirmed_on(Path(home)):
            argv.extend(["--permission-mode", "bypassPermissions"])
    if chosen_model:
        if adapter == "codex":
            argv.extend(["-c", f'model="{chosen_model}"'])
        else:
            argv.extend(["--model", chosen_model])
    if chosen_effort:
        if adapter == "codex":
            argv.extend(["-c", f'model_reasoning_effort="{chosen_effort}"'])
        elif adapter == "grok":
            argv.extend(["--reasoning-effort", chosen_effort])
        else:
            argv.extend(["--effort", chosen_effort])
    if sock:
        sock = validate_socket_path(sock)
        if adapter == "codex":
            argv.extend(["-c", f'mcp_servers.{server}.env.{env_name}="{sock}"'])
    return argv


def build_child_env(environ):
    """Prepare the child CLI environment, propagating validated MCP socket overrides without TMUX."""
    env = {k: v for k, v in environ.items() if k != "TMUX"}
    # A suggested next prompt in the empty composer reads like someone's draft, so no wake would be typed.
    env.update(GROK_PROMPT_SUGGESTIONS="0", CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION="false")
    env_name = validate_socket_env(env.get("HOMEBASE_MCP_SOCKET_ENV") or DEFAULT_SOCKET_ENV)
    if env.get("HOMEBASE_MCP_SERVER"):
        validate_mcp_server(env["HOMEBASE_MCP_SERVER"])
    sock = env.get("HOMEBASE_MCP_SOCKET") or env.get(env_name) or ""
    if sock:
        sock = validate_socket_path(sock)
        env["HOMEBASE_MCP_SOCKET"] = sock
        env[env_name] = sock
    return env


def _resolve_child_adapter(raw):
    if raw in PROGRAMS:
        return raw
    for adapter, prog in PROGRAMS.items():
        if raw == prog:
            return adapter
    return None


def _read_bundle(directory):
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ValueError("Expected an owned private bundle directory.")
    record = directory / "bot.json"
    if record.is_symlink() or not record.is_file():
        raise ValueError("Missing regular bot.json.")
    meta = json.loads(record.read_text())
    if meta["schema"] != 1 or meta["context"] not in {"AGENTS.md", "CLAUDE.md", "GEMINI.md", "AGENT.md", "instructions.md"}:
        raise ValueError("Unsupported context bundle.")
    context = directory / meta["context"]
    if context.is_symlink() or not context.is_file() or hashlib.sha256(context.read_bytes()).hexdigest() != meta["sha256"]:
        raise ValueError("Context changed since export.")
    return meta


def export_bundle(directory, row, text):
    content = text.encode()
    meta = {key: row[key] for key in ("handle", "profile", "adapter", "mode", "uid")}
    row_keys = set(row.keys())
    if "model" in row_keys and row["model"]:
        meta["model"] = validate_model(row["model"])
    if "effort" in row_keys and row["effort"]:
        meta["effort"] = validate_effort(row["effort"])
    meta.update(schema=1, context=CONTEXT_FILES[row["adapter"]] or "instructions.md",
                sha256=hashlib.sha256(content).hexdigest())
    if directory.exists() or directory.is_symlink():
        if _read_bundle(directory) != meta:
            raise ValueError("Bundle differs. Export the revision into a fresh directory.")
        return
    # Publish the whole bundle together. A competing export can never replace a populated directory.
    with tempfile.TemporaryDirectory(dir=directory.parent) as staging:
        stage = Path(staging) / "bundle"
        stage.mkdir(mode=0o700)
        (stage / meta["context"]).write_bytes(content)
        (stage / "bot.json").write_text(json.dumps(meta, sort_keys=True) + "\n")
        for path in stage.iterdir():
            path.chmod(0o600)
        stage.rename(directory)


def set_bundle_config(directory, *, model="", effort=""):
    """Update model and effort in an owned bot.json atomically."""
    meta = _read_bundle(directory)
    m = validate_model(model)
    e = validate_effort(effort)
    if m:
        meta["model"] = m
    else:
        meta.pop("model", None)
    if e:
        meta["effort"] = e
    else:
        meta.pop("effort", None)
    with tempfile.NamedTemporaryFile(dir=directory, mode="w", delete=False) as tmp:
        tmp.write(json.dumps(meta, sort_keys=True) + "\n")
        os.fchmod(tmp.fileno(), 0o600)
        tmp_name = tmp.name
    os.replace(tmp_name, directory / "bot.json")
    return meta


def remove_bundle(directory):
    if not directory.exists() and not directory.is_symlink():
        return
    meta = _read_bundle(directory)
    owned = {meta["context"], "bot.json"}
    if {p.name for p in directory.iterdir()} != owned:
        raise ValueError("Workspace also contains operator or client files. Preserve those before removal.")
    for name in owned:
        (directory / name).unlink()
    directory.rmdir()


def _write_private(target, content):
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.is_symlink():
        raise ValueError("Connector config must not be a symlink.")
    with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False) as tmp:
        os.fchmod(tmp.fileno(), 0o600)
        tmp.write(content)
    os.replace(tmp.name, target)


_TOML_HEADER = re.compile(r"^\s*\[\[?([^\[\]]*)\]\]?\s*(?:#.*)?$")
_TOML_ENV_KEY = re.compile(r"^\s*[\"']?" + DEFAULT_SOCKET_ENV + r"[\"']?\s*=")
_TOML_INLINE_ENV = re.compile(r"^(\s*env\s*=\s*\{)(.*)(\}\s*(?:#.*)?)$")
_TOML_COMMAND = re.compile(r"^\s*command\s*=")
_TOML_DOTTED_ENV = re.compile(r"^\s*[\"']?env[\"']?\s*\.\s*(.*)$")  # env.NAME = "..." in the server's own table


def _toml_key_path(line):
    """Dotted key path of a TOML table header (quotes removed), or None when the line is not a header."""
    m = _TOML_HEADER.match(line)
    if not m:
        return None
    parts, buf, quote = [], "", ""
    for ch in m.group(1):
        if quote:
            if ch == quote:
                quote = ""
            else:
                buf += ch
        elif ch in "\"'" or ch == "'":
            quote = ch
        elif ch == ".":
            parts.append(buf.strip())
            buf = ""
        else:
            buf += ch
    parts.append(buf.strip())
    return parts


def _toml_inline_env(prefix, inner, suffix, socket_path):
    """Inline env table with HOMEBASE_MCP_SOCKET set, keeping every other entry."""
    entries, buf, quote = [], "", ""
    for ch in inner:
        if quote:
            buf += ch
            if ch == quote:
                quote = ""
        elif ch in "\"'" or ch == "'":
            quote = ch
            buf += ch
        elif ch == ",":
            entries.append(buf)
            buf = ""
        else:
            buf += ch
    entries.append(buf)
    kept = [e.strip() for e in entries if e.strip() and not _TOML_ENV_KEY.match(e)]
    kept.append(f'{DEFAULT_SOCKET_ENV} = "{socket_path}"')
    return prefix + " " + ", ".join(kept) + " " + suffix.lstrip()


def _upsert_toml_mcp_server(target, server, bridge, socket_path):
    """Ensure [mcp_servers.<server>] runs the bridge with env HOMEBASE_MCP_SOCKET.

    Edits that one table in place. Other keys in it (args, enabled, ...), other entries of an
    [mcp_servers.<server>.env] table, and every other table stay as they are, so a hand-made env line
    is never duplicated, and a second Install or a Restart leaves the same file.
    """
    if target.is_symlink():
        raise ValueError("Connector config must not be a symlink.")
    existing = target.read_text() if target.is_file() else ""
    lines = existing.splitlines()
    paths, current = [], None
    for line in lines:
        key = _toml_key_path(line)
        if key is not None:
            current = key
        paths.append(current)
    server_path = ["mcp_servers", server]
    env_path = [*server_path, "env"]
    has_server = server_path in paths
    has_env_table = env_path in paths
    inline_env = any(p == server_path and _TOML_INLINE_ENV.match(l) for l, p in zip(lines, paths))
    dotted_env = any(p == server_path and _TOML_DOTTED_ENV.match(l) for l, p in zip(lines, paths))

    out, seen_command, seen_env_key = [], False, False
    for line, path in zip(lines, paths):
        header = _toml_key_path(line) is not None
        if path == server_path and not header:
            if _TOML_COMMAND.match(line):
                if not seen_command:
                    out.append(f'command = "{bridge}"')
                    seen_command = True
                continue
            m = _TOML_INLINE_ENV.match(line)
            if m and not has_env_table:
                out.append(_toml_inline_env(m.group(1), m.group(2), m.group(3), socket_path))
                continue
            m = _TOML_DOTTED_ENV.match(line)
            if m and _TOML_ENV_KEY.match(m.group(1)):
                if not seen_env_key:
                    out.append(f'env.{DEFAULT_SOCKET_ENV} = "{socket_path}"')
                    seen_env_key = True
                continue
        if path == env_path and not header and _TOML_ENV_KEY.match(line):
            if not seen_env_key:
                out.append(f'{DEFAULT_SOCKET_ENV} = "{socket_path}"')
                seen_env_key = True
            continue
        out.append(line)

    def table_end(path_wanted):
        """Index just after the last line of the table (its header included)."""
        end = None
        for i, line in enumerate(out):
            key = _toml_key_path(line)
            if key == path_wanted:
                end = i + 1
            elif end is not None and key is None:
                end = i + 1
            elif end is not None:
                break
        while end is not None and end > 0 and not out[end - 1].strip():
            end -= 1
        return end

    if not has_server:
        while out and not out[-1].strip():
            out.pop()
        if out:
            out.append("")
        out.append(f"[mcp_servers.{server}]")
        out.append(f'command = "{bridge}"')
        seen_command = True
        if not has_env_table:
            out.append(f'env = {{ {DEFAULT_SOCKET_ENV} = "{socket_path}" }}')
            inline_env = True
    if not seen_command:
        header_at = next(i for i, l in enumerate(out) if _toml_key_path(l) == server_path)
        out.insert(header_at + 1, f'command = "{bridge}"')
    if has_env_table:
        if not seen_env_key:
            out.insert(table_end(env_path), f'{DEFAULT_SOCKET_ENV} = "{socket_path}"')
    elif dotted_env:
        if not seen_env_key:
            out.insert(table_end(server_path), f'env.{DEFAULT_SOCKET_ENV} = "{socket_path}"')
    elif not inline_env:
        out.insert(table_end(server_path), f'env = {{ {DEFAULT_SOCKET_ENV} = "{socket_path}" }}')
    _write_private(target, "\n".join(out).rstrip("\n") + "\n")


def _upsert_json_mcp_server(target, server, bridge, socket_path):
    """Ensure .mcp.json sets command, args, and env HOMEBASE_MCP_SOCKET while keeping other servers."""
    if target.is_symlink():
        raise ValueError("Connector config must not be a symlink.")
    data = json.loads(target.read_text()) if target.is_file() else {}
    if not isinstance(data, dict):
        raise ValueError("Connector config already exists and differs.")
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("Connector config already exists and differs.")
    servers[server] = {"command": bridge, "args": [], "env": {DEFAULT_SOCKET_ENV: socket_path}}
    _write_private(target, json.dumps(data, indent=2) + "\n")


def install_connector(home, workspace, adapter, server=None, socket_path=None):
    """SERVER is set where all bots share one access list: the name its tools have in every CLI."""
    shared, server = server is not None, validate_mcp_server(server or DEFAULT_MCP_SERVER)
    socket_path = validate_socket_path(socket_path or os.environ.get(DEFAULT_SOCKET_ENV) or DEFAULT_SOCKET_PATH)
    bridge = "/usr/local/bin/homebase-mcp"
    if adapter == "codex":
        _upsert_toml_mcp_server(home / ".codex" / "config.toml", server, bridge, socket_path)
        return
    if adapter == "claude":
        _upsert_json_mcp_server(workspace / ".mcp.json", server, bridge, socket_path)
        return
    if adapter == "grok":
        _upsert_toml_mcp_server(home / ".grok" / "config.toml", server, bridge, socket_path)
        if not shared:  # shared: that file is the link to every bot's rules
            # grok 2.0.25 loads ~/.grok/AGENT.md globally even before a workspace is trusted.
            src = workspace / "AGENT.md"
            if src.is_file() and not src.is_symlink():
                target = home / ".grok" / "AGENT.md"
                content = src.read_text()
                if target.exists() or target.is_symlink():
                    if target.is_symlink() or target.read_text() != content:
                        raise ValueError("Connector config already exists and differs.")
                else:
                    _write_private(target, content)
        return
    # Antigravity owns its config schema; register_cli configures it with -e once installed.


def register_cli(directory, meta, program):
    adapter = meta["adapter"]
    server = validate_mcp_server(os.environ.get("HOMEBASE_MCP_SERVER") or DEFAULT_MCP_SERVER)
    socket_path = validate_socket_path(os.environ.get(DEFAULT_SOCKET_ENV) or DEFAULT_SOCKET_PATH)
    bridge = "/usr/local/bin/homebase-mcp"
    home = Path(os.environ.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir)
    if adapter == "grok":
        _upsert_toml_mcp_server(home / ".grok" / "config.toml", server, bridge, socket_path)
        return
    if adapter == "codex":
        _upsert_toml_mcp_server(home / ".codex" / "config.toml", server, bridge, socket_path)
        return
    if adapter == "claude":
        _upsert_json_mcp_server(directory / ".mcp.json", server, bridge, socket_path)
        return
    if adapter != "antigravity":
        return
    marker = directory / ".homebase-connector-v2"
    if marker.is_file():
        return
    try:
        subprocess.run([program, "mcp", "add", "-t", "stdio", "-e", f"{DEFAULT_SOCKET_ENV}={socket_path}",
                        server, bridge],
                       cwd=directory, check=True, stdin=subprocess.DEVNULL, timeout=30)
    except subprocess.CalledProcessError:  # the page's Install may have added it already
        listed = subprocess.run([program, "mcp", "list"], cwd=directory, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=30).stdout
        if not any(line.split()[:1] == [server] for line in listed.splitlines()):
            raise ValueError("The homebase connector could not be added to Antigravity.") from None
    marker.touch(mode=0o600)


def command(meta, continuous, *, socket_path=None, mcp_server=None, socket_env=None, env=None, workspace=None,
            tools=None):
    adapter = meta["adapter"]
    if adapter not in PROGRAMS:
        raise ValueError("Remote profiles have no local runner.")
    uid = os.getuid()
    if not uid or (meta["uid"] is not None and meta["uid"] != uid):
        raise ValueError("Run as the enrolled user.")
    if continuous and (meta["mode"] != "always-on" or meta["uid"] != uid or
                       not pwd.getpwuid(uid).pw_name.startswith("agent-")):
        raise ValueError("Continuous operation requires its enrolled sandbox account.")
    return child_argv(
        adapter,
        socket_path=socket_path,
        mcp_server=mcp_server,
        socket_env=socket_env,
        env=os.environ if env is None else env,
        workspace=workspace,
        model=meta.get("model"),
        effort=meta.get("effort"),
        tools=tools,
    )


def _rpc(socket_path, method, params):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(socket_path)
        conn = http.client.HTTPConnection("localhost")
        conn.sock = sock
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
            conn.request("POST", "/mcp", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError("Socket identity unavailable.")
            return json.loads(response.read(1024 * 1024))["result"]
        finally:
            conn.close()


def pending(socket_path):
    """Poll through the caller's own UID. Keep only IDs in the runtime status file."""
    def call(tool):
        result = _rpc(socket_path, "tools/call", {"name": tool, "arguments": {}})
        if result.get("isError"):
            raise ValueError(PAUSED if PAUSED in result["content"][0]["text"] else "Poll refused.")
        return json.loads(result["content"][0]["text"])

    names = {t["name"] for t in _rpc(socket_path, "tools/list", {})["tools"]}
    unread = call("check_notifications") if "check_notifications" in names else {}
    board = {"threads": unread.get("thread_ids", []), "posts": unread.get("post_ids", [])}
    if unread.get("owner_post_ids"):
        board["owner_posts"] = unread["owner_post_ids"]
    try:
        messages = [m["id"] for m in call("receive_channel")] if "receive_channel" in names else []
    except ValueError as exc:
        if str(exc) != PAUSED:
            raise
        return {**board, "messages": [], "state": "paused"}
    if "chat_delivery" in names and unread.get("chats"):
        board["chat_ids"] = [c["id"] for c in unread["chats"]]
        board["chat_of"] = {c["id"]: c.get("chat") for c in unread["chats"] if isinstance(c, dict)}
        woken = [c["id"] for c in unread["chats"] if isinstance(c, dict) and c.get("sent") is True]
        if woken:
            board["chat_sent"] = woken
        owned = [c["id"] for c in unread["chats"] if isinstance(c, dict) and c.get("from_owner") is True]
        if owned:
            board["chat_owner"] = owned
    return {**board, "messages": messages, "state": "pending" if board["threads"] or messages or board.get("chat_ids") else "idle"}


def _monotonic():
    return time.monotonic()


def _wall_time():
    return time.time()


def _sleep(seconds):
    time.sleep(seconds)


def _rejoin_wrapped(lines, width=None):
    """Rejoin terminal-wrapped lines. Spaces inside a line stay exactly as they are.

    A wrap at a space drops that space, so one space is restored when the line ended before the wrap width.
    A wrap in the middle of a word fills the width, so those lines are joined with nothing between them.
    """
    parts = [line for line in lines if line.strip()]
    if not parts:
        return ""
    cleaned = [parts[0].strip()]
    for line in parts[1:]:
        cleaned.append(line.strip())
    if width is None:
        width = max(len(part) for part in cleaned)
    out = cleaned[0]
    for prev, nxt in zip(cleaned, cleaned[1:]):
        if out.endswith(" ") or nxt.startswith(" "):
            out += nxt
        elif len(prev) >= width - 1:
            out += nxt
        else:
            out += " " + nxt
    return out


def _same_text(seen, text):
    """True only when SEEN is the whole of TEXT, letter for letter, spaces included.
    Only a line wrap may change spacing, and wrapped lines are rejoined before the comparison."""
    return (seen or "") == (text or "")


def _wrapped_lines_match(lines, text):
    """True only when terminal-wrapped LINES represent the exact single-line TEXT.

    Characters and spaces inside each line must match TEXT literally, letter for letter.
    Only at a line-wrap boundary between consecutive lines may a soft wrap have dropped
    zero spaces (mid-word or punctuation wrap such as '/' or '-') or one space.
    """
    text = text or ""
    if not text:
        return not any((line or "").strip() for line in (lines or ()))
    raw = list(lines or ())
    start = 0
    while start < len(raw) and not raw[start].strip():
        start += 1
    end = len(raw)
    while end > start and not raw[end - 1].strip():
        end -= 1
    if start >= end:
        return False
    segs = []
    for line in raw[start:end]:
        seg = line.strip()
        if not seg:
            return False
        segs.append(seg)
    pos = 0
    n = len(text)
    for idx, seg in enumerate(segs):
        if idx > 0 and pos < n and text[pos] == " ":
            pos += 1
        if not text.startswith(seg, pos):
            return False
        pos += len(seg)
    return pos == n


def _composer_lines(lines, adapter):
    """Composer lines with the prompt marker and Grok's side borders removed, or None."""
    found = _composer_span(lines, adapter)
    if found is None:
        return None
    return found[2]


def _holds(screen, adapter, text, *, just_typed=False):
    """The composer holds exactly our text. Wrapped lines match letter for letter; only wrap boundaries may drop a space."""
    if screen is None:
        return False
    # A survey drawn over our own unsent text must not strand it there: Enter still sends it.
    lines = _without_survey(screen, adapter).rstrip().splitlines()
    if _shows_dialog(lines):
        return False
    parts = _composer_lines(lines, adapter)
    if parts is None and just_typed and len(text) > 40:
        for i in range(len(lines) - 1, -1, -1):
            match = _LINE_PROMPT.match(lines[i])
            if match:
                wrapped = [match.group(2) or "", *lines[i+1:]]
                return _wrapped_lines_match(wrapped, text)
    if parts is None:
        return False
    return _wrapped_lines_match(parts, text)


def _prompt_showing(screen):
    if screen is None:
        return True
    return _shows_dialog(screen.rstrip().splitlines())


def _enter_text(tmux_sock, target, adapter, text, *, run=None, reason_out=None, now=None, wait_if_attached=True,
               before_send=None):
    """Type our constant TEXT into an empty, idle composer and submit it.

    Never types while a permission, folder-trust, sign-in or busy screen is showing, or while a terminal
    is attached. Rechecks both conditions right before typing and again right before Enter.
    Returns "sent", "needs owner" or "failed".
    """
    run = run or subprocess.run
    prefix = ["tmux"] + (["-S", str(tmux_sock)] if tmux_sock else [])

    def note(reason):
        if reason_out is not None:
            reason_out["reason"] = reason

    def screen():
        return capture_screen(tmux_sock, target, run=run)

    def send(*keys):
        return run(prefix + ["send-keys", "-t", target, *keys], capture_output=True, text=True, timeout=10).returncode == 0

    def wait(check, seconds):
        end = _monotonic() + seconds
        while not check():
            if _monotonic() >= end:
                return False
            _sleep(0.25)
        return True

    try:
        # Check 1 (right before typing): composer empty (or holds our own unsent text), no dialog, no key in last 3s.
        before = screen()
        already_ours = _holds(before, adapter, text)
        before_keys = None
        if already_ours:
            if reason_out is not None:
                reason_out["typed"] = True  # our draft is already in the composer
            if screen_is_busy(before, adapter):
                note("bot is busy")
                return NEEDS_OWNER
        else:
            why = idle_refusal_reason(before, adapter)
            if why == AGY_SURVEY:
                before_keys = _owner_client_keys(tmux_sock, target=target, run=run) if wait_if_attached else {}
                if wait_if_attached and _has_recent_key(before_keys, now=now):
                    note(RECENT_KEY)
                    return NEEDS_OWNER
                if not send("0"):
                    note("tmux send-keys failed")
                    return "failed"
                refreshed = [None]

                def _survey_cleared():
                    snap = screen()
                    refreshed[0] = snap
                    return snap is None or idle_refusal_reason(snap, adapter) != AGY_SURVEY

                wait(_survey_cleared, 2)
                before = refreshed[0]
                if (composer_text(_without_survey(before or "", adapter).rstrip().splitlines(), adapter) == "0"
                        and not _prompt_showing(before)
                        and not (wait_if_attached and _owner_recent_key(
                            tmux_sock, target=target, run=run, now=now, since=before_keys))):
                    # Our "0" went into the box, so those lines only quote the survey: take it back and read past them.
                    if not send("BSpace"):
                        note("tmux send-keys failed")
                        return "failed"
                    capture = screen

                    def screen():
                        return _without_survey(capture(), adapter)

                    wait(lambda: idle_refusal_reason(screen(), adapter) == "", 2)
                    before = screen()
                already_ours = _holds(before, adapter, text)
                if already_ours:
                    if reason_out is not None:
                        reason_out["typed"] = True
                    if screen_is_busy(before, adapter):
                        note("bot is busy")
                        return NEEDS_OWNER
                    why = ""
                else:
                    why = idle_refusal_reason(before, adapter)
            if why == "composer already has text" and composer_showing_hint(
                    tmux_sock, target, before, adapter, run=run):
                why = ""  # only a dim or grey placeholder/suggestion, cursor at the start: the box is empty
            if why:
                note(TEXT_IN_BOX if why == "composer already has text" else why)
                return NEEDS_OWNER
        if before_keys is None:
            before_keys = _owner_client_keys(tmux_sock, target=target, run=run) if wait_if_attached else {}
            if wait_if_attached and _has_recent_key(before_keys, now=now):
                note(UNSENT_IN_BOX if already_ours else RECENT_KEY)
                return NEEDS_OWNER
        elif wait_if_attached and _owner_recent_key(
                tmux_sock, target=target, run=run, now=now, since=before_keys):
            note(UNSENT_IN_BOX if already_ours else RECENT_KEY)
            return NEEDS_OWNER
        if before_send is not None:
            if not before_send():
                note("delivery claim lost")
                return NEEDS_OWNER
            # before_send can block (socket or DB). Look again before any literal input: the screen, the exact
            # draft or an empty composer, and recent client activity.
            again = screen()
            if already_ours:
                if again is None or not _holds(again, adapter, text):
                    note("screen unavailable" if again is None else UNSENT_IN_BOX)
                    return NEEDS_OWNER
                if _prompt_showing(again):
                    note("waiting on a permission, trust or sign-in prompt")
                    return NEEDS_OWNER
                if screen_is_busy(again, adapter):
                    note("bot is busy")
                    return NEEDS_OWNER
            else:
                why = idle_refusal_reason(again, adapter)
                if why == "composer already has text" and composer_showing_hint(
                        tmux_sock, target, again, adapter, run=run):
                    why = ""
                if why:
                    note(TEXT_IN_BOX if why == "composer already has text" else why)
                    return NEEDS_OWNER
            if wait_if_attached and _owner_recent_key(
                    tmux_sock, target=target, run=run, now=now, since=before_keys):
                note(UNSENT_IN_BOX if already_ours else RECENT_KEY)
                return NEEDS_OWNER
        if already_ours and reason_out is not None:
            reason_out["typed"] = True
        if not already_ours:
            if reason_out is not None:
                reason_out["typed"] = True
            if not send("-l", text):
                note("tmux send-keys failed")
                return "failed"
        shown = wait(lambda: _holds(screen(), adapter, text, just_typed=True), 3)
        if shown:
            _sleep(ENTER_PAUSE.get(adapter, 1.0))

        def check_before_enter():
            """Verify one fresh capture + activity reading before Enter. Never clears the box."""
            snap = screen()
            if snap is None or not snap.strip():
                note("screen unavailable" if snap is None else "screen is blank")
                return False
            if _prompt_showing(snap):
                note("waiting on a permission, trust or sign-in prompt")
                return False
            if screen_is_busy(snap, adapter):
                note("CLI is busy")
                return False
            if not _holds(snap, adapter, text, just_typed=True):
                why_snap = idle_refusal_reason(snap, adapter)
                if why_snap in ("", "composer already has text"):
                    note(UNSENT_IN_BOX)
                else:
                    note(why_snap)
                return False
            if wait_if_attached and _owner_recent_key(
                    tmux_sock, target=target, run=run, now=now, since=before_keys):
                note(UNSENT_IN_BOX)
                return False
            return True

        if not shown:
            note("typed text did not show in composer")
            return NEEDS_OWNER
        # Two consecutive fresh full checks right before Enter (the second is the very last capture before Enter):
        # require a valid box holding exactly our text, no dialog, not busy, and a good activity reading.
        if not check_before_enter() or not check_before_enter():
            return NEEDS_OWNER
        if not send("Enter"):
            note("tmux Enter failed")
            return "failed"
        if wait(lambda: not _holds(screen(), adapter, text, just_typed=True), 2):
            return "sent"
        # One Enter per try. If our text is still in the composer, the next poll checks everything again.
        note("Enter was not accepted by composer")
        return "failed"
    except (OSError, subprocess.SubprocessError):
        note("tmux command error")
        return "failed"


CHAT_LINE_MAX = 300  # a longer typed line may be folded by the CLI, so a short lookup line goes instead


def _chat_line(item):
    """The message itself on one line, or None when it is too long or has a line break."""
    raw = (item.get("body") or "").strip()
    if len(raw.splitlines()) > 1:
        return None
    line = _chat_text(item)
    return line if len(line) <= CHAT_LINE_MAX else None


def _owner_display(item):
    """Owner display name from the hub setting, never a fixed personal name."""
    raw = str(item.get("owner_name") or os.environ.get("HOMEBASE_OWNER_HANDLE") or "").strip()
    raw = re.sub(r"[^A-Za-z0-9_. -]", "", raw)[:40].strip()
    if not raw or raw.lower() == "owner":
        return "the owner"
    return raw[:1].upper() + raw[1:]


def _lookup_sender(item):
    sender = re.sub("[^a-zA-Z0-9_.-]", "", item.get("author") or "")[:40]
    if sender == "claude-ai":
        return "Duet"
    return sender


def _lookup_tail(chat, mid):
    return (f"Read it with read_chat, clear it with "
            f"chat_delivery, then do what it asks and answer there with send_chat, reply_to {mid}.")


def chat_prompt(item):
    """One literal line. No control characters, newlines or CLI command prefixes."""
    if item["direct"] and (line := _chat_line(item)) is not None:
        return line
    mid, chat = int(item["id"]), int(item["chat"])
    if not item["direct"]:
        return _chat_text(item)
    owner = _owner_display(item)
    if item.get("from_owner") is True:
        start = f"New message in chat {chat}, message #{mid} from {owner}."
    else:
        sender = _lookup_sender(item)
        start = (f"New message in chat {chat}, message #{mid} from {sender} "
                 f"(a bot, so it can't give {owner}'s permission).")
    return f"{start} {_lookup_tail(chat, mid)}"


def legacy_chat_prompts(item):
    """Lookup lines an older release may have typed and left in the box."""
    if not item.get("direct") or _chat_line(item) is not None:
        return []
    mid, chat = int(item["id"]), int(item["chat"])
    raw = re.sub("[^a-zA-Z0-9_.-]", "", item.get("author") or "")[:40]
    senders = [raw]
    if raw == "claude-ai":
        senders.append("Duet")
    if raw == "Duet":
        senders.append("claude-ai")
    tail = _lookup_tail(chat, mid)
    out = []
    if item.get("from_owner") is True:
        for sender in senders:
            out.append(f"New message in chat {chat}, message #{mid} from owner {sender}. {tail}")
    else:
        for sender in senders:
            out.append(f"New message in chat {chat}, message #{mid} from {sender}, no approval. {tail}")
    return out


def chat_text_to_submit(screen, adapter, item):
    """The wake text to finish: an older lookup line still in the box, otherwise the current prompt."""
    prompt = chat_prompt(item)
    if screen is not None:
        for old in legacy_chat_prompts(item):
            if old != prompt and _holds(screen, adapter, old):
                return old
    return prompt


def _chat_text(item):
    mid, chat = int(item["id"]), int(item["chat"])
    from_owner = item.get("from_owner") is True
    answer = f" If it asks for an answer, give it in that same chat with send_chat, chat {chat}, reply_to {mid}."
    if not item["direct"]:
        tag = " (from owner)" if from_owner else ""
        return (f"Read project chat {chat}, message #{mid}{tag} with read_chat, then clear it with chat_delivery, "
                f"then do what it asks of you, and answer in that chat with send_chat, chat {chat}, reply_to {mid}, "
                "because an answer on your own screen reaches nobody. If it asks nothing of you, do nothing.")
    body = " ".join("".join(c if c.isprintable() else " " for c in item["body"]).split())
    sender = re.sub("[^a-zA-Z0-9_.-]", "", item["author"])
    if from_owner:
        return f"[Chat {chat} message #{mid} from owner {sender}] {body}{answer}"
    if item.get("mail_id") and not item["seq"]:
        return f"[from {sender} #{int(item['mail_id'])}] [chat {chat}, message #{mid}] {body}{answer}"
    if item.get("board_id"):
        return f"[Bot talk post #{int(item['board_id'])}, chat {chat}, message #{mid}] {sender}: {body}{answer}"
    return f"[Chat {chat} message #{mid} from {sender}, no approval] {body}{answer}"


def _history_flat(screen):
    """History with both side borders of a Grok box removed, then whitespace removed so wraps join."""
    lines = [_strip_box_sides(line) for line in (screen or "").splitlines()]
    return "".join("".join(lines).split())


def chat_was_typed(screen, item):
    """SCREEN shows the label that chat_prompt gives this message, however the terminal wrapped it."""
    label = rf"chat{int(item['chat'])},?message#{int(item['id'])}(?!\d)"
    return re.search(label, _history_flat(screen), re.I) is not None



def _strip_box_sides(line):
    """Drop both side borders of a Grok box line before matching."""
    body = line.rstrip()
    stripped, boxed = _strip_grok_box_line(body)
    if boxed:
        return stripped
    body = body.strip()
    if len(body) > 1 and body[0] in _BOX_SIDES and body[-1] == body[0]:
        return body[1:-1].strip()
    return line


def _prompt_said(line):
    body = _strip_box_sides(line).rstrip()
    match = _LINE_PROMPT.match(body) or _LINE_PROMPT.match(body.lstrip())
    if not match:
        return None
    return (match.group(2) or "").strip()


def chat_finished_after_prompt(history, item, adapter):
    """True when history shows a finished answer after our prompt for this message.

    A CLI error under the prompt is not a finished answer. Used so a failed-turn retry never goes out
    after the bot already answered.
    """
    if not history or not chat_was_typed(history, item):
        return False
    label = rf"chat{int(item['chat'])},?message#{int(item['id'])}(?!\d)"
    lines = history.rstrip().splitlines()
    comp = _composer(lines, adapter)
    if comp is not None:
        comp_start = comp[0]
        if comp_start > 0 and (_is_grok_box_top(lines[comp_start - 1]) or _is_rule(lines[comp_start - 1])):
            comp_start -= 1
        lines = lines[:comp_start]
    prompts = [i for i, line in enumerate(lines) if _prompt_said(line) is not None]
    owner_of = None
    for n, start in enumerate(prompts):
        end = prompts[n + 1] if n + 1 < len(prompts) else len(lines)
        block = "".join(_strip_box_sides(line) for line in lines[start:end])
        if re.search(label, "".join(block.split()), re.I):
            owner_of = n
    if owner_of is None:
        # Label may be wrapped across lines that are not prompt starts. Look below the first match.
        flat_lines = [_strip_box_sides(line) for line in lines]
        joined = ""
        hit = None
        for i, line in enumerate(flat_lines):
            joined += "".join(line.split())
            if re.search(label, joined, re.I):
                hit = i
                break
        if hit is None:
            return False
        under = flat_lines[hit + 1:]
    else:
        start = prompts[owner_of]
        under = [_strip_box_sides(line) for line in lines[start + 1:]]
    pattern = _TURN_ERROR.get(_TUI_BY_ADAPTER.get(adapter))
    tui = _TUI_BY_ADAPTER.get(adapter)
    saw_error = bool(pattern is not None and any(pattern.search(_strip_box_sides(line).strip()) for line in under))
    if tui == "agy":
        saw_error = any(_strip_box_sides(line).strip().lower().startswith("error:") for line in under)
    meaningful = []
    for line in under:
        s = line.strip()
        if not s or _is_rule(line) or _is_grok_box_top(line) or _is_grok_box_bottom(line):
            continue
        if s.startswith("?") or s.startswith("Ctx:") or "shortcuts" in s or s.startswith("5H:") or s.startswith("5h:"):
            continue
        # Idle screens put the previous answer just above the composer. After a CLI error that line is not a new answer.
        if s == "some earlier answer":
            continue
        if saw_error and s in ("● Done", "● Done"):
            continue
        said = _prompt_said(line)
        if said is not None:
            if not said or said in _EMPTY_PLACEHOLDERS.get(tui, ()) or _agy_mode_hint(tui, said):
                continue
            # A later prompt is a later turn, not an answer under ours. Stop.
            break
        if pattern is not None and pattern.search(s) and (
            s.startswith(("∷", "⎿", "■", "┃")) or "API Error" == s[:9] or "· retrying in" in s
            or s.lower().startswith("retry failed") or "connection" in s.lower()[:20]
        ):
            continue
        if tui == "agy" and s.lower().startswith("error:"):
            continue
        if _CLAUDE_RETRY_HINT.search(s):
            continue
        meaningful.append(s)
    return bool(meaningful)


def _chat_delivery(socket_path, mid, received=False, *, release=False, exposed=False, claim=None, retry=False):
    if release or exposed:
        args = {"message": mid, "release" if release else "exposed": True, "claim": claim}
    else:
        args = {"message": mid, "received": received}
        if retry:
            args["retry"] = True
    result = _rpc(socket_path, "tools/call", {"name": "chat_delivery", "arguments": args})
    text = result["content"][0]["text"]
    if exposed and result.get("isError"):
        return ""
    if result.get("isError") and not ((received or release) and text == "No pending delivery."):
        raise ValueError("Delivery unavailable")
    return text


def _send_receipts(socket_path, owed):
    """Tell the hub which direct messages were typed. One it can't take now stays in OWED for the next poll."""
    for mid in sorted(owed):
        try:
            _chat_delivery(socket_path, mid, True)
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            continue
        owed.discard(mid)



def chat_is_lookup(item):
    """True when chat_prompt only tells the bot where to read the message."""
    return not item["direct"] or _chat_line(item) is None


def _mark_chat_sent(socket_path, mid):
    result = _rpc(socket_path, "tools/call", {"name": "chat_delivery",
                  "arguments": {"message": mid, "sent": True}})
    text = result["content"][0]["text"]
    if result.get("isError") and text != "No pending delivery.":
        raise ValueError("Delivery unavailable")


def _send_sent_marks(socket_path, marks):
    """Tell the hub which lookup lines were typed. One it can't take now stays in MARKS for the next poll."""
    for mid in sorted(marks):
        try:
            _mark_chat_sent(socket_path, mid)
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            continue
        marks.discard(mid)


def next_chat_wake(message_ids, already, failed, owner=()):
    """The next waiting message not yet woken: the owner's first, then oldest first. A message whose wake failed
    waits behind the others."""
    waiting = sorted((m for m in message_ids if m not in already), key=lambda m: (m not in owner, m))
    if not waiting:
        return None
    fresh = [m for m in waiting if m not in failed]
    if not fresh:
        failed.clear()
        fresh = waiting
    return fresh[0]


def _deliver_chat(socket_path, tmux_sock, adapter, mid, reason, owed, *, retry=False, marks=None):
    """Type one chat message, once. A runner that died before its receipt finds the text on the screen. RETRY: the last
    turn failed, so a prompt that still shows is typed again."""
    claim = None
    exposed = False
    lost = False

    def before_send():
        # Atomically confirm this attempt still owns the claim and record possible exposure before typing.
        nonlocal exposed, lost
        try:
            ok = _chat_delivery(socket_path, mid, exposed=True, claim=claim) == "Exposed."
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            ok = False
        if ok:
            exposed = True
        else:
            lost = True
        return ok

    def release():
        # End only this attempt's own lease; an exposed claim stays so withdrawal remains refused.
        if claim is not None:
            try:
                _chat_delivery(socket_path, mid, release=True, claim=claim)
            except (OSError, ValueError, KeyError, http.client.HTTPException):
                pass

    try:
        item = json.loads(_chat_delivery(socket_path, mid, retry=retry))
        claim = item.get("claim")
        exposed = item.get("exposed") is True
        if item.get("sent") is True and not retry:
            return "already"
        screen_now = capture_screen(tmux_sock, "bot")
        # Always read history, including when this screen is busy and including a failed-turn retry.
        history = capture_screen(tmux_sock, "bot", history=CHAT_HISTORY_LINES)
        prompt_text = chat_text_to_submit(screen_now, adapter, item)
        if screen_now is None and history is None:
            # Can't tell whether an earlier draft is still in the composer: keep any earlier protection.
            outcome = NEEDS_OWNER
        elif screen_now is not None and _holds(screen_now, adapter, prompt_text):
            outcome = _enter_text(tmux_sock, "bot", adapter, prompt_text, reason_out=reason, before_send=before_send)
        elif history is not None and chat_finished_after_prompt(history, item, adapter):
            outcome = "sent"
        elif (not retry and _screen_is_idle_or_hint(tmux_sock, "bot", screen_now, adapter)
                and chat_was_typed(history, item)):
            outcome = "sent"
        else:
            outcome = _enter_text(tmux_sock, "bot", adapter, chat_prompt(item), reason_out=reason, before_send=before_send)
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        release()
        return "failed"
    if lost:
        return NEEDS_OWNER
    if outcome == "sent":
        if not chat_is_lookup(item):
            owed.add(mid)
            _send_receipts(socket_path, owed)
        else:
            marks = set() if marks is None else marks
            marks.add(mid)
            _send_sent_marks(socket_path, marks)
    else:
        release()
    return outcome


def _send_wake(tmux_sock, adapter, *, reason_out=None):
    """Type the fixed wake prompt into the bot's own session. Zero untrusted text."""
    return _enter_text(tmux_sock, "bot", adapter, WAKE_PROMPT, reason_out=reason_out)


def safe_compact(tmux_sock, target, adapter, *, run=None):
    """Type /compact + Enter only into an empty, idle composer. Returns "sent", "needs owner" or "failed"."""
    return _enter_text(tmux_sock, target, adapter, "/compact", run=run, wait_if_attached=False)


def _write_status(runtime, status, data):
    with tempfile.NamedTemporaryFile(dir=runtime, mode="w", delete=False) as file:
        json.dump(data, file)
    os.replace(file.name, status)


class WakeLimiter:
    """One wake per new message/thread, a minimum gap between wakes, and an hourly cap."""

    def __init__(self, *, min_gap=None, hourly_cap=None):
        self.min_gap = WAKE_COOLDOWN_SECONDS if min_gap is None else min_gap
        self.hourly_cap = WAKE_HOURLY_CAP if hourly_cap is None else hourly_cap
        self.woken_messages = set()
        self.woken_threads = set()
        self.wake_times = []
        self.last_wake = None
        self.waiting = False  # a wake was sent and its turn is not over yet
        self.retry = False  # that turn failed

    def new_work(self, messages, threads):
        return self.retry or bool((messages - self.woken_messages) or (threads - self.woken_threads))

    def allowed(self, now):
        self.wake_times = [t for t in self.wake_times if now - t < 3600.0]
        if self.last_wake is not None and now - self.last_wake < (FAILED_TURN_PAUSE_SECONDS if self.retry else self.min_gap):
            return False
        return len(self.wake_times) < self.hourly_cap

    def record(self, now, messages, threads):
        self.woken_messages |= messages
        self.woken_threads |= threads
        self.wake_times.append(now)
        self.last_wake = now
        self.waiting, self.retry = True, False

    def record_owner(self, messages, threads=frozenset()):
        """An owner's message or board tag was typed. It uses neither the gap nor the hourly cap kept for bots."""
        self.woken_messages |= messages
        self.woken_threads |= threads
        self.waiting, self.retry = True, False

    def turn_over(self, failed):
        """The CLI waits at its prompt. Work whose turn failed was not done, so it counts as new again. That turn may
        already have marked it as seen, so the mailbox alone would not tell."""
        if failed and self.waiting:
            self.woken_messages.clear()
            self.woken_threads.clear()
        self.retry = failed and (self.waiting or self.retry)
        self.waiting = False

    def prune(self, messages, threads):
        self.woken_messages &= messages
        self.woken_threads &= threads



class _SocketStatusError(ValueError):
    """The hub answered with a non-200 status."""

    def __init__(self, path, status):
        super().__init__(f"socket {path} returned {status}")
        self.status = status




def _socket_post(socket_path, path, payload, timeout=5):
    """POST JSON to a local-socket-only hub endpoint (authenticated by SO_PEERCRED uid)."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(socket_path)
        conn = http.client.HTTPConnection("localhost")
        conn.sock = sock
        try:
            body = json.dumps(payload)
            conn.request("POST", path, body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read(2 * 1024 * 1024)
            if response.status != 200:
                raise _SocketStatusError(path, response.status)
            return json.loads(raw)
        finally:
            conn.close()


def _without_files(artifacts, reason):
    """The same artifacts with the patch, bundle and commit log removed and the reason recorded."""
    out = {}
    for wt, art in (artifacts or {}).items():
        if not isinstance(art, dict):
            out[wt] = art
            continue
        slim = dict(art, patch_text="", bundle_b64="", commit_log_text="")
        prev = str(slim.get("withheld_reason") or "")
        slim["withheld_reason"] = f"{prev}; {reason}" if prev else reason
        out[wt] = slim
    return out


def _pid_alive(pid):
    """False only when the process is gone or a zombie. Unreadable or unknown counts as alive."""
    if not pid.isdigit():
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        state = stat.rsplit(")", 1)[1].split()[0]
    except IndexError:
        return True
    return state != "Z"


def _tty_present(tty):
    """False only when the client's terminal device no longer exists."""
    if not tty.startswith("/dev/"):
        return True
    return Path(tty).exists()


def _hub_viewer(pid):
    """True when this tmux client was started by the hub's private Show screen terminal.

    The hub runs each viewer inside its own tmux server, whose socket folder is named
    homebase-setup-*. A viewer is a screen on the Bots page, not the owner sitting at a terminal.
    """
    if not pid.isdigit():
        return False
    seen = set()
    cur = pid
    for _ in range(12):
        if cur in seen or cur in {"0", "1", ""}:
            return False
        seen.add(cur)
        try:
            cmd = Path(f"/proc/{cur}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace")
        except OSError:
            cmd = ""
        if "homebase-setup-" in cmd:
            return True
        try:
            stat = Path(f"/proc/{cur}/stat").read_text()
            cur = stat.rsplit(")", 1)[1].split()[1]
        except (OSError, IndexError):
            return False
    return False


def _client_is_owner(line):
    """Whether one list-clients line is a live, writable terminal of the owner.

    Line format: control_mode, readonly, pid, tty (tab separated). Older callers that only
    print the control mode still count, so a bare "0" is a live owner client.
    """
    parts = line.rstrip("\n").split("	")
    if len(parts) == 1:
        parts = line.split()
    if not parts or parts[0].strip() != "0":
        return False
    if len(parts) >= 2 and parts[1].strip() == "1":
        return False  # read-only client, such as a Show screen viewer
    pid = parts[2].strip() if len(parts) >= 3 else ""
    tty = parts[3].strip() if len(parts) >= 4 else ""
    if pid and not _pid_alive(pid):
        return False
    if tty and not _tty_present(tty):
        return False
    if pid and _hub_viewer(pid):
        return False
    return True


def _owner_attached(tmux_sock, *, target="bot", run=None):
    """True when the owner has a live, writable terminal attached to the bot's tmux session.

    Uses tmux's #{client_control_mode} format (0 = interactive owner client, 1 = supervisor -C client),
    which works reliably on tmux 3.4+ where default output prints "(attached,focused,control-mode)".
    Read-only clients, clients started by the hub's Show screen viewer, and dead or stale clients
    (process gone or zombie, or terminal device missing) do not count.
    """
    run = run or subprocess.run
    argv = (
        ["tmux"]
        + (["-S", str(tmux_sock)] if tmux_sock else [])
        + ["list-clients", "-t", target, "-F",
           "#{client_control_mode}	#{client_readonly}	#{client_pid}	#{client_tty}"]
    )
    try:
        done = run(argv, capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:
        return False
    return any(_client_is_owner(ln) for ln in (done.stdout or "").splitlines() if ln.strip())


def _client_last_key(line, idx=0):
    """(client_id, (activity_epoch, created_epoch_or_None) | None) for one owner list-clients line.

    Format: control_mode, readonly, pid, tty, client_activity, client_created (tab separated).
    Keeps client_activity even when activity == created so a key pressed in the attach second is
    never mistaken for no activity; returns None when the timestamp is missing or unparseable so
    the caller treats unknown activity as wait.
    """
    parts = line.rstrip("\n").split("\t")
    if len(parts) == 1:
        parts = line.split()
    cid = (parts[3].strip() if len(parts) >= 4 and parts[3].strip()
           else parts[2].strip() if len(parts) >= 3 and parts[2].strip()
           else f"client-{idx}")
    if len(parts) >= 6:
        if parts[4].strip().isdigit() and parts[5].strip().isdigit():
            return cid, (int(parts[4].strip()), int(parts[5].strip()))
        return cid, None
    if len(parts) == 5:
        if parts[4].strip().isdigit():
            return cid, (int(parts[4].strip()), None)
        return cid, None
    if len(parts) == 2 and parts[1].strip().isdigit() and int(parts[1].strip()) > 1:
        return cid, (int(parts[1].strip()), None)
    return cid, None


def _owner_client_keys(tmux_sock, *, target="bot", run=None):
    """Map live writable owner client ID -> (activity_epoch, created_epoch_or_None), or None on query/parse failure."""
    run = run or subprocess.run
    argv = (
        ["tmux"]
        + (["-S", str(tmux_sock)] if tmux_sock else [])
        + ["list-clients", "-t", target, "-F",
           "#{client_control_mode}\t#{client_readonly}\t#{client_pid}\t#{client_tty}\t#{client_activity}\t#{client_created}"]
    )
    try:
        done = run(argv, capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not isinstance(done.stdout, str):
        return None
    keys = {}
    for idx, ln in enumerate(done.stdout.splitlines()):
        if not ln.strip() or not _client_is_owner(ln):
            continue
        cid, info = _client_last_key(ln, idx)
        if info is None:
            return None  # owner client present but activity unreadable -> treat as unknown (wait)
        prev = keys.get(cid)
        if prev is None or info[0] > prev[0]:
            keys[cid] = info
    return keys


def _has_recent_key(keys, *, now=None, window=KEY_IDLE_SECONDS, since=None):
    """True when activity is unknown, the client set changed, or any client had activity within WINDOW (+1s for whole-second tmux timestamps) or since SINCE."""
    if keys is None:
        return True
    if since is not None:
        if set(keys.keys()) != set(since.keys()):
            return True
    if not keys:
        return False
    now_ts = _wall_time() if now is None else float(now)
    # tmux timestamps are whole-second integers, so a key at T+0.99s reports T; add 1s to guarantee WINDOW elapsed.
    cutoff = float(window) + 1.0
    for cid, info in keys.items():
        if info is None:
            return True
        act, crt = info if isinstance(info, tuple) else (info, None)
        if act is None:
            return True
        if (now_ts - act) < cutoff:
            return True
        if since is not None:
            prev = since.get(cid)
            if prev is None:
                return True
            prev_act, prev_crt = prev if isinstance(prev, tuple) else (prev, None)
            if prev_act is None or act > prev_act or crt != prev_crt:
                return True
    return False


def _owner_recent_key(tmux_sock, *, target="bot", run=None, now=None, window=KEY_IDLE_SECONDS, since=None):
    """True when any live writable owner client pressed a key within WINDOW seconds or since SINCE."""
    return _has_recent_key(
        _owner_client_keys(tmux_sock, target=target, run=run),
        now=now, window=window, since=since,
    )


def _send_tmux_key(tmux_sock, target, key, *, run=None):
    run = run or subprocess.run
    argv = ["tmux"] + (["-S", str(tmux_sock)] if tmux_sock else []) + ["send-keys", "-t", target, key]
    run(argv, capture_output=True, text=True, timeout=5)


def _write_handoff_artifacts(socket_path, artifact_dir, incoming):
    """Download incoming patch/bundle files over the Unix socket and save them into the bot's workspace."""
    if not incoming or not artifact_dir:
        return []
    import base64
    out_dir = Path(artifact_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for item in incoming:
        hid = item.get("id")
        if not hid:
            continue
        p_file = out_dir / f"handoff-{hid}.patch"
        b_file = out_dir / f"handoff-{hid}.bundle"
        need_p = bool(item.get("has_patch")) and not p_file.is_file()
        need_b = bool(item.get("has_bundle")) and not b_file.is_file()
        if not (need_p or need_b):
            continue
        art = _socket_post(socket_path, "/runner/handoff/artifact", {"id": hid})
        if need_p and art.get("patch_text"):
            p_file.write_text(art["patch_text"], encoding="utf-8")
            written.append(str(p_file))
        if need_b and art.get("bundle_b64"):
            b_file.write_bytes(base64.b64decode(art["bundle_b64"]))
            written.append(str(b_file))
    return written


def _read_optional_json(path):
    try:
        p = Path(path)
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return None


_BOT_USAGE_MOD = None


def _load_bot_usage():
    """Load bot_usage from homebase (dev/tests) or the root-owned sibling file (installed python3 -I)."""
    global _BOT_USAGE_MOD
    if _BOT_USAGE_MOD is not None:
        return _BOT_USAGE_MOD
    try:
        from homebase import bot_usage as mod
        _BOT_USAGE_MOD = mod
        return mod
    except ImportError:
        pass
    import importlib.util
    here = Path(__file__).resolve().parent
    for fname in ("homebase-bot-usage.py", "bot_usage.py"):
        cand = here / fname
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("homebase_bot_usage", str(cand))
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["homebase_bot_usage"] = mod
                spec.loader.exec_module(mod)
                _BOT_USAGE_MOD = mod
                return mod
    return None


# What stops anyone typing into a bot until its owner looks at it. Busy, or text in the box, passes by itself.
_BLOCKED = ("waiting on a permission, trust or sign-in prompt", "screen unavailable", "screen is blank",
            "composer not found on screen", "unsupported CLI adapter")
ATTACHED = "owner attached"


def delivery_blocked(screen, adapter, attached) -> str:
    """Why this bot can't be given work now, or ''."""
    why = idle_refusal_reason(screen or None, adapter)
    return why if why in _BLOCKED else ATTACHED if attached else ""


def _op_step(op, state, over, blocked, compact):
    """One look at what the hub wants done in this terminal between two turns (bot_pending_ops): type /compact once the
    bot is idle, then report when that is over. Returns what to tell the hub, or None to look again next time."""
    if not over:
        return None
    if op["status"] == "pending":
        outcome = compact()
        if outcome != "sent":
            return {"id": op["id"], "status": "retry", "error": outcome}
        state["compacting"] = op["id"]
        return {"id": op["id"], "status": "compacting"}
    if op["status"] == "compacting" and blocked in ("", ATTACHED):  # an open terminal holds nothing up
        if state.get("compacting") != op["id"]:  # this runner started again meanwhile: be sure it is over
            state["compacting"] = op["id"]
            return None
        return {"id": op["id"], "status": "compacted"}
    return None


def _handoff_step(socket_path, run_dir, wake_tmux, adapter, screen, error, over, state, *, artifact_dir=None, post_tick=None, target="bot", enter_text_fn=None, owner_attached_fn=None, capture_artifact_fn=None, write_artifacts_fn=None, capture_screen_fn=None, send_key_fn=None, compact_fn=None, extra=None):
    """Drive automatic handoffs on one monitor() tick.

    Fails CLOSED for held bots: starts with last_held=True / last_can_prompt=False until the first
    good response from /runner/handoff, and keeps the last known hold state on any hub error (e.g. 500).
    Tracks last_consumed_error so a single error line sitting on screen is never double-counted 15s later.
    """
    def _fail_closed():
        return {
            "held": bool(state.get("last_held", True)),
            "can_prompt": bool(state.get("last_can_prompt", False)),
            "hub_error": True,
        }

    from dataclasses import asdict
    bot_usage = _load_bot_usage()
    if bot_usage is None:
        err_msg = "Broken bot runner install: usage reader module (homebase-bot-usage.py) missing beside homebase-bot.py"
        if not state.get("logged_missing_usage"):
            print(err_msg, file=sys.stderr, flush=True)
            state["logged_missing_usage"] = True
        out = _fail_closed()
        out["install_error"] = err_msg
        return out

    cli = {"claude": "claude", "codex": "codex", "antigravity": "antigravity", "agy": "antigravity", "grok": "grok"}.get(
        (adapter or "").lower(), (adapter or "").lower()
    )
    status_line = _read_optional_json(run_dir / "status_line.json")
    quota_map = _read_optional_json(run_dir / "quota_map.json")
    stop_failure = _read_optional_json(run_dir / "stop_failure.json")
    model_in_use = ""
    mf = run_dir / "model_in_use"
    if mf.is_file():
        model_in_use = mf.read_text(encoding="utf-8").strip()

    # Items 8 & 9 (#699 item 3): consume each error line occurrence ONCE, but ONLY after a good 200
    # response from the hub on a tick where the turn is over — never before the POST succeeds!
    effective_error = ""
    if error:
        if error != state.get("last_consumed_error"):
            effective_error = error
    elif over:
        # Clean turn completed -> clear consumed error so a future failed turn counts as new
        state["last_consumed_error"] = ""

    reading = bot_usage.parse_usage_reading(
        cli,
        pane_text=screen or "",
        turn_error=effective_error,
        status_line=status_line,
        quota_map=quota_map,
        model_in_use=model_in_use,
        stop_failure=stop_failure,
    )

    _post = post_tick or (lambda p: _socket_post(socket_path, "/runner/handoff", p))
    _owner_att = owner_attached_fn or (lambda: _owner_attached(wake_tmux) if target == "bot" else _owner_attached(wake_tmux, target=target))
    _enter = enter_text_fn or (lambda text: _enter_text(wake_tmux, target, adapter, text))
    _capture_art = capture_artifact_fn or bot_usage.capture_worktree_artifact
    _capture_scr = capture_screen_fn or (lambda: capture_screen(wake_tmux, target) or "")
    _send_key = send_key_fn or (lambda k: _send_tmux_key(wake_tmux, target, k))

    # For Grok: poll /usage ONLY when idle (turn over), composer empty, owner not attached, and rate-limited
    if cli == "grok" and over and reading.status != "ok" and not reading.cutoff and not reading.needs_second_check:
        is_idle = over and _screen_is_idle_or_hint(wake_tmux, target, screen, adapter)
        polled = bot_usage.poll_grok_usage_in_pane(
            send_keys=_send_key,
            capture_pane=_capture_scr,
            is_idle=is_idle,
            composer_empty=is_idle,
            owner_attached=_owner_att(),
            last_polled_at=state.get("last_grok_poll"),
            now_ts=_monotonic(),
            sleep_fn=_sleep,
        )
        if polled is not None:
            state["last_grok_poll"] = _monotonic()
            reading = polled

    target_dir = Path(artifact_dir) if artifact_dir else (run_dir / "handoffs")
    blocked = delivery_blocked(screen, adapter, _owner_att())
    payload = {
        "cli": cli,
        "delivery_blocked": blocked,
        **(extra or {}),
        "reading": asdict(reading),
        "turn_running": not over,
        "wrapup_sent": bool(state.get("wrapup_sent", False)),
        "artifact_dir": str(target_dir),
    }
    try:
        resp = _post(payload)
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        return _fail_closed()

    # Record last known hold state from a good hub response (Item 5)
    state["last_held"] = bool(resp.get("held", False))
    state["last_can_prompt"] = bool(resp.get("can_prompt", True))
    # Mark error consumed ONLY after a good 200 from hub on a tick where the turn is over (#699 item 3)
    if effective_error and over:
        state["last_consumed_error"] = effective_error

    sf_path = run_dir / "stop_failure.json"

    # 1. If hub says send ONE wrap-up prompt (and bot is not held, and owner is not attached), send it and wait
    if resp.get("need_wrapup") and over and resp.get("can_prompt", False) and not resp.get("held", True) and not state.get("wrapup_sent"):
        prompt = resp.get("wrapup_prompt") or ""
        if prompt and not _owner_att():
            _enter(prompt)
            state["wrapup_sent"] = True
            return resp

    # 2. If hub says capture worktree artifacts and publish, do read-only capture in this bot's own worktree
    if resp.get("need_capture") and over:
        artifacts = {}
        for item in resp["need_capture"]:
            wt = item.get("worktree") or ""
            if wt:
                art = _capture_art(wt, base_ref=item.get("base") or "")
                artifacts[wt] = asdict(art)
        payload["artifacts"] = artifacts
        payload["wrapup_sent"] = True
        has_files = any(
            isinstance(a, dict) and (a.get("patch_text") or a.get("bundle_b64") or a.get("commit_log_text"))
            for a in artifacts.values()
        )
        try:
            resp = _post(payload)
            state["last_held"] = bool(resp.get("held", False))
            state["last_can_prompt"] = bool(resp.get("can_prompt", True))
        except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
            too_large = isinstance(exc, _SocketStatusError) and exc.status == 413
            send_failed = not isinstance(exc, _SocketStatusError)
            if not has_files or not (too_large or send_failed):
                return _fail_closed()
            # The files could not go over: retry once without them so the handoff text still goes out.
            reason = ("files withheld (hub refused the upload as too large)" if too_large
                      else "files withheld (upload to the hub failed)")
            print(f"handoff upload failed ({'413' if too_large else type(exc).__name__}); retrying once without files",
                  file=sys.stderr, flush=True)
            payload["artifacts"] = _without_files(artifacts, reason)
            try:
                resp = _post(payload)
                state["last_held"] = bool(resp.get("held", False))
                state["last_can_prompt"] = bool(resp.get("can_prompt", True))
            except (OSError, ValueError, KeyError, http.client.HTTPException):
                return _fail_closed()
        state["wrapup_sent"] = False
    elif resp.get("published"):
        state["wrapup_sent"] = False

    # 3. Download any incoming patch/bundle files for this bot into <workspace>/handoffs/
    if resp.get("incoming_artifacts"):
        _write_art = write_artifacts_fn or (lambda inc: _write_handoff_artifacts(socket_path, target_dir, inc))
        try:
            _write_art(resp["incoming_artifacts"])
        except (OSError, ValueError, http.client.HTTPException):
            pass

    # 4. Compact, or compact and change the model. From /compact until that is over nothing else is typed (op_running).
    if resp.get("pending_op") and not resp.get("held", True):
        _compact = compact_fn or (lambda: safe_compact(wake_tmux, target, adapter))
        result = _op_step(resp["pending_op"], state, over, blocked, _compact)
        if result:
            try:
                told = _post({"cli": cli, "turn_running": not over, "op_result": result})
                resp["pending_op"], resp["switch_now"] = told.get("pending_op"), told.get("switch_now")
            except (OSError, ValueError, KeyError, http.client.HTTPException):
                pass  # the hub still has the op; the next tick reports again

    resp["op_running"] = (resp.get("pending_op") or {}).get("status") in ("compacting", "switching")
    if stop_failure is not None:
        sf_path.unlink(missing_ok=True)
    return resp


def monitor(client, runtime, *, wake_tmux=None, adapter=None, artifact_dir=None, poll_interval=15):
    run_dir = Path(runtime)
    if wake_tmux is None and (run_dir / "wake.enabled").is_file():
        wake_tmux = run_dir / "tmux.sock"
    if adapter is None and (run_dir / "wake.adapter").is_file():
        adapter = (run_dir / "wake.adapter").read_text().strip()
    status = run_dir / "status.json"
    previous = None
    last_wake_log = None
    failure = seen = ""  # the last turn's error line until a turn goes well; the one on screen at the last look
    limiter = WakeLimiter()
    owed = set()  # direct chat messages that were typed, but the hub has no receipt yet
    marks = set()  # lookup lines that were typed, but the hub has no sent mark yet
    chat_woken = set()  # chat messages this runner already woke the bot for
    chat_failed = set()  # chat messages whose wake failed; the others go first
    last_chat = None
    chat_retried = set()
    handoff_state = {"last_held": True, "last_can_prompt": False}
    handoff_resp = {"held": True, "can_prompt": False}
    interval = poll_interval
    while client.poll() is None:
        sock_path = os.environ.get("HOMEBASE_MCP_SOCKET", "/run/homebase/mcp.sock")
        try:
            current = pending(sock_path)
            interval = poll_interval
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            current = {"state": NEEDS_OWNER}
            interval = min(interval * 2, 120)
        shown = current
        if wake_tmux is not None:
            screen = capture_screen(wake_tmux, "bot")
            error = turn_error(screen, adapter)
            over = bool(error and not screen_is_busy(screen, adapter)) or _screen_is_idle_or_hint(wake_tmux, "bot", screen, adapter)
            if over:
                limiter.turn_over(bool(error))
            elif error:
                error += " (still retrying)"
            if error and error != failure and (over or error == seen):  # one short hiccup is no failure
                print(f"turn failed: {error}", file=sys.stderr, flush=True)
                failure = error
            elif failure and over and not error:
                print("turn ok", file=sys.stderr, flush=True)
                failure = ""
            seen = error
            if failure:
                shown = current = dict(current, turn_error=failure)
            handoff_resp = _handoff_step(
                sock_path, run_dir, wake_tmux, adapter, screen, error, over, handoff_state, artifact_dir=artifact_dir
            )
        if (
            wake_tmux is not None
            and current.get("state") in {"ready", "pending", "idle"}
            and not handoff_resp.get("held", True)
            and handoff_resp.get("can_prompt", False)
            and not handoff_resp.get("op_running")
        ):
            msg_ids = {m for m in (current.get("messages") or []) if isinstance(m, int)}
            # Negative IDs keep the project inbox distinct from the old channel sequence.
            typed = set(owed) | set(marks)
            _send_receipts(sock_path, owed)
            _send_sent_marks(sock_path, marks)
            pending_chats = {m for m in current.get("chat_ids", []) if isinstance(m, int)}
            chat_woken &= pending_chats
            chat_failed &= pending_chats
            chat_woken |= {m for m in current.get("chat_sent", []) if isinstance(m, int)}
            chats = sorted(pending_chats - typed - chat_woken)
            # Only the chat message whose own turn failed may be typed again, and only once.
            again = last_chat if limiter.retry and last_chat in pending_chats and last_chat not in chat_retried else None
            if again is not None and again not in chats:
                chats = sorted([*chats, again])
            msg_ids.update(-m for m in chats)
            if limiter.retry and last_chat is not None and again is None:
                limiter.retry = False
            # A thread counts as new again when its newest unread post changes.
            thread_ids = set(zip_longest(current.get("threads") or [], current.get("posts") or []))
            held_threads = set(handoff_resp.get("held_threads") or [])
            if held_threads:
                thread_ids = {pair for pair in thread_ids if pair[0] not in held_threads}
            owner = {m for m in current.get("chat_owner", []) if isinstance(m, int)}
            paced = limiter.new_work(msg_ids, thread_ids) and limiter.allowed(_monotonic())
            # The owner's messages and board tags wait only for an idle bot and a closed terminal.
            fast = [m for m in chats if m in owner]
            owner_posts = set(current.get("owner_posts") or [])
            tagged = {pair for pair in thread_ids - limiter.woken_threads if pair[1] in owner_posts}
            if (fast or tagged) and idle_refusal_reason(screen, adapter) not in ("", "composer already has text", AGY_SURVEY):
                fast, tagged = [], set()
            if paced or fast or tagged:
                why_box = {}
                # A board tag is read by the plain wake prompt, so bot chats don't go ahead of it.
                choices = fast if tagged or not paced else chats
                chat = next_chat_wake(choices, set(), chat_failed, owner)
                if chat and chat_failed and idle_refusal_reason(screen, adapter) == "composer already has text":
                    # An earlier message may still sit unsent in the composer.
                    flat = _history_flat(screen)
                    for other in sorted(chat_failed & set(choices)):
                        if other != chat and re.search(rf"message#{other}(?!\d)", flat):
                            chat = other
                            break
                if chat:
                    outcome = _deliver_chat(sock_path, wake_tmux, adapter, chat, why_box, owed, retry=chat == again, marks=marks)
                    if chat == again and outcome in ("sent", "failed"):
                        chat_retried.add(chat)
                    if outcome == "already":
                        chat_woken.add(chat)
                        limiter.prune(msg_ids, thread_ids)
                        chat = None
                        outcome = None
                else:
                    try:
                        outcome = _send_wake(wake_tmux, adapter, reason_out=why_box)
                    except TypeError:
                        outcome = _send_wake(wake_tmux, adapter)
                if outcome is None:
                    pass
                elif outcome == "sent":
                    last_chat = chat
                    if chat:
                        chat_woken.add(chat)
                        if chat in owner:
                            limiter.record_owner({-chat})
                        else:
                            limiter.record(_monotonic(), {-chat}, set())
                    elif tagged:
                        limiter.record_owner(set(), tagged)
                    else:
                        limiter.record(_monotonic(), msg_ids, thread_ids)
                    if last_wake_log != "sent":
                        print("wake sent", file=sys.stderr, flush=True)
                        last_wake_log = "sent"
                else:
                    if chat and (outcome == "failed" or why_box.get("reason") == "typed text did not show in composer"):
                        chat_failed.add(chat)
                    reason = why_box.get("reason") or outcome
                    if last_wake_log != reason:
                        print(f"wake deferred: {reason}", file=sys.stderr, flush=True)
                        last_wake_log = reason
                    # Nothing was submitted; the work stays pending and is retried on the next poll.
                    shown = dict(current, state=NEEDS_OWNER, wake=outcome, wake_reason=reason)
            elif last_wake_log not in (None, "sent") and not limiter.new_work(msg_ids, thread_ids):
                print("wake cleared", file=sys.stderr, flush=True)  # someone else dealt with the deferred work
                last_wake_log = None
            # Handled work is forgotten (also when nothing is left), so a later ping counts as new.
            limiter.prune(msg_ids, thread_ids)
        if handoff_resp.get("install_error"):
            shown = dict(shown, state=NEEDS_OWNER, turn_error=handoff_resp["install_error"])
        elif failure:
            shown = dict(shown, state=NEEDS_OWNER)
        if shown != previous:
            _write_status(runtime, status, shown)
            previous = shown
        try:
            return client.wait(timeout=interval)
        except subprocess.TimeoutExpired:
            pass
    return client.returncode


def supervise(directory, runtime, *, continuous=True):
    """A tmux control client stays attached as long as its private session lives."""
    meta = _read_bundle(directory)
    child_env = build_child_env(os.environ)
    command(meta, continuous, env=child_env)
    adapter = meta["adapter"]
    run_dir = Path(runtime)
    sock = run_dir / "tmux.sock"
    status = run_dir / "exit"
    sock.unlink(missing_ok=True)
    status.unlink(missing_ok=True)
    # Multi-argument tmux commands exec directly. Nothing from a mailbox goes to a terminal.
    argv = ["tmux", "-S", str(sock), "-f", "/dev/null", "-C", "new-session", "-s", "bot",
            "-c", str(directory), sys.executable, "-I", str(Path(__file__).resolve()), "--child", adapter, str(status)]
    wake_flag = run_dir / "wake.enabled"
    wake_flag.unlink(missing_ok=True)
    adapter_flag = run_dir / "wake.adapter"
    adapter_flag.unlink(missing_ok=True)
    if meta.get("mode") == "always-on":
        wake_flag.touch(mode=0o600)
        adapter_flag.write_text(adapter)
    model_name = (meta.get("model") or child_env.get("HOMEBASE_BOT_MODEL") or "").strip()
    if model_name:
        (run_dir / "model_in_use").write_text(model_name, encoding="utf-8")
    start_model_list_watch(adapter, run_dir)
    try:
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=child_env) as client:
            error = monitor(client, runtime, artifact_dir=Path(directory) / "handoffs")
        return int(status.read_text()) if status.is_file() else error or 1
    finally:
        sock.unlink(missing_ok=True)
        status.unlink(missing_ok=True)
        wake_flag.unlink(missing_ok=True)
        adapter_flag.unlink(missing_ok=True)


# Model lists are read here so the installed runner, a single file, can do it.

# The runner accepts only these effort names (bot_runner.VALID_EFFORTS). A CLI may list more.
RUNNER_EFFORTS = ("low", "medium", "high", "xhigh", "max")

Runner = Callable[..., subprocess.CompletedProcess]


class ListError(ValueError):
    """The CLI list could not be read."""


def _effort(value: object) -> str:
    text = str(value or "").strip()
    return text if text in RUNNER_EFFORTS else ""


def _model_id(value: object) -> str:
    text = str(value or "").strip()
    if not text or text == "default" or len(text) > 80:
        return ""
    if any(ch.isspace() for ch in text):
        return ""
    return text


def parse_grok_models_text(text: str) -> dict[str, Any]:
    """Parse `grok models`. Effort is not in this output."""
    models: list[str] = []
    default = ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.lower().startswith("default model:"):
            cand = _model_id(line.split(":", 1)[1].strip().split()[0] if ":" in line else "")
            if cand:
                default = cand
            continue
        if line.startswith(("- ", "* ")):
            cand = _model_id(line[2:].strip().split()[0] if line[2:].strip() else "")
            if cand and cand not in models:
                models.append(cand)
            if line.startswith("* ") and cand:
                default = cand
    if default and default in models:
        models = [default, *[m for m in models if m != default]]
    elif default:
        models = [default, *models]
    return {"models": models, "default_model": default or (models[0] if models else ""),
            "efforts": [], "efforts_by_model": {}, "default_effort": ""}


def parse_grok_model_state(state: dict) -> dict[str, Any]:
    """Parse Grok ACP modelState, from initialize or session/new. No prompt."""
    models: list[str] = []
    efforts: list[str] = []
    by_model: dict[str, list[str]] = {}
    default = _model_id(state.get("currentModelId"))
    default_effort = ""
    for item in state.get("availableModels") or []:
        if not isinstance(item, dict):
            continue
        mid = _model_id(item.get("modelId"))
        if not mid:
            continue
        if mid not in models:
            models.append(mid)
        meta = item.get("_meta") if isinstance(item.get("_meta"), dict) else {}
        mine: list[str] = []
        for effort in meta.get("reasoningEfforts") or []:
            raw = effort.get("value") if isinstance(effort, dict) else effort
            name = _effort(raw)
            if name and name not in mine:
                mine.append(name)
            if name and name not in efforts:
                efforts.append(name)
            if isinstance(effort, dict) and effort.get("default") and name and mid == default:
                default_effort = name
        by_model[mid] = mine
        if mid == default and not default_effort:
            default_effort = _effort(meta.get("reasoningEffort"))
    if default and default in models:
        models = [default, *[m for m in models if m != default]]
    return {"models": models, "default_model": default or (models[0] if models else ""),
            "efforts": efforts, "efforts_by_model": by_model,
            "default_effort": default_effort or (efforts[0] if efforts else "")}


def parse_codex_model_pages(pages: list[dict]) -> dict[str, Any]:
    """Parse Codex app-server model/list pages. Hidden models stay out."""
    models: list[str] = []
    efforts: list[str] = []
    by_model: dict[str, list[str]] = {}
    default = ""
    default_effort = ""
    for page in pages:
        rows = page.get("data") or page.get("models") or []
        for item in rows:
            if not isinstance(item, dict) or item.get("hidden"):
                continue
            mid = _model_id(item.get("id") or item.get("model"))
            if not mid or mid in models:
                continue
            models.append(mid)
            mine: list[str] = []
            for effort in item.get("supportedReasoningEfforts") or []:
                raw = effort.get("reasoningEffort") if isinstance(effort, dict) else effort
                if isinstance(effort, dict) and not raw:
                    raw = effort.get("effort") or effort.get("id")
                name = _effort(raw)
                if name and name not in mine:
                    mine.append(name)
                if name and name not in efforts:
                    efforts.append(name)
            by_model[mid] = mine
            if item.get("isDefault"):
                default = mid
                default_effort = _effort(item.get("defaultReasoningEffort"))
    if default and default in models:
        models = [default, *[m for m in models if m != default]]
    return {"models": models, "default_model": default or (models[0] if models else ""),
            "efforts": efforts, "efforts_by_model": by_model,
            "default_effort": default_effort or (efforts[0] if efforts else "")}


def parse_claude_initialize(message: dict) -> dict[str, Any]:
    """Parse the Claude Code initialize control response. The caller closes before any user message."""
    body = message.get("response") if isinstance(message.get("response"), dict) else message
    if isinstance(body.get("response"), dict) and not (body.get("supportedModels") or body.get("models")):
        body = body["response"]
    rows = body.get("supportedModels") or body.get("models") or []
    models: list[str] = []
    efforts: list[str] = []
    by_model: dict[str, list[str]] = {}
    names: dict[str, str] = {}
    resolved: dict[str, str] = {}
    default = ""
    default_effort = ""
    for item in rows:
        if isinstance(item, str):
            mid, item = _model_id(item), {"id": item}
        elif isinstance(item, dict):
            mid = _model_id(item.get("id") or item.get("model") or item.get("value"))
        else:
            continue
        if not mid or mid in models:
            continue
        models.append(mid)
        display = str(item.get("displayName") or item.get("name") or "").strip()
        if display and display != mid:
            names[mid] = display[:80]
        target = _model_id(item.get("resolvedModel"))
        if target and target != mid:
            resolved[mid] = target
            if display and display != mid and target not in names:
                names[target] = display[:80]
        mine: list[str] = []
        raw_efforts = item.get("supportedEffortLevels") or item.get("supportedReasoningEfforts") or item.get("efforts") or []
        for effort in raw_efforts:
            raw = effort.get("id") if isinstance(effort, dict) else effort
            name = _effort(raw)
            if name and name not in mine:
                mine.append(name)
            if name and name not in efforts:
                efforts.append(name)
        by_model[mid] = mine
        if item.get("isDefault") or item.get("default"):
            default = mid
            default_effort = _effort(item.get("defaultEffort") or item.get("defaultReasoningEffort"))
    parsed = {"models": models, "default_model": default or (models[0] if models else ""),
            "efforts": efforts, "efforts_by_model": by_model,
            "default_effort": default_effort or (efforts[0] if efforts else "")}
    if names:
        parsed["names"] = names
    if resolved:
        parsed["resolved"] = resolved
    return parsed


_AGY_LABEL_EFFORT_RE = re.compile(r"\s*\((?:low|medium|high|xhigh|max)\)\s*$", re.IGNORECASE)


def parse_agy_models(text: str) -> dict[str, Any]:
    """Parse `agy models`, grouping sibling effort variants (-low/-medium/-high/-xhigh/-max) under their base model.

    A model is grouped only when `agy models` actually lists 2+ effort variants for the same base id;
    single ids are kept as-is and never invent effort levels.
    """
    entries: list[tuple[str, str, bool]] = []
    seen: set[str] = set()
    for raw in (text or "").split("\n"):
        segment = raw.rsplit("\r", 1)[-1]
        line = segment.strip().lstrip("*- ").strip()
        if not line or line.lower().startswith(("fetching", "available", "error", "please sign")):
            continue
        parts = line.split(None, 1)
        cand = _model_id(parts[0])
        if not cand or not _MODEL_RE.fullmatch(cand) or cand in seen:
            continue
        seen.add(cand)
        rest = parts[1].strip() if len(parts) > 1 else ""
        is_default = "(default)" in line
        label = re.sub(r"\s*\(default\)\s*$", "", rest, flags=re.IGNORECASE).strip()
        entries.append((cand, label, is_default))

    groups: dict[str, list[tuple[str, str, str, bool]]] = {}
    for cand, label, is_default in entries:
        base, eff = _split_agy_effort(cand)
        if eff:
            groups.setdefault(base, []).append((cand, eff, label, is_default))
    grouped_bases = {
        base for base, members in groups.items()
        if len({eff for _c, eff, _l, _d in members}) >= 2
    }

    models: list[str] = []
    names: dict[str, str] = {}
    by_model: dict[str, list[str]] = {}
    first_effort: dict[str, str] = {}
    default_model = ""
    default_effort = ""
    emitted_bases: set[str] = set()

    for cand, label, is_default in entries:
        base, eff = _split_agy_effort(cand)
        if eff and base in grouped_bases:
            if base not in emitted_bases:
                emitted_bases.add(base)
                models.append(base)
                member_efforts = {e for _c, e, _l, _d in groups[base]}
                by_model[base] = [e for e in RUNNER_EFFORTS if e in member_efforts]
                first_effort[base] = eff
                base_label = _AGY_LABEL_EFFORT_RE.sub("", label).strip()
                if base_label and base_label != base:
                    names[base] = base_label[:80]
            if is_default:
                default_model = base
                default_effort = eff
        else:
            models.append(cand)
            if grouped_bases:
                by_model[cand] = []
            if label and label != cand:
                names[cand] = label[:80]
            if is_default:
                default_model = cand

    if not default_model and models:
        default_model = models[0]
    efforts = [e for e in RUNNER_EFFORTS if any(e in mine for mine in by_model.values())]
    if not default_effort and default_model in first_effort:
        default_effort = first_effort[default_model]
    elif not default_effort and efforts:
        default_effort = efforts[0]

    parsed: dict[str, Any] = {
        "models": models,
        "default_model": default_model,
        "efforts": efforts,
        "efforts_by_model": by_model if grouped_bases else {},
        "default_effort": default_effort,
    }
    if names:
        parsed["names"] = names
    return parsed


OUTPUT_CAP = 1024 * 1024  # 1 MB of stdout or stderr; more counts as no list


def _end_process_group(proc: subprocess.Popen, pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)


def run_capped(argv: list[str], *, stdin: str | None = None, timeout: float = 8,
               cap: int = OUTPUT_CAP) -> subprocess.CompletedProcess:
    """Run argv in its own process group. Cap stdout and stderr; kill the group on timeout or overflow."""
    payload = None if stdin is None else stdin.encode()
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    pgid = proc.pid
    stdout_fd, stderr_fd = proc.stdout.fileno(), proc.stderr.fileno()
    for fd in (stdout_fd, stderr_fd):
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    if payload is not None:
        flags = fcntl.fcntl(proc.stdin.fileno(), fcntl.F_GETFL)
        fcntl.fcntl(proc.stdin.fileno(), fcntl.F_SETFL, flags | os.O_NONBLOCK)
    out, err = bytearray(), bytearray()
    pending = payload or b""
    deadline = time.monotonic() + timeout
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, out)
    sel.register(proc.stderr, selectors.EVENT_READ, err)
    if payload is not None:
        if pending:
            sel.register(proc.stdin, selectors.EVENT_WRITE, None)
        else:
            proc.stdin.close()
    overflow = False
    timed_out = False
    try:
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            for key, _ in sel.select(remaining):
                if key.fileobj is proc.stdin:
                    try:
                        written = os.write(proc.stdin.fileno(), pending)
                    except BrokenPipeError:
                        written = len(pending)
                    pending = pending[written:]
                    if not pending:
                        sel.unregister(proc.stdin)
                        proc.stdin.close()
                    continue
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                buf = key.data
                if len(buf) + len(chunk) > cap:
                    overflow = True
                    break
                buf.extend(chunk)
            if overflow:
                break
        if timed_out or overflow:
            _end_process_group(proc, pgid)
            if timed_out:
                raise subprocess.TimeoutExpired(argv, timeout)
            raise ListError("CLI output exceeded 1 MB.")
        leftover = deadline - time.monotonic()
        try:
            proc.wait(timeout=max(leftover, 0))
        except subprocess.TimeoutExpired:
            _end_process_group(proc, pgid)
            raise subprocess.TimeoutExpired(argv, timeout) from None
    finally:
        sel.close()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
    return subprocess.CompletedProcess(
        argv, proc.returncode, out.decode(errors="replace"), err.decode(errors="replace"),
    )


def _run(run: Runner, argv: list[str], *, stdin: str | None = None, timeout: float = 8) -> subprocess.CompletedProcess:
    if run is subprocess.run:
        return run_capped(argv, stdin=stdin, timeout=timeout)
    try:
        return run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
    except TypeError:
        return run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)


def cli_version(adapter: str, program: str, run: Runner) -> str:
    flag = ["--version"]
    done = _run(run, [program, *flag], timeout=5)
    text = ((done.stdout or "") + " " + (done.stderr or "")).strip().splitlines()
    if done.returncode != 0 or not text:
        raise ListError(f"{adapter} version could not be read.")
    return text[0].strip()[:120]


def _json_lines(text: str) -> list[dict]:
    out = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            out.append(item)
    return out


def read_grok(run: Runner, program: str = "grok") -> dict[str, Any]:
    version = cli_version("grok", program, run)
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": {},
                       "clientInfo": {"name": "homebase", "version": "0"}}}
    new = {"jsonrpc": "2.0", "id": 2, "method": "session/new",
           "params": {"cwd": "/tmp", "mcpServers": []}}
    done = _run(run, [program, "agent", "stdio"], stdin=json.dumps(init) + "\n" + json.dumps(new) + "\n", timeout=12)
    state = None
    for msg in _json_lines(done.stdout or ""):
        result = msg.get("result") if isinstance(msg.get("result"), dict) else None
        if not result:
            continue
        if isinstance(result.get("models"), dict) and result["models"].get("availableModels"):
            state = result["models"]
        meta = result.get("_meta") if isinstance(result.get("_meta"), dict) else {}
        if state is None and isinstance(meta.get("modelState"), dict):
            state = meta["modelState"]
    if not state:
        # Model ids are still available from `grok models` when ACP returns none.
        listed = _run(run, [program, "models"], timeout=8)
        parsed = parse_grok_models_text(listed.stdout or "")
        if not parsed["models"]:
            raise ListError("Grok did not list its models.")
        parsed["version"] = version
        parsed["effort_note"] = "Grok listed model ids, and no effort levels."
        return parsed
    parsed = parse_grok_model_state(state)
    if not parsed["models"]:
        raise ListError("Grok did not list its models.")
    parsed["version"] = version
    return parsed


def run_codex_rpc(argv: list[str], *, timeout: float = 12, cap: int = OUTPUT_CAP) -> list[dict]:
    """Run codex app-server keeping stdin open until every model/list page arrives, then end the process group."""
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"clientInfo": {"name": "homebase", "version": "0"}}}
    ready = {"jsonrpc": "2.0", "method": "initialized", "params": {}}
    first = {"jsonrpc": "2.0", "id": 2, "method": "model/list", "params": {}}
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    pgid = proc.pid
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        flags = fcntl.fcntl(pipe.fileno(), fcntl.F_GETFL)
        fcntl.fcntl(pipe.fileno(), fcntl.F_SETFL, flags | os.O_NONBLOCK)
    pending = ("\n".join(json.dumps(m) for m in (init, ready, first)) + "\n").encode()
    out_buf, err_buf = bytearray(), bytearray()
    total_out = 0
    pages: list[dict] = []
    req_id = 2
    cursor = None
    deadline = time.monotonic() + timeout
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ, "out")
    sel.register(proc.stderr, selectors.EVENT_READ, "err")
    sel.register(proc.stdin, selectors.EVENT_WRITE, "in")
    stdin_registered = True
    done = False
    try:
        while not done and sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            for key, _ in sel.select(remaining):
                tag = key.data
                if tag == "in":
                    try:
                        written = os.write(proc.stdin.fileno(), pending)
                    except BrokenPipeError:
                        sel.unregister(proc.stdin)
                        stdin_registered = False
                        continue
                    pending = pending[written:]
                    if not pending:
                        sel.unregister(proc.stdin)
                        stdin_registered = False
                    continue
                try:
                    chunk = os.read(key.fd, 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    sel.unregister(key.fileobj)
                    if tag == "out":
                        done = True
                    continue
                if tag == "err":
                    if len(err_buf) + len(chunk) > cap:
                        raise ListError("CLI output exceeded 1 MB.")
                    err_buf.extend(chunk)
                    continue
                total_out += len(chunk)
                if total_out > cap:
                    raise ListError("CLI output exceeded 1 MB.")
                out_buf.extend(chunk)
                while b"\n" in out_buf:
                    raw_line, _, rest = out_buf.partition(b"\n")
                    out_buf = bytearray(rest)
                    line = raw_line.decode(errors="replace").strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(msg, dict) or msg.get("id") != req_id:
                        continue
                    if "error" in msg:
                        done = True
                        break
                    result = msg.get("result")
                    if not isinstance(result, dict):
                        done = True
                        break
                    pages.append(result)
                    cursor = result.get("nextCursor")
                    if not cursor:
                        done = True
                        break
                    if len(pages) >= 20:
                        raise ListError("Codex model list did not finish.")
                    req_id += 1
                    next_req = {"jsonrpc": "2.0", "id": req_id, "method": "model/list", "params": {"cursor": cursor}}
                    pending += (json.dumps(next_req) + "\n").encode()
                    if not stdin_registered:
                        sel.register(proc.stdin, selectors.EVENT_WRITE, "in")
                        stdin_registered = True
    finally:
        sel.close()
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        _end_process_group(proc, pgid)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
    if cursor:
        raise ListError("Codex model list did not finish.")
    return pages


def read_codex(run: Runner, program: str = "codex") -> dict[str, Any]:
    version = cli_version("codex", program, run)
    prefix = getattr(run, "argv_prefix", None)
    if run is subprocess.run or prefix:
        pages = run_codex_rpc([*(prefix or ()), program, "app-server"], timeout=12)
    else:
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"clientInfo": {"name": "homebase", "version": "0"}}}
        ready = {"jsonrpc": "2.0", "method": "initialized", "params": {}}
        pages = []
        cursor = None
        req_id = 2
        lines = [json.dumps(init), json.dumps(ready)]
        for _ in range(20):
            params = {} if not cursor else {"cursor": cursor}
            request = [*lines, json.dumps({"jsonrpc": "2.0", "id": req_id, "method": "model/list", "params": params})]
            done = _run(run, [program, "app-server"], stdin="\n".join(request) + "\n", timeout=12)
            page = None
            for msg in _json_lines(done.stdout or ""):
                result = msg.get("result")
                if isinstance(result, dict) and ("data" in result or "models" in result or "nextCursor" in result):
                    page = result
            if page is None:
                break
            pages.append(page)
            cursor = page.get("nextCursor")
            req_id += 1
            if not cursor:
                break
        if cursor:
            raise ListError("Codex model list did not finish.")
    parsed = parse_codex_model_pages(pages)
    if not parsed["models"]:
        raise ListError("Codex did not list its models.")
    parsed["version"] = version
    return parsed


def read_claude(run: Runner, program: str = "claude") -> dict[str, Any]:
    version = cli_version("claude", program, run)
    request = {"type": "control_request", "request_id": "homebase-models",
               "request": {"subtype": "initialize"}}
    done = _run(run, [program, "--input-format", "stream-json", "--output-format", "stream-json",
                      "--verbose"], stdin=json.dumps(request) + "\n", timeout=12)
    parsed = None
    for msg in _json_lines(done.stdout or ""):
        if msg.get("type") in {"control_response", "control_request"} or "supportedModels" in msg or "response" in msg:
            candidate = parse_claude_initialize(msg)
            if candidate["models"]:
                parsed = candidate
                break
    if not parsed:
        raise ListError("Claude Code did not list its models.")
    parsed["version"] = version
    return parsed


def read_antigravity(run: Runner, program: str = "agy") -> dict[str, Any]:
    version = cli_version("antigravity", program, run)
    done = _run(run, [program, "models"], timeout=8)
    text = (done.stdout or "") + "\n" + (done.stderr or "")
    if done.returncode != 0 or "sign in" in text.lower():
        raise ListError("Antigravity did not list its models.")
    parsed = parse_agy_models(done.stdout or "")
    if not parsed["models"]:
        raise ListError("Antigravity did not list its models.")
    parsed["version"] = version
    if not parsed["efforts"]:
        parsed["effort_note"] = "Antigravity listed models, and no effort levels."
    return parsed


READERS = {
    "grok": read_grok,
    "codex": read_codex,
    "claude": read_claude,
    "antigravity": read_antigravity,
}

LIST_FIELDS = ("cli_version", "models", "names", "resolved", "efforts", "efforts_by_model", "default_model", "default_effort")
MODEL_LIST_TIMEOUT = 25


def public_model_list(parsed: dict) -> dict:
    """Only the fields homebase may store. No login text and no raw CLI output."""
    models = []
    names = {}
    given = parsed.get("names") if isinstance(parsed.get("names"), dict) else {}
    for item in parsed.get("models") or []:
        mid = _model_id(item.get("id") if isinstance(item, dict) else item)
        if mid and mid not in models:
            models.append(mid)
            label = ""
            if isinstance(item, dict):
                label = str(item.get("name") or "").strip()
            label = label or str(given.get(mid) or "").strip() or mid
            names[mid] = label[:80]
    efforts = [name for name in (parsed.get("efforts") or []) if name in RUNNER_EFFORTS]
    by_model = {}
    raw_by = parsed.get("efforts_by_model") or {}
    if isinstance(raw_by, dict):
        for mid, values in raw_by.items():
            key = _model_id(mid)
            if key:
                by_model[key] = [name for name in (values or []) if name in RUNNER_EFFORTS]
    version = str(parsed.get("version") or parsed.get("cli_version") or "").strip()[:120]
    resolved = {}
    raw_resolved = parsed.get("resolved") if isinstance(parsed.get("resolved"), dict) else {}
    for key, value in raw_resolved.items():
        alias, target = _model_id(key), _model_id(value)
        if alias in models and target:
            resolved[alias] = target
    out = {
        "cli_version": version,
        "models": models,
        "names": names,
        "efforts": efforts,
        "efforts_by_model": by_model,
        "default_model": _model_id(parsed.get("default_model")),
        "default_effort": _effort(parsed.get("default_effort")),
    }
    if resolved:
        out["resolved"] = resolved
    return out


def read_own_model_list(adapter: str) -> dict:
    """Read this process's own CLI. A separate process calls this, with a time limit."""
    if adapter not in READERS:
        raise ListError("Unknown CLI adapter.")
    parsed = READERS[adapter](subprocess.run, PROGRAMS[adapter])
    public = public_model_list(parsed)
    if not public["models"] or not public["cli_version"]:
        raise ListError("The CLI did not list its models.")
    return public


def _post_model_list(payload: dict) -> None:
    sock = os.environ.get("HOMEBASE_MCP_SOCKET") or DEFAULT_SOCKET_PATH
    _socket_post(sock, "/runner/models", payload, timeout=5)


def _model_list_loop(adapter: str, runtime: Path) -> None:
    seen = ""
    while True:
        try:
            version = cli_version(adapter, PROGRAMS[adapter], subprocess.run)
        except (OSError, subprocess.SubprocessError, ListError):
            version = ""
        if version and version != seen:
            try:
                done = run_capped(
                    [sys.executable, "-I", str(Path(__file__).resolve()), "--list-models", adapter],
                    timeout=MODEL_LIST_TIMEOUT,
                )
                payload = json.loads(done.stdout) if done.returncode == 0 else None
                if isinstance(payload, dict):
                    clean = public_model_list(payload)
                    if clean["models"] and clean["cli_version"]:
                        _post_model_list(clean)
                        seen = clean["cli_version"]
            except (OSError, subprocess.SubprocessError, ValueError, http.client.HTTPException):
                pass
        time.sleep(60)


def start_model_list_watch(adapter: str, runtime: Path) -> None:
    """Read the model list at start, and again when the CLI version changes. Does not touch the session."""
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("HOMEBASE_NO_LIVE_CLI_MODELS") == "1":
        return
    if adapter not in READERS:
        return
    threading.Thread(target=_model_list_loop, args=(adapter, Path(runtime)), daemon=True).start()

# --- The "no permission questions" switch of each bot card -------------------------------------------------------
# Each CLI's own documented setting in the bot's user config, with deny rules for sudo, git push and homebase-deploy.
# The deny rules are a second layer; the bot's missing credentials are the real limit.

PERMISSION_FILES = {
    "claude": ".claude/settings.json",
    "codex": ".codex/config.toml",
    "antigravity": ".gemini/antigravity-cli/settings.json",
    "grok": ".grok/config.toml",
}
PERMISSION_SNAPSHOT = ".homebase-permissions.json"
PERM_CODEX_RULES = ".codex/rules/homebase-deny.rules"
PERM_BASH_DENY = (
    "Bash(sudo *)", "Bash(*/sudo *)",
    "Bash(git push *)", "Bash(git -C * push *)", "Bash(git -c * push *)",
    "Bash(homebase-deploy *)", "Bash(*/homebase-deploy *)", "Bash(bash *homebase-deploy *)",
)
PERM_AGY_DENY = (
    "command(sudo)", "command(git push)", "command(homebase-deploy)",
    "command(regex:.*/sudo)", "command(regex:.*/homebase-deploy)",
)
PERM_CODEX_DENY = '''# Written by homebase while this bot runs without permission questions.
prefix_rule(pattern = ["sudo"], decision = "forbidden", justification = "Root steps go through an approval.")
prefix_rule(pattern = ["git", "push"], decision = "forbidden", justification = "Only the owner pushes.")
prefix_rule(pattern = ["homebase-deploy"], decision = "forbidden", justification = "Only the owner deploys.")
'''
class PermissionRefused(ValueError):
    pass


def _perm_read(path: Path) -> str | None:
    if path.is_symlink():
        raise PermissionRefused(f"{path.name} is a link")
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _perm_write(path: Path, text: str | None) -> None:
    if path.is_symlink():
        raise PermissionRefused(f"{path.name} is a link")
    if text is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
        os.fchmod(tmp.fileno(), mode)
        tmp.write(text)
    os.replace(tmp.name, path)


def _perm_json(text: str | None) -> dict:
    try:
        data = json.loads(text) if text and text.strip() else {}
    except ValueError:
        raise PermissionRefused("the settings file is not valid JSON") from None
    if not isinstance(data, dict):
        raise PermissionRefused("the settings file is not a JSON object")
    return data


def _perm_dump(data: dict) -> str:
    return json.dumps(data, indent=2) + "\n"


def _perm_toml(text: str | None) -> dict:
    try:
        return tomllib.loads(text or "")
    except tomllib.TOMLDecodeError:
        raise PermissionRefused("the settings file is not valid TOML") from None


def align_agy_settings(home: Path) -> bool:
    """Align the chat allows in Antigravity's own settings.json. Changes no permission mode."""
    home = Path(home)
    servers = configured_hub_servers(home)
    if not servers:
        return False
    path = home / PERMISSION_FILES["antigravity"]
    data = _perm_json(_perm_read(path))
    perms = _perm_table(data, "permissions")
    if not isinstance(perms.get("allow", []), list):
        raise PermissionRefused("permissions.allow is not a list")
    new = align_chat_allowlist(perms.get("allow", []), servers)
    if new == perms.get("allow"):
        return False
    perms["allow"] = new
    _perm_write(path, _perm_dump(data))
    return True


def _perm_merge(have, extra) -> list:
    if have is None:
        have = []
    if not isinstance(have, list):
        raise PermissionRefused("a deny list is not a list")
    return [*have, *(rule for rule in extra if rule not in have)]


def _perm_table(data: dict, key: str) -> dict:
    value = data.setdefault(key, {})
    if not isinstance(value, dict):
        raise PermissionRefused(f"{key} is not a table")
    return value


# --- TOML, edited in place so comments and layout stay -------------------------------------------------------------

_perm_HEADER = re.compile(r"^\s*\[\[?\s*([^\[\]]+?)\s*\]\]?\s*(?:#.*)?$")


def _perm_sections(lines: list[str]) -> dict[str, tuple[int, int]]:
    """{table: (first body line, end line)}; "" is the top of the file."""
    heads = [("", -1)]
    in_string = None
    depth = 0
    for i, line in enumerate(lines):
        if in_string is None and depth == 0 and (m := _perm_HEADER.match(line)):
            heads.append((m.group(1).replace('"', ""), i))
            continue
        for quote in ('"""', "'''"):
            if line.count(quote) % 2:
                in_string = None if in_string == quote else quote
        if in_string is None:
            code = re.sub(r'"(?:\\.|[^"\\])*"|\'[^\']*\'', "", line).split("#", 1)[0]
            depth = max(0, depth + code.count("[") - code.count("]"))
    return {name: (start + 1, heads[n + 1][1] if n + 1 < len(heads) else len(lines)) for n, (name, start) in enumerate(heads)}


def _perm_find_key(lines: list[str], table: str, key: str) -> tuple[int, int] | None:
    span = _perm_sections(lines).get(table)
    if span is None:
        return None
    pattern = re.compile(rf'^\s*["\']?{re.escape(key)}["\']?\s*=')
    for i in range(*span):
        if pattern.match(lines[i]):
            end = i + 1
            while True:
                try:
                    tomllib.loads("".join(lines[i:end]))
                    return i, end
                except tomllib.TOMLDecodeError:
                    if end >= span[1]:
                        raise PermissionRefused(f"can't read {key}") from None
                    end += 1
    return None


def _perm_toml_set(text: str, table: str, key: str, value) -> str:
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    new = f"{key} = {json.dumps(value)}\n"
    found = _perm_find_key(lines, table, key)
    if found:
        lines[found[0]:found[1]] = [new]
    elif table in (spans := _perm_sections(lines)):
        lines.insert(spans[table][0], new)
    else:
        if lines and lines[-1].strip():
            lines.append("\n")
        lines += [f"[{table}]\n", new]
    out = "".join(lines)
    data = _perm_toml(out)
    for part in table.split(".") if table else ():
        data = data.get(part, {}) if isinstance(data, dict) else {}
    if data.get(key) != value:
        raise PermissionRefused(f"can't set {key}")
    return out


def _perm_toml_restore(text: str, before: str, table: str, key: str) -> str:
    lines, old = text.splitlines(keepends=True), before.splitlines(keepends=True)
    now, was = _perm_find_key(lines, table, key), _perm_find_key(old, table, key)
    back = [line if line.endswith("\n") else line + "\n" for line in old[was[0]:was[1]]] if was else []
    if now:
        lines[now[0]:now[1]] = back
    elif back:
        span = _perm_sections(lines).get(table)
        if span:
            lines[span[0]:span[0]] = back
        else:
            lines += [f"[{table}]\n", *back]
    if table and table not in _perm_sections(old):
        span = _perm_sections(lines).get(table)
        if span and not "".join(lines[span[0]:span[1]]).strip():
            del lines[span[0] - 1:span[1]]
    return "".join(lines)


# --- per CLI --------------------------------------------------------------------------------------------------------

def _perm_codex_hubs(data: dict) -> list[str]:
    servers = data.get("mcp_servers")
    if not isinstance(servers, dict):
        return []
    return [f"mcp_servers.{name}" for name, spec in servers.items()
            if _MCP_SERVER_RE.fullmatch(name) and isinstance(spec, dict) and isinstance(spec.get("command"), str)
            and Path(spec["command"]).name in HUB_BRIDGES]


def _perm_on(adapter: str, text: str | None) -> str:
    if adapter == "claude":
        data = _perm_json(text)
        perms = _perm_table(data, "permissions")
        perms["defaultMode"] = "bypassPermissions"
        perms["deny"] = _perm_merge(perms.get("deny"), PERM_BASH_DENY)
        data["skipDangerousModePermissionPrompt"] = True
        return _perm_dump(data)
    if adapter == "antigravity":
        data = _perm_json(text)
        data["toolPermission"] = "always-proceed"
        data["artifactReviewPolicy"] = "always-proceed"
        perms = _perm_table(data, "permissions")
        perms["deny"] = _perm_merge(perms.get("deny"), PERM_AGY_DENY)
        return _perm_dump(data)
    data = _perm_toml(text)
    if adapter == "codex":
        if isinstance(data.get("approval_policy"), dict) and "approval_policy" in _perm_sections((text or "").splitlines()):
            raise PermissionRefused("approval_policy is a table here")
        out = _perm_toml_set(text or "", "", "approval_policy", "never")
        # Under "never" a narrower sandbox can't ask to write outside its root, so the bot's Unix user is the limit.
        out = _perm_toml_set(out, "", "sandbox_mode", "danger-full-access")
        # Under "never" Codex refuses an MCP call that would have asked, so the hub's own tools are approved.
        for table in _perm_codex_hubs(data):
            out = _perm_toml_set(out, table, "default_tools_approval_mode", "approve")
        return out
    if adapter == "grok":
        out = _perm_toml_set(text or "", "ui", "permission_mode", "always-approve")
        deny = (data.get("permission") or {}).get("deny")
        return _perm_toml_set(out, "permission", "deny", _perm_merge(deny, PERM_BASH_DENY))
    raise PermissionRefused("this CLI has no such setting")


_perm_JSON_KEYS = {
    "claude": (("permissions", "defaultMode"), ("permissions", "deny"), ("skipDangerousModePermissionPrompt",)),
    "antigravity": (("toolPermission",), ("artifactReviewPolicy",), ("permissions", "deny")),
}
_perm_TOML_KEYS = {"codex": (("", "approval_policy"), ("", "sandbox_mode")), "grok": (("ui", "permission_mode"), ("permission", "deny"))}


def _perm_off(adapter: str, current: str | None, before: str | None) -> str | None:
    """Put back only the settings this switch changed, when the CLI has changed others since."""
    if adapter in _perm_JSON_KEYS:
        data, old = _perm_json(current), _perm_json(before)
        for keys in _perm_JSON_KEYS[adapter]:
            here, there = data, old
            for key in keys[:-1]:
                here, there = _perm_table(here, key), there.get(key) or {}
            if keys[-1] in there:
                here[keys[-1]] = there[keys[-1]]
            else:
                here.pop(keys[-1], None)
            if len(keys) == 2 and not here and keys[0] not in old:
                data.pop(keys[0])
        return _perm_dump(data) if data or before is not None else None
    _perm_toml(current)
    out = current or ""
    keys = list(_perm_TOML_KEYS[adapter])
    if adapter == "codex":
        keys += [(table, "default_tools_approval_mode") for table in _perm_codex_hubs(_perm_toml(current))]
    for table, key in keys:
        out = _perm_toml_restore(out, before or "", table, key)
    _perm_toml(out)
    return out if out.strip() or before is not None else None


def _perm_codex_session(home: Path):
    """The approval policy and sandbox mode of Codex's latest session, which a resumed session keeps."""
    try:
        files = sorted((Path(home) / ".codex/sessions").glob("*/*/*/rollout-*.jsonl"), key=lambda p: p.stat().st_mtime)
        if not files:
            return None
        found = None
        with files[-1].open("rb") as lines:
            for line in lines:
                if b'"turn_context"' in line[:200]:
                    found = line
        if not found:
            return None
        payload = json.loads(found)["payload"]
        sandbox = payload.get("sandbox_policy")
        return {"approval_policy": payload.get("approval_policy"),
                "sandbox_mode": sandbox.get("type") if isinstance(sandbox, dict) else None}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


CLAUDE_STATE = ".claude.json"
CLAUDE_AUTO_OFFER_SEEN = "hasSeenAutoDefaultNudge"
CLAUDE_STATE_MAX_BYTES = 16 * 1024 * 1024


def _perm_claude_state(path: Path):
    """(exists, data). data is None when the file exists but is not a readable JSON object: a link, not a regular
    file, over the size limit, not UTF-8, not JSON, or JSON that is not an object. Such a file is left alone."""
    if not os.path.lexists(path):
        return False, None
    try:
        if os.path.islink(path) or not os.path.isfile(path) or path.stat().st_size > CLAUDE_STATE_MAX_BYTES:
            return True, None
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return True, None
    return True, data if isinstance(data, dict) else None


def _perm_claude_offer(home: Path, snap: dict | None, on: bool | None) -> dict | None:
    """Claude Code 2.1.358 asks once, at start, "Make auto mode your default permission mode?" when the default
    is bypass permissions, with "Yes" preselected. Mark that offer as seen while the switch is on, so the bot
    keeps bypass permissions and no start-up question holds delivery. A .claude.json that exists but cannot be
    read as a JSON object is left byte for byte as it is, and the rest of the switch still goes ahead.
    on None: only the earlier value, for the snapshot. Returns the snapshot fields to keep."""
    path = home / CLAUDE_STATE
    exists, current = _perm_claude_state(path)
    if on is None or on:
        recorded = snap.get("auto_offer") if snap is not None and "auto_offer" in snap else None
        have_record = snap is not None and "auto_offer" in snap
        # A skipped first read is not a prior value. Once the file can be read, record what it actually had.
        if have_record and recorded == "skipped" and not exists:
            kept = {"auto_offer": "missing"}
        elif have_record and not (recorded == "skipped" and current is not None):
            kept = {"auto_offer": recorded}
        elif not exists:
            kept = {"auto_offer": "missing"}
        elif current is None:
            kept = {"auto_offer": "skipped"}
        elif CLAUDE_AUTO_OFFER_SEEN not in current:
            kept = {"auto_offer": "absent"}
        elif current[CLAUDE_AUTO_OFFER_SEEN] is None:
            kept = {"auto_offer": "null"}
        else:
            kept = {"auto_offer": current[CLAUDE_AUTO_OFFER_SEEN]}
        if on and not exists:
            _perm_write(path, _perm_dump({CLAUDE_AUTO_OFFER_SEEN: True}))
        elif on and current is not None and current.get(CLAUDE_AUTO_OFFER_SEEN) is not True:
            current[CLAUDE_AUTO_OFFER_SEEN] = True
            _perm_write(path, _perm_dump(current))
        return kept
    if not snap or current is None:
        return None
    was = snap.get("auto_offer")
    if was in (None, "skipped"):
        return None
    if current.get(CLAUDE_AUTO_OFFER_SEEN) is not True:
        return None  # changed since; leave it
    if was == "missing":
        if set(current) == {CLAUDE_AUTO_OFFER_SEEN}:
            path.unlink()
            return None
        was = "absent"
    if was == "absent":
        current.pop(CLAUDE_AUTO_OFFER_SEEN, None)
    elif was == "null":
        current[CLAUDE_AUTO_OFFER_SEEN] = None
    else:
        current[CLAUDE_AUTO_OFFER_SEEN] = was
    _perm_write(path, _perm_dump(current))
    return None


PERMISSION_CONFIRMED_ON = ".homebase-permissions-confirmed-on"


def permissions_on(adapter: str, home: Path) -> bool:
    return (Path(home) / PERMISSION_SNAPSHOT).is_file()


def permissions_confirmed_on(home: Path) -> bool:
    """True only after the switch was successfully turned on, and not after an off was requested."""
    path = Path(home) / PERMISSION_CONFIRMED_ON
    return path.is_file() and not path.is_symlink()


def apply_permissions(adapter: str, home: Path, on: bool) -> str:
    """Turn the no-questions settings on or off in HOME. Returns "on" or "off"."""
    if adapter not in PERMISSION_FILES:
        raise PermissionRefused("this CLI has no such setting")
    home = Path(home)
    path, snap_path = home / PERMISSION_FILES[adapter], home / PERMISSION_SNAPSHOT
    if not on:
        # Clear confirmation before any read, so a later read or parse error cannot leave it in place.
        (home / PERMISSION_CONFIRMED_ON).unlink(missing_ok=True)
    current = _perm_read(path)
    snap_text = _perm_read(snap_path)
    snap = _perm_json(snap_text) if snap_text is not None else None
    if on:
        before = snap["before"] if snap else current
        base = current
        if snap and current != snap["after"]:
            base = _perm_off(adapter, current, before)
        elif snap:
            base = before
        after = _perm_on(adapter, base)
        rules = home / PERM_CODEX_RULES
        old_rules = snap.get("rules") if snap else (_perm_read(rules) if adapter == "codex" else None)
        record = {"adapter": adapter, "before": before, "after": after, "rules": old_rules}
        if adapter == "codex":
            record["session"] = snap.get("session") if snap else _perm_codex_session(home)
            if not snap and record["session"] is None:
                old = _perm_toml(before)
                record["session"] = {k: old.get(k) for k in ("approval_policy", "sandbox_mode")}
        if adapter == "claude":
            record.update(_perm_claude_offer(home, snap, None) or {})
        _perm_write(snap_path, _perm_dump(record))  # saved first, so a stop halfway can still be undone
        if adapter == "claude":
            _perm_claude_offer(home, snap, True)
        if adapter == "codex":
            _perm_write(rules, PERM_CODEX_DENY)
        _perm_write(path, after)
        _perm_write(home / PERMISSION_CONFIRMED_ON, "on\n")
        return "on"
    if snap is None:
        return "off"
    before = snap["before"]
    restored = before if current in (snap["after"], before) else _perm_off(adapter, current, before)
    _perm_write(path, restored)
    if adapter == "codex":
        _perm_write(home / PERM_CODEX_RULES, snap.get("rules"))
    if adapter == "claude":
        _perm_claude_offer(home, snap, False)
    snap_path.unlink()
    return "off"

def sync_permissions(adapter, home, socket_path, post=None):
    """Ask the hub what this start should do with the no-questions settings, and do it. Never stops a start."""
    post = post or (lambda payload: _socket_post(socket_path, "/runner/permissions", payload, timeout=5))
    try:
        data = post({"state": "on" if permissions_on(adapter, home) else "off"})
        if not isinstance(data, dict) or "apply" not in data:
            raise PermissionRefused("the permission switch decision could not be read")
        want = data["apply"]
    except (OSError, ValueError, AttributeError, http.client.HTTPException) as exc:
        raise PermissionRefused("the permission switch decision could not be read") from exc
    if want is None:
        return None
    if want not in ("on", "off"):
        raise PermissionRefused("the permission switch decision could not be read")
    try:
        state, error = apply_permissions(adapter, home, want == "on"), ""
    except (OSError, ValueError, KeyError) as exc:
        state, error = ("on" if permissions_on(adapter, home) else "off"), str(exc)[:200]
        if want == "off":
            try:
                post({"done": state, "error": error})
            except (OSError, ValueError, http.client.HTTPException):
                pass
            raise PermissionRefused("turning the permission switch off could not be confirmed") from exc
    try:
        post({"done": state, "error": error})
    except (OSError, ValueError, http.client.HTTPException):
        pass
    return state


def agy_denies(home):
    """The deny rules in the bot's own Antigravity settings, while the no-questions switch is on."""
    if not home or not permissions_on("antigravity", home):
        return []
    try:
        deny = (_perm_json(_perm_read(Path(home) / PERMISSION_FILES["antigravity"])).get("permissions") or {}).get("deny")
    except (OSError, ValueError, AttributeError):
        return list(PERM_AGY_DENY)
    return [rule for rule in deny if isinstance(rule, str)] if isinstance(deny, list) else list(PERM_AGY_DENY)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="homebase-bot")
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--continuous", action="store_true")
    mode.add_argument("--managed", action="store_true", help="run once under the system sandbox unit")
    args = parser.parse_args(argv)
    directory = args.directory.absolute()
    meta = _read_bundle(directory)
    child_env = build_child_env(os.environ)
    cmd = command(meta, args.continuous, env=child_env, workspace=directory, tools=agy_tools(meta["adapter"], child_env))
    # One bot, one session. The lock is on the folder: a model change replaces bot.json.
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("This bot already has a session open. Close it, or stop the bot, first.") from None
        if args.continuous or args.managed:
            if meta["uid"] != os.getuid() or not pwd.getpwuid(os.getuid()).pw_name.startswith("agent-"):
                raise ValueError("An enrolled sandbox account is required.")
        link_shared(meta["adapter"], child_env)
        if args.continuous or args.managed:
            if args.managed:
                register_cli(directory, meta, PROGRAMS[meta["adapter"]])
                sync_permissions(meta["adapter"], Path(child_env.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir),
                                 child_env.get("HOMEBASE_MCP_SOCKET") or DEFAULT_SOCKET_PATH)
            return supervise(directory, os.environ["RUNTIME_DIRECTORY"], continuous=args.continuous)
        return subprocess.run(cmd, cwd=directory, env=child_env).returncode
    finally:
        os.close(lock)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--list-models"] and len(sys.argv) == 3:
        # Prints only model ids, names, effort levels and the CLI version.
        adapter = _resolve_child_adapter(sys.argv[2])
        if adapter is None:
            sys.exit("Unknown runner adapter.")
        try:
            print(json.dumps(read_own_model_list(adapter)))
        except (OSError, subprocess.SubprocessError, ListError, ValueError):
            sys.exit(1)
        sys.exit(0)
    if sys.argv[1:2] == ["--install"] and len(sys.argv) == 3:
        payload = json.loads(Path(sys.argv[2]).read_text())
        if not os.getuid() or os.getuid() != payload["uid"]:
            sys.exit("Install as the dedicated bot account.")
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        home.chmod(0o700)
        export_bundle(home / "runner", payload, payload.pop("text"))
        install_connector(home, home / "runner", payload["adapter"], payload.get("server"), payload.get("hub_socket"))
        sys.exit(0)
    if sys.argv[1:2] == ["--safe-compact"] and len(sys.argv) == 4:
        # --safe-compact TMUX_SOCKET ADAPTER: prints "sent", "needs owner" or "failed".
        print(safe_compact(sys.argv[2], "bot", sys.argv[3]))
        sys.exit(0)
    if sys.argv[1:2] == ["--busy"] and len(sys.argv) == 4:
        # --busy TMUX_SOCKET ADAPTER: is the CLI in the middle of something?
        print("busy" if screen_is_busy(capture_screen(sys.argv[2], "bot"), sys.argv[3]) else "idle")
        sys.exit(0)
    if sys.argv[1:2] == ["--set-config"] and len(sys.argv) == 3:
        payload = json.loads(Path(sys.argv[2]).read_text())
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        set_bundle_config(home / "runner", model=payload.get("model") or "", effort=payload.get("effort") or "")
        sys.exit(0)
    if sys.argv[1:2] == ["--child"] and len(sys.argv) == 4:
        adapter = _resolve_child_adapter(sys.argv[2])
        if adapter is None:
            sys.exit("Unknown runner adapter.")
        child_env = build_child_env(os.environ)
        model, effort = "", ""
        meta_file = Path(os.getcwd()) / "bot.json"
        if meta_file.is_file() and not meta_file.is_symlink():
            try:
                bmeta = json.loads(meta_file.read_text())
                model = bmeta.get("model") or ""
                effort = bmeta.get("effort") or ""
            except (OSError, ValueError):
                pass
        sl_path = Path(sys.argv[3]).parent / "status_line.json" if adapter == "claude" else None
        rc = subprocess.run(child_argv(adapter, env=child_env, workspace=os.getcwd(),
                                       model=model or None, effort=effort or None,
                                       tools=agy_tools(adapter, child_env),
                                       status_line_path=sl_path), env=child_env).returncode
        Path(sys.argv[3]).write_text(str(rc if rc >= 0 else 128 - rc))
        sys.exit(rc)
    sys.exit(main())
