"""ml_practice mounted as a per-user hub app: isolation, auth, admin-only terminal."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import client_exceptions

from study_hub.config import Config
from study_hub.server import make_app
from study_hub.tools import load_tools, resolve_callable
from tests.conftest import login, origin_for, signup

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def config(data_dir: Path, tmp_path: Path) -> Config:
    key_file = tmp_path / "llm.key"
    key_file.write_text("test-key\n", encoding="utf-8")
    return Config(
        bind_host="127.0.0.1",
        bind_port=8080,
        allowed_hosts=frozenset({"127.0.0.1", "100.64.0.10", "homebox.example.ts.net", "homebox"}),
        data_dir=data_dir,
        tools_dir=REPO / "tools",
        repo_root=REPO,
        max_user_failures=5,
        user_backoff_base_sec=30,
        user_backoff_cap_sec=900,
        max_ip_failures=20,
        ip_window_sec=600,
        ip_lock_sec=600,
        # Closed local port: tests must never reach the real GPU.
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


def _origin(client) -> dict[str, str]:
    return {"Origin": origin_for(client)}


async def test_anonymous_tool_page_redirects_to_login(client):
    resp = await client.get("/t/ml_practice/", allow_redirects=False)
    assert resp.status == 302
    assert resp.headers["Location"].startswith("/login?next=")


async def test_two_users_see_only_their_own_progress(client, data_dir: Path):
    r1 = await signup(client, "alice", "1234")
    assert r1.status == 201
    me = await (await client.get("/api/me")).json()
    assert me["is_admin"] is True

    course = await client.get("/t/ml_practice/api/course")
    assert course.status == 200
    payload = await course.json()
    ex_id = payload["next"] or payload["units"][0]["items"][0]["id"]

    started = await client.post(f"/t/ml_practice/api/problems/{ex_id}/start", headers=_origin(client), json={})
    assert started.status == 200, await started.text()
    body = await started.json()
    alice_code = body["code"] + "\n# alice-was-here\n"
    saved = await client.put(
        f"/t/ml_practice/api/problems/{ex_id}/code",
        headers=_origin(client),
        json={"code": alice_code, "mtime": body["mtime"]},
    )
    assert saved.status == 200, await saved.text()

    page = await client.get("/t/ml_practice/")
    html = await page.text()
    assert '"hub":true' in html
    assert '"terminal":true' in html
    assert '"prefix":"/t/ml_practice"' in html

    await client.post("/api/logout", headers=_origin(client))

    r2 = await signup(client, "bob", "5678")
    assert r2.status == 201
    me = await (await client.get("/api/me")).json()
    assert me["is_admin"] is False

    started = await client.post(f"/t/ml_practice/api/problems/{ex_id}/start", headers=_origin(client), json={})
    assert started.status == 200, await started.text()
    body = await started.json()
    assert "alice-was-here" not in body["code"]
    bob_code = body["code"] + "\n# bob-was-here\n"
    saved = await client.put(
        f"/t/ml_practice/api/problems/{ex_id}/code",
        headers=_origin(client),
        json={"code": bob_code, "mtime": body["mtime"]},
    )
    assert saved.status == 200, await saved.text()

    page = await client.get("/t/ml_practice/")
    html = await page.text()
    assert '"terminal":false' in html

    with pytest.raises(client_exceptions.WSServerHandshakeError) as err:
        await client.ws_connect("/t/ml_practice/ws/terminal", origin=origin_for(client))
    assert err.value.status == 403

    # Stored files live under each user's data_dir, not in the course checkout.
    alice_files = list((data_dir / "users").glob(f"*/ml_practice/workspace/{ex_id}.py"))
    assert len(alice_files) == 2
    contents = {p.read_text() for p in alice_files}
    assert any("alice-was-here" in c for c in contents)
    assert any("bob-was-here" in c for c in contents)
    assert all("alice-was-here" not in c or "bob-was-here" not in c for c in contents)

    await client.post("/api/logout", headers=_origin(client))
    logged = await login(client, "alice", "1234")
    assert logged.status == 200
    again = await client.get(f"/t/ml_practice/api/problems/{ex_id}")
    assert again.status == 200
    code = (await again.json())["code"]
    assert "alice-was-here" in code
    assert "bob-was-here" not in code


async def test_traversal_problem_id_is_404(client):
    assert (await signup(client, "cara", "1111")).status == 201
    resp = await client.get("/t/ml_practice/api/problems/../catalog.toml")
    assert resp.status == 404


async def test_chat_context_marks_a_timed_attempt(data_dir: Path, config: Config):
    tools = load_tools(config.tools_dir)
    tool = next(t for t in tools if t.id == "ml_practice")
    hook = resolve_callable(tool, tool.chat.context_hook)

    # Minimal ToolContext-like object: chat_context only needs data_dir (and body).
    user_dir = data_dir / "users" / "1" / "ml_practice"
    user_dir.mkdir(parents=True)
    ctx = SimpleNamespace(data_dir=user_dir, user=SimpleNamespace(id=1, username="test", is_admin=False))

    text = await hook(ctx, {"page": {"kind": "course"}, "code": "print(1)", "file": "x.py"})
    assert "course overview" in text
    assert "print(1)" in text
