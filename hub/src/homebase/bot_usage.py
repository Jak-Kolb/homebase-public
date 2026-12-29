"""Usage readers and read-only git worktree artifact capture for automatic bot handoffs.

Each CLI (Claude Code, Codex, Antigravity, Grok) exposes usage differently:
- Claude Code: statusLine JSON (preferred) or pane footer; cutoff from StopFailure hook or runner turn_error.
- Codex: pane footer ("% left") or rollout session JSONL token_count (distinguished by window_minutes); cutoff from turn_error.
- Antigravity: flat quota map (e.g. {"gemini-weekly": {"remaining_fraction", "reset_time", "reset_in_seconds"}})
  or pane footer, verified against the active model group; mismatch -> "can't read limit".
- Grok: weekly creditUsagePercent JSON, /usage panel (polled ONLY when idle, empty composer, owner not attached,
  rate-limited, waiting for panel load before reading, and always closed with Escape), and runner turn_error
  (503/529 sets needs_second_check; rate-limit sets cutoff).

Unknown or stale readings NEVER count as 0% used. Percentages >100% clamp to 100.0% (never unknown).
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import zlib
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable


MAX_PATCH_BYTES = 512 * 1024
MAX_BUNDLE_BYTES = 1024 * 1024
MAX_COMMIT_LOG_BYTES = 512 * 1024
GROK_USAGE_POLL_MIN_SECONDS = 240.0
GROK_USAGE_LOAD_WAIT_STEPS = 6
GROK_USAGE_LOAD_WAIT_STEP_SEC = 0.4
# Precision tolerances for countdown reset matching (no 15-min bucket edge double-fires)

CANT_READ_LIMIT = "can't read limit"

# Regexes for footer / panel parsing
_CLAUDE_5H_RE = re.compile(
    r"(?:5h|5-hour|session)\D{0,15}(\d+(?:\.\d+)?)\s*%(?:\s*used)?(?:\s*\(([^)]{1,24})\))?",
    re.I,
)
_CLAUDE_7D_RE = re.compile(
    r"(?:7d|weekly|week)\D{0,15}(\d+(?:\.\d+)?)\s*%(?:\s*used)?(?:\s*\(([^)]{1,24})\))?",
    re.I,
)
_RESET_COUNTDOWN_RE = re.compile(
    r"(?:resets?\s+in\s+|in\s+)?(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?",
    re.I,
)
_RESET_PHRASE_RE = re.compile(r"(?:resets?(?:\s+in)?\s+)([0-9a-zA-Z: .+-]{2,32})", re.I)

_CODEX_5H_LEFT_RE = re.compile(r"(?:5h|5-hour)\D{0,15}(\d+(?:\.\d+)?)\s*%\s*left", re.I)
_CODEX_7D_LEFT_RE = re.compile(r"(?:weekly|7d|week)\D{0,15}(\d+(?:\.\d+)?)\s*%\s*left", re.I)
_CODEX_5H_USED_RE = re.compile(r"(?:5h|5-hour)\D{0,15}(\d+(?:\.\d+)?)\s*%\s*used", re.I)
_CODEX_7D_USED_RE = re.compile(r"(?:weekly|7d|week)\D{0,15}(\d+(?:\.\d+)?)\s*%\s*used", re.I)

_AGY_PCT_RE = re.compile(
    r"(?:quota|5h|5-hour)\D{0,15}(\d+(?:\.\d+)?)\s*%(?:\s*(left|used))?(?:\s*\(([^)]{1,24})\))?",
    re.I,
)
_AGY_WEEKLY_RE = re.compile(
    r"(?:weekly|7d)\D{0,15}(\d+(?:\.\d+)?)\s*%(?:\s*(left|used))?(?:\s*\(([^)]{1,24})\))?",
    re.I,
)

# Grok /usage panel: "Weekly limit (SuperGrok)" followed by a bar line and "42%" on a later line,
# or single-line "Weekly limit: 42%".
_GROK_PANEL_HEADER_RE = re.compile(r"weekly\s+limit(?:\s*\([^)]*\))?", re.I)
_GROK_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%(?:\s*(used|left))?", re.I)

# Turn-error cutoff patterns (ONLY matched against runner turn_error or StopFailure hook, never scrollback)
_CUTOFF_ERR_RE = re.compile(
    r"rate[ _-]?limit|usage limit|quota exceeded|out of (?:usage|credits|quota)|"
    r"credit limit|limit reached|too many requests|429",
    re.I,
)
_GROK_CAPACITY_RE = re.compile(r"\b(503|529)\b|overloaded|temporarily unavailable|capacity", re.I)


@dataclass(frozen=True)
class UsageReading:
    cli: str
    pct_5h: float | None = None
    reset_5h: str = ""
    pct_weekly: float | None = None
    reset_weekly: str = ""
    model_group: str = ""
    status: str = "unknown"  # "ok" | "unknown" | "can't read limit"
    status_note: str = ""
    cutoff: bool = False
    needs_second_check: bool = False


@dataclass(frozen=True)
class WorktreeArtifact:
    base_commit: str = ""
    head_commit: str = ""
    patch_text: str = ""
    bundle_b64: str = ""
    withheld_reason: str = ""
    commit_log_text: str = ""


def _clamp_pct(val: object) -> float | None:
    """Convert a numeric percentage to [0.0, 100.0]. Values >100% clamp to 100.0 (never unknown)."""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f < 0.0:
        return None
    if f > 100.0:
        return 100.0
    return round(f, 2)


def _hub_scanners_available() -> bool:
    try:
        from homebase.secret_scan import find_secret  # noqa: F401
        from homebase import plugins  # noqa: F401
        return True
    except ImportError:
        return False


def check_text_and_plugins(label: str, text: str) -> str | None:
    """Run credential scan AND all active plugin text_checks (neural data, B2T test sentences, etc.).

    When invoked from the standalone installed runner (/usr/bin/python3 -I) where homebase is not
    importable, returns None locally; the hub always runs the full scan on patch, commit_log_text,
    and bundle_b64 in publish_handoff().
    """
    if not text:
        return None
    try:
        from homebase.secret_scan import find_secret
        from homebase import plugins
    except ImportError:
        return None
    kind = find_secret(text)
    if kind:
        return f"{label} looks like it contains a {kind}"
    for check in plugins.active().text_checks:
        problem = check(text)
        if problem:
            return f"{label}: {problem}"
    return None


def parse_reset_estimate(reset_text: str, now_dt: datetime | None = None) -> tuple[float | None, float]:
    """Parse a reset timestamp or countdown into (estimated_reset_epoch_sec, precision_sec).

    Precision reflects the coarsest unit shown so ticking countdowns stay on one window:
    - ISO / seconds / minute countdown ("2h10m", "45m"): precision 120s
    - Hour-only countdown ("1d22h", "5h"): precision 3900s (1h + 5m jitter)
    - Day-only countdown ("3d"): precision 86700s (1d + 5m jitter)
    - Unparseable / empty: (None, 0.0)
    """
    dt = now_dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    raw = (reset_text or "").strip()
    if not raw:
        return None, 0.0

    if re.fullmatch(r"\d+(?:\.\d+)?", raw):
        val = float(raw)
        if val > 1e12:
            val /= 1000.0
        if val >= 1_000_000_000.0:
            return val, 120.0

    iso_candidate = raw.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(iso_candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp(), 120.0
    except ValueError:
        pass

    m_sec = re.fullmatch(r"(\d+(?:\.\d+)?)\s*s(?:ec(?:onds?)?)?", raw, re.I)
    if m_sec:
        return (dt + timedelta(seconds=float(m_sec.group(1)))).timestamp(), 120.0

    m_cd = _RESET_COUNTDOWN_RE.search(raw)
    if m_cd and any(m_cd.groups()):
        days = int(m_cd.group(1) or 0)
        hours = int(m_cd.group(2) or 0)
        mins = int(m_cd.group(3) or 0)
        total_sec = days * 86400 + hours * 3600 + mins * 60
        if total_sec > 0:
            if m_cd.group(3) is not None:
                precision = 120.0
            elif m_cd.group(2) is not None:
                precision = 3900.0
            else:
                precision = 86700.0
            return (dt + timedelta(seconds=total_sec)).timestamp(), precision

    return None, 0.0


def resolve_window_id(
    reset_text: str,
    now_dt: datetime | None = None,
    *,
    prev_window_id: str = "",
    prev_reset_ts: float | None = None,
    prev_precision: float = 0.0,
    below_reset_floor: bool = False,
) -> tuple[str, float | None, float]:
    """Resolve a stable window_id by comparing against the stored reset within the countdown's precision.

    Never uses fixed 15-minute buckets (which double-fire near bucket edges and drift on hourly/daily countdowns).
    For CLIs with no reset text (e.g. Codex footer without countdown), stays on one hysteresis window
    until usage drops below the reset floor.
    """
    dt = now_dt or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    raw = (reset_text or "").strip()

    est_ts, prec = parse_reset_estimate(raw, dt)
    if est_ts is not None:
        if prev_window_id and prev_reset_ts is not None:
            tol = max(prec, prev_precision or 0.0)
            if abs(est_ts - prev_reset_ts) <= tol:
                return prev_window_id, prev_reset_ts, tol
        return f"ts:{int(round(est_ts))}", est_ts, prec

    if raw:
        cleaned = re.sub(r"\s+", " ", raw.lower()).strip()
        wid = f"txt:{cleaned[:64]}"
        return wid, None, 0.0

    if below_reset_floor:
        return "", None, 0.0
    if prev_window_id.startswith("noreset:"):
        return prev_window_id, None, 0.0
    return f"noreset:{int(dt.timestamp())}", None, 0.0


def normalize_window_id(reset_text: str, now_dt: datetime | None = None) -> str:
    """Stateless convenience wrapper around resolve_window_id."""
    wid, _, _ = resolve_window_id(reset_text, now_dt)
    return wid


def _fresh_reading_under_limit(
    pct_5h: float | None,
    pct_weekly: float | None,
    *,
    headroom_5h: float = 85.0,
    headroom_weekly: float = 90.0,
    prev_pct_5h: float | None = None,
    prev_pct_weekly: float | None = None,
) -> bool:
    """True ONLY when a fresh numeric reading clearly indicates a reset (not a lagging footer on a 429).

    Never hard-codes 95/98: a real 429 can hit while the footer lags at 88%, 93%, or 94.9%.
    Treats a reading as already reset only when every present percentage is strictly below
    config headroom AND either shows a clear drop (>= 20 pts) from the prior reading or,
    when no prior reading is available, is well under headroom (>= 15 pts below).
    """
    if pct_5h is None and pct_weekly is None:
        return False
    if pct_5h is not None and pct_5h >= headroom_5h:
        return False
    if pct_weekly is not None and pct_weekly >= headroom_weekly:
        return False
    if prev_pct_5h is not None or prev_pct_weekly is not None:
        dropped_5h = pct_5h is not None and prev_pct_5h is not None and (prev_pct_5h - pct_5h) >= 20.0
        dropped_7d = pct_weekly is not None and prev_pct_weekly is not None and (prev_pct_weekly - pct_weekly) >= 20.0
        return dropped_5h or dropped_7d
    well_5h = pct_5h is None or pct_5h <= (headroom_5h - 15.0)
    well_7d = pct_weekly is None or pct_weekly <= (headroom_weekly - 15.0)
    return well_5h and well_7d


def _detect_cutoff_from_error(cli: str, turn_error: str, stop_failure: dict | None) -> tuple[bool, bool, str]:
    """Detect mid-turn cutoff ONLY from explicit runner turn_error or StopFailure hook.

    Never scans pane scrollback.
    Returns (cutoff, needs_second_check, note).
    """
    if isinstance(stop_failure, dict):
        reason = str(stop_failure.get("reason") or stop_failure.get("error") or "").strip()
        if reason and _CUTOFF_ERR_RE.search(reason):
            return True, False, f"StopFailure: {reason[:120]}"
    err = (turn_error or "").strip()
    if not err:
        return False, False, ""
    if cli == "grok" and _GROK_CAPACITY_RE.search(err) and not _CUTOFF_ERR_RE.search(err):
        return False, True, f"Grok capacity error (needs second check): {err[:120]}"
    if _CUTOFF_ERR_RE.search(err):
        return True, False, f"turn error: {err[:120]}"
    return False, False, ""


def _extract_reset_text(text: str) -> str:
    m = _RESET_PHRASE_RE.search(text or "")
    return m.group(1).strip().rstrip(".,;)") if m else ""


def _parse_claude(
    *, status_line: dict | None, pane_text: str, turn_error: str, stop_failure: dict | None
) -> UsageReading:
    cutoff, needs_2nd, note = _detect_cutoff_from_error("claude", turn_error, stop_failure)
    if isinstance(status_line, dict):
        rl = status_line.get("rate_limits") or status_line
        five = rl.get("five_hour") if isinstance(rl, dict) else None
        week = rl.get("seven_day") if isinstance(rl, dict) else None
        p5 = _clamp_pct(five.get("used_percentage") if isinstance(five, dict) else rl.get("pct_5h"))
        p7 = _clamp_pct(week.get("used_percentage") if isinstance(week, dict) else rl.get("pct_weekly"))
        r5 = str((five.get("resets_at") if isinstance(five, dict) else "") or "")
        r7 = str((week.get("resets_at") if isinstance(week, dict) else "") or "")
        if p5 is not None or p7 is not None:
            return UsageReading(
                cli="claude", pct_5h=p5, reset_5h=r5, pct_weekly=p7, reset_weekly=r7,
                status="ok", status_note=note, cutoff=False if _fresh_reading_under_limit(p5, p7) else cutoff,
                needs_second_check=False if _fresh_reading_under_limit(p5, p7) else needs_2nd,
            )

    if pane_text:
        footer = "\n".join(pane_text.splitlines()[-8:])
        m5 = _CLAUDE_5H_RE.search(footer)
        m7 = _CLAUDE_7D_RE.search(footer)
        p5 = _clamp_pct(m5.group(1)) if m5 else None
        p7 = _clamp_pct(m7.group(1)) if m7 else None
        if p5 is not None or p7 is not None:
            rst = _extract_reset_text(footer)
            r5 = (m5.group(2).strip() if (m5 and m5.group(2)) else rst) if p5 is not None else ""
            r7 = (m7.group(2).strip() if (m7 and m7.group(2)) else (rst if p7 is not None else ""))
            return UsageReading(
                cli="claude", pct_5h=p5, reset_5h=r5, pct_weekly=p7, reset_weekly=r7,
                status="ok", status_note=note, cutoff=False if _fresh_reading_under_limit(p5, p7) else cutoff,
                needs_second_check=False if _fresh_reading_under_limit(p5, p7) else needs_2nd,
            )

    return UsageReading(
        cli="claude", status="unknown" if not cutoff else "ok",
        status_note=note, cutoff=cutoff, needs_second_check=needs_2nd,
    )


def _parse_codex(
    *, rollout_events: list[dict] | None, pane_text: str, turn_error: str, stop_failure: dict | None
) -> UsageReading:
    cutoff, needs_2nd, note = _detect_cutoff_from_error("codex", turn_error, stop_failure)
    p5 = p7 = None
    r5 = r7 = ""

    if rollout_events:
        for ev in reversed(rollout_events):
            if not isinstance(ev, dict):
                continue
            rl = ev.get("rate_limits") or (ev.get("payload") or {}).get("rate_limits")
            if not isinstance(rl, dict):
                continue
            for bucket in (rl.get("primary"), rl.get("secondary")):
                if not isinstance(bucket, dict):
                    continue
                mins = bucket.get("window_minutes")
                used = _clamp_pct(bucket.get("used_percent"))
                rst = str(bucket.get("resets_at") or "")
                if mins is not None and used is not None:
                    try:
                        m_int = int(mins)
                    except (TypeError, ValueError):
                        continue
                    if m_int <= 480 and p5 is None:
                        p5, r5 = used, rst
                    elif m_int > 480 and p7 is None:
                        p7, r7 = used, rst
            if p5 is not None or p7 is not None:
                return UsageReading(
                    cli="codex", pct_5h=p5, reset_5h=r5, pct_weekly=p7, reset_weekly=r7,
                    status="ok", status_note=note, cutoff=False if _fresh_reading_under_limit(p5, p7) else cutoff,
                needs_second_check=False if _fresh_reading_under_limit(p5, p7) else needs_2nd,
                )

    if pane_text:
        footer = "\n".join(pane_text.splitlines()[-8:])
        m5l = _CODEX_5H_LEFT_RE.search(footer)
        m7l = _CODEX_7D_LEFT_RE.search(footer)
        m5u = _CODEX_5H_USED_RE.search(footer)
        m7u = _CODEX_7D_USED_RE.search(footer)
        if m5l:
            p5 = _clamp_pct(100.0 - float(m5l.group(1)))
        elif m5u:
            p5 = _clamp_pct(m5u.group(1))
        if m7l:
            p7 = _clamp_pct(100.0 - float(m7l.group(1)))
        elif m7u:
            p7 = _clamp_pct(m7u.group(1))
        if p5 is not None or p7 is not None:
            rst = _extract_reset_text(footer)
            return UsageReading(
                cli="codex", pct_5h=p5, reset_5h=rst, pct_weekly=p7, reset_weekly=rst if p7 is not None else "",
                status="ok", status_note=note, cutoff=False if _fresh_reading_under_limit(p5, p7) else cutoff,
                needs_second_check=False if _fresh_reading_under_limit(p5, p7) else needs_2nd,
            )

    return UsageReading(
        cli="codex", status="unknown" if not cutoff else "ok",
        status_note=note, cutoff=cutoff, needs_second_check=needs_2nd,
    )


def _agy_entry_used_and_reset(entry: dict) -> tuple[float | None, str]:
    used = None
    if "used_percent" in entry or "used_percentage" in entry:
        used = _clamp_pct(entry.get("used_percent", entry.get("used_percentage")))
    elif "remaining_fraction" in entry and entry["remaining_fraction"] is not None:
        try:
            used = _clamp_pct((1.0 - float(entry["remaining_fraction"])) * 100.0)
        except (TypeError, ValueError):
            used = None
    elif "remaining_percent" in entry and entry["remaining_percent"] is not None:
        try:
            used = _clamp_pct(100.0 - float(entry["remaining_percent"]))
        except (TypeError, ValueError):
            used = None
    rst = str(entry.get("reset_time") or entry.get("resets_at") or "")
    if not rst and entry.get("reset_in_seconds") is not None:
        rst = f"{int(float(entry['reset_in_seconds']))}s"
    return used, rst


def _parse_antigravity(
    *,
    quota_map: dict | None,
    model_in_use: str,
    pane_text: str,
    turn_error: str,
    stop_failure: dict | None,
) -> UsageReading:
    cutoff, needs_2nd, note = _detect_cutoff_from_error("antigravity", turn_error, stop_failure)
    group = (model_in_use or "").strip().lower()
    # Normalize model name to family prefix (e.g. "gemini-4-neon-xhigh" -> "gemini")
    family = group.split("-")[0] if group else ""

    if isinstance(quota_map, dict) and quota_map:
        p5 = p7 = None
        r5 = r7 = ""
        matched_any = False

        # Flat quota map shape: {"gemini-weekly": {"remaining_fraction", "reset_time", "reset_in_seconds"}, ...}
        for key, val in quota_map.items():
            if not isinstance(val, dict):
                continue
            k = str(key).lower()
            # Check if this entry matches the active model group/family (when model_in_use is known)
            if group and not (k == group or k.startswith(group) or (family and k.startswith(family))):
                continue
            matched_any = True
            # Nested fallback shape: {"gemini-4-neon": {"five_hour": {...}, "weekly": {...}}}
            if "five_hour" in val or "weekly" in val:
                if isinstance(val.get("five_hour"), dict):
                    p5, r5 = _agy_entry_used_and_reset(val["five_hour"])
                if isinstance(val.get("weekly"), dict):
                    p7, r7 = _agy_entry_used_and_reset(val["weekly"])
                continue
            used, rst = _agy_entry_used_and_reset(val)
            if used is None:
                continue
            if any(tok in k for tok in ("weekly", "7d", "week")):
                p7, r7 = used, rst
            else:
                p5, r5 = used, rst

        if group and not matched_any:
            return UsageReading(
                cli="antigravity", model_group=group, status=CANT_READ_LIMIT,
                status_note=f"quota map has no entry for active model {group}",
                cutoff=cutoff, needs_second_check=needs_2nd,
            )
        if p5 is not None or p7 is not None:
            return UsageReading(
                cli="antigravity", pct_5h=p5, reset_5h=r5, pct_weekly=p7, reset_weekly=r7,
                model_group=group, status="ok", status_note=note,
                cutoff=cutoff, needs_second_check=needs_2nd,
            )

    if pane_text:
        footer = "\n".join(pane_text.splitlines()[-8:])
        if group and family and family not in footer.lower():
            return UsageReading(
                cli="antigravity", model_group=group, status=CANT_READ_LIMIT,
                status_note=f"footer does not match active model {group}",
                cutoff=cutoff, needs_second_check=needs_2nd,
            )
        m5 = _AGY_PCT_RE.search(footer)
        m7 = _AGY_WEEKLY_RE.search(footer)
        p5 = None
        r5 = ""
        if m5:
            v = float(m5.group(1))
            kind5 = (m5.group(2) or "used").lower()
            p5 = _clamp_pct(100.0 - v if kind5 == "left" else v)
            r5 = (m5.group(3) or "").strip()
        p7 = None
        r7 = ""
        if m7:
            v = float(m7.group(1))
            kind7 = (m7.group(2) or "used").lower()
            p7 = _clamp_pct(100.0 - v if kind7 == "left" else v)
            r7 = (m7.group(3) or "").strip()
        if p5 is not None or p7 is not None:
            rst = _extract_reset_text(footer)
            return UsageReading(
                cli="antigravity", pct_5h=p5, reset_5h=r5 or rst, pct_weekly=p7,
                reset_weekly=r7 or (rst if p7 is not None else ""),
                model_group=group, status="ok", status_note=note,
                cutoff=False if _fresh_reading_under_limit(p5, p7) else cutoff,
                needs_second_check=False if _fresh_reading_under_limit(p5, p7) else needs_2nd,
            )

    return UsageReading(
        cli="antigravity", model_group=group,
        status="unknown" if not cutoff else "ok",
        status_note=note, cutoff=cutoff, needs_second_check=needs_2nd,
    )


def parse_grok_usage_panel(panel_text: str) -> tuple[float | None, str]:
    """Parse Grok CLI's /usage panel text.

    Supports both single-line ("Weekly limit: 42% used") and multi-line xAI layout:
        Weekly limit (SuperGrok)
        ████████░░░░░░░░░░░░
        42%
        Resets in 3d 4h
    """
    if not panel_text:
        return None, ""
    lines = panel_text.splitlines()
    for i, line in enumerate(lines):
        if _GROK_PANEL_HEADER_RE.search(line):
            window = "\n".join(lines[i : i + 5])
            m = _GROK_PCT_RE.search(window)
            if m:
                val = float(m.group(1))
                kind = (m.group(2) or "used").lower()
                pct = _clamp_pct(100.0 - val if kind == "left" else val)
                rst = _extract_reset_text(window)
                return pct, rst
    return None, ""


def _parse_grok(
    *, grok_json: dict | None, pane_text: str, turn_error: str, stop_failure: dict | None
) -> UsageReading:
    cutoff, needs_2nd, note = _detect_cutoff_from_error("grok", turn_error, stop_failure)
    if isinstance(grok_json, dict):
        p7 = _clamp_pct(grok_json.get("creditUsagePercent", grok_json.get("pct_weekly")))
        r7 = str(grok_json.get("resetsAt") or grok_json.get("reset_weekly") or "")
        if p7 is not None:
            return UsageReading(
                cli="grok", pct_weekly=p7, reset_weekly=r7,
                status="ok", status_note=note, cutoff=False if _fresh_reading_under_limit(None, p7) else cutoff,
                needs_second_check=False if _fresh_reading_under_limit(None, p7) else needs_2nd,
            )

    if pane_text:
        p7, r7 = parse_grok_usage_panel(pane_text)
        if p7 is not None:
            return UsageReading(
                cli="grok", pct_weekly=p7, reset_weekly=r7,
                status="ok", status_note=note, cutoff=False if _fresh_reading_under_limit(None, p7) else cutoff,
                needs_second_check=False if _fresh_reading_under_limit(None, p7) else needs_2nd,
            )

    return UsageReading(
        cli="grok", status="unknown" if not cutoff else "ok",
        status_note=note, cutoff=cutoff, needs_second_check=needs_2nd,
    )


def parse_usage_reading(
    cli: str,
    *,
    pane_text: str = "",
    turn_error: str = "",
    status_line: dict | None = None,
    rollout_events: list[dict] | None = None,
    quota_map: dict | None = None,
    model_in_use: str = "",
    grok_json: dict | None = None,
    stop_failure: dict | None = None,
) -> UsageReading:
    kind = (cli or "").strip().lower()
    if kind in ("claude", "claude-code"):
        return _parse_claude(
            status_line=status_line, pane_text=pane_text,
            turn_error=turn_error, stop_failure=stop_failure,
        )
    if kind == "codex":
        return _parse_codex(
            rollout_events=rollout_events, pane_text=pane_text,
            turn_error=turn_error, stop_failure=stop_failure,
        )
    if kind in ("antigravity", "agy"):
        return _parse_antigravity(
            quota_map=quota_map, model_in_use=model_in_use, pane_text=pane_text,
            turn_error=turn_error, stop_failure=stop_failure,
        )
    if kind == "grok":
        return _parse_grok(
            grok_json=grok_json, pane_text=pane_text,
            turn_error=turn_error, stop_failure=stop_failure,
        )
    return UsageReading(cli=kind, status="unknown")


def can_poll_grok_usage(
    *,
    is_idle: bool,
    composer_empty: bool,
    owner_attached: bool,
    last_polled_at: float | None,
    now_ts: float | None = None,
    min_interval_sec: float = GROK_USAGE_POLL_MIN_SECONDS,
) -> bool:
    if not is_idle or not composer_empty or owner_attached:
        return False
    cur = time.monotonic() if now_ts is None else now_ts
    if last_polled_at is not None and (cur - last_polled_at) < min_interval_sec:
        return False
    return True


def poll_grok_usage_in_pane(
    *,
    send_keys: Callable[[str], None],
    capture_pane: Callable[[], str],
    is_idle: bool,
    composer_empty: bool,
    owner_attached: bool,
    last_polled_at: float | None,
    now_ts: float | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> UsageReading | None:
    """Open /usage in Grok's pane ONLY when idle, composer empty, owner not attached, and rate-limited.

    Waits for the panel to finish loading before reading, and ALWAYS closes it with Escape.
    Returns None if polling was skipped due to preconditions, or UsageReading (with status
    "can't read limit" on failure).
    """
    if not can_poll_grok_usage(
        is_idle=is_idle, composer_empty=composer_empty, owner_attached=owner_attached,
        last_polled_at=last_polled_at, now_ts=now_ts,
    ):
        return None
    try:
        send_keys("/usage")
        send_keys("Enter")
        pct = None
        rst = ""
        for _ in range(GROK_USAGE_LOAD_WAIT_STEPS):
            sleep_fn(GROK_USAGE_LOAD_WAIT_STEP_SEC)
            text = capture_pane() or ""
            pct, rst = parse_grok_usage_panel(text)
            if pct is not None:
                break
            if "loading" not in text.lower() and _GROK_PANEL_HEADER_RE.search(text):
                # Panel appeared without percentage yet; give one more step
                continue
        if pct is not None:
            return UsageReading(cli="grok", pct_weekly=pct, reset_weekly=rst, status="ok")
        return UsageReading(cli="grok", status=CANT_READ_LIMIT, status_note="/usage panel did not show weekly limit")
    except Exception as exc:
        return UsageReading(cli="grok", status=CANT_READ_LIMIT, status_note=f"/usage poll failed: {exc}")
    finally:
        try:
            send_keys("Escape")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Read-only git worktree artifact capture (never git add/commit, no safe.directory=*)
# ---------------------------------------------------------------------------

_GIT_SECTION_RE = re.compile(r'^\s*\[(filter|diff)\s+"([^"\r\n]+)"\s*\]', re.IGNORECASE | re.MULTILINE)


def _git_config_path(worktree: str) -> Path | None:
    """Locate the local git config for worktree without running git (handles .git dirs and worktree .git files)."""
    dot_git = Path(worktree) / ".git"
    try:
        if dot_git.is_dir():
            cand = dot_git / "config"
            return cand if cand.is_file() else None
        if dot_git.is_file():
            first = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            if first.lower().startswith("gitdir:"):
                gd = Path(first.split(":", 1)[1].strip())
                if not gd.is_absolute():
                    gd = (Path(worktree) / gd).resolve()
                commondir = gd / "commondir"
                if commondir.is_file():
                    cd = (gd / commondir.read_text(encoding="utf-8", errors="replace").strip()).resolve()
                    cand = cd / "config"
                    if cand.is_file():
                        return cand
                cand = gd / "config"
                return cand if cand.is_file() else None
    except OSError:
        return None
    return None


def _hostile_section_overrides(worktree: str) -> list[str]:
    """Return -c overrides that neutralize any [filter "..."] / [diff "..."] drivers in local .git/config."""
    cfg_path = _git_config_path(worktree)
    if cfg_path is None:
        return []
    try:
        text = cfg_path.read_text(encoding="utf-8", errors="replace")[:512 * 1024]
    except OSError:
        return []
    out: list[str] = []
    seen: set[tuple[str, str]] = set()
    for m in _GIT_SECTION_RE.finditer(text):
        sec, name = m.group(1).lower(), m.group(2)
        if (sec, name) in seen:
            continue
        seen.add((sec, name))
        if sec == "filter":
            out.extend(["-c", f"filter.{name}.clean=", "-c", f"filter.{name}.smudge=", "-c", f"filter.{name}.process="])
        elif sec == "diff":
            out.extend(["-c", f"diff.{name}.textconv=", "-c", f"diff.{name}.command="])
    return out


def safe_git_env() -> dict[str, str]:
    """Environment for read-only git inspection with external diff/config/prompt hooks disabled."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_EXTERNAL_DIFF": "",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
    })
    return env


def safe_git_command(worktree: str, args: list[str]) -> list[str]:
    """Build a hardened read-only git command that disables fsmonitor, hooks, external diff, textconv, and filters.

    Names ONLY this single resolved worktree in safe.directory — never safe.directory=*.
    """
    wt = str(Path(worktree).resolve())
    sub_args = list(args)
    if sub_args and sub_args[0] in ("diff", "log"):
        sub_args = [sub_args[0], "--no-ext-diff", "--no-textconv", *sub_args[1:]]
    return [
        "git",
        "--no-optional-locks",
        "-c", "core.fsmonitor=false",
        "-c", "core.hooksPath=/dev/null",
        "-c", "diff.external=",
        "-c", "core.attributesFile=/dev/null",
        "-c", "core.pager=cat",
        "-c", "protocol.ext.allow=never",
        "-c", f"safe.directory={wt}",
        *_hostile_section_overrides(wt),
        "-C", wt,
        *sub_args,
    ]


def _default_run_git(worktree: str, args: list[str]) -> tuple[int, bytes, bytes]:
    cmd = safe_git_command(worktree, args)
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=30, env=safe_git_env())
        return res.returncode, res.stdout, res.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, b"", str(exc).encode("utf-8", errors="replace")


MAX_OBJECT_BYTES = 16 * 1024 * 1024
MAX_UNPACKED_BYTES = 128 * 1024 * 1024
_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@(.*)$")


def added_lines_only(diff_text: str) -> str:
    """What a diff or `git log -p` adds: everything outside the hunks (commit messages, file names) and the lines a
    hunk adds. Lines that were already there, or were taken out, are not part of the work and are left out."""
    out: list[str] = []
    old = new = 0  # lines the current hunk still has to show
    for line in diff_text.split("\n"):
        if old > 0 or new > 0:
            if line.startswith("+"):
                new -= 1
                out.append(line[1:])
                continue
            if line.startswith("-"):
                old -= 1
                continue
            if line.startswith(" ") or not line:
                old, new = old - 1, new - 1
                continue
            if line.startswith("\\"):
                continue
            old = new = 0  # not a hunk after all: keep reading as plain text
        m = _HUNK_RE.match(line)
        if m:
            old, new = (int(n) if n is not None else 1 for n in m.group(1, 2))
            continue
        if not line.startswith("\\ No newline"):
            out.append(line)
    return "\n".join(out)


def _bundle_objects(raw: bytes, base_get) -> tuple[dict, list[bytes]]:
    """({sha: (kind, content)}, inserts of deltas whose base cannot be read). Raises ValueError if damaged."""
    import hashlib
    import struct

    from homebase.work import _apply_delta

    start = raw.find(b"PACK")
    pack = raw[start:]
    count = struct.unpack(">I", pack[8:12])[0]
    kinds = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
    pos, total = 12, 0
    plain: dict[int, tuple[str, bytes]] = {}
    deltas: list[tuple[int, object, bytes]] = []  # own offset, base (offset or sha), instructions
    objects: dict[str, tuple[str, bytes]] = {}

    def keep(offset, kind, data):
        plain[offset] = (kind, data)
        sha = hashlib.sha1(f"{kind} {len(data)}".encode() + b"\x00" + data).hexdigest()
        objects[sha] = (kind, data)

    for _ in range(count):
        offset = pos
        c = pack[pos]
        pos += 1
        kind = (c >> 4) & 7
        while c & 0x80:
            c = pack[pos]
            pos += 1
        base: object = None
        if kind == 6:
            c = pack[pos]
            pos += 1
            back = c & 0x7F
            while c & 0x80:
                c = pack[pos]
                pos += 1
                back = ((back + 1) << 7) | (c & 0x7F)
            base = offset - back
        elif kind == 7:
            base = pack[pos:pos + 20].hex()
            pos += 20
        elif kind not in kinds:
            raise ValueError("unknown object")
        z = zlib.decompressobj()
        data = z.decompress(pack[pos:], MAX_OBJECT_BYTES)
        if not z.eof:
            raise ValueError("object too large or cut off")
        pos = len(pack) - len(z.unused_data)
        total += len(data)
        if total > MAX_UNPACKED_BYTES:
            raise ValueError("too large")
        if base is None:
            keep(offset, kinds[kind], data)
        else:
            deltas.append((offset, base, data))
    while deltas:
        left = []
        for offset, base, data in deltas:
            got = plain.get(base) if isinstance(base, int) else objects.get(base) or base_get(base)
            if got is None:
                left.append((offset, base, data))
                continue
            built = _apply_delta(got[1], data)
            total += len(built)
            if total > MAX_UNPACKED_BYTES:
                raise ValueError("too large")
            keep(offset, got[0], built)
        if len(left) == len(deltas):
            break
        deltas = left
    return objects, [data for _, _, data in deltas]


def _tree_entries(content: bytes) -> dict[bytes, tuple[bool, str]]:
    out, i = {}, 0
    while i < len(content):
        space = content.index(b" ", i)
        end = content.index(b"\x00", space)
        out[content[space + 1:end]] = (content[i:space] in (b"40000", b"040000"), content[end + 1:end + 21].hex())
        i = end + 21
    return out


def _bundle_new_text(raw: bytes, base) -> str:
    """The text a bundle's commits bring in: their messages, and each file's lines that the commit before it did
    not have. BASE (work.CommitBase) says which commits outside the bundle are already on main or live. A file
    without such an earlier version counts whole."""
    objects, loose = _bundle_objects(raw, base.get if base else lambda sha: None)
    texts, seen = list(loose), set()

    def look(sha):
        return objects.get(sha) or (base.get(sha) if base else None)

    def tree(sha):
        got = look(sha) if sha else None
        return _tree_entries(got[1]) if got and got[0] == "tree" else {}

    def walk(new, olds):
        before = [tree(sha) for sha in olds]
        for name, (is_dir, sha) in tree(new).items():
            if any(b.get(name, (None, None))[1] == sha for b in before):
                continue
            texts.append(name)
            old = [b[name][1] for b in before if name in b and b[name][0] == is_dir]
            if is_dir:
                walk(sha, old)
            elif sha in objects:
                seen.add(sha)
                had: set[bytes] = set()
                for o in old:
                    got = look(o)
                    if got and got[0] == "blob":
                        had.update(got[1].split(b"\n"))
                texts.append(b"\n".join(ln for ln in objects[sha][1].split(b"\n") if ln not in had))

    for sha, (kind, data) in list(objects.items()):
        if kind not in ("commit", "tag"):
            continue
        texts.append(data)
        if kind == "tag":
            continue
        head = data.split(b"\n\n", 1)[0].decode("ascii", "replace").splitlines()
        parents = [ln[7:] for ln in head if ln.startswith("parent ")]
        roots = []
        for parent in parents:
            got = objects.get(parent) or (base.get(parent) if base and base.trusted(parent) else None)
            if got and got[0] == "commit":
                roots.append(got[1].split(b"\n", 1)[0][5:].decode("ascii", "replace"))
        walk(head[0][5:], roots)
    texts += [data for sha, (kind, data) in objects.items() if kind == "blob" and sha not in seen]
    return b"\n".join(texts).decode("utf-8", errors="ignore")


def scan_bundle_b64(bundle_b64: str, base=None) -> str:
    """Verify a base64 git bundle brings in no credentials or plugin-blocked text (neural data / B2T).

    Only what its commits add counts: old lines of a file that BASE (work.CommitBase) shows is already on main or
    live are not this work. Anything that cannot be compared is checked whole."""
    if not bundle_b64:
        return ""
    try:
        raw = base64.b64decode(bundle_b64.encode("ascii"), validate=True)
    except Exception:
        return "invalid base64 bundle"
    if len(raw) > MAX_BUNDLE_BYTES:
        return f"bundle exceeds {MAX_BUNDLE_BYTES} bytes"
    prob = check_text_and_plugins("bundle", raw.decode("utf-8", errors="ignore"))
    if prob:
        return prob
    if b"PACK" in raw:
        try:
            text = _bundle_new_text(raw, base)
        except (ValueError, IndexError, zlib.error, RecursionError, ArithmeticError):
            return "bundle could not be read to check it"
        return check_text_and_plugins("bundle commits", text) or ""
    return ""


def capture_worktree_artifact(
    worktree: str,
    *,
    base_ref: str = "",
    run_git: Callable[[str, list[str]], tuple[int, bytes, bytes]] | None = None,
) -> WorktreeArtifact:
    """Capture uncommitted edits + unreachable local commits read-only.

    - Never runs git add or git commit, never uses safe.directory=*, always uses --no-optional-locks.
    - Respects .gitignore for untracked files (git ls-files --others --exclude-standard).
    - Reports binary changes in withheld_reason (since text diff omits them).
    - Scans what the patch AND every bundled commit add, and the messages; if git log fails, withholds bundle.
    """
    git = run_git or _default_run_git
    notes: list[str] = []

    rc, out, _ = git(worktree, ["rev-parse", "HEAD"])
    if rc != 0:
        return WorktreeArtifact(withheld_reason="not a readable git worktree")
    head_commit = out.decode("utf-8", errors="replace").strip()

    # Start from the newest commit that is not this work, so old commits are never packed again.
    base_commit, fewest = head_commit, None
    rc_h, out_h, _ = git(worktree, ["rev-parse", "--abbrev-ref", "HEAD"])
    on_main = rc_h == 0 and out_h.strip() == b"main"  # then main is this work, not what it started from
    for candidate in (base_ref, "@{u}", "" if on_main else "main", "origin/main"):
        if not candidate or candidate.startswith("-"):
            continue
        rc_b, out_b, _ = git(worktree, ["merge-base", "HEAD", candidate])
        found = out_b.decode("utf-8", errors="replace").strip()
        if rc_b != 0 or not found:
            continue
        rc_n, out_n, _ = git(worktree, ["rev-list", "--count", f"{found}..HEAD"])
        ahead = int(out_n) if rc_n == 0 and out_n.strip().isdigit() else sys.maxsize
        if fewest is None or ahead < fewest:
            base_commit, fewest = found, ahead

    # Detect binary changes in working tree
    rc_num, out_num, _ = git(worktree, ["diff", "--numstat", "HEAD"])
    binary_files: list[str] = []
    if rc_num == 0:
        for line in out_num.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and parts[0] == "-" and parts[1] == "-":
                binary_files.append(parts[2])
    if binary_files:
        notes.append("binary changes omitted from text patch: " + ", ".join(binary_files[:10]))

    # Tracked uncommitted diff
    patch_chunks: list[str] = []
    rc_d, out_d, _ = git(worktree, ["diff", "HEAD"])
    if rc_d == 0 and out_d:
        patch_chunks.append(out_d.decode("utf-8", errors="replace"))

    # Untracked non-gitignored files (read-only)
    rc_u, out_u, _ = git(worktree, ["ls-files", "--others", "--exclude-standard"])
    if rc_u == 0 and out_u:
        for rel in out_u.decode("utf-8", errors="replace").splitlines():
            rel = rel.strip()
            if not rel:
                continue
            fp = Path(worktree) / rel
            try:
                raw = fp.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                notes.append(f"binary untracked file omitted: {rel}")
                continue
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines(keepends=True)
            diff_lines = [
                f"diff --git a/{rel} b/{rel}\n",
                "new file mode 100644\n",
                "--- /dev/null\n",
                f"+++ b/{rel}\n",
                f"@@ -0,0 +1,{len(lines)} @@\n",
                *(f"+{ln}" if ln.endswith("\n") else f"+{ln}\n" for ln in lines),
            ]
            patch_chunks.append("".join(diff_lines))

    patch_text = "".join(patch_chunks)
    if patch_text:
        if len(patch_text.encode("utf-8")) > MAX_PATCH_BYTES:
            notes.append(f"patch withheld (exceeds {MAX_PATCH_BYTES} bytes)")
            patch_text = ""
        else:
            p_prob = check_text_and_plugins("patch", added_lines_only(patch_text))
            if p_prob:
                notes.append(f"patch withheld ({p_prob})")
                patch_text = ""

    # Local commits not yet in base_commit -> git bundle (read-only)
    bundle_b64 = ""
    commit_log_text = ""
    if base_commit and head_commit and base_commit != head_commit:
        rc_log, out_log, _ = git(worktree, ["log", "-p", f"{base_commit}..HEAD"])
        if rc_log != 0:
            notes.append("bundle withheld (git log failed)")
        elif not _hub_scanners_available() and len(out_log) > MAX_COMMIT_LOG_BYTES:
            notes.append(f"bundle withheld (commit log exceeds {MAX_COMMIT_LOG_BYTES} bytes for hub scan)")
        else:
            commit_text = out_log.decode("utf-8", errors="replace")
            c_prob = check_text_and_plugins("commits", added_lines_only(commit_text))
            if c_prob:
                notes.append(f"bundle withheld ({c_prob})")
            else:
                if len(out_log) <= MAX_COMMIT_LOG_BYTES:
                    commit_log_text = commit_text
                rc_bun, bbytes, _ = git(worktree, ["bundle", "create", "-", f"{base_commit}..HEAD"])
                if rc_bun != 0 or not bbytes:
                    notes.append("bundle withheld (git bundle create failed)")
                elif len(bbytes) > MAX_BUNDLE_BYTES:
                    notes.append(f"bundle withheld (exceeds {MAX_BUNDLE_BYTES} bytes)")
                else:
                    bundle_b64 = base64.b64encode(bbytes).decode("ascii")

    return WorktreeArtifact(
        base_commit=base_commit,
        head_commit=head_commit,
        patch_text=patch_text,
        bundle_b64=bundle_b64,
        withheld_reason="; ".join(notes),
        commit_log_text=commit_log_text,
    )

