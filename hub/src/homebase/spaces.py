"""Every account's own Board, Bot talk, projects, work list and memory: its space.

The hub owner's space is the hub database itself (hub.db), exactly as it was. Every other account's is a database file
of its own, <data dir>/spaces/<account uid>.db, made when the account first needs one. So another account's rows are
not filtered out of an answer: they are not in the file that was asked. Their ids don't exist there ("no post #12"),
and their counts, names and claims can't show or get in the way. Nothing crosses from one space to another, and being
an admin opens nobody else's.

- space_home records, once, which account hub.db belongs to: the hub's owner, after a copy of the database is put in
  backups/. It is never decided again. Until the hub has one owner (db.owner_account), hub.db belongs to nobody and
  nobody is shown it.
- An account is known by its permanent uid, never its name or number, so one made later under the same name starts
  empty. A deleted account's file is moved to spaces-removed/.
- A space's owner is its account, under its username, where hub.db's is HOMEBASE_OWNER_HANDLE. The web guard and the
  MCP dispatch say whose request it is (acting), and a space's database refuses to open for anyone else, so code that
  got hold of the wrong one fails instead of reading it.
- What reaches outside a space stays the hub owner's: approvals, the machine's bots and their handoffs and usage,
  digests, webhooks, and looking into the shared code folder. Another space has none of it.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from homebase import board, mcp_access
from homebase.api_tokens import OAUTH_PROFILE
from homebase.auth import User, _row_user, iso, now
from homebase.config import Config
from homebase.db import Database, owner_account

log = logging.getLogger("homebase.spaces")

FOLDER, REMOVED = "spaces", "spaces-removed"
_UID = re.compile(r"[0-9a-f]{32}")


class WrongSpace(RuntimeError):
    """A space's database was opened while working for someone else. Always a bug in the hub."""


def _handle(name: str) -> str:
    """The handle an app's token name has in its account's space."""
    from homebase.talk import is_owner_impersonation

    return f"{name}-bot" if is_owner_impersonation(name) else name


class SpaceDatabase(Database):
    """One account's own database. It opens only while the hub acts for that account."""

    def __init__(self, path: Path, handle: str) -> None:
        self.handle = handle
        super().__init__(path)

    def _migrate(self) -> None:
        # The hub's own claude.ai connector gets a profile in every database; in a space it is nobody's.
        had = self._conn.execute("SELECT 1 FROM mcp_agents WHERE name = ?", (OAUTH_PROFILE,)).fetchone()
        super()._migrate()
        if not had:
            self._conn.execute("DELETE FROM mcp_agents WHERE name = ?", (OAUTH_PROFILE,))

    def _mine(self) -> None:
        if board.acting_owner() != self.handle:
            raise WrongSpace("this space belongs to another account")

    @contextmanager
    def connect(self) -> Iterator:
        self._mine()
        with super().connect() as conn:
            yield conn

    @contextmanager
    def transaction(self) -> Iterator:
        self._mine()
        with super().transaction() as conn:
            yield conn


class Spaces:
    def __init__(self, cfg: Config, db: Database, main: board.BoardStore) -> None:
        """MAIN: the store over the hub database, the hub owner's."""
        self.cfg, self.db, self.main = cfg, db, main
        self.folder = cfg.data_dir / FOLDER
        self._home: str | None = None  # space_home once it is recorded; it never changes
        self._open: dict[str, board.BoardStore] = {}
        self._lock = threading.RLock()
        main.connected = self._home_connected

    # -------------------------------------------------------------- whose hub.db is

    def home_uid(self) -> str | None:
        """The uid of the account hub.db belongs to, or None while the hub has no single owner."""
        if self._home is None:
            with self._lock:
                with self.db.connect() as conn:
                    row = conn.execute("SELECT account_uid FROM space_home").fetchone()
                self._home = row["account_uid"] if row else self._adopt()
        return self._home

    def _adopt(self) -> str | None:
        """Once per hub: record hub.db as its owner's, after copying it if there is anything in it."""
        with self.db.connect() as conn:
            if owner_account(conn) is None:
                return None
            used = any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                       for table in ("board_posts", "talk_messages", "handoffs", "active_work", "approvals", "talk_projects"))
        if used:
            from homebase.updater import backup_db

            backup_db(self.db.path, self.cfg.data_dir, "before-spaces")
        with self.db.transaction() as conn:
            owner = owner_account(conn)
            if owner is None:
                return None
            conn.execute("INSERT OR IGNORE INTO space_home (singleton, user_id, account_uid, recorded_at) VALUES (1, ?, ?, ?)",
                         (*owner, iso(now())))
            uid = conn.execute("SELECT account_uid FROM space_home").fetchone()["account_uid"]
        log.info("spaces: the hub database's Board, Bot talk and memory are recorded as the hub owner's")
        return uid

    def _home_connected(self) -> set[str] | None:
        """The hub owner's apps that can sign in now, or None while the hub has no owner to have them."""
        uid = self.home_uid()
        return None if uid is None else mcp_access.connected_apps(self.db, uid, hub_owner=True)

    def _connected(self, uid: str) -> set[str]:
        """Another account's apps that can sign in now, by the handle each has in its space (see bot())."""
        return {_handle(name) for name in mcp_access.connected_apps(self.db, uid, hub_owner=False)}

    def is_home(self, user: User | None) -> bool:
        return user is not None and bool(user.account_uid) and user.account_uid == self.home_uid()

    # -------------------------------------------------------------- opening one

    def for_user(self, user: User) -> board.BoardStore:
        """The account's own store. Use it under acting(user)."""
        if self.is_home(user):
            return self.main
        uid = user.account_uid
        if not _UID.fullmatch(uid or ""):
            raise WrongSpace("this account has no permanent id")
        with self._lock:
            store = self._open.get(uid)
            if store is None:
                self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.folder.chmod(0o700)
                path = self.folder / f"{uid}.db"
                if self.folder.is_symlink() or path.is_symlink():
                    raise WrongSpace("a space must be a file of its own, not a link to another")
                path.touch(mode=0o600)
                path.chmod(0o600)  # SQLite gives its -wal and -shm files the same mode
                with self.acting(user):
                    # mentions=False: webhooks are the hub owner's, so a mention here never leaves the hub.
                    store = board.BoardStore(SpaceDatabase(path, user.username), mentions=False)
                    store.connected = partial(self._connected, uid)
                self._open[uid] = store
        return store

    def for_caller(self, reader: User | None) -> board.BoardStore | None:
        """What an MCP caller works in: the space of the account it belongs to (mcp_access.reader). None for a caller
        of nobody's. A hub that has no accounts at all has only its own database and nobody to keep it from."""
        if reader is not None:
            return self.for_user(reader)
        return self.main if self._no_accounts() else None

    def _no_accounts(self) -> bool:
        with self.db.connect() as conn:
            return conn.execute("SELECT 1 FROM users UNION ALL SELECT 1 FROM space_home LIMIT 1").fetchone() is None

    def acting(self, user: User | None):
        """The hub works for USER until this block ends: who "the owner" is, and which space may be opened."""
        return board.acting(None if user is None or self.is_home(user) else user.username)

    def bot(self, store: board.BoardStore, name: str) -> str:
        """The handle a connected app has in STORE, a space that isn't the hub owner's: its token's name, never the
        account's own. The first call adds it to the space's bots, so it can be mentioned and given chats."""
        handle = _handle(name)
        with store.db.connect() as conn:
            known = conn.execute("SELECT 1 FROM bot_profiles WHERE profile = ?", (handle,)).fetchone()
        if not known:
            with store.db.transaction() as conn:
                conn.execute("INSERT OR IGNORE INTO mcp_agents (name, scope, doors, created_at) VALUES (?, '', '', ?)",
                             (handle, iso(now())))
                conn.execute("INSERT OR IGNORE INTO bot_profiles (profile, handle, adapter, purpose, mode, uid, adopted) "
                             "VALUES (?, ?, 'remote', '', 'on-demand', NULL, 1)", (handle, handle))
        return handle

    # -------------------------------------------------------------- all of them

    def each(self, work: Callable[[board.BoardStore], object]) -> None:
        """WORK on every space there is, one at a time and each as its owner's: the hub's own housekeeping."""
        with self.acting(None):
            work(self.main)
        with self.db.connect() as conn:
            accounts = [_row_user(row) for row in conn.execute("SELECT * FROM users")]
        for user in accounts:
            if not self.is_home(user) and (self.folder / f"{user.account_uid}.db").is_file():
                with self.acting(user):
                    work(self.for_user(user))

    def close(self) -> None:
        with self._lock:
            for store in self._open.values():
                store.db.close()
            self._open.clear()


def set_aside(cfg: Config, user: User) -> Path | None:
    """Move a deleted account's space out of the way: kept, but no account can open it. Returns where, or None."""
    source = cfg.data_dir / FOLDER / f"{user.account_uid}.db"
    if not _UID.fullmatch(user.account_uid or "") or not source.is_file():
        return None
    folder = cfg.data_dir / REMOVED
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / f"{user.username}-{user.account_uid}.db"
    for ending in ("-wal", "-shm", ""):  # the last writes may still be in -wal
        part = source.with_name(source.name + ending)
        if part.exists():
            part.rename(target.with_name(target.name + ending))
    return target
