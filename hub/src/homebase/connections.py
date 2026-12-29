"""An account's own logins at outside services (SERVICES), for tools that need one (mcp_tools.CONNECTED).

One file per account and service, <data>/connections/<account uid>/<service>.json, mode 0600 in 0700 folders. It is
read only to use it for that account's own calls. A token is never in the database (so in no backup of it), a log, an
error, a page or a tool's answer. The hub owner's callers don't use these: their GitHub token is the hub's own setting
(mcp_tools/github.py), and no other account's call ever gets that one.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path

from homebase.auth import User, iso, now
from homebase.config import Config

SERVICES = {"github": "GitHub"}
TOKENS = {"github": re.compile(r"(gh[a-z]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255})")}
UID_RE = re.compile(r"[0-9a-f]{32}")


class ConnectionProblem(ValueError):
    """Safe to show: it never repeats the token."""


@dataclass(frozen=True)
class Connection:
    login: str  # whose account it is there, to show
    since: str
    token: str = field(repr=False)


def _folder(cfg: Config, account_uid: str) -> Path:
    if not UID_RE.fullmatch(account_uid or ""):
        raise ConnectionProblem("That account can't have connections.")
    return cfg.data_dir / "connections" / account_uid


def _file(cfg: Config, user: User, service: str) -> Path:
    if service not in SERVICES:
        raise ConnectionProblem("Unknown service.")
    return _folder(cfg, user.account_uid) / f"{service}.json"


def check_token(service: str, token: str) -> str:
    token = token.strip() if isinstance(token, str) else ""
    if service not in SERVICES or not TOKENS[service].fullmatch(token):
        raise ConnectionProblem(f"That isn't a {SERVICES.get(service, 'known')} token.")
    return token


def save(cfg: Config, user: User, service: str, token: str, login: str) -> None:
    token, file = check_token(service, token), _file(cfg, user, service)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    for folder in (file.parent.parent, file.parent):
        folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ConnectionProblem("The hub's connections folder isn't its own. Tell the owner of this hub.")
        folder.chmod(0o700)
    part = file.with_name(f".{file.name}.{os.getpid()}.{os.urandom(4).hex()}")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump({"login": login, "since": iso(now()), "token": token}, out)
        os.replace(part, file)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def load(cfg: Config, user: User | None, service: str) -> Connection | None:
    """USER's own connection, or None: not connected, or the file isn't one only the hub can read."""
    if user is None:
        return None
    try:
        fd = os.open(_file(cfg, user, service), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ConnectionProblem):
        return None
    with os.fdopen(fd, encoding="utf-8") as saved:
        info = os.fstat(saved.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return None
        try:
            data = json.load(saved)
            return Connection(str(data["login"]), str(data["since"]), check_token(service, data["token"]))
        except (ValueError, KeyError, TypeError):
            return None


def services(cfg: Config, user: User | None) -> frozenset[str]:
    return frozenset(name for name in SERVICES if load(cfg, user, name) is not None)


def remove(cfg: Config, user: User, service: str) -> bool:
    try:
        _file(cfg, user, service).unlink()
    except FileNotFoundError:
        return False
    return True


def forget(cfg: Config, account_uid: str) -> bool:
    """A deleted account's logins go with it."""
    folder = _folder(cfg, account_uid)
    if not folder.is_dir() or folder.is_symlink():
        return False
    shutil.rmtree(folder)
    return True
