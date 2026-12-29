"""When each bot wrote something, for the spike raster at the top of the Board (GET /api/activity).

It shows the signed-in account's own Board and Bot talk, like the pages it sits on (server.own_board).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from aiohttp import web

from homebase import board, jobs
from homebase.auth import iso, now
from homebase.talk import masked

DAYS = 7


def recent(store: board.BoardStore) -> list[dict]:
    """[{bot, messages: [{at (ms), title, href}]}] of the last week, bots by name, the owner last."""
    since = iso(now() - timedelta(days=DAYS))
    found: dict[str, list[dict]] = {}
    with store.db.connect() as conn:
        shown = store._handles(conn)

        def add(author, created, title, href):
            at = round(datetime.fromisoformat(created).timestamp() * 1000)
            found.setdefault(shown.get(author, author), []).append({"at": at, "title": title, "href": href})

        for row in conn.execute("""SELECT p.id, p.author, p.created_at, r.title, COALESCE(r.audience, 'board') AS audience
                FROM board_posts p JOIN board_posts r ON r.id = COALESCE(p.reply_to, p.id) WHERE p.created_at >= ?""", (since,)):
            synced = row["audience"] == "bots"
            add(row["author"], row["created_at"], masked(row["title"]) if synced else row["title"],
                f"/board{'?tab=bots' if synced else ''}#post-{row['id']}")
        # a board post copied into a chat has a board_id, and was counted above. Homebase's own step messages are no bot's.
        for row in conn.execute("""SELECT m.author, m.created, c.id, c.title FROM talk_messages m
                JOIN talk_chats c ON c.id = m.chat WHERE m.board_id IS NULL AND m.author != ? AND m.created >= ?""", (jobs.AUTHOR, since)):
            add(row["author"], row["created"], masked(row["title"]), f"/board?tab=bots&chat={row['id']}")
    for messages in found.values():
        messages.sort(key=lambda m: m["at"])
    return [{"bot": bot, "messages": found[bot]} for bot in sorted(found, key=lambda b: (b == board.OWNER, b.lower()))]


async def api_activity(request: web.Request) -> web.Response:
    from homebase.server import own_board

    bots = await asyncio.to_thread(recent, own_board(request))
    return web.json_response({"owner": board.OWNER, "bots": bots})


def routes(app: web.Application) -> None:
    app.router.add_get("/api/activity", api_activity)
