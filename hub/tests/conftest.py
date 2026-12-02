from __future__ import annotations

import os
from pathlib import Path

# The core is tested without plugins (tests/test_plugins.py loads the example one).
os.environ.pop("HOMEBASE_PLUGINS", None)
# The tests use "jak" as the owner's board handle (HOMEBASE_OWNER_HANDLE).
os.environ["HOMEBASE_OWNER_HANDLE"] = "jak"
from homebase import board as _board  # noqa: E402

_board.set_owner("jak")

import pytest

from homebase.config import Config
from homebase.server import make_app

DEMO_HTML = """<!doctype html>
<html><head><title>Demo</title></head>
<body><h1>Demo tool</h1><script src="./app.js"></script></body></html>
"""

DEMO_JS = """
const KEY = "demo-key";
const n = Number(localStorage.getItem(KEY) || "0") + 1;
localStorage.setItem(KEY, String(n));
"""


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def tools_dir(tmp_path: Path) -> Path:
    root = tmp_path / "tools" / "demo"
    root.mkdir(parents=True)
    www = root / "www"
    www.mkdir()
    (www / "index.html").write_text(DEMO_HTML)
    (www / "app.js").write_text(DEMO_JS)
    (root / "tool.toml").write_text(
        "id = 'demo'\n"
        "name = 'Demo tool'\n"
        "description = 'A tiny static tool for tests.'\n"
        "kind = 'static'\n"
        "root = 'www'\n"
        "sort = 1\n"
    )
    # Also register an app placeholder like ml_practice.
    app_dir = tmp_path / "tools" / "future_app"
    app_dir.mkdir()
    (app_dir / "tool.toml").write_text(
        "id = 'future_app'\n"
        "name = 'Future App'\n"
        "description = 'Not mounted yet.'\n"
        "kind = 'app'\n"
        "adapter = 'adapter:mount'\n"
        "sort = 2\n"
    )
    return tmp_path / "tools"


@pytest.fixture
def config(data_dir: Path, tools_dir: Path, tmp_path: Path) -> Config:
    key_file = tmp_path / "llm.key"
    key_file.write_text("test-key\n", encoding="utf-8")
    return Config(
        bind_host="127.0.0.1",
        bind_port=8080,
        allowed_hosts=frozenset({"127.0.0.1", "100.64.0.10", "homebox.example.ts.net", "homebox"}),
        data_dir=data_dir,
        tools_dir=tools_dir,
        repo_root=Path(__file__).resolve().parents[1],
        max_user_failures=5,
        user_backoff_base_sec=30,
        user_backoff_cap_sec=900,
        max_ip_failures=20,
        ip_window_sec=600,
        ip_lock_sec=600,
        # Closed local port: accidental chat posts must never reach the real GPU.
        llm_url="http://127.0.0.1:9/v1/chat/completions",
        llm_key_file=key_file,
        llm_model="osgilai",
        llm_timeout_sec=2.0,
    )


@pytest.fixture
def app(config: Config):
    return make_app(config)


@pytest.fixture
async def client(app, aiohttp_client):
    return await aiohttp_client(app)


def password_for(pin: str) -> str:
    """Tests still say short PINs; accounts need real passwords, so each PIN maps to one."""
    return f"{pin}-test-password"


class _Created:
    """The answer for the first account, which tests make the owner (as homebase create-owner does)."""

    def __init__(self, status: int, data: dict | None = None, cookies=None) -> None:
        self.status = status
        self._data = data or {}
        self.cookies = cookies or {}

    async def json(self) -> dict:
        return self._data


def _headers(client, origin) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if origin is True:
        headers["Origin"] = str(client.make_url("/")).rstrip("/")
    elif origin:
        headers["Origin"] = origin
    return headers


async def signup(client, username: str, pin: str, origin: str | None = True, access=("tools", "ask")):
    """Make an account the way the hub does: the first one is the owner, later ones redeem an invite
    (with the given access) through POST /api/signup."""
    from homebase.auth import AuthError
    from homebase.server import AUTH

    auth = client.server.app[AUTH]
    if not auth.has_owner():
        try:
            auth.create_owner(username, password_for(pin))
        except AuthError as exc:
            return _Created(exc.status, {"error": exc.message})
        resp = await login(client, username, pin, origin)
        if resp.status != 200:
            return _Created(resp.status)
        return _Created(201, await resp.json(), resp.cookies)
    invite = auth.create_invite(access)
    body = {"username": username, "password": password_for(pin), "invite": invite}
    return await client.post("/api/signup", json=body, headers=_headers(client, origin))


async def login(client, username: str, pin: str, origin: str | None = True):
    body = {"username": username, "password": password_for(pin)}
    return await client.post("/api/login", json=body, headers=_headers(client, origin))


def origin_for(client) -> str:
    return str(client.make_url("/")).rstrip("/")


@pytest.fixture(autouse=True)
def _site_mentions(monkeypatch):
    """Core ships no agent handles or groups; the tests use a site's typical mentions.toml values."""
    from homebase import mentions

    monkeypatch.setattr(mentions, "DEFAULT_ALLOW", ("jak", "grokbot", "dev-setup-coach", "hobby-dev",
                                                    "investment-simulator-lead", "research-verifier"))
    monkeypatch.setattr(mentions, "DEFAULT_GROUPS", {
        "claude": ("claude-ai", "claude-homebox", "claude-mac"),
        "grok": ("grok-mac", "grok-homebox", "grokbot", "dev-setup-coach", "hobby-dev",
                 "investment-simulator-lead", "research-verifier"),
    })
    monkeypatch.setattr(mentions, "GROUP_LABELS", {mentions.EVERYONE: "Everyone (all agents and the owner)",
                                                   "claude": "All Claude agents", "grok": "All Grok agents + Grok Bots"})
    monkeypatch.setattr(mentions, "LABELS", {"grokbot": "Grok Bot", "claude-ai": "Claude (claude.ai / Duet)"})
    monkeypatch.setattr(mentions, "FIRST", ("grokbot",))
    monkeypatch.setattr(mentions, "WORDS", {**mentions.WORDS, "b2t": "B2T"})
