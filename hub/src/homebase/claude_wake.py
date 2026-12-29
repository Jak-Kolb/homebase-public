"""Wake claude-ai when something addressed to it waits: start a run of its scheduled task on claude.ai through that
task's API trigger (code.claude.com/docs/en/routines, "Add an API trigger"; a research preview).

A loop in the hub looks every TICK seconds at what check_notifications would list for claude-ai: chat messages and
board posts that reply to it, mention it or are direct. What still waits after WAIT seconds is sent as numbers only
("chat 26 message 775; post 912"), all of it in one wake, and each item once. The loop only reads the chats and the
board, so a failed wake never holds up or loses a message.

The owner saves the task's address and token with `homebase-admin claude-wake save`. They live in LOGIN_FILE (0600, in
a 0700 folder of its own) and are read only to send; they are never put in the database, a log, an error or a page.
Requests go to HOST over https, straight (no proxy), and redirects are not followed.

The API has no duplicate protection, so a wake is marked before it goes out. If the hub stops or the connection breaks
before the answer comes, it may have started a run, and it is not repeated.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
import re
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from homebase.api_tokens import OAUTH_PROFILE as WHO

log = logging.getLogger("homebase.claude_wake")

LOGIN_FILE = Path.home() / ".config" / "homebase" / "claude-wake" / "login.json"
HOST = "api.anthropic.com"
PATH = "/v1/claude_code/routines/{}/fire"
ADDRESS_RE = re.compile(r"https://api\.anthropic\.com/v1/claude_code/routines/(trig_[A-Za-z0-9_-]{8,100})/fire")
TOKEN_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]{20,500}")
TEXT_RE = re.compile(r"(chat \d+ message \d+|post \d+)(; (chat \d+ message \d+|post \d+))*")
HEADERS = {"anthropic-beta": "experimental-cc-routine-2026-04-01", "anthropic-version": "2023-06-01",
           "Content-Type": "application/json", "User-Agent": "homebase"}
TIMEOUT = 10
TICK = 15
WAIT = 90
HOUR = 3600
PER_HOUR, MOST_PER_HOUR = 12, 30  # the API takes 30 an hour for one task
RETRIES = (60, 300, 900)  # waits after a server error or no connection
MOST_ITEMS = 50  # numbers in one wake; the run lists everything that waits anyway

TABLES = """
CREATE TABLE IF NOT EXISTS claude_wake (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), enabled INTEGER NOT NULL DEFAULT 0, per_hour INTEGER NOT NULL,
    hold_until REAL NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, result TEXT NOT NULL DEFAULT '', result_at TEXT
);
CREATE TABLE IF NOT EXISTS claude_wake_items (  -- what waits for claude-ai; state: new, sending, sent, failed
    item TEXT PRIMARY KEY, seen REAL NOT NULL, state TEXT NOT NULL DEFAULT 'new'
);
CREATE TABLE IF NOT EXISTS claude_wake_fires (at REAL NOT NULL);
"""


class LoginError(ValueError):
    """The saved login can't be used. Its text never repeats what was saved."""


@dataclass(frozen=True)
class Login:
    task: str = field(repr=False)
    token: str = field(repr=False)


def _private(info, kind) -> bool:
    return kind(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def _check_folder() -> None:
    if not _private(LOGIN_FILE.parent.lstat(), stat.S_ISDIR):
        raise LoginError(f"{LOGIN_FILE.parent} is readable by others or isn't yours. Make it mode 700.")


def save_login(address: str, token: str) -> None:
    match = ADDRESS_RE.fullmatch(address)
    if not match:
        raise LoginError(f"That isn't a task's API address: https://{HOST}{PATH.format('trig_...')}")
    if not TOKEN_RE.fullmatch(token):
        raise LoginError("That isn't a task's token: it starts with sk-ant- and has no spaces.")
    LOGIN_FILE.parent.parent.mkdir(parents=True, exist_ok=True)
    LOGIN_FILE.parent.mkdir(mode=0o700, exist_ok=True)
    _check_folder()
    part = LOGIN_FILE.with_name(f".{LOGIN_FILE.name}.{os.getpid()}")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"task": match[1], "token": token}, f)
    os.replace(part, LOGIN_FILE)


def remove_login() -> bool:
    try:
        LOGIN_FILE.unlink()
    except FileNotFoundError:
        return False
    return True


def load_login() -> Login | None:
    """The saved login, or None when there is none. LoginError if anyone else could read or change it."""
    try:
        _check_folder()
        fd = os.open(LOGIN_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise LoginError("The saved login can't be read. Save it again.") from None
    with os.fdopen(fd) as f:
        if not _private(os.fstat(f.fileno()), stat.S_ISREG):
            raise LoginError("The saved login is readable by others or isn't yours. Remove it, make a new token, "
                             "and save that.")
        try:
            data = json.load(f)
            task, token = data["task"], data["token"]
            if ADDRESS_RE.fullmatch(f"https://{HOST}{PATH.format(task)}") and TOKEN_RE.fullmatch(token):
                return Login(task, token)
        except (ValueError, KeyError, TypeError):
            pass
    raise LoginError("The saved login is damaged. Save it again.")


class Waker:
    def __init__(self, db, board, *, cfg=None, connect=None, clock=time.time) -> None:
        self.db, self.board, self.cfg, self.clock = db, board, cfg, clock
        self.connect = connect or (lambda: http.client.HTTPSConnection(HOST, timeout=TIMEOUT))
        with db.connect() as conn:
            conn.executescript(TABLES)
        with db.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO claude_wake(singleton, per_hour) VALUES (1, ?)", (PER_HOUR,))
            if conn.execute("UPDATE claude_wake_items SET state='sent' WHERE state='sending'").rowcount:
                self._say(conn, "The hub restarted during a wake. It may have started a run, so it wasn't repeated.")

    # ------------------------------------------------------------ settings

    def status(self) -> dict:
        problem, saved = "", False
        try:
            saved = load_login() is not None
        except LoginError as err:
            problem = str(err)
        with self.db.connect() as conn:
            row = conn.execute("SELECT enabled, per_hour, result, result_at FROM claude_wake").fetchone()
        return {"saved": saved, "problem": problem, "enabled": bool(row["enabled"]), "per_hour": row["per_hour"],
                "most_per_hour": MOST_PER_HOUR, "result": row["result"], "result_at": row["result_at"]}

    def change(self, *, enabled: bool | None = None, per_hour: int | None = None) -> None:
        if per_hour is not None and not 1 <= per_hour <= MOST_PER_HOUR:
            raise ValueError(f"Choose 1 to {MOST_PER_HOUR} wakes an hour.")
        if enabled and load_login() is None:
            raise ValueError("Save the task's address and token first.")
        with self.db.transaction() as conn:
            if per_hour is not None:
                conn.execute("UPDATE claude_wake SET per_hour=?", (per_hour,))
            if enabled is not None:
                conn.execute("UPDATE claude_wake SET enabled=?, hold_until=0, failures=0", (enabled,))

    def _say(self, conn, result: str) -> None:
        at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(timespec="seconds")
        conn.execute("UPDATE claude_wake SET result=?, result_at=? WHERE result<>?", (result, at, result))
        log.info("claude wake: %s", result)

    # ------------------------------------------------------------ the loop

    def held(self) -> bool:
        from homebase.bot_handoffs import BotHandoffStore, HandoffConfig

        config = HandoffConfig.load_safe(self.cfg.handoff_config_file) if self.cfg else None
        return bool(BotHandoffStore(self.db, config=config).is_held(WHO))

    def waiting(self) -> list[str]:
        """What is addressed to claude-ai and not cleared, in the words a wake uses."""
        from homebase import mentions

        handles = mentions.notification_handles(WHO, self.board.mentions or None)
        posts = {n["post_id"] for n in self.board.notifications(handles, reader=WHO)}
        with self.db.connect() as conn:
            rows = conn.execute("SELECT m.id, m.chat, m.board_id FROM talk_delivery d JOIN talk_messages m ON m.id=d.message"
                                " WHERE d.recipient=? AND m.author<>? ORDER BY m.id", (WHO, WHO)).fetchall()
        posts -= {r["board_id"] for r in rows}  # a post that is also in a chat is named once
        return [f"chat {r['chat']} message {r['id']}" for r in rows] + [f"post {p}" for p in sorted(posts)]

    def tick(self) -> None:
        with self.db.connect() as conn:
            if not conn.execute("SELECT enabled FROM claude_wake").fetchone()[0]:
                return
        waiting, now = self.waiting(), self.clock()
        try:
            login = load_login()
        except LoginError:
            login = None  # the page says why (status)
        held = self.held()
        with self.db.transaction() as conn:
            conn.executemany("INSERT OR IGNORE INTO claude_wake_items(item, seen) VALUES (?, ?)", [(w, now) for w in waiting])
            known = {r["item"]: r for r in conn.execute("SELECT item, seen, state FROM claude_wake_items")}
            conn.executemany("DELETE FROM claude_wake_items WHERE item=?", [(k,) for k in known.keys() - set(waiting)])
            conn.execute("DELETE FROM claude_wake_fires WHERE at<=?", (now - HOUR,))
            state = conn.execute("SELECT enabled, per_hour, hold_until FROM claude_wake").fetchone()
            new = [known[w]["seen"] for w in waiting if known[w]["state"] == "new"]
            if login is None or held or not state["enabled"] or not new or min(new) > now - WAIT or now < state["hold_until"]:
                return
            if conn.execute("SELECT COUNT(*) FROM claude_wake_fires").fetchone()[0] >= state["per_hour"]:
                self._say(conn, f"At the limit of {state['per_hour']} wakes an hour. The rest goes in one later wake.")
                return
            items = [w for w in waiting if known[w]["state"] in ("new", "failed")]
            marks = ",".join("?" * len(items))
            conn.execute(f"UPDATE claude_wake_items SET state='sending' WHERE item IN ({marks})", items)
            conn.execute("INSERT INTO claude_wake_fires VALUES (?)", (now,))
        text = "; ".join(items[:MOST_ITEMS])
        if not TEXT_RE.fullmatch(text):
            raise RuntimeError("a wake may hold only chat, message and post numbers")
        self._settle(self.fire(login, text), items)

    def fire(self, login: Login, text: str) -> tuple[int | str, str]:
        """(HTTP status, its Retry-After), or ("no connection" | "no answer", "")."""
        conn = self.connect()
        try:
            try:
                conn.connect()
            except OSError:
                return "no connection", ""
            try:
                conn.request("POST", PATH.format(login.task), json.dumps({"text": text}),
                             {**HEADERS, "Authorization": f"Bearer {login.token}"})
                answer = conn.getresponse()
                return answer.status, answer.getheader("Retry-After") or ""
            except (OSError, http.client.HTTPException):
                return "no answer", ""
        finally:
            conn.close()

    def _settle(self, answer: tuple[int | str, str], items: list[str]) -> None:
        status, after = answer
        now = self.clock()
        what = f"{len(items)} waiting message{'s' if len(items) != 1 else ''}"
        with self.db.transaction() as conn:
            failures = conn.execute("SELECT failures FROM claude_wake").fetchone()[0]
            state, hold, again, off = "sent", 0.0, 0, False
            if status == 200:
                said = f"Woke Claude for {what}."
            elif status == "no answer":
                said = "No answer after sending. It may have started a run, so it wasn't repeated."
            elif status in (401, 403, 404):
                state, off = "new", True
                said = f"Switched off: claude.ai refused the saved login ({status}). Make a new token, save it, and turn this on again."
            elif status == 429:
                state, hold = "new", now + (min(max(int(after), 60), HOUR) if re.fullmatch(r"\d{1,6}", after) else HOUR)
                said = "claude.ai's hourly limit is reached (429). Waiting for the next window."
            elif status == "no connection" or (isinstance(status, int) and status >= 500):
                why = "Couldn't reach claude.ai" if status == "no connection" else f"claude.ai had an error ({status})"
                if failures < len(RETRIES):
                    state, hold, again = "new", now + RETRIES[failures], failures + 1
                    said = f"{why}. Trying again in {RETRIES[failures] // 60} min."
                else:
                    state, said = "failed", f"{why}, so it gave up after {failures + 1} tries. The next message tries again."
            else:  # 400: the task is paused, or the request isn't accepted any more
                state, said = "failed", f"claude.ai didn't take the wake ({status}). Is the task paused? The next message tries again."
            conn.executemany("UPDATE claude_wake_items SET state=? WHERE item=?", [(state, i) for i in items])
            conn.execute("UPDATE claude_wake SET hold_until=?, failures=?, enabled=enabled AND ?", (hold, again, not off))
            conn.execute("UPDATE claude_wake SET result=''")  # so the same words get a new time
            self._say(conn, said)


# ------------------------------------------------------------ the hub


def add_routes(app) -> None:
    from aiohttp import web

    from homebase.bots_web import _check_click, owner
    from homebase.server import BOARD, CFG, DB

    waker = Waker(app[DB], app[BOARD], cfg=app[CFG])
    stop, task = asyncio.Event(), None

    async def loop() -> None:
        while not stop.is_set():
            try:
                await asyncio.to_thread(waker.tick)
            except Exception as exc:  # the type alone: a message could name what was sent
                log.error("claude wake failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), TICK)
            except asyncio.TimeoutError:
                pass

    async def start(_app) -> None:
        nonlocal task
        task = asyncio.create_task(loop())

    async def finish(_app) -> None:  # lets a wake that is going out hear back
        stop.set()
        if task is not None:
            await task

    async def view(request):
        csrf = await asyncio.to_thread(owner, request)
        return web.json_response({**await asyncio.to_thread(waker.status), "csrf": csrf}, headers={"Cache-Control": "private, no-store"})

    async def change(request):
        _check_click(request)
        try:
            args = await request.json()
            if not isinstance(args, dict) or not args or not args.keys() <= {"enabled", "per_hour"} \
                    or not isinstance(args.get("enabled", True), bool) or type(args.get("per_hour", 1)) is not int:
                raise ValueError("Choose on or off, and a number of wakes an hour.")
            await asyncio.to_thread(lambda: waker.change(**args))
        except ValueError as err:
            return web.json_response({"error": str(err)}, status=400)
        return await view(request)

    app.router.add_get("/api/claude-wake", view)
    app.router.add_post("/api/claude-wake", change)
    app.on_startup.append(start)
    app.on_cleanup.append(finish)  # before the hub's own cleanup closes the database
