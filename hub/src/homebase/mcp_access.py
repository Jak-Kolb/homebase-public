"""Which hub account each MCP caller belongs to, and what a non-admin account may use.

Every OAuth connection (oauth_tokens) and agent token (mcp_agents) records, when it is issued, the
hub account it belongs to (user_id), that account's permanent uid (account_uid: an account made
later under a reused users.id never inherits anything) and its class then (auth_class: 'admin' or
'account'). A token's class is never upgraded, and changing an account's role either way, deleting
it, or signing a connector out ends its tokens and pending codes. NULL user_id means the admin: the
admin's own agents (bots, socket users, the claude-ai profile) and every connection made before
accounts were recorded.

- Admin-class callers keep exactly their agent profile's scopes, as before.
- An account-class caller acts as user:<name>, never as its agent profile or the claude-ai profile,
  so no allowlist of named agents ever matches it. What it may use follows from its account alone,
  whatever its OAuth client asked for or its agent token's profile lists: with the switch "Connect AI
  apps" on (area ai_apps, Access page), every tool on the account's own data, tools of an outside
  account it has connected itself, and, if the hub's owner lets it, the owner's local model
  (mcp_tools.KINDS). With the switch off it signs in fine and sees no tools. It is read on every
  request, so a change applies to the next call. mcp_withheld keeps off what was off for an account
  before there was one switch, until somebody uses the switch.
- What a caller may do (scopes) and whose Materials it reads (reader) are separate. Everyone reads as one
  account and sees that account's own files only: an account's token or connection reads as that account,
  the hub's own agents as the hub owner they were bound to (mcp_agents.data_uid). One bound to no account
  that still exists reads nothing. Being an admin, or an admin's agent, opens nobody else's files. The same
  account decides whose Board, Bot talk and memory it works in (spaces.py), and tools that reach the hub owner's
  machine, bots or accounts are only for the hub owner's callers (McpTool.kind).
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from homebase.api_tokens import (HANDOFF_READ, HANDOFF_WRITE, NOTES_READ, OAUTH_PROFILE, Agent, TokenError, active_scopes, check_name,
                                 effective_scopes, name_key)
from homebase.auth import User, _row_user, iso, now
from homebase.db import Database

ADMIN, ACCOUNT = "admin", "account"
# Scopes that only read the account's own view of the notes. Every other scope reaches something
# beyond it (this machine, its agents, the board and approvals, GitHub, handoffs, a plugin's
# services), so the Access page marks it sensitive. A plugin's new scope is sensitive too.
SAFE_SCOPES = frozenset({NOTES_READ})
SENSITIVE_WHY = {
    "board:read": "reads this account's own Board, Bot talk and work list",
    "board:write": "writes on this account's own Board, Bot talk and work list",
    "memory:read": "reads the memory this account's own bots keep",
    "memory:write": "changes the memory this account's own bots keep",
    "github:read": "reads the GitHub account this account connects here, private repositories included",
}
SENSITIVE_DEFAULT = "reaches beyond this account's notes: this machine, its services or its agents"


class AccessError(ValueError):
    """A refused change. The message is safe to show."""


@dataclass(frozen=True)
class Bearer:
    """What a bearer token resolver found: WHO for logs and limits, and for an OAuth token the
    account it was issued to (user_id None = the admin), that account's uid and the token's class
    (scopes: what the client asked for, None when it sent no list; not used for access)."""

    who: str
    user_id: int | None = None
    scopes: frozenset[str] | None = None
    account_uid: str | None = None
    auth_class: str | None = None


def account(db: Database, user_id: int) -> User | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _row_user(row) if row else None


# ----------------------------------------------------------------- issuing and checking owners


def issuance(conn, user_id: int | None, *, account_uid: str | None = None,
             epoch: int | None = None) -> tuple[str | None, str]:
    """(account uid, class) to record on a token or code issued now to USER_ID (None = the admin).
    ACCOUNT_UID and EPOCH, when given, are what a consent form was shown for: the account must
    still be that one (by uid) with no sign-out or revoke since, else AccessError."""
    if user_id is None:
        return None, ADMIN
    row = conn.execute("SELECT is_admin, account_uid, mcp_epoch FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not row["account_uid"]:
        raise AccessError("That account no longer exists.")
    if account_uid is not None and row["account_uid"] != account_uid:
        raise AccessError("That account no longer exists.")
    if epoch is not None and row["mcp_epoch"] != epoch:
        raise AccessError("The account's connections were signed out meanwhile.")
    return row["account_uid"], ADMIN if row["is_admin"] else ACCOUNT


def consent_epoch(conn, user_id: int) -> int:
    """Changes whenever the account's connections are signed out or revoked (see issuance)."""
    row = conn.execute("SELECT mcp_epoch FROM users WHERE id = ?", (user_id,)).fetchone()
    return row["mcp_epoch"] if row is not None else -1


def _bump_epoch(conn, user_id: int) -> None:
    conn.execute("UPDATE users SET mcp_epoch = mcp_epoch + 1 WHERE id = ?", (user_id,))


def owner_ok(conn, user_id: int | None, account_uid: str | None, auth_class: str | None) -> bool:
    """Whether a token or code issued to (USER_ID, ACCOUNT_UID, AUTH_CLASS) may still be used: the
    account still exists as the same account, and an admin-class one still belongs to an admin."""
    if user_id is None:
        return auth_class in (None, ADMIN)
    row = conn.execute("SELECT is_admin, account_uid FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not account_uid or row["account_uid"] != account_uid:
        return False
    return auth_class != ADMIN or bool(row["is_admin"])


def for_caller(db: Database, agent: Agent, bearer: Bearer | None) -> tuple[Agent, User | None] | None:
    """The agent a request acts as, and the non-admin account it is limited to (else None).

    AGENT is the profile the caller authenticated as (its binding is already checked). Returns None
    to refuse: the account the token was issued to is gone, or is no longer the same account, or an
    admin-class token's account is no longer an admin."""
    oauth = bearer is not None and bearer.who.startswith("oauth:")
    src = bearer if oauth else agent
    user_id, uid, cls = src.user_id, src.account_uid, src.auth_class
    with db.connect() as conn:
        if not owner_ok(conn, user_id, uid, cls):
            return None
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone() if user_id is not None else None
        if user_id is None or cls == ADMIN:
            return agent, None
        user = replace(_row_user(row), is_admin=False)
        scopes = _scopes(conn, user)
        name = _app_name(conn, user_id, bearer.who.removeprefix("oauth:")) if oauth else agent.name
    # Account class (a token from before classes were recorded counts as one): never upgraded, and
    # exactly what the account's switches give. The token's class decides, not the account's role now:
    # even if the account became an admin (set_admin revokes its tokens, but whatever got past
    # that), the caller is that account as a non-admin, so it never gets an admin agent's scopes.
    return replace(agent, name=f"user:{user.username}", scopes=scopes, account=user.username,
                   profile=name), user


def reader(db: Database, agent: Agent, bearer: Bearer | None, user: User | None) -> User | None:
    """The account whose Materials a request reads, or None for nobody's. AGENT and USER are for_caller's
    answer, so an account the token names is known to be still the same one."""
    if user is not None:
        return user
    src = bearer if bearer is not None and bearer.who.startswith("oauth:") else agent
    with db.connect() as conn:
        if src.user_id is not None:
            row = conn.execute("SELECT * FROM users WHERE id = ? AND account_uid = ?",
                               (src.user_id, src.account_uid)).fetchone()
        else:
            row = conn.execute("SELECT * FROM users WHERE account_uid = ?", (agent.data_uid,)).fetchone()
    return _row_user(row) if row is not None else None


def caller_name(who: str, user: User | None) -> str:
    """An account's caller is named for the account (user:<name>), whatever token it used."""
    return f"user:{user.username}" if user is not None else who


# ----------------------------------------------------------------- what an account's callers may use


def _scopes(conn, user: User) -> frozenset[str]:
    """The scopes of every tool USER's own AI apps may have (tools check the rest: McpTool.open_to)."""
    from homebase.mcp_tools import CONNECTED, GENERAL, MODEL, load_tools

    if not user.can("ai_apps"):
        return frozenset()
    kinds = {GENERAL, CONNECTED} | ({MODEL} if user.can("local_model") else set())
    withheld = {r["scope"] for r in conn.execute("SELECT scope FROM mcp_withheld WHERE user_id = ?", (user.id,))}
    # effective_scopes: a scope with two names (memory, handoff) is off by either.
    return frozenset({tool.scope for tool in load_tools().values() if tool.kind in kinds} - effective_scopes(withheld))


def _account_scopes(conn, user_id: int) -> frozenset[str]:
    row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _scopes(conn, replace(_row_user(row), is_admin=False)) if row is not None else frozenset()


def granted_text(conn, user_id: int) -> str:
    """What the account's connections may use now, as an OAuth scope string in the usual scope order."""
    have = _account_scopes(conn, user_id)
    return " ".join(s for s in active_scopes() if s in have)


def scopes(db: Database, user_id: int) -> frozenset[str]:
    with db.connect() as conn:
        return _account_scopes(conn, user_id)


def withheld(db: Database) -> dict[int, list[str]]:
    """The scopes still off for an account from before "Connect AI apps" was one switch."""
    out: dict[int, list[str]] = {}
    with db.connect() as conn:
        for row in conn.execute("SELECT user_id, scope FROM mcp_withheld ORDER BY scope"):
            out.setdefault(row["user_id"], []).append(row["scope"])
    return out


def is_sensitive(scope: str) -> bool:
    return scope not in SAFE_SCOPES


def describe_grants(db: Database, user_id: int) -> list[dict]:
    """What the account's connections may use now, as the consent page states it: each scope's description,
    whether it is sensitive, and why (in the usual scope order). Memory is stated once, not under its old name too."""
    have = scopes(db, user_id) - {HANDOFF_READ, HANDOFF_WRITE}
    return [
        {"id": scope, "description": description, "sensitive": is_sensitive(scope),
         "why": SENSITIVE_WHY.get(scope, SENSITIVE_DEFAULT) if is_sensitive(scope) else ""}
        for scope, description in active_scopes().items() if scope in have
    ]


# ----------------------------------------------------------------- the names of an account's own apps


def _app_name(conn, user_id: int, client_id: str) -> str:
    row = conn.execute("SELECT name FROM account_apps WHERE user_id = ? AND client_id = ?", (user_id, client_id)).fetchone()
    return row["name"] if row else OAUTH_PROFILE


def check_app_name(conn, user: User, name: str) -> str:
    """NAME for a bot of USER's, or AccessError. It is a name on that account's own Board only, so other accounts,
    and whether they use it too, don't matter."""
    from homebase.board import REPLY_GROUPS

    try:
        name = check_name(name)
    except TokenError:
        raise AccessError("Use a-z, 0-9, - and _, up to 32 characters, for example my-claude.") from None
    key = name_key(name)
    if key in {name_key(n) for n in (user.username, "all", *REPLY_GROUPS)}:
        raise AccessError(f'"{name}" already means someone else on your Board. Pick another name.')
    for row in conn.execute("SELECT name FROM mcp_agents WHERE user_id = ?", (user.id,)):
        if name_key(row["name"]) == key:
            raise AccessError(f'You already have an app called "{row["name"]}". Pick another name.')
    return name


def apply_code_name(conn, code) -> None:
    """The code is being exchanged, inside that transaction: give its connector the name approved with it.
    A code from before names were kept with codes has none and changes nothing."""
    if "app_name" not in code.keys() or code["app_name"] is None:
        return
    user = _row_user(conn.execute("SELECT * FROM users WHERE id = ?", (code["user_id"],)).fetchone())
    name_app(conn, user, code["client_id"], code["app_name"])


def name_app(conn, user: User, client_id: str, name: str) -> None:
    """Inside the transaction that lets USER's connector CLIENT_ID in: call it NAME."""
    conn.execute("INSERT INTO account_apps (user_id, client_id, name, created_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT (user_id, client_id) DO UPDATE SET name = excluded.name, created_at = excluded.created_at",
                 (user.id, client_id, check_app_name(conn, user, name), iso(now())))


def replace_namesakes(conn, user_id: int, client_id: str) -> None:
    """Once CLIENT_ID is connected: it takes the place of the account's older connector with the same name."""
    key = name_key(_app_name(conn, user_id, client_id))
    for row in conn.execute("SELECT DISTINCT client_id FROM oauth_tokens WHERE user_id = ? AND client_id != ?",
                            (user_id, client_id)).fetchall():
        if name_key(_app_name(conn, user_id, row["client_id"])) == key:
            conn.execute("DELETE FROM oauth_tokens WHERE user_id = ? AND client_id = ?", (user_id, row["client_id"]))


# ----------------------------------------------------------------- an account's tokens


def tokens(db: Database, user_id: int) -> dict[str, list[dict]]:
    """The account's agent tokens and OAuth connections (one entry per connected client)."""
    with db.connect() as conn:
        api = [
            {"name": r["name"], "scopes": r["scope"].split(), "created_at": r["created_at"],
             "last_used_at": r["last_used_at"]}
            for r in conn.execute(
                "SELECT name, scope, created_at, last_used_at FROM mcp_agents WHERE user_id = ? ORDER BY name",
                (user_id,),
            )
        ]
        oauth = [
            {"client_id": r["client_id"], "name": r["name"] or OAUTH_PROFILE,
             "client_name": r["client_name"] or "MCP client", "scopes": r["scope"].split(),
             "created_at": r["created_at"], "expires_at": r["expires_at"]}
            for r in conn.execute(
                "SELECT t.client_id, c.client_name, a.name, MAX(t.scope) AS scope, "
                "COALESCE(a.created_at, MIN(t.created_at)) AS created_at, "
                "MAX(t.expires_at) AS expires_at FROM oauth_tokens t "
                "LEFT JOIN oauth_clients c ON c.client_id = t.client_id "
                "LEFT JOIN account_apps a ON a.client_id = t.client_id AND a.user_id = t.user_id "
                "WHERE t.user_id = ? GROUP BY t.client_id ORDER BY created_at",
                (user_id,),
            )
        ]
    return {"api": api, "oauth": oauth}


def connected_apps(db: Database, account_uid: str, *, hub_owner: bool) -> set[str]:
    """The names of the account's apps that can sign in now: they hold an agent token or an unexpired connection.
    HUB_OWNER also has the agents bound to no account and the ones that are a Unix user on this machine."""
    mine = "(a.account_uid = ? OR (? AND a.user_id IS NULL))"
    with db.connect() as conn:
        names = {r[0] for r in conn.execute(
            f"SELECT a.name FROM mcp_agents a WHERE {mine} AND (a.name IN (SELECT name FROM mcp_api_tokens) "
            "OR a.name IN (SELECT name FROM mcp_uids))", (account_uid, hub_owner))}
        for row in conn.execute(
                "SELECT DISTINCT a.name FROM oauth_tokens t "
                "LEFT JOIN account_apps a ON a.client_id = t.client_id AND a.user_id = t.user_id "
                "WHERE (t.account_uid = ? OR (? AND t.user_id IS NULL)) AND t.expires_at > ?",
                (account_uid, hub_owner, iso(now()))):
            names.add(row[0] or OAUTH_PROFILE)
            if hub_owner:  # the hub owner's own connectors all act as claude-ai, named or not
                names.add(OAUTH_PROFILE)
    return names


def revoke_oauth(db: Database, user_id: int, client_id: str) -> int:
    """Sign one of the account's connected clients out: its tokens and any code not yet exchanged."""
    with db.transaction() as conn:
        _bump_epoch(conn, user_id)  # consent forms already open stop working too
        conn.execute("DELETE FROM oauth_codes WHERE user_id = ? AND client_id = ?", (user_id, client_id))
        return conn.execute("DELETE FROM oauth_tokens WHERE user_id = ? AND client_id = ?",
                            (user_id, client_id)).rowcount


def revoke_token(db: Database, user_id: int, name: str) -> bool:
    """Delete one of the account's agent tokens and its profile (never another account's)."""
    with db.transaction() as conn:
        if conn.execute("SELECT 1 FROM mcp_agents WHERE name = ? AND user_id = ?", (name, user_id)).fetchone() is None:
            return False
        conn.execute("DELETE FROM mcp_api_tokens WHERE name = ?", (name,))
        conn.execute("DELETE FROM mcp_agents WHERE name = ?", (name,))
    return True


def revoke_account_in(conn, user_id: int) -> tuple[int, int]:
    """Inside a transaction: every OAuth token, pending code and agent token the account has, and
    any consent form already open."""
    _bump_epoch(conn, user_id)
    names = [r["name"] for r in conn.execute("SELECT name FROM mcp_agents WHERE user_id = ?", (user_id,))]
    for name in names:
        conn.execute("DELETE FROM mcp_api_tokens WHERE name = ?", (name,))
    conn.execute("DELETE FROM mcp_agents WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM oauth_codes WHERE user_id = ?", (user_id,))
    oauth = conn.execute("DELETE FROM oauth_tokens WHERE user_id = ?", (user_id,)).rowcount
    return oauth, len(names)


def revoke_account(db: Database, user_id: int) -> tuple[int, int]:
    """Every OAuth connection, pending code and agent token the account has: (oauth tokens, agent tokens)."""
    with db.transaction() as conn:
        return revoke_account_in(conn, user_id)
