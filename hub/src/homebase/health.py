"""Owner health strip: unit and timer state, agent heartbeats and read-only drift checks.

Unit names come from HOMEBASE_HEALTH_UNITS (comma-separated, default homebase.service). Prefix a
system unit with ``system:``. Nothing here runs as root; checks that need root are listed as such.
"""
from __future__ import annotations

import asyncio
import configparser
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from homebase import doctor

OK, WARN, FAIL, ROOT = "ok", "warn", "fail", "needs root"
_UNIT_RE = re.compile(r"^(system:)?[A-Za-z0-9@._-]{1,128}\.(service|timer)$")
_PROPS = "ActiveState,SubState,Result,LastTriggerUSec,NextElapseUSecRealtime"


def _row(status, kind, name, message):
    return {"status": status, "kind": kind, "name": name, "message": message}


def configured_units(raw=None):
    raw = os.environ.get("HOMEBASE_HEALTH_UNITS", "homebase.service") if raw is None else raw
    units = [u.strip() for u in raw.split(",") if u.strip()]
    return [u for u in units if _UNIT_RE.fullmatch(u)]


def _show(unit, run):
    scope = [] if unit.startswith("system:") else ["--user"]
    name = unit.removeprefix("system:")
    out = run(["systemctl", *scope, "show", "-p", _PROPS, "--", name],
              capture_output=True, text=True, timeout=5, check=False).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def unit_rows(units, run=None):
    run = run or subprocess.run
    rows = []
    for unit in units:
        try:
            props = _show(unit, run)
            service = _show(unit[:-len(".timer")] + ".service", run) if unit.endswith(".timer") else props
        except (OSError, subprocess.SubprocessError):
            rows.append(_row(WARN, "unit", unit, "systemctl is unavailable"))
            continue
        active, result = props.get("ActiveState", "unknown"), service.get("Result", "")
        parts = [f"{active}/{props.get('SubState', '?')}"]
        if result:
            parts.append(f"last result {result}")
        if unit.endswith(".timer"):
            parts.append(f"last run {props.get('LastTriggerUSec') or 'never'}")
            parts.append(f"next {props.get('NextElapseUSecRealtime') or 'none'}")
        ok = active == "active" and result in ("", "success")
        rows.append(_row(OK if ok else FAIL, "unit", unit, ", ".join(parts)))
    return rows


def heartbeat_rows(conn, *, stale_hours=None, clock=None):
    stale = float(os.environ.get("HOMEBASE_HEALTH_STALE_HOURS", "24") if stale_hours is None else stale_hours)
    current = clock or datetime.now(timezone.utc)
    paused = set()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_pauses'").fetchone():
        paused = {r[0] for r in conn.execute("SELECT target FROM channel_pauses")}
    rows = []
    for name, last in conn.execute("SELECT name, last_used_at FROM mcp_agents ORDER BY name"):
        note = " (mailbox paused)" if name in paused else ""
        if not last:
            rows.append(_row(WARN, "agent", name, "never seen" + note))
            continue
        try:
            seen = datetime.fromisoformat(last)
            if seen.tzinfo is None:
                seen = seen.replace(tzinfo=timezone.utc)
            hours = (current - seen).total_seconds() / 3600
        except ValueError:
            rows.append(_row(WARN, "agent", name, f"unreadable last activity {last}{note}"))
            continue
        status = WARN if hours > stale or note else OK
        rows.append(_row(status, "agent", name, f"last activity {last}{note}"))
    return rows


def wsl_interop_row(conf=Path("/etc/wsl.conf"), probe=Path("/proc/sys/fs/binfmt_misc/WSLInterop")):
    if not conf.exists() and not probe.exists():
        return None
    parser = configparser.ConfigParser()
    try:
        parser.read_string(conf.read_text() if conf.exists() else "")
    except (OSError, configparser.Error):
        return _row(WARN, "drift", "WSL interop", f"could not read {conf}")
    wanted = parser.get("interop", "enabled", fallback="true").strip().lower() not in ("false", "0", "no")
    try:
        actual = probe.exists() and probe.read_text().startswith("enabled")
    except OSError:
        actual = probe.exists()
    if wanted == actual:
        return _row(OK, "drift", "WSL interop", "enabled" if actual else "disabled, as configured")
    return _row(FAIL, "drift", "WSL interop",
                f"{conf} says {'on' if wanted else 'off'} but the kernel reports {'on' if actual else 'off'}")


def drift_rows(cfg):
    rows = [_row(c.status, "drift", c.name, c.message)
            for c in (doctor.check_data_dir(cfg), doctor.check_binding(cfg), doctor.check_mcp(cfg))]
    interop = wsl_interop_row()
    if interop:
        rows.append(interop)
    rows.append(_row(ROOT, "drift", "nftables guard", "check as root: sudo nft list chain inet agents guard"))
    return rows


def strip(cfg, db, run=None):
    with db.connect() as conn:
        rows = unit_rows(configured_units(), run) + heartbeat_rows(conn) + drift_rows(cfg)
    # Warnings (e.g. a rarely used agent) are advisory; any failed row keeps the strip red.
    return {"rows": rows, "green": not any(r["status"] == FAIL for r in rows)}


async def api_strip(request):
    from homebase.bots_web import owner
    from homebase.server import CFG, DB

    owner(request)
    return web.json_response(await asyncio.to_thread(strip, request.app[CFG], request.app[DB]))


def routes(app):
    app.add_routes([web.get("/api/health/strip", api_strip)])
