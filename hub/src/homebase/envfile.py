"""Read settings from a .env file (written by ./setup) into the environment.

The file is HOMEBASE_ENV_FILE if set, else .env in the current folder or the project folder above
hub/. Lines are KEY=VALUE (optionally quoted); blank lines and # comments are skipped. A variable
already set in the environment wins over the file.
"""

from __future__ import annotations

import os
from pathlib import Path

SANDBOX_DEFAULTS = Path("/etc/homebase-bots/hub.env")
PROJECT_ROOT = Path(__file__).resolve().parents[3]  # the clone: hub/src/homebase -> ../../..


def candidates() -> list[Path]:
    explicit = os.environ.get("HOMEBASE_ENV_FILE")
    if explicit:
        return [Path(explicit).expanduser()]
    return [Path.cwd() / ".env", PROJECT_ROOT / ".env"]


def parse(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def load() -> Path | None:
    """Apply the first .env found; returns its path (None when there is none)."""
    loaded = None
    explicit = bool(os.environ.get("HOMEBASE_ENV_FILE"))
    for path in candidates():
        if path.is_file():
            for key, value in parse(path.read_text(encoding="utf-8")).items():
                os.environ.setdefault(key, value)
            loaded = path
            break
    if not explicit and SANDBOX_DEFAULTS.is_file() and not SANDBOX_DEFAULTS.is_symlink():
        try:
            info = SANDBOX_DEFAULTS.lstat()
            if info.st_uid == os.getuid() and not (info.st_mode & 0o077):
                for key, value in parse(SANDBOX_DEFAULTS.read_text(encoding="utf-8")).items():
                    os.environ.setdefault(key, value)
        except OSError:
            pass
    return loaded
