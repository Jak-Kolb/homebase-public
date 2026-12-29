"""Which bots do which kind of work, and in what order they are picked (jobs.py).

The owner ranks the bots of each role on the Bots page. A role only points at bots: their model and effort are their
own, and no bot, model or company is named in the code that picks.
"""
from __future__ import annotations

import asyncio

from aiohttp import web

ROLES = {"brainstormer": "Brainstormer", "planner": "Planner", "builder": "Builder", "checker": "Checker",
         "quick_builder": "Quick builder", "quick_checker": "Quick checker"}
STEP = {"brainstorm": "brainstormer", "plan": "planner", "build": "builder", "check": "checker"}
QUICK = {"build": "quick_builder", "check": "quick_checker"}  # a "Quick edit" job


def role_for(kind: str, quick=False) -> str:
    return (quick and QUICK.get(kind)) or STEP[kind]


def ranking(conn) -> dict[str, list[str]]:
    """{role: MCP profiles, first choice first}."""
    out = {role: [] for role in ROLES}
    for role, bot in conn.execute("SELECT role, bot FROM bot_roles ORDER BY role, rank"):
        if role in out:
            out[role].append(bot)
    return out


def save(conn, role: str, bots: list[str]) -> None:
    conn.execute("DELETE FROM bot_roles WHERE role=?", (role,))
    conn.executemany("INSERT INTO bot_roles(role,bot,rank) VALUES(?,?,?)", [(role, b, n) for n, b in enumerate(bots, 1)])


def _view(jobs) -> dict:
    inv = jobs.inventory()
    with jobs.db.connect() as conn:
        ranked = ranking(conn)
    return {"roles": [{"id": role, "label": label, "bots": [b for b in ranked[role] if b in inv]} for role, label in ROLES.items()],
            "bots": [{"bot": b.profile, "handle": b.handle, "model": b.model, "effort": b.effort, "note": b.model_note}
                     for b in sorted(inv.values(), key=lambda b: (not b.local, b.handle))]}


async def show(request):
    from homebase import bots_web
    from homebase.jobs import Jobs
    from homebase.server import BOARD, CFG

    bots_web.owner(request)
    return web.json_response(await asyncio.to_thread(_view, Jobs(request.app[BOARD], request.app[CFG])))


async def change(request):
    """{role, bot, on} gives a bot a role (last in rank) or takes it away; {role, bot, move: -1 or 1} ranks it.
    One small change at a time, so a page that shows an old order can't undo another change."""
    from homebase import bots_web
    from homebase.jobs import Jobs
    from homebase.server import BOARD, CFG

    bots_web._check_click(request)
    jobs = Jobs(request.app[BOARD], request.app[CFG])

    def act(body):
        if not isinstance(body, dict) or set(body) not in ({"role", "bot", "on"}, {"role", "bot", "move"}):
            raise ValueError("Give a role, a bot, and on or move.")
        role, bot, inv = body["role"], body["bot"], jobs.inventory()
        if not isinstance(role, str) or role not in ROLES:
            raise ValueError("No such role.")
        if not isinstance(bot, str) or bot not in inv:
            raise ValueError("No such bot.")
        if "on" in body and not isinstance(body["on"], bool) or "move" in body and body["move"] not in (-1, 1):
            raise ValueError("on is true or false; move is -1 or 1.")
        with jobs.db.transaction() as conn:
            now = [b for b in ranking(conn)[role] if b in inv]
            if "on" in body:
                if body["on"] and bot not in now:
                    now.append(bot)
                elif not body["on"] and bot in now:
                    now.remove(bot)
            elif bot not in now:
                raise ValueError("That bot doesn't have this role.")
            else:
                at = now.index(bot)
                to = at + body["move"]
                if 0 <= to < len(now):
                    now[at], now[to] = now[to], now[at]
            save(conn, role, now)
        jobs.tick()  # a job may have been waiting for a bot with this role
        return _view(jobs)

    try:
        return web.json_response(await asyncio.to_thread(act, await request.json()))
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=409)


def routes(app):
    app.router.add_get("/api/bots/roles", show)
    app.router.add_post("/api/bots/roles", change)
