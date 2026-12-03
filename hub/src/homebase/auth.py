"""Users, passwords (scrypt), the owner, per-user access, invite links, sessions, and lockout."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from homebase.config import (
    SALT_LEN,
    SCRYPT_DKLEN,
    SCRYPT_N,
    SCRYPT_P,
    SCRYPT_R,
    Config,
)
from homebase.db import Database

USERNAME_RE = re.compile(r"^[a-z0-9_-]{3,32}$")
MIN_PASSWORD_LEN = 10
MAX_PASSWORD_LEN = 256
# What a non-admin user may be allowed to use (the admin has everything). New users start with
# nothing; the admin turns areas on per user on the Access page.
AREAS = {
    "materials": "Materials (the shared library) and its Ask/Tutor panel",
    "tools": "study tools",
    "ask": "the Ask panel inside study tools",
    "board": "reading the agent board",
    "agents": "setting up agents (reserved)",
    "mcp": "MCP access for their own agents (reserved)",
}
INVITE_TTL = timedelta(days=7)


class AuthError(Exception):
    """User-facing auth failure."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass(frozen=True)
class User:
    id: int
    username: str
    is_admin: bool
    created_at: str
    access: frozenset[str] = frozenset()

    def can(self, area: str) -> bool:
        return self.is_admin or area in self.access

    @property
    def can_read_materials(self) -> bool:
        return self.can("materials")


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def normalize_username(raw: str) -> str:
    return raw.strip().lower()


def validate_username(username: str) -> str:
    username = normalize_username(username)
    if not USERNAME_RE.fullmatch(username):
        raise AuthError("Username must be 3–32 characters: lowercase letters, digits, _ or -.")
    return username


def validate_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LEN:
        raise AuthError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")
    if len(password) > MAX_PASSWORD_LEN:
        raise AuthError(f"Password must be at most {MAX_PASSWORD_LEN} characters.")
    return password


def _access_text(areas) -> str:
    unknown = set(areas) - set(AREAS)
    if unknown:
        raise AuthError(f"Unknown access area(s): {', '.join(sorted(unknown))}.")
    return " ".join(a for a in AREAS if a in set(areas))


def hash_pin(pin: str, salt: bytes | None = None) -> tuple[bytes, bytes]:
    if salt is None:
        salt = os.urandom(SALT_LEN)
    digest = hashlib.scrypt(
        pin.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return salt, digest


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_pin(pin: str, salt: bytes, expected: bytes) -> bool:
    _, digest = hash_pin(pin, salt)
    return hmac.compare_digest(digest, expected)


def _row_user(row) -> User:
    return User(
        id=row["id"],
        username=row["username"],
        is_admin=bool(row["is_admin"]),
        created_at=row["created_at"],
        access=frozenset((row["access"] or "").split()),
    )


class Auth:
    def __init__(self, db: Database, config: Config) -> None:
        self.db = db
        self.config = config

    def count_users(self) -> int:
        with self.db.connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])

    def get_user(self, user_id: int) -> User | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _row_user(row) if row else None

    def get_user_by_name(self, username: str) -> User | None:
        username = normalize_username(username)
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        return _row_user(row) if row else None

    def list_users(self) -> list[User]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        return [_row_user(r) for r in rows]

    def has_owner(self) -> bool:
        with self.db.connect() as conn:
            return conn.execute("SELECT 1 FROM users WHERE is_admin = 1 LIMIT 1").fetchone() is not None

    def create_user(self, username: str, password: str, *, admin: bool = False, access=(), _setup_owner=False) -> User:
        username = validate_username(username)
        password = validate_password(password)
        access_text = _access_text(access)
        salt, digest = hash_pin(password)
        created = iso(now())
        try:
            with self.db.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO users (username, pin_salt, pin_hash, is_admin, created_at, access) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (username, salt, digest, 1 if admin else 0, created, access_text),
                )
                user_id = int(cur.lastrowid)
                if _setup_owner:
                    self.db_owner(conn, user_id)
        except Exception as exc:
            # sqlite3.IntegrityError, but don't leak internals if something else raced.
            if "UNIQUE" in str(exc).upper():
                raise AuthError("That username is taken.", status=409) from exc
            raise
        return User(id=user_id, username=username, is_admin=admin, created_at=created,
                    access=frozenset(access_text.split()))

    @staticmethod
    def db_owner(conn, user_id):
        existing = conn.execute("SELECT user_id FROM setup_owner").fetchone()
        if existing and existing[0] != user_id:
            raise AuthError("A setup owner is already bound.", status=409)
        conn.execute("INSERT OR IGNORE INTO setup_owner VALUES(1,?)", (user_id,))

    def create_owner(self, username: str, password: str) -> User:
        """The admin account, made once from the terminal (homebase create-owner), never on the web."""
        if self.has_owner():
            raise AuthError("This hub already has an owner.", status=409)
        return self.create_user(username, password, admin=True, _setup_owner=True)

    # ------------------------------------------------------------- invites

    def create_invite(self, access=(), ttl: timedelta = INVITE_TTL) -> str:
        """A single-use sign-up token (shown once; only its hash is stored)."""
        access_text = _access_text(access)
        token = secrets.token_urlsafe(24)
        created = now()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO invites (token_hash, access, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (_token_hash(token), access_text, iso(created), iso(created + ttl)),
            )
        return token

    def list_invites(self) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT i.created_at, i.expires_at, i.used_at, i.access, u.username AS used_by FROM invites i "
                "LEFT JOIN users u ON u.id = i.used_by ORDER BY i.created_at DESC LIMIT 50"
            ).fetchall()
        return [dict(r) for r in rows]

    def signup_with_invite(self, token: str, username: str, password: str) -> User:
        """Redeem an invite: the new account gets the invite's access, nothing more."""
        if not self.has_owner():
            raise AuthError("This hub has no owner yet. On the server run: homebase create-owner", status=403)
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM invites WHERE token_hash = ?", (_token_hash(token or ""),)).fetchone()
        if row is None or row["used_at"] or row["expires_at"] < iso(now()):
            raise AuthError("This invite link is not valid (used, expired or mistyped). Ask for a new one.",
                            status=403)
        user = self.create_user(username, password, access=(row["access"] or "").split())
        with self.db.transaction() as conn:
            claimed = conn.execute(
                "UPDATE invites SET used_at = ?, used_by = ? WHERE token_hash = ? AND used_at IS NULL",
                (iso(now()), user.id, row["token_hash"]),
            ).rowcount
            if not claimed:  # someone redeemed it at the same moment
                conn.execute("DELETE FROM users WHERE id = ?", (user.id,))
                raise AuthError("This invite link was just used. Ask for a new one.", status=403)
        return user

    def set_access(self, username: str, area: str, allowed: bool) -> User:
        user = self.get_user_by_name(normalize_username(username))
        if user is None:
            raise AuthError("No such user.", status=404)
        areas = set(user.access) | {area} if allowed else set(user.access) - {area}
        with self.db.transaction() as conn:
            conn.execute("UPDATE users SET access = ? WHERE id = ?", (_access_text(areas), user.id))
        updated = self.get_user(user.id)
        assert updated is not None
        return updated

    def login(self, username: str, password: str, client_ip: str) -> tuple[User, str]:
        """Verify the password and return (user, session_token). Raises AuthError on failure.
        Accounts from before passwords still sign in with their old 4-digit PIN."""
        username = normalize_username(username)
        # Validate shape first so we don't count malformed input as a guess against a user.
        if not USERNAME_RE.fullmatch(username):
            raise AuthError("Invalid username or password.", status=401)
        if not password or len(password) > MAX_PASSWORD_LEN:
            self._record_failure(username, client_ip)
            raise AuthError("Invalid username or password.", status=401)
        pin = password

        self._check_lockouts(username, client_ip)

        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()

        if row is None or not verify_pin(pin, row["pin_salt"], row["pin_hash"]):
            self._record_failure(username, client_ip)
            raise AuthError("Invalid username or password.", status=401)

        self._clear_user_failures(username)
        user = _row_user(row)
        token = self.create_session(user.id)
        return user, token

    def create_session(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        ts = now()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, last_seen_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (token, user_id, iso(ts), iso(ts), iso(ts + timedelta(seconds=self.config.session_ttl_sec))),
            )
        return token

    def resolve_session(self, token: str | None) -> User | None:
        if not token:
            return None
        ts = now()
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT u.*, s.expires_at AS session_expires FROM sessions s "
                "JOIN users u ON u.id = s.user_id WHERE s.token = ?",
                (token,),
            ).fetchone()
            if row is None:
                return None
            expires = parse_iso(row["session_expires"])
            if expires is None or expires <= ts:
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                return None
            conn.execute(
                "UPDATE sessions SET last_seen_at = ?, expires_at = ? WHERE token = ?",
                (
                    iso(ts),
                    iso(ts + timedelta(seconds=self.config.session_ttl_sec)),
                    token,
                ),
            )
        return _row_user(row)

    def delete_session(self, token: str | None) -> None:
        if not token:
            return
        with self.db.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))

    def delete_user_sessions(self, user_id: int) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))

    def set_password(self, username: str, pin: str) -> None:
        username = validate_username(username)
        pin = validate_password(pin)
        user = self.get_user_by_name(username)
        if user is None:
            raise AuthError("No such user.", status=404)
        salt, digest = hash_pin(pin)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE users SET pin_salt = ?, pin_hash = ? WHERE id = ?",
                (salt, digest, user.id),
            )
        self.delete_user_sessions(user.id)
        self._clear_user_failures(username)

    def set_admin(self, username: str, is_admin: bool = True) -> User:
        username = validate_username(username)
        user = self.get_user_by_name(username)
        if user is None:
            raise AuthError("No such user.", status=404)
        with self.db.connect() as conn:
            conn.execute("UPDATE users SET is_admin = ? WHERE id = ?", (1 if is_admin else 0, user.id))
        updated = self.get_user(user.id)
        assert updated is not None
        return updated

    def set_materials(self, username: str, allowed: bool = True) -> User:
        """Grant or revoke the Materials area (kept for the admin CLI's materials command)."""
        return self.set_access(username, "materials", allowed)

    def delete_user(self, username: str) -> User:
        username = validate_username(username)
        user = self.get_user_by_name(username)
        if user is None:
            raise AuthError("No such user.", status=404)
        with self.db.transaction() as conn:
            bound = conn.execute("SELECT user_id FROM setup_owner").fetchone()
            if bound and bound["user_id"] == user.id:
                raise AuthError("The bound setup owner cannot be deleted.", status=409)
            conn.execute("DELETE FROM users WHERE id = ?", (user.id,))
        return user

    def _check_lockouts(self, username: str, client_ip: str) -> None:
        ts = now()
        with self.db.connect() as conn:
            lock = conn.execute("SELECT * FROM lockouts WHERE username = ?", (username,)).fetchone()
            if lock and lock["locked_until"]:
                until = parse_iso(lock["locked_until"])
                if until and until > ts:
                    raise AuthError("Too many attempts. Try again later.", status=429)

            cutoff = iso(ts - timedelta(seconds=self.config.ip_window_sec))
            ip_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM auth_failures WHERE client_ip = ? AND at >= ?",
                    (client_ip, cutoff),
                ).fetchone()[0]
            )
        if ip_count >= self.config.max_ip_failures:
            raise AuthError("Too many attempts from this address. Try again later.", status=429)

    def _record_failure(self, username: str, client_ip: str) -> None:
        ts = now()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO auth_failures (username, client_ip, at) VALUES (?, ?, ?)",
                (username, client_ip, iso(ts)),
            )
            row = conn.execute("SELECT * FROM lockouts WHERE username = ?", (username,)).fetchone()
            fail_count = int(row["fail_count"]) + 1 if row else 1
            locked_until = None
            extra = fail_count - self.config.max_user_failures
            if extra >= 0:
                delay = min(
                    self.config.user_backoff_base_sec * (2**extra),
                    self.config.user_backoff_cap_sec,
                )
                locked_until = iso(ts + timedelta(seconds=delay))
            conn.execute(
                "INSERT INTO lockouts (username, fail_count, locked_until, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(username) DO UPDATE SET "
                "fail_count = excluded.fail_count, "
                "locked_until = excluded.locked_until, "
                "updated_at = excluded.updated_at",
                (username, fail_count, locked_until, iso(ts)),
            )

    def _clear_user_failures(self, username: str) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM lockouts WHERE username = ?", (username,))
