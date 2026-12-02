from __future__ import annotations

import os
from pathlib import Path

# Until the owner plugin moves to the private repo, its tests run here with it loaded.
os.environ.setdefault("HOMEBASE_PLUGINS", "homebase.owner_plugin")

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


async def signup(client, username: str, pin: str, origin: str | None = True):
    headers = {"Content-Type": "application/json"}
    if origin is True:
        headers["Origin"] = str(client.make_url("/")).rstrip("/")
    elif origin:
        headers["Origin"] = origin
    return await client.post("/api/signup", json={"username": username, "pin": pin}, headers=headers)


async def login(client, username: str, pin: str, origin: str | None = True):
    headers = {"Content-Type": "application/json"}
    if origin is True:
        headers["Origin"] = str(client.make_url("/")).rstrip("/")
    elif origin:
        headers["Origin"] = origin
    return await client.post("/api/login", json={"username": username, "pin": pin}, headers=headers)


def origin_for(client) -> str:
    return str(client.make_url("/")).rstrip("/")
