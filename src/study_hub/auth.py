"""Users, 4-digit PINs (scrypt), sessions, and lockout."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from study_hub.config import (
    SALT_LEN,
    SCRYPT_DKLEN,
    SCRYPT_N,
    SCRYPT_P,
    SCRYPT_R,
    Config,
)
from study_hub.db import Database

USERNAME_RE = re.compile(r"^[a-z0-9_-]{3,32}$")
PIN_RE = re.compile(r"^\d{4}$")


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
    materials: bool = False  # granted read access to the Materials page

    @property
    def can_read_materials(self) -> bool:
        return self.is_admin or self.materials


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


def validate_pin(pin: str) -> str:
    if not PIN_RE.fullmatch(pin):
        raise AuthError("PIN must be exactly 4 digits.")
    return pin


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


def verify_pin(pin: str, salt: bytes, expected: bytes) -> bool:
    _, digest = hash_pin(pin, salt)
    return hmac.compare_digest(digest, expected)


def _row_user(row) -> User:
    return User(
        id=row["id"],
        username=row["username"],
        is_admin=bool(row["is_admin"]),
        created_at=row["created_at"],
        materials=bool(row["materials"]) if "materials" in row.keys() else False,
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

    def signup(self, username: str, pin: str) -> User:
        username = validate_username(username)
        pin = validate_pin(pin)
        salt, digest = hash_pin(pin)
        created = iso(now())
        try:
            with self.db.transaction() as conn:
                n = int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])
                is_admin = 1 if n == 0 else 0
                cur = conn.execute(
                    "INSERT INTO users (username, pin_salt, pin_hash, is_admin, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (username, salt, digest, is_admin, created),
                )
                user_id = int(cur.lastrowid)
        except Exception as exc:
            # sqlite3.IntegrityError, but don't leak internals if something else raced.
            if "UNIQUE" in str(exc).upper():
                raise AuthError("That username is taken.", status=409) from exc
            raise
        return User(id=user_id, username=username, is_admin=bool(is_admin), created_at=created)

    def login(self, username: str, pin: str, client_ip: str) -> tuple[User, str]:
        """Verify PIN and return (user, session_token). Raises AuthError on failure."""
        username = normalize_username(username)
        # Validate shape first so we don't count malformed input as a guess against a user.
        if not USERNAME_RE.fullmatch(username):
            raise AuthError("Invalid username or PIN.", status=401)
        try:
            pin = validate_pin(pin)
        except AuthError:
            self._record_failure(username, client_ip)
            raise AuthError("Invalid username or PIN.", status=401) from None

        self._check_lockouts(username, client_ip)

        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()

        if row is None or not verify_pin(pin, row["pin_salt"], row["pin_hash"]):
            self._record_failure(username, client_ip)
            raise AuthError("Invalid username or PIN.", status=401)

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

    def set_pin(self, username: str, pin: str) -> None:
        username = validate_username(username)
        pin = validate_pin(pin)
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
        """Grant or revoke reading the Materials page (her own highlights, notes and tutor chat)."""
        user = self.get_user_by_name(normalize_username(username))
        if user is None:
            raise AuthError("No such user.", status=404)
        with self.db.transaction() as conn:
            conn.execute("UPDATE users SET materials = ? WHERE id = ?", (1 if allowed else 0, user.id))
        updated = self.get_user(user.id)
        assert updated is not None
        return updated

    def delete_user(self, username: str) -> User:
        username = validate_username(username)
        user = self.get_user_by_name(username)
        if user is None:
            raise AuthError("No such user.", status=404)
        with self.db.connect() as conn:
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
