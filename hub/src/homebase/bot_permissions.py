"""Each bot card's "no permission questions" switch.

The switch only records the owner's choice. The CLI settings are written when the owner starts or restarts the bot,
and the no-questions settings only while the deploy lock is in place. Without a lock check from a plugin, there is
no lock, and nothing is turned on.
"""
from __future__ import annotations

import base64
import inspect
import json
import time
import zlib

from homebase import bot_runner, plugins

ARM_SECONDS = 120


def install(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_permissions (
        profile TEXT PRIMARY KEY, wanted INTEGER NOT NULL DEFAULT 1, applied INTEGER NOT NULL DEFAULT 0,
        armed REAL NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '')""")
    cols = {row[1] for row in conn.execute("PRAGMA table_info(bot_permissions)")}
    if "pending_off" not in cols:
        conn.execute("ALTER TABLE bot_permissions ADD COLUMN pending_off INTEGER NOT NULL DEFAULT 0")


def lock_state() -> dict:
    check = getattr(plugins.active(), "deploy_lock", None)
    if check is None:
        return {"locked": False, "reason": "This hub has no deploy lock."}
    try:
        state = check()
    except Exception as exc:  # fail closed
        return {"locked": False, "reason": f"The deploy lock could not be checked ({type(exc).__name__})."}
    if not isinstance(state, dict) or state.get("locked") is not True:
        reason = state.get("reason") if isinstance(state, dict) else ""
        return {"locked": False, "reason": str(reason or "The deploy lock is not in place.")}
    return {"locked": True, "reason": ""}


def _row(conn, profile):
    install(conn)
    row = conn.execute("SELECT * FROM bot_permissions WHERE profile=?", (profile,)).fetchone()
    if row:
        data = dict(row)
        data.setdefault("pending_off", 0)
        return data
    return {"profile": profile, "wanted": 1, "applied": 0, "armed": 0.0, "note": "", "pending_off": 0}


def _save(conn, row):
    row.setdefault("pending_off", 0)
    conn.execute("""INSERT INTO bot_permissions(profile,wanted,applied,armed,note,pending_off)
        VALUES(:profile,:wanted,:applied,:armed,:note,:pending_off)
        ON CONFLICT(profile) DO UPDATE SET wanted=excluded.wanted, applied=excluded.applied, armed=excluded.armed,
        note=excluded.note, pending_off=excluded.pending_off""", row)


def view(db, profile, lock=None) -> dict:
    lock = lock or lock_state()
    with db.transaction() as conn:
        row = _row(conn, profile)
    wanted, applied = bool(row["wanted"]), bool(row["applied"])
    if row["note"]:
        status = row["note"]
    elif wanted and not lock["locked"]:
        status = f"Blocked: the deploy lock is not in place ({lock['reason']})"
    elif wanted != applied:
        status = "Applies at the next Restart."
    else:
        # The bot's own runner reports this, so the card says only what it was told.
        status = "On, as the bot reports" if applied else "Off: the CLI's old setting is back."
    return {"on": wanted, "applied": applied, "locked": lock["locked"], "status": status}


def set_switch(db, profile, on: bool) -> dict:
    lock = lock_state()
    if on and not lock["locked"]:
        raise ValueError(f"Not turned on: the deploy lock is not in place ({lock['reason']}).")
    with db.transaction() as conn:
        row = _row(conn, profile)
        row.update(wanted=int(on), armed=0.0, note="")
        if on:
            row["pending_off"] = 0
        _save(conn, row)
    return view(db, profile, lock)


def arm(db, profile):
    """The owner is starting or restarting this bot: its next start applies the switch."""
    with db.transaction() as conn:
        row = _row(conn, profile)
        row["armed"] = time.time()
        _save(conn, row)


def disarm(db, profile):
    with db.transaction() as conn:
        row = _row(conn, profile)
        if row["armed"]:
            row["armed"] = 0.0
            _save(conn, row)
        return None


def take(db, profile, current: str) -> str | None:
    """What this start writes: "on", "off" or None. Uses up the owner's restart."""
    lock = lock_state()
    with db.transaction() as conn:
        row = _row(conn, profile)
        armed = row["armed"] and 0 <= time.time() - row["armed"] <= ARM_SECONDS
        row["armed"] = 0.0
        row["applied"] = int(current == "on")
        want = None
        if row.get("pending_off"):
            want = "off"  # a previous off did not finish; retry it even without a new restart
        elif armed:
            row["note"] = ""
            if row["wanted"] and lock["locked"]:
                want = "on"
            elif current == "on":
                want = "off"
        elif current == "on" and not lock["locked"]:
            want = "off"  # fail closed
        if want == "off":
            row["pending_off"] = 1
        elif want == "on":
            row["pending_off"] = 0
        _save(conn, row)
    return want


def done(db, profile, state: str, error: str = ""):
    with db.transaction() as conn:
        row = _row(conn, profile)
        row["applied"] = int(state == "on")
        row["note"] = f"The permission settings were not changed: {error[:200]}" if error else ""
        if state == "off" and not error:
            row["pending_off"] = 0
        _save(conn, row)


def runner(db, profile, body: dict) -> dict:
    if "done" in body:
        if body["done"] not in ("on", "off"):
            raise ValueError("bad state")
        done(db, profile, body["done"], str(body.get("error") or ""))
        return {"ok": True}
    if body.get("state") not in ("on", "off"):
        raise ValueError("bad state")
    return {"apply": take(db, profile, body["state"])}


def inside_code() -> str:
    """The part of bot_runner that writes these settings, for a bot that does not run the runner."""
    source = inspect.getsource(bot_runner)
    start = source.index("# --- The \"no permission questions\" switch")
    end = source.index("def sync_permissions(")
    helpers = [bot_runner.configured_hub_servers, bot_runner.align_chat_allowlist]
    head = ("from __future__ import annotations\nimport json, os, re, tempfile, tomllib\nfrom pathlib import Path\n"
            f"CHAT_TOOLS = {bot_runner.CHAT_TOOLS!r}\nHUB_BRIDGES = {bot_runner.HUB_BRIDGES!r}\n"
            f"_MCP_SERVER_RE = re.compile({bot_runner._MCP_SERVER_RE.pattern!r})\n"
            f"_MCP_ALLOW_RE = re.compile({bot_runner._MCP_ALLOW_RE.pattern!r})\n")
    return head + "".join(inspect.getsource(f) + "\n" for f in helpers) + source[start:end]


_INSIDE_MAIN = '''
import sys
job = json.loads(sys.argv[1])
home = Path.home()
out = {}
try:
    if job["adapter"] == "antigravity":
        align_agy_settings(home)
    if job.get("apply") == "off" and job["adapter"] == "codex" and permissions_on("codex", home):
        out["session"] = _perm_json(_perm_read(home / PERMISSION_SNAPSHOT)).get("session")
    if job.get("apply") in ("on", "off"):
        apply_permissions(job["adapter"], home, job["apply"] == "on")
except (OSError, ValueError, KeyError) as exc:
    out["error"] = str(exc)[:200]
out["state"] = "on" if permissions_on(job["adapter"], home) else "off"
print("HOMEBASE_PERMISSIONS " + json.dumps(out))
'''


def inside_argv(adapter: str, apply: str | None) -> list[str]:
    code = base64.b64encode(zlib.compress((inside_code() + _INSIDE_MAIN).encode(), 9)).decode()
    return ["/usr/bin/python3", "-I", "-c", f"import base64,zlib;exec(zlib.decompress(base64.b64decode('{code}')))",
            json.dumps({"adapter": adapter, "apply": apply})]


def parse_inside(stdout: str) -> dict:
    for line in reversed((stdout or "").splitlines()):
        if line.startswith("HOMEBASE_PERMISSIONS "):
            data = json.loads(line.split(" ", 1)[1])
            if data.get("state") in ("on", "off"):
                return data
    raise ValueError("the bot's settings could not be reached")


def apply_inside(db, profile, adapter, run):
    """For a bot without the runner: RUN(argv) runs argv as the bot's user and returns its CompletedProcess.

    Returns "on", "off", None, or ("off", what its Codex session had before) when Codex was turned off.
    That last value comes from the bot's own files: check it before using it.
    """
    want = None
    try:
        seen = parse_inside(run(inside_argv(adapter, None)).stdout)
        want = take(db, profile, seen["state"])
        if want is None:
            if seen.get("error"):
                done(db, profile, seen["state"], seen["error"])
            return seen["state"]
        result = parse_inside(run(inside_argv(adapter, want)).stdout)
        done(db, profile, result["state"], result.get("error", ""))
        if want == "off" and result.get("error"):
            raise ValueError("turning the permission switch off could not be confirmed")
        if want == "off" and result["state"] == "off" and adapter == "codex":
            return ("off", result.get("session"))
        return result["state"]
    except (OSError, ValueError) as exc:
        disarm(db, profile)
        with db.transaction() as conn:
            row = _row(conn, profile)
            row["note"] = f"The permission settings were not changed: {str(exc)[:200]}"
            _save(conn, row)
        if want == "off" or want is None:
            raise
