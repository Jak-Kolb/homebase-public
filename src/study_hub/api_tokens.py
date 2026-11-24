"""Static per-agent API tokens for the notes MCP endpoint.

OAuth (oauth.py) only serves Claude's hosted apps, whose redirect URI is fixed.
Command-line agents (Claude Code, grok) and cloud connectors that send a static
`Authorization: Bearer ...` header use these instead. Each token has a name
(one per agent and machine), is stored only as a SHA-256 hash, and carries the
read-only `notes:read` scope plus any granted extras (space-separated in the scope
column): `board:write` lets an agent post to the message board (board.py), and only
through the tailnet door. `study-hub-admin mcp-token` creates, lists, and
revokes them; create writes the plaintext to a 0600 file and never prints it.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

from study_hub.auth import iso, now
from study_hub.db import Database

TOKEN_PREFIX = "shm_"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SCOPE = "notes:read"  # every token has it
BOARD_WRITE = "board:write"
EXTRA_SCOPES = (BOARD_WRITE,)
RESERVED_NAMES = frozenset({"jak"})  # board author for the owner's web UI posts
LAST_USED_WRITE_SEC = 60  # write last_used_at at most once a minute per token


class TokenError(ValueError):
    """Bad token name or state. The message is safe to show."""


@dataclass(frozen=True)
class ApiToken:
    name: str
    scope: str
    created_at: str
    last_used_at: str | None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not NAME_RE.fullmatch(name):
        raise TokenError("Token names use a-z, 0-9, '-' and '_', up to 32 characters (e.g. claude-mac).")
    return name


def name_key(name: str) -> str:
    """Comparison key for look-alike names: lowercase with separators removed."""
    return re.sub(r"[-_.\s]", "", (name or "").lower())


def check_not_impersonating(conn, name: str) -> None:
    """Refuse a new token name that imitates a reserved name or another existing token
    (case-insensitive, ignoring '-', '_', '.'), so no agent can post as someone else."""
    key = name_key(name)
    if key in {name_key(r) for r in RESERVED_NAMES}:
        raise TokenError(f'"{name}" is too close to a reserved name (the owner\'s name on the message board).')
    for row in conn.execute("SELECT name FROM mcp_api_tokens WHERE name != ?", (name,)):
        if name_key(row["name"]) == key:
            raise TokenError(f'"{name}" is too close to the existing token "{row["name"]}"; pick a distinct name.')


def check_scope(scope: str) -> str:
    if scope not in EXTRA_SCOPES:
        raise TokenError(f"Unknown scope {scope!r}; grantable scopes: {', '.join(EXTRA_SCOPES)}.")
    return scope


def _scope_text(scopes) -> str:
    return " ".join([SCOPE, *sorted(set(scopes) - {SCOPE})])


def create_token(db: Database, name: str, *, replace: bool = False, scopes=()) -> str:
    """Create (or with replace=True, rotate) a named token and return its plaintext once.
    A rotated token keeps the old token's granted scopes plus any new ones."""
    name = check_name(name)
    if name in RESERVED_NAMES:
        raise TokenError(f'"{name}" is reserved (it is the owner\'s name on the message board).')
    scopes = {check_scope(s) for s in scopes}
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    with db.transaction() as conn:
        check_not_impersonating(conn, name)
        exists = conn.execute("SELECT 1 FROM mcp_api_tokens WHERE name = ?", (name,)).fetchone()
        if exists and not replace:
            raise TokenError(f'A token named "{name}" already exists. Revoke it first or pass --rotate.')
        if exists:
            old = conn.execute("SELECT scope FROM mcp_api_tokens WHERE name = ?", (name,)).fetchone()
            scopes |= set(old["scope"].split())
        conn.execute("DELETE FROM mcp_api_tokens WHERE name = ?", (name,))
        conn.execute(
            "INSERT INTO mcp_api_tokens (name, token_hash, scope, created_at, last_used_at) VALUES (?, ?, ?, ?, NULL)",
            (name, token_hash(token), _scope_text(scopes), iso(now())),
        )
    return token


def set_scope(db: Database, name: str, scope: str, *, granted: bool) -> str:
    """Grant (or remove) an extra scope on an existing token; returns the new scope text."""
    name, scope = check_name(name), check_scope(scope)
    with db.transaction() as conn:
        row = conn.execute("SELECT scope FROM mcp_api_tokens WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise TokenError(f"No token named {name!r}.")
        scopes = set(row["scope"].split())
        scopes = scopes | {scope} if granted else scopes - {scope}
        text = _scope_text(scopes)
        conn.execute("UPDATE mcp_api_tokens SET scope = ? WHERE name = ?", (text, name))
    return text


def token_scopes(db: Database, name: str) -> frozenset[str]:
    with db.connect() as conn:
        row = conn.execute("SELECT scope FROM mcp_api_tokens WHERE name = ?", (name,)).fetchone()
    return frozenset(row["scope"].split()) if row else frozenset()


def list_tokens(db: Database) -> list[ApiToken]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT name, scope, created_at, last_used_at FROM mcp_api_tokens ORDER BY name"
        ).fetchall()
    return [ApiToken(r["name"], r["scope"], r["created_at"], r["last_used_at"]) for r in rows]


def revoke_token(db: Database, name: str) -> bool:
    with db.transaction() as conn:
        return conn.execute("DELETE FROM mcp_api_tokens WHERE name = ?", (check_name(name),)).rowcount > 0


def revoke_all_api(db: Database) -> int:
    with db.transaction() as conn:
        return conn.execute("DELETE FROM mcp_api_tokens").rowcount


class ApiTokenChecker:
    """Looks up bearer tokens; throttles last_used_at writes so frequent pings stay cheap."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._last_write: dict[str, float] = {}

    def check(self, token: str) -> str | None:
        """Return the token's name if it is a valid API token, else None."""
        if not token.startswith(TOKEN_PREFIX):
            return None
        hashed = token_hash(token)
        with self.db.connect() as conn:
            row = conn.execute("SELECT name FROM mcp_api_tokens WHERE token_hash = ?", (hashed,)).fetchone()
        if row is None:
            return None
        name = row["name"]
        clock = time.monotonic()
        if clock - self._last_write.get(name, -1e9) >= LAST_USED_WRITE_SEC:
            self._last_write[name] = clock
            with self.db.transaction() as conn:
                conn.execute("UPDATE mcp_api_tokens SET last_used_at = ? WHERE name = ?", (iso(now()), name))
        return name


def write_secret_file(path: Path, token: str, *, overwrite: bool = False) -> Path:
    """Write the token to path with mode 0600 (directory 0700). Refuses to clobber unless overwrite."""
    path = path.expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_TRUNC if overwrite else os.O_EXCL)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError as exc:
        raise TokenError(f"{path} already exists; pass --rotate to replace it.") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    os.chmod(path, 0o600)
    return path
