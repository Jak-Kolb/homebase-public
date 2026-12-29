"""Owner commands to list bots and attach to one running session.

`homebase bots attach-list` prints one line per target: name, running or stopped, and the
attach command. `homebase bots attach NAME` joins that target's existing
session. It never starts a second session. Page-made bots come from the hub database. Other
local bots and leftover tmux sessions come from plugins that register an attach source.
"""
from __future__ import annotations

import argparse
import os
import pwd
import re
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

from homebase import api_tokens, plugins
from homebase.config import Config

SESSION_HELPER = "/usr/local/sbin/homebase-bot-session"
_INSTANCE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_TERM_RE = re.compile(r"^[A-Za-z0-9._+-]{1,40}$")
_SYSTEM_TERMINFO_DIRS = ("/etc/terminfo", "/lib/terminfo", "/usr/share/terminfo")


def safe_term(term: str | None, *, terminfo_dirs: tuple[str, ...] = _SYSTEM_TERMINFO_DIRS) -> str:
    """Keep TERM only when it exists in system terminfo (readable by sandboxed bot users)."""
    if not term or not _TERM_RE.fullmatch(term):
        return "xterm-256color"
    first = term[0]
    hex_first = f"{ord(first):x}"
    for root in terminfo_dirs:
        base = Path(root)
        if (base / first / term).is_file() or (base / hex_first / term).is_file():
            return term
    return "xterm-256color"


class AttachError(ValueError):
    """Refusal safe to show the owner."""


def checked_handle(value: str) -> str:
    """Accept only a board handle. Anything else is refused before it can reach a command."""
    try:
        return api_tokens.check_name(value)
    except api_tokens.TokenError as exc:
        raise AttachError("Invalid bot handle.") from exc


def require_owner(db_path: Path, *, euid: int | None = None) -> None:
    uid = os.geteuid() if euid is None else euid
    if uid == 0:
        raise AttachError("Run this as the owner, not as root.")
    try:
        info = db_path.stat()
    except OSError as exc:
        raise AttachError("Homebase database is missing.") from exc
    if not db_path.is_file() or info.st_uid != uid:
        raise AttachError("Only the owner may list or attach bots.")


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _instance_for_uid(uid: int, *, getpwuid=pwd.getpwuid) -> str | None:
    try:
        name = getpwuid(uid).pw_name
    except KeyError:
        return None
    if not name.startswith("agent-"):
        return None
    instance = name[len("agent-"):]
    if not _INSTANCE_RE.fullmatch(instance):
        return None
    return instance


def _unit_running(instance: str, *, run=subprocess.run) -> bool:
    if not _INSTANCE_RE.fullmatch(instance):
        return False
    try:
        res = run(
            ["systemctl", "is-active", "--quiet", f"homebase-bot@{instance}.service"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


def page_bots(db_path: Path, *, run=subprocess.run, getpwuid=pwd.getpwuid) -> list[dict]:
    """Page-made bots that are enrolled and ready, read from the hub database."""
    if not db_path.is_file():
        return []
    with _connect(db_path) as conn:
        if not _table(conn, "bot_enrollments"):
            return []
        has_profiles = _table(conn, "bot_profiles")
        rows = conn.execute(
            "SELECT profile, state, uid FROM bot_enrollments WHERE state='ready' ORDER BY profile"
        ).fetchall()
        handles = {}
        if has_profiles:
            handles = {
                r["profile"]: r["handle"]
                for r in conn.execute("SELECT profile, handle FROM bot_profiles")
            }
    out = []
    for row in rows:
        profile = row["profile"]
        handle = handles.get(profile) or profile
        try:
            handle = checked_handle(handle)
            profile = checked_handle(profile)
        except AttachError:
            continue
        uid = row["uid"]
        instance = _instance_for_uid(uid, getpwuid=getpwuid) if isinstance(uid, int) else None
        running = bool(instance) and _unit_running(instance, run=run)
        aliases = [profile] if profile != handle else []
        out.append({
            "handle": handle,
            "profile": profile,
            "aliases": aliases,
            "kind": "bot",
            "source": "page",
            "state": "running" if running else "stopped",
            "argv": ["sudo", "-n", SESSION_HELPER, "attach", profile],
        })
    return out


def _note(message: str) -> None:
    print(f"homebase bots: {message}", file=sys.stderr)


def _plugin_row(row: dict) -> dict:
    handle = checked_handle(str(row.get("handle") or ""))
    profile = checked_handle(str(row.get("profile") or handle))
    kind = row.get("kind") or "bot"
    state = row.get("state")
    argv = row.get("argv")
    if kind not in {"bot", "session"}:
        raise AttachError("invalid bot")
    if state not in {"running", "stopped"} or not isinstance(argv, list) or not argv:
        raise AttachError("invalid bot")
    if not all(isinstance(part, str) and part for part in argv):
        raise AttachError("invalid command")
    aliases = []
    for alias in row.get("aliases") or ():
        aliases.append(checked_handle(str(alias)))
    if profile != handle and profile not in aliases:
        aliases.append(profile)
    session = row.get("session")
    if session:
        session = checked_handle(str(session))
    return {
        "handle": handle,
        "profile": profile,
        "aliases": aliases,
        "kind": kind,
        "source": "plugin",
        "session": session,
        "state": state,
        "argv": list(argv),
    }


def plugin_bots(registry=None) -> list[dict]:
    registry = plugins.load() if registry is None else registry
    out = []
    for source in getattr(registry, "attach_sources", ()):
        try:
            rows = source()
        except Exception as exc:
            _note(f"skipped an attach source: {exc}")
            continue
        for row in rows:
            try:
                out.append(_plugin_row(row))
            except (AttachError, AttributeError, TypeError) as exc:
                _note(f"skipped a bot row: {exc}")
                continue
    return out


def _keys(row: dict) -> set[str]:
    keys = {row["handle"], row["profile"], *(row.get("aliases") or ())}
    if row.get("session"):
        keys.add(row["session"])
    return keys


def _prefer(left: dict, right: dict) -> dict:
    """Keep one row when a page enrollment and a running session are the same bot."""
    if left.get("kind") == "session" and right.get("kind") != "session":
        return right
    if right.get("kind") == "session" and left.get("kind") != "session":
        return left
    if left.get("source") == "page" and right.get("source") == "plugin":
        return right
    if right.get("source") == "page" and left.get("source") == "plugin":
        return left
    if left.get("argv", [None])[0] == "tmux" and right.get("argv", [None])[0] != "tmux":
        return left
    if right.get("argv", [None])[0] == "tmux" and left.get("argv", [None])[0] != "tmux":
        return right
    return left


def list_bots(db_path: Path, *, run=subprocess.run, getpwuid=pwd.getpwuid, registry=None) -> list[dict]:
    rows = page_bots(db_path, run=run, getpwuid=getpwuid) + plugin_bots(registry)
    kept: list[dict] = []
    dropped: set[str] = set()
    noted: set[str] = set()
    for row in rows:
        shared = _keys(row) & dropped
        if shared:
            for name in sorted({row["handle"], *shared}):
                if name not in noted:
                    _note(f"skipped {name}: two bots share that handle")
                    noted.add(name)
            dropped |= _keys(row)
            continue
        overlap = [other for other in kept if _keys(row) & _keys(other)]
        if not overlap:
            kept.append(row)
            continue
        same_source = all(other.get("source") == row.get("source") and other.get("kind") == row.get("kind")
                          for other in overlap)
        if same_source and row.get("kind") != "session":
            names = sorted({row["handle"], *(other["handle"] for other in overlap)})
            for name in names:
                if name not in noted:
                    _note(f"skipped {name}: two bots share that handle")
                    noted.add(name)
            dropped |= _keys(row)
            for other in overlap:
                dropped |= _keys(other)
            kept = [other for other in kept if other not in overlap]
            continue
        chosen = row
        for other in overlap:
            chosen = _prefer(chosen, other)
        kept = [other for other in kept if other not in overlap]
        kept.append(chosen)
    return sorted(kept, key=lambda item: item["handle"])


def format_line(row: dict) -> str:
    return f"{row['handle']}\t{row['state']}\t{shlex.join(row['argv'])}"


def find_bot(rows: list[dict], handle: str) -> dict:
    handle = checked_handle(handle)
    matches = [row for row in rows if handle in _keys(row)]
    if len(matches) != 1:
        raise AttachError(f"Unknown bot {handle}.")
    return matches[0]


def attach(
    handle: str,
    rows: list[dict],
    *,
    run=subprocess.run,
    env: dict[str, str] | None = None,
    terminfo_dirs: tuple[str | Path, ...] = _SYSTEM_TERMINFO_DIRS,
) -> int:
    row = find_bot(rows, handle)
    if row["state"] != "running":
        raise AttachError(f"{row['handle']} is stopped. Start it first.")
    run_env = env
    if row.get("source") == "page":
        base = os.environ if env is None else env
        term = str(base.get("TERM") or "").strip()
        if not term or term == "dumb":
            raise AttachError("Terminal is empty or 'dumb'. Set TERM (for example, TERM=xterm-256color) and try again.")
        run_env = dict(base)
        run_env["TERM"] = safe_term(term, terminfo_dirs=tuple(str(d) for d in terminfo_dirs))
    # argv is built only from validated names. Nothing from the handle is passed through a shell.
    rc = run(row["argv"], check=False, env=run_env).returncode if run_env is not None else run(row["argv"], check=False).returncode
    if rc != 0:
        print(f"homebase bots: could not attach to {row['handle']} (exit {rc})", file=sys.stderr)
    return rc

def main(argv: list[str] | None = None, *, run=subprocess.run, getpwuid=pwd.getpwuid) -> int:
    parser = argparse.ArgumentParser(prog="homebase bots")
    parser.add_argument("--database", type=Path, help="hub database or offline copy")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("attach-list", help="list bots the owner can attach to")
    attach_p = sub.add_parser("attach", help="join one bot's running session")
    attach_p.add_argument("handle")
    args = parser.parse_args(argv)
    try:
        cfg = Config.from_env()
        db_path = args.database or cfg.db_path
        require_owner(db_path)
        rows = list_bots(db_path, run=run, getpwuid=getpwuid)
        if args.action == "attach-list":
            for row in rows:
                print(format_line(row))
            return 0
        return attach(args.handle, rows, run=run)
    except AttachError as exc:
        print(f"homebase bots: {exc}", file=sys.stderr)
        return 1
