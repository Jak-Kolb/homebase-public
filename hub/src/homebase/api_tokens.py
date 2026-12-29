"""Per-agent access to the notes MCP endpoint: static API tokens and agent profiles.

OAuth (oauth.py) only serves Claude's hosted apps, whose redirect URI is fixed.
Command-line agents (Claude Code, grok) and cloud connectors that send a static
`Authorization: Bearer ...` header use API tokens instead. Each token has a name (one
per agent and machine) and is stored only as a SHA-256 hash (mcp_api_tokens); create
writes the plaintext to a 0600 file and never prints it.

Every agent has a profile (mcp_agents), and so does the claude.ai connector: every
OAuth client uses the profile named claude-ai. A profile holds:
- scopes: each MCP tool needs exactly one (SCOPES). tools/list shows only the tools
  the agent's scopes allow, and tools/call refuses the rest.
- a binding: the doors the agent may connect through (DOORS) and, optionally, the
  client IPs it may connect from. IPs apply to tailnet and funnel requests; a loopback
  or socket request is always from homebox itself.
- honor: when on, the binding is not enforced; uses outside it are allowed but logged
  (service log and audit file). When off, they are refused with a 403.
Agents that run on homebox as their own Unix users use the socket door instead of a token:
the hub asks the kernel which user is calling (SO_PEERCRED) and looks the uid up in
mcp_uids. Nothing on disk can be copied to pose as another agent there.
`homebase-admin mcp-token` manages tokens, profiles and uids.

Each profile and OAuth connection also belongs to a hub account (user_id; mcp_access.py). The
admin's own agents and connections use their profile as above. A non-admin account's token or
connection gets only the scopes the admin has given that account on the Access page.
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from homebase.auth import iso, now
from homebase.db import Database, bind_agents

TOKEN_PREFIX = "hbm_"
LEGACY_TOKEN_PREFIXES = ("shm_",)  # tokens issued before the rename still work
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
# Each scope with what it allows, in plain words (CLI help and the OAuth approval page).
CORE_SCOPES = MappingProxyType({
    "notes:read": "list, search and read the notes library",
    "board:read": "read the agent message board",
    "board:write": "post to the agent message board",
    "memory:read": "read shared agent memory (summaries and archives)",
    "memory:write": "save shared agent memory and rewrite its archives",
    "handoff:read": "read shared agent memory (legacy alias for memory:read)",
    "handoff:write": "save shared agent memory (legacy alias for memory:write)",
    "github:read": "read GitHub repositories via api.github.com (repos, trees, files, search, commits, diffs)",
})
NOTES_READ, BOARD_READ, BOARD_WRITE = "notes:read", "board:read", "board:write"
MEMORY_READ, MEMORY_WRITE = "memory:read", "memory:write"
HANDOFF_READ, HANDOFF_WRITE = "handoff:read", "handoff:write"
GITHUB_READ = "github:read"
# Core scopes that "all" leaves out: an agent gets them only when granted by name.
CORE_OPT_IN = frozenset({MEMORY_READ, MEMORY_WRITE, HANDOFF_READ, HANDOFF_WRITE, GITHUB_READ})
# Legacy/renamed scope pairs that satisfy each other for tool access and instructions.
SCOPE_ALIASES = MappingProxyType({
    HANDOFF_READ: MEMORY_READ,
    MEMORY_READ: HANDOFF_READ,
    HANDOFF_WRITE: MEMORY_WRITE,
    MEMORY_WRITE: HANDOFF_WRITE,
})


def effective_scopes(scopes) -> frozenset[str]:
    """Expand renamed scope aliases so old and new scope names stay mutually compatible."""
    out = set(scopes)
    for s in list(out):
        alias = SCOPE_ALIASES.get(s)
        if alias:
            out.add(alias)
    return frozenset(out)
# Where a request came from (mcp_server.request_door), in plain words.
CORE_DOORS = MappingProxyType({
    "loopback": "this machine (a direct local connection)",
    "socket": "this machine's local socket, as its own Unix user (no token)",
})


def active_scopes(registry=None) -> dict[str, str]:
    from homebase import plugins

    reg = registry if registry is not None else plugins.active()
    out = dict(CORE_SCOPES)
    for scope, description in reg.scopes.items():
        out.setdefault(scope, description)
    return out


def opt_in_scopes(registry=None) -> set[str]:
    """Scopes that "all" leaves out: the core ones and any a plugin added with include_in_all=False."""
    from homebase import plugins

    reg = registry if registry is not None else plugins.active()
    return CORE_OPT_IN | set(reg.opt_in_scopes)


def active_doors(registry=None) -> dict[str, str]:
    from homebase import plugins

    reg = registry if registry is not None else plugins.active()
    out = dict(CORE_DOORS)
    for door, (description, _resolver) in reg.doors.items():
        out.setdefault(door, description)
    return out


class _ActiveView(Mapping[str, str]):
    """Live read-only mapping over core + active plugin registry entries (isolated across configs)."""

    def __init__(self, loader) -> None:
        self._loader = loader

    def __getitem__(self, key: str) -> str:
        return self._loader()[key]

    def __iter__(self):
        return iter(self._loader())

    def __len__(self) -> int:
        return len(self._loader())

    def copy(self) -> dict[str, str]:
        return self._loader()


# Plugins add scopes/doors via Registry.add_scope / Registry.add_door; these views read the active registry.
SCOPES: Mapping[str, str] = _ActiveView(active_scopes)
DOORS: Mapping[str, str] = _ActiveView(active_doors)
OAUTH_PROFILE = "claude-ai"  # the claude.ai connector; it has no API token
NEW_TOKEN_SCOPES = (NOTES_READ,)
NEW_TOKEN_DOORS = ("loopback",)  # a plugin may change it (Registry.set_new_token_doors)


def new_token_doors() -> tuple[str, ...]:
    from homebase import plugins

    return plugins.active().new_token_doors or NEW_TOKEN_DOORS
def reserved_names() -> frozenset[str]:
    """Names no agent token may take: the owner's board handle (their web posts)."""
    from homebase import board

    return frozenset({board.OWNER})
LAST_USED_WRITE_SEC = 60  # write last_used_at at most once a minute per agent (sooner if its IP changes)


class TokenError(ValueError):
    """Bad token name or state. The message is safe to show."""


@dataclass(frozen=True)
class Agent:
    name: str
    scopes: frozenset[str]
    doors: frozenset[str]
    ips: tuple[str, ...]
    honor: bool
    created_at: str = ""
    last_used_at: str | None = None
    last_ip: str | None = None
    # The hub account this profile's token belongs to (None = the admin's own agent), that account's
    # permanent uid and its class ('admin' or 'account') when the token was made (mcp_access.py).
    user_id: int | None = None
    account_uid: str | None = None
    auth_class: str | None = None
    # The account whose Materials an agent without an account of its own reads (db.bind_agents).
    data_uid: str | None = None
    # Set (to the account's username) when this caller is a non-admin account's connection, whose
    # scopes are already cut down to that account's grants (mcp_access.for_caller).
    account: str = ""
    # The profile it signed in with, when that isn't NAME (an account's connection is named user:<name>).
    profile: str = ""

    def binding_problem(self, door: str, ip: str) -> str | None:
        """Why a request through DOOR from client IP is outside this agent's binding, or None if inside."""
        if door not in self.doors:
            return f"it came through the {door} door; {self.name} may use: {_text(self.doors, DOORS) or 'no door'}"
        if self.ips and door not in ("loopback", "socket") and _ip(ip) not in self.ips:
            return f"it came from {ip}; {self.name} may connect from: {' '.join(self.ips)}"
        return None


def _text(values, order) -> str:
    """Space-separated, in the canonical order of ORDER (SCOPES or DOORS)."""
    return " ".join(v for v in order if v in values)


def _ip(value: str) -> str:
    try:
        return ipaddress.ip_address(value).compressed
    except ValueError:
        return value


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
    """Refuse a new token name that imitates a reserved name or another agent (case-insensitive,
    ignoring '-', '_', '.'), so no agent can post as someone else."""
    key = name_key(name)
    if key in {name_key(r) for r in reserved_names()}:
        raise TokenError(f'"{name}" is too close to a reserved name (the owner\'s name on the message board).')
    for row in conn.execute("SELECT handle FROM bot_profiles WHERE profile != ?", (name,)):
        if name_key(row["handle"]) == key:
            raise TokenError("This name is already an enrolled bot handle.")
    for row in conn.execute("SELECT name FROM mcp_agents WHERE name != ?", (name,)):
        if name_key(row["name"]) == key:
            raise TokenError(f'"{name}" is too close to the existing agent "{row["name"]}"; pick a distinct name.')


def check_account_name(conn, name: str) -> None:
    """A non-admin account's token may not take a name any allowlist of named agents uses (tools
    pinned to agents, compatibility grants) or the claude-ai profile's, in any spelling
    (check_not_impersonating already keeps every token off the owner's, a bot's and other agents'
    names). It acts as user:<account> anyway; this keeps the names apart too."""
    from homebase import plugins
    from homebase.mcp_tools import load_tools

    taken = {OAUTH_PROFILE, *reserved_names()}
    for tool in load_tools(plugins.active()).values():
        taken |= set(tool.agents or ())
        for _scope, names in tool.alternate_grants:
            taken |= set(names)
    if name_key(name) in {name_key(t) for t in taken}:
        raise TokenError(f'"{name}" is reserved for the owner, a bot or a named agent; pick another name.')


def check_scopes(scopes, *, registry=None, include_opt_in: bool = False) -> set[str]:
    """Validate scope names; "all" means every non-opt-in scope (or every scope when include_opt_in=True)."""
    from homebase import plugins

    reg = registry if registry is not None else plugins.active()
    valid = active_scopes(reg)
    all_scopes = set(valid) if include_opt_in else set(valid) - opt_in_scopes(reg)
    out = set()
    for scope in scopes:
        if scope == "all":
            out |= all_scopes
        elif scope in valid:
            out.add(scope)
        else:
            raise TokenError(f"Unknown scope {scope!r}; scopes: {', '.join(valid)} (or all).")
    return out


def agent_name(who: str) -> str:
    """The profile a caller uses: 'api:<name>' (token) or 'unix:<name>' (socket door) -> name,
    'oauth:<client id>' -> claude-ai."""
    if who.startswith("oauth:"):
        return OAUTH_PROFILE
    return who.removeprefix("api:").removeprefix("unix:")


def _agent(row) -> Agent:
    return Agent(
        name=row["name"],
        scopes=frozenset(row["scope"].split()),
        doors=frozenset(row["doors"].split()),
        ips=tuple(row["ips"].split()),
        honor=bool(row["honor"]),
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        last_ip=row["last_ip"],
        user_id=row["user_id"] if "user_id" in row.keys() else None,
        account_uid=row["account_uid"] if "account_uid" in row.keys() else None,
        auth_class=row["auth_class"] if "auth_class" in row.keys() else None,
        data_uid=row["data_uid"] if "data_uid" in row.keys() else None,
    )


def load_agent(db: Database, name: str) -> Agent | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM mcp_agents WHERE name = ?", (name,)).fetchone()
    return _agent(row) if row else None


def list_agents(db: Database) -> list[Agent]:
    with db.connect() as conn:
        return [_agent(r) for r in conn.execute("SELECT * FROM mcp_agents ORDER BY name")]


def create_token(db: Database, name: str, *, replace: bool = False, scopes=(), user_id: int | None = None,
                 for_account: Callable[[], None] | None = None) -> str:
    """Create (or with replace=True, rotate) a named token and return its plaintext once.
    A new agent gets SCOPES (default notes:read) and the tailnet door from any address; a
    rotated token keeps its agent's profile, plus any scopes given. USER_ID is the hub account
    the token belongs to (default: the hub's setup owner, the admin); a rotated token keeps its
    account, and naming a different one is refused. FOR_ACCOUNT is called before a non-admin
    account's token is written and may refuse it (TokenError)."""
    name = check_name(name)
    if name in reserved_names():
        raise TokenError(f'"{name}" is reserved (it is the owner\'s name on the message board).')
    if name == OAUTH_PROFILE:
        raise TokenError(
            f'"{name}" is the claude.ai connector\'s profile and has no token; manage it with grant, bind and honor.'
        )
    scopes = check_scopes(scopes)
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    stamp = iso(now())
    with db.transaction() as conn:
        check_not_impersonating(conn, name)
        exists = conn.execute("SELECT 1 FROM mcp_api_tokens WHERE name = ?", (name,)).fetchone()
        if exists and not replace:
            raise TokenError(f'A token named "{name}" already exists. Revoke it first or pass --rotate.')
        row = conn.execute("SELECT user_id FROM mcp_agents WHERE name = ?", (name,)).fetchone()
        if row is not None and user_id is not None and row["user_id"] != user_id:
            raise TokenError(f'"{name}" belongs to another account; revoke it first to give the name to this one.')
        owner = user_id
        if owner is None and row is None:
            bound = conn.execute("SELECT user_id FROM setup_owner").fetchone()
            owner = bound["user_id"] if bound else None
        if owner is not None:
            found = conn.execute("SELECT is_admin, account_uid FROM users WHERE id = ?", (owner,)).fetchone()
            if found is None or not found["account_uid"]:
                raise TokenError("No such account.")
            owner_uid, owner_class = found["account_uid"], "admin" if found["is_admin"] else "account"
            if owner_class == "account":
                check_account_name(conn, name)
                for app in conn.execute("SELECT name FROM account_apps WHERE user_id = ?", (owner,)):
                    if name_key(app["name"]) == name_key(name):
                        raise TokenError(f'That account already has an app called "{app["name"]}"; pick another name.')
                if for_account is not None:
                    for_account()
        else:
            owner_uid, owner_class = None, "admin"
        conn.execute("DELETE FROM mcp_api_tokens WHERE name = ?", (name,))
        # scope and last_used_at in mcp_api_tokens are superseded by mcp_agents.
        conn.execute(
            "INSERT INTO mcp_api_tokens (name, token_hash, scope, created_at, last_used_at) VALUES (?, ?, '', ?, NULL)",
            (name, token_hash(token), stamp),
        )
        row = conn.execute("SELECT scope FROM mcp_agents WHERE name = ?", (name,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO mcp_agents (name, scope, doors, ips, honor, created_at, user_id, account_uid, auth_class) "
                "VALUES (?, ?, ?, '', 0, ?, ?, ?, ?)",
                (name, _text(scopes or NEW_TOKEN_SCOPES, SCOPES), _text(new_token_doors(), DOORS), stamp, owner,
                 owner_uid, owner_class),
            )
            bind_agents(conn)
        elif scopes:
            conn.execute(
                "UPDATE mcp_agents SET scope = ? WHERE name = ?",
                (_text(scopes | set(row["scope"].split()), SCOPES), name),
            )
    return token


def _update(db: Database, name: str, change) -> Agent:
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM mcp_agents WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise TokenError(f"No agent named {name!r} (see: homebase-admin mcp-token list).")
        sql, values = change(_agent(row))
        conn.execute(f"UPDATE mcp_agents SET {sql} WHERE name = ?", (*values, name))
        return _agent(conn.execute("SELECT * FROM mcp_agents WHERE name = ?", (name,)).fetchone())


def set_scopes(db: Database, name: str, scopes, *, granted: bool, registry=None) -> Agent:
    """Grant (or remove) scopes on an agent, including the claude-ai profile."""
    valid = active_scopes(registry)
    scopes = check_scopes(scopes, registry=registry, include_opt_in=not granted)

    def change(agent: Agent):
        new = agent.scopes | scopes if granted else agent.scopes - scopes
        return "scope = ?", (_text(new, valid),)

    return _update(db, name, change)


def set_binding(db: Database, name: str, doors, ips=()) -> Agent:
    """Replace an agent's binding: the doors it may use and, if any are given, the only client IPs."""
    doors = set(doors)
    if not doors or doors - set(DOORS):
        raise TokenError(f"Give one or more doors: {', '.join(DOORS)}.")
    clean = []
    for ip in ips:
        try:
            clean.append(ipaddress.ip_address(ip.strip()).compressed)
        except ValueError:
            raise TokenError(f"{ip!r} is not an IP address.") from None
    return _update(db, name, lambda _: ("doors = ?, ips = ?", (_text(doors, DOORS), " ".join(dict.fromkeys(clean)))))


def set_honor(db: Database, name: str, on: bool) -> Agent:
    return _update(db, name, lambda _: ("honor = ?", (int(on),)))


def set_uid(db: Database, name: str, uid: int | None) -> Agent:
    """Make Unix user UID agent NAME on the socket door (None removes NAME's uid). An agent
    without a profile gets one with notes:read and the socket door only, and needs no token."""
    name = check_name(name)
    if name in reserved_names() or name == OAUTH_PROFILE:
        raise TokenError(f'"{name}" can\'t be given a Unix user.')
    if uid is not None and (uid <= 0 or uid == os.getuid()):
        raise TokenError(f"uid {uid} is root or the hub's own user (the owner); give an agent's own user.")
    with db.transaction() as conn:
        has_enrollments = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bot_enrollments'"
        ).fetchone() is not None
        if has_enrollments:
            if conn.execute(
                "SELECT 1 FROM bot_enrollments WHERE profile = ? AND state IN ('pending', 'ready', 'removing')",
                (name,),
            ).fetchone():
                raise TokenError(f'"{name}" is a managed bot; its socket UID cannot be changed here.')
            if uid is not None and conn.execute(
                "SELECT 1 FROM bot_enrollments WHERE uid = ? AND state IN ('pending', 'ready', 'removing')",
                (uid,),
            ).fetchone():
                raise TokenError(f"uid {uid} belongs to a managed bot enrollment and cannot be rebound.")
        has_bot_profiles = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'bot_profiles'"
        ).fetchone() is not None
        if has_bot_profiles:
            if conn.execute("SELECT 1 FROM bot_profiles WHERE profile = ? AND adopted = 0", (name,)).fetchone():
                raise TokenError(f'"{name}" is a managed bot; its socket UID cannot be changed here.')
            if uid is not None and conn.execute(
                "SELECT 1 FROM bot_profiles WHERE uid = ? AND adopted = 0",
                (uid,),
            ).fetchone():
                raise TokenError(f"uid {uid} belongs to a managed bot and cannot be rebound.")
        if conn.execute("SELECT 1 FROM mcp_agents WHERE name = ?", (name,)).fetchone() is None:
            if uid is None:
                raise TokenError(f"No agent named {name!r} (see: homebase-admin mcp-token list).")
            check_not_impersonating(conn, name)
            conn.execute(
                "INSERT INTO mcp_agents (name, scope, doors, ips, honor, created_at) VALUES (?, ?, 'socket', '', 0, ?)",
                (name, _text(NEW_TOKEN_SCOPES, SCOPES), iso(now())),
            )
            bind_agents(conn)
        conn.execute("DELETE FROM mcp_uids WHERE name = ?", (name,))
        if uid is not None:
            # One agent per uid: mapping a uid again moves it to this agent.
            conn.execute("INSERT OR REPLACE INTO mcp_uids (uid, name, created_at) VALUES (?, ?, ?)", (uid, name, iso(now())))
        return _agent(conn.execute("SELECT * FROM mcp_agents WHERE name = ?", (name,)).fetchone())


def uid_agent(db: Database, uid: int) -> str | None:
    """The agent a Unix user is on the socket door, or None."""
    with db.connect() as conn:
        row = conn.execute("SELECT name FROM mcp_uids WHERE uid = ?", (uid,)).fetchone()
    return row["name"] if row else None


def agent_uids(db: Database) -> dict[str, int]:
    with db.connect() as conn:
        return {r["name"]: r["uid"] for r in conn.execute("SELECT name, uid FROM mcp_uids")}


def revoke_token(db: Database, name: str) -> bool:
    name = check_name(name)
    if name == OAUTH_PROFILE:
        raise TokenError(
            f'"{name}" is the claude.ai connector\'s profile, not a token; sign it out with homebase-admin mcp-revoke.'
        )
    with db.transaction() as conn:
        # The profile's Unix user mapping (mcp_uids) goes with it (ON DELETE CASCADE).
        profile = conn.execute("DELETE FROM mcp_agents WHERE name = ?", (name,)).rowcount
        token = conn.execute("DELETE FROM mcp_api_tokens WHERE name = ?", (name,)).rowcount
        return bool(profile or token)


def revoke_all_api(db: Database) -> int:
    """Delete every agent API token and its profile. The claude-ai profile stays."""
    with db.transaction() as conn:
        conn.execute("DELETE FROM mcp_agents WHERE name != ?", (OAUTH_PROFILE,))
        return conn.execute("DELETE FROM mcp_api_tokens").rowcount


class ApiTokenChecker:
    """Looks up bearer tokens."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def check(self, token: str) -> str | None:
        """Return the token's name if it is a valid API token, else None."""
        if not token.startswith((TOKEN_PREFIX, *LEGACY_TOKEN_PREFIXES)):
            return None
        with self.db.connect() as conn:
            row = conn.execute("SELECT name FROM mcp_api_tokens WHERE token_hash = ?", (token_hash(token),)).fetchone()
        return row["name"] if row else None


class AgentUsage:
    """Records each agent's last use and client IP; throttled so frequent pings stay cheap."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._last: dict[str, tuple[float, str]] = {}

    def record(self, name: str, ip: str) -> None:
        clock = time.monotonic()
        last = self._last.get(name)
        if last and last[1] == ip and clock - last[0] < LAST_USED_WRITE_SEC:
            return
        self._last[name] = (clock, ip)
        with self.db.transaction() as conn:
            conn.execute("UPDATE mcp_agents SET last_used_at = ?, last_ip = ? WHERE name = ?", (iso(now()), ip, name))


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


def revoke_oauth(db: Database) -> tuple[int, int]:
    """Delete every OAuth client and token (connectors must sign in again). Agent tokens stay."""
    with db.transaction() as conn:
        conn.execute("DELETE FROM oauth_codes")
        tokens = conn.execute("DELETE FROM oauth_tokens").rowcount
        clients = conn.execute("DELETE FROM oauth_clients").rowcount
    return clients, tokens
