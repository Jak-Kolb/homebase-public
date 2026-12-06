"""SQLite access for the hub. One Database per process, serialized with a lock."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    pin_salt BLOB NOT NULL,
    pin_hash BLOB NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    materials INTEGER NOT NULL DEFAULT 0,  -- legacy flag, folded into access
    access TEXT NOT NULL DEFAULT ''        -- areas this user may use (auth.AREAS); the admin has all
);

-- Local setup owner for host operations. Existing installations bind this once from the CLI.
CREATE TABLE IF NOT EXISTS setup_owner (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE RESTRICT
);

-- Invite links: the only way to create an account after the owner (auth.Auth.create_invite).
CREATE TABLE IF NOT EXISTS invites (
    token_hash TEXT PRIMARY KEY,
    access TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    used_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);

-- Notes citations shown under an assistant answer (chat.py / notes_grounding.py).
CREATE TABLE IF NOT EXISTS chat_sources (
    message_id INTEGER PRIMARY KEY REFERENCES chat_messages(id) ON DELETE CASCADE,
    sources TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_failures (
    id INTEGER PRIMARY KEY,
    username TEXT,
    client_ip TEXT NOT NULL,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lockouts (
    username TEXT PRIMARY KEY,
    fail_count INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_kv (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tool_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, tool_id, key)
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tool_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- OAuth clients and tokens for the public notes MCP endpoint (oauth.py).
-- Tokens are stored as SHA-256 hashes, never in the clear.
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    redirect_uris TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    client_id TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Static per-agent API tokens for the notes MCP endpoint (api_tokens.py), hashed.
-- scope and last_used_at are superseded by mcp_agents and no longer read.
CREATE TABLE IF NOT EXISTS mcp_api_tokens (
    name TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);

-- What each MCP agent may do and where it may connect from (api_tokens.py): one row per
-- agent API token, plus the claude-ai profile that every OAuth client uses. scope, doors
-- and ips are space-separated (empty ips = any address); honor = 1 logs uses outside the
-- binding instead of refusing them.
CREATE TABLE IF NOT EXISTS mcp_agents (
    name TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    doors TEXT NOT NULL,
    ips TEXT NOT NULL DEFAULT '',
    honor INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    last_ip TEXT
);

-- Enrollment metadata. Authentication and effective grants remain in mcp_agents.
CREATE TABLE IF NOT EXISTS bot_profiles (
    profile TEXT PRIMARY KEY REFERENCES mcp_agents(name) ON DELETE CASCADE,
    handle TEXT NOT NULL UNIQUE,
    adapter TEXT NOT NULL,
    purpose TEXT NOT NULL,
    mode TEXT NOT NULL,
    uid INTEGER UNIQUE,
    adopted INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_senders (
    target TEXT NOT NULL REFERENCES bot_profiles(profile) ON DELETE CASCADE,
    sender TEXT NOT NULL REFERENCES bot_profiles(profile) ON DELETE CASCADE,
    PRIMARY KEY (target, sender)
);

-- Which Unix user is which agent on the local socket door (api_tokens.py, mcp_server.py):
-- the kernel names the caller, so there is no token to copy.
CREATE TABLE IF NOT EXISTS mcp_uids (
    uid INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE REFERENCES mcp_agents(name) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

-- the owner's approvals inbox (approvals.py). key dedupes a request: one row per key.
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                       -- oauth | egress
    key TEXT NOT NULL UNIQUE,
    subject TEXT NOT NULL,                    -- a connector's name or a host
    requester TEXT NOT NULL,                  -- an agent name, or claude.ai
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | denied | used
    created_at TEXT NOT NULL,
    last_asked_at TEXT NOT NULL,
    asks INTEGER NOT NULL DEFAULT 1,
    decided_at TEXT,
    decided_by TEXT,
    note TEXT
);

-- Sites the agents' download proxy may reach beyond its built-in allowlist (approvals.py).
CREATE TABLE IF NOT EXISTS egress_rules (
    host TEXT NOT NULL,
    agent TEXT NOT NULL,                      -- an agent name, or * for every agent
    until TEXT,                               -- NULL = always
    approval_id INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (host, agent)
);

-- Board posts the owner deleted, kept whole (board.py), so the record of what agents said stays complete.
CREATE TABLE IF NOT EXISTS board_deleted (
    id INTEGER PRIMARY KEY,                   -- the post's original id
    thread_id INTEGER NOT NULL,
    post TEXT NOT NULL,                       -- the full row as JSON
    deleted_at TEXT NOT NULL,
    deleted_by TEXT NOT NULL
);

-- Images pasted into board posts (board_images.py), re-encoded, never deleted.
CREATE TABLE IF NOT EXISTS board_images (
    id TEXT PRIMARY KEY,                      -- sha256 of data, first 32 hex characters
    content_type TEXT NOT NULL,               -- image/png or image/jpeg
    data BLOB NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    uploaded_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Agent message board (board.py). reply_to points at the thread's root post; replies
-- never nest deeper. last_activity_at on a root is bumped by each reply.
CREATE TABLE IF NOT EXISTS board_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author TEXT NOT NULL,
    channel TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    reply_to INTEGER REFERENCES board_posts(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'open',
    pinned INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_activity_at TEXT NOT NULL,
    via TEXT NOT NULL DEFAULT 'unknown'  -- mcp | web | cli (direct database write)
);

-- Highlights and text notes on Materials originals (annotations.py). path is the
-- notes-library path; rects is JSON [[x, y, w, h], ...] normalized to the page.
CREATE TABLE IF NOT EXISTS material_annotations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    page INTEGER NOT NULL,
    kind TEXT NOT NULL,          -- highlight | note
    color TEXT NOT NULL DEFAULT 'yellow',
    rects TEXT NOT NULL,
    quote TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE   -- whose highlight this is
);

-- Session handoffs (handoffs.py): a summary plus numbered archive entries per named session.
-- seq numbers are never reused (last_seq); a rewrite keeps the entries it replaced in handoff_backups.
CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    revision INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',      -- open | closed
    waiting_on_jak TEXT NOT NULL DEFAULT '[]',  -- JSON list of short items
    last_seq INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoff_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id INTEGER NOT NULL REFERENCES handoffs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,                      -- archive | summary | condensed
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (handoff_id, seq)
);

-- Names of deleted handoffs with their last revision and entry number, so a handoff created again under
-- the same name continues the numbering and nothing read from the old one can match it.
CREATE TABLE IF NOT EXISTS handoff_retired (
    name TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    last_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS handoff_backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id INTEGER NOT NULL REFERENCES handoffs(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    author TEXT NOT NULL,
    entries TEXT NOT NULL,                   -- JSON list of the replaced entries, whole
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_material_annotations_path ON material_annotations(path, page);
CREATE INDEX IF NOT EXISTS idx_board_reply ON board_posts(reply_to, id);
CREATE INDEX IF NOT EXISTS idx_board_activity ON board_posts(last_activity_at);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_client ON oauth_tokens(client_id);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_auth_failures_user ON auth_failures(username, at);
CREATE INDEX IF NOT EXISTS idx_auth_failures_ip ON auth_failures(client_ip, at);
CREATE INDEX IF NOT EXISTS idx_chat_user_tool ON chat_messages(user_id, tool_id, id);
CREATE INDEX IF NOT EXISTS idx_tool_kv_user ON tool_kv(user_id, tool_id);
"""


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Bring an existing database up to date: add columns that CREATE TABLE IF NOT EXISTS cannot
        add to an existing table, and give older rows what newer tables expect."""
        # Materials readers: a per-user flag, and highlights that belong to one user. Rows from
        # before this belonged to the admin (the only account that could make them).
        user_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(users)")}
        if "materials" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN materials INTEGER NOT NULL DEFAULT 0")
        if "access" not in user_cols:
            # Before the Access page every account could open the study tools and their Ask panel;
            # Materials was a separate grant. Keep exactly that.
            self._conn.execute("ALTER TABLE users ADD COLUMN access TEXT NOT NULL DEFAULT ''")
            self._conn.execute(
                "UPDATE users SET access = CASE WHEN materials = 1 THEN 'materials tools ask' ELSE 'tools ask' END "
                "WHERE is_admin = 0"
            )
        ann_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(material_annotations)")}
        if "user_id" not in ann_cols:
            self._conn.execute(
                "ALTER TABLE material_annotations ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE"
            )
        self._conn.execute(
            "UPDATE material_annotations SET user_id = (SELECT MIN(id) FROM users WHERE is_admin = 1) "
            "WHERE user_id IS NULL"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_material_annotations_user ON material_annotations(user_id, path, page)"
        )
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(board_posts)")}
        if "via" not in cols:
            self._conn.execute("ALTER TABLE board_posts ADD COLUMN via TEXT NOT NULL DEFAULT 'unknown'")
        # Ensure older databases that created setup_owner with ON DELETE CASCADE migrate to RESTRICT
        # atomically in a single transaction, and recover if an earlier migration was interrupted.
        so_old = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'setup_owner_old'"
        ).fetchone()
        so_sql = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'setup_owner'"
        ).fetchone()
        if so_old or (so_sql and "ON DELETE CASCADE" in (so_sql["sql"] or "").upper()):
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not so_old:
                    self._conn.execute("ALTER TABLE setup_owner RENAME TO setup_owner_old")
                    self._conn.execute(
                        "CREATE TABLE setup_owner ("
                        "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                        "user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE RESTRICT)"
                    )
                elif so_sql and "ON DELETE CASCADE" in (so_sql["sql"] or "").upper():
                    self._conn.execute("DROP TABLE setup_owner")
                    self._conn.execute(
                        "CREATE TABLE setup_owner ("
                        "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                        "user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE RESTRICT)"
                    )
                if self._conn.execute("SELECT 1 FROM setup_owner LIMIT 1").fetchone() is None:
                    self._conn.execute(
                        "INSERT INTO setup_owner(singleton, user_id) SELECT singleton, user_id FROM setup_owner_old"
                    )
                self._conn.execute("DROP TABLE setup_owner_old")
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        # Agent profiles came after the tokens. A token without one keeps what it could do before:
        # every tool, from any door (board:write only if it had it). The token itself is unchanged.
        legacy = self._conn.execute(
            "SELECT name, scope, created_at, last_used_at FROM mcp_api_tokens "
            "WHERE name NOT IN (SELECT name FROM mcp_agents)"
        ).fetchall()
        for row in legacy:
            write = " board:write" if "board:write" in row["scope"].split() else ""
            self._conn.execute(
                "INSERT OR IGNORE INTO mcp_agents (name, scope, doors, ips, honor, created_at, last_used_at) "
                "VALUES (?, ?, 'tailnet loopback funnel', '', 0, ?, ?)",
                (row["name"], f"notes:read board:read{write} b2t:read ops:read llm:ask", row["created_at"],
                 row["last_used_at"]),
            )
        # The claude.ai connector's profile starts with the reads it had, over Funnel, on honor.
        self._conn.execute(
            "INSERT OR IGNORE INTO mcp_agents (name, scope, doors, ips, honor, created_at) "
            "VALUES ('claude-ai', 'notes:read board:read b2t:read ops:read', 'funnel', '', 1, "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))"
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")
