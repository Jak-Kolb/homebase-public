from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

from aiohttp import web

from homebase.chat import API_PROVIDERS, approx_tokens, build_messages, trim_history
from homebase.server import make_app
from tests.conftest import signup


def _origin(client) -> dict[str, str]:
    return {
        "Origin": str(client.make_url("/")).rstrip("/"),
        "Content-Type": "application/json",
    }


async def _as(client, username: str, pin: str):
    await client.post("/api/logout", headers=_origin(client), json={})
    resp = await signup(client, username, pin)
    if resp.status == 409:
        from tests.conftest import login

        resp = await login(client, username, pin)
    assert resp.status in {200, 201}


async def _sse(request: web.Request, pieces: list[str], reasoning: str | None = "hidden-thought"):
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await resp.prepare(request)

    async def send(obj: dict) -> None:
        await resp.write(f"data: {json.dumps(obj)}\n\n".encode())

    if reasoning:
        await send({"choices": [{"delta": {"reasoning": reasoning}}]})
    for piece in pieces:
        await send({"choices": [{"delta": {"content": piece}}]})
    await resp.write(b"data: [DONE]\n\n")
    return resp


async def _stub_server(aiohttp_server, handler=None, store=None):
    captured = store if store is not None else {"requests": []}
    stub = web.Application()

    async def wrapped(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        captured["requests"].append(body)
        captured["auth"] = request.headers.get("Authorization")
        if handler:
            return await handler(request, body)
        return await _sse(request, ["Hello ", "world"])

    stub.router.add_post("/v1/chat/completions", wrapped)
    server = await aiohttp_server(stub)
    return server, captured


def _app_with_llm(config, server):
    cfg = replace(config, llm_url=str(server.make_url("/v1/chat/completions")))
    return make_app(cfg)


async def test_chat_requires_auth(client):
    assert (await client.get("/api/chat/demo/history")).status == 401
    posted = await client.post(
        "/api/chat/demo",
        json={"message": "hello"},
        headers=_origin(client),
    )
    assert posted.status == 401
    cleared = await client.delete("/api/chat/demo/history", headers=_origin(client))
    assert cleared.status == 401


async def test_chat_requires_origin(client):
    await _as(client, "alice", "1111")
    posted = await client.post(
        "/api/chat/demo",
        json={"message": "hello"},
        headers={"Content-Type": "application/json"},
    )
    assert posted.status == 403
    cleared = await client.delete(
        "/api/chat/demo/history",
        headers={"Content-Type": "application/json"},
    )
    assert cleared.status == 403


async def test_unknown_tool_and_empty_message(client):
    await _as(client, "alice", "1111")
    missing = await client.post(
        "/api/chat/nope",
        json={"message": "hello"},
        headers=_origin(client),
    )
    assert missing.status == 404
    empty = await client.post(
        "/api/chat/demo",
        json={"message": "   "},
        headers=_origin(client),
    )
    assert empty.status == 400


async def test_streaming_persistence_and_reasoning_stripped(config, aiohttp_server, aiohttp_client):
    server, captured = await _stub_server(aiohttp_server)
    client = await aiohttp_client(_app_with_llm(config, server))
    await _as(client, "alice", "1111")

    posted = await client.post(
        "/api/chat/demo",
        json={"message": "hi there"},
        headers=_origin(client),
    )
    assert posted.status == 200
    body = await posted.text()
    lines = [json.loads(line) for line in body.splitlines() if line.strip()]
    assert lines[-1] == {"t": "done"}
    text = "".join(ev["d"] for ev in lines if ev.get("t") == "text")
    assert text == "Hello world"
    assert "hidden-thought" not in body

    hist = await (await client.get("/api/chat/demo/history")).json()
    roles = [(m["role"], m["content"]) for m in hist["messages"]]
    assert roles == [("user", "hi there"), ("assistant", "Hello world")]
    assert "hidden-thought" not in json.dumps(hist)
    assert captured["auth"] == "Bearer test-key"
    assert captured["requests"][0]["model"] == "osgilai"
    assert captured["requests"][0]["stream"] is True
    assert captured["requests"][0]["reasoning_effort"] == "low"
    assert captured["requests"][0]["docs"] is False


async def test_history_isolated_across_users_and_tools(config, aiohttp_server, aiohttp_client):
    async def handler(request, body):
        last = body["messages"][-1]["content"]
        return await _sse(request, [f"reply:{last}"], reasoning=None)

    server, _ = await _stub_server(aiohttp_server, handler)
    client = await aiohttp_client(_app_with_llm(config, server))

    await _as(client, "alice", "1111")
    assert (
        await client.post("/api/chat/demo", json={"message": "alice-demo"}, headers=_origin(client))
    ).status == 200
    assert (
        await client.post(
            "/api/chat/future_app", json={"message": "alice-app"}, headers=_origin(client)
        )
    ).status == 200

    await _as(client, "bob", "2222")
    assert (
        await client.post("/api/chat/demo", json={"message": "bob-demo"}, headers=_origin(client))
    ).status == 200

    bob_demo = await (await client.get("/api/chat/demo/history")).json()
    bob_app = await (await client.get("/api/chat/future_app/history")).json()
    bob_texts = " ".join(m["content"] for m in bob_demo["messages"])
    assert "bob-demo" in bob_texts
    assert "alice-demo" not in bob_texts
    assert "alice-app" not in bob_texts
    assert bob_app["messages"] == []

    await client.post("/api/logout", headers=_origin(client), json={})
    from tests.conftest import login

    assert (await login(client, "alice", "1111")).status == 200
    alice_demo = await (await client.get("/api/chat/demo/history")).json()
    alice_app = await (await client.get("/api/chat/future_app/history")).json()
    alice_demo_text = " ".join(m["content"] for m in alice_demo["messages"])
    alice_app_text = " ".join(m["content"] for m in alice_app["messages"])
    assert "alice-demo" in alice_demo_text
    assert "bob-demo" not in alice_demo_text
    assert "alice-app" in alice_app_text
    assert "alice-demo" not in alice_app_text


async def test_reset_and_delete_history(config, aiohttp_server, aiohttp_client):
    server, _ = await _stub_server(aiohttp_server)
    client = await aiohttp_client(_app_with_llm(config, server))
    await _as(client, "alice", "1111")
    await client.post("/api/chat/demo", json={"message": "first"}, headers=_origin(client))
    await client.post("/api/chat/demo", json={"message": "second"}, headers=_origin(client))
    hist = await (await client.get("/api/chat/demo/history")).json()
    assert len(hist["messages"]) == 4

    cleared = await client.delete("/api/chat/demo/history", headers=_origin(client))
    assert cleared.status == 200
    assert (await (await client.get("/api/chat/demo/history")).json())["messages"] == []

    await client.post(
        "/api/chat/demo",
        json={"message": "kept", "reset": False},
        headers=_origin(client),
    )
    await client.post(
        "/api/chat/demo",
        json={"message": "fresh", "reset": True},
        headers=_origin(client),
    )
    hist = await (await client.get("/api/chat/demo/history")).json()
    contents = [m["content"] for m in hist["messages"]]
    assert "kept" not in contents
    assert contents[0] == "fresh"


async def test_gateway_error_and_timeout_are_friendly(config, aiohttp_server, aiohttp_client):
    async def boom(request, body):
        return web.Response(status=500, text="nope")

    server, _ = await _stub_server(aiohttp_server, boom)
    client = await aiohttp_client(_app_with_llm(config, server))
    await _as(client, "alice", "1111")
    posted = await client.post("/api/chat/demo", json={"message": "hi"}, headers=_origin(client))
    assert posted.status == 502
    assert "try again" in (await posted.json())["error"].lower()
    assert (await (await client.get("/api/chat/demo/history")).json())["messages"] == []


async def test_concurrency_limit_returns_busy(config, aiohttp_server, aiohttp_client):
    release = asyncio.Event()
    started = asyncio.Event()
    inflight = 0

    async def blocker(request, body):
        nonlocal inflight
        inflight += 1
        if inflight >= 2:
            started.set()
        await release.wait()
        return await _sse(request, ["ok"], reasoning=None)

    server, _ = await _stub_server(aiohttp_server, blocker)
    client = await aiohttp_client(_app_with_llm(config, server))
    await _as(client, "alice", "1111")
    # Need two users: one in-flight per user, global cap of 2.
    await signup(client, "bob", "2222")  # still logged in as alice after? signup switches cookie
    # Recreate two sessions via cookies by using separate clients against the same app.
    app = client.app
    other = await aiohttp_client(app)
    await _as(client, "alice", "1111")
    await _as(other, "bob", "2222")
    third = await aiohttp_client(app)
    await _as(third, "cara", "3333")

    task_a = asyncio.create_task(
        client.post("/api/chat/demo", json={"message": "a"}, headers=_origin(client))
    )
    task_b = asyncio.create_task(
        other.post("/api/chat/demo", json={"message": "b"}, headers=_origin(other))
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    busy = await third.post("/api/chat/demo", json={"message": "c"}, headers=_origin(third))
    assert busy.status == 503
    assert "busy" in (await busy.json())["error"].lower()
    release.set()
    resp_a = await task_a
    resp_b = await task_b
    assert resp_a.status == 200
    assert resp_b.status == 200


async def test_trim_history_drops_oldest():
    system = "sys"
    history = [
        {"role": "user", "content": "old " * 40},
        {"role": "assistant", "content": "old-answer " * 40},
        {"role": "user", "content": "new"},
        {"role": "assistant", "content": "new-answer"},
    ]
    budget = approx_tokens(system) + approx_tokens("latest") + approx_tokens("new") + approx_tokens("new-answer") + 80
    trimmed = trim_history(system, history, "latest", budget=budget)
    contents = [m["content"] for m in trimmed if m["role"] != "system"]
    assert "new" in contents
    assert "new-answer" in contents
    assert all("old" not in c for c in contents)
    messages = build_messages(system, history, "latest")
    assert messages[0]["role"] == "system"
    assert messages[-1] == {"role": "user", "content": "latest"}


async def test_trimming_applied_before_gateway(config, aiohttp_server, aiohttp_client):
    server, captured = await _stub_server(aiohttp_server)
    client = await aiohttp_client(_app_with_llm(config, server))
    await _as(client, "alice", "1111")
    # Persist a long prior conversation directly so we do not generate it via the GPU stub loop.
    from homebase.chat import save_exchange

    db = client.app["db"] if False else None
    # Access the typed key via the running app's chat DB used by handlers.
    from homebase.server import DB

    db = client.app[DB]
    long_user = "x" * 2000
    long_asst = "y" * 2000
    for _ in range(30):
        save_exchange(db, 1, "demo", long_user, long_asst)
    posted = await client.post(
        "/api/chat/demo",
        json={"message": "short question"},
        headers=_origin(client),
    )
    assert posted.status == 200
    sent = captured["requests"][0]["messages"]
    # System + current user must be present; oldest bulky turns must not all fit.
    assert sent[0]["role"] == "system"
    assert sent[-1] == {"role": "user", "content": "short question"}
    user_turns = [m for m in sent if m["role"] == "user" and m["content"] == long_user]
    assert len(user_turns) < 30


async def test_context_hook_and_page_are_added(config, tools_dir: Path, aiohttp_server, aiohttp_client):
    hook_dir = tools_dir / "hooked"
    hook_dir.mkdir()
    (hook_dir / "NOTES.md").write_text("hook-file-secret-no wait, just notes about vectors.\n")
    (hook_dir / "adapter.py").write_text(
        "async def chat_context(ctx, body):\n"
        "    page = (body or {}).get('page') or {}\n"
        "    return f\"problem={page.get('id', '')}\"\n"
    )
    (hook_dir / "tool.toml").write_text(
        "id = 'hooked'\n"
        "name = 'Hooked'\n"
        "description = 'Has a context hook.'\n"
        "kind = 'app'\n"
        "adapter = 'adapter:mount'\n"
        "[chat]\n"
        "enabled = true\n"
        "system_prompt = 'You tutor hooked problems.'\n"
        "context_hook = 'adapter:chat_context'\n"
        "context_files = ['NOTES.md']\n"
        "reasoning_effort = 'medium'\n"
        "widget = false\n"
    )
    server, captured = await _stub_server(aiohttp_server)
    client = await aiohttp_client(_app_with_llm(config, server))
    await _as(client, "alice", "1111")
    posted = await client.post(
        "/api/chat/hooked",
        json={"message": "help", "page": {"id": "42", "title": "Q42", "url": "/t/hooked/"}},
        headers=_origin(client),
    )
    assert posted.status == 200, await posted.text()
    system = captured["requests"][0]["messages"][0]["content"]
    assert "You tutor hooked problems." in system
    assert "problem=42" in system
    assert "notes about vectors" in system
    assert "Q42" in system
    assert captured["requests"][0]["reasoning_effort"] == "medium"


async def test_widget_injected_into_static_not_app(client):
    await _as(client, "alice", "1111")
    page = await client.get("/t/demo/")
    html = await page.text()
    assert "chat_widget.js" in html
    assert "chat_widget.css" in html
    assert "vendor/marked.min.js" in html
    assert 'data-tool-id="demo"' in html
    app_page = await (await client.get("/t/future_app/")).text()
    assert "chat_widget.js" not in app_page


async def test_disabled_chat_is_not_found(config, tools_dir: Path, aiohttp_client):
    silent = tools_dir / "silent"
    silent.mkdir()
    www = silent / "www"
    www.mkdir()
    (www / "index.html").write_text("<!doctype html><html><head></head><body>hi</body></html>")
    (silent / "tool.toml").write_text(
        "id = 'silent'\n"
        "name = 'Silent'\n"
        "description = 'No chat.'\n"
        "kind = 'static'\n"
        "root = 'www'\n"
        "[chat]\n"
        "enabled = false\n"
        "widget = false\n"
    )
    client = await aiohttp_client(make_app(config))
    await _as(client, "alice", "1111")
    posted = await client.post(
        "/api/chat/silent",
        json={"message": "hi"},
        headers=_origin(client),
    )
    assert posted.status == 404
    html = await (await client.get("/t/silent/")).text()
    assert "chat_widget.js" not in html


def test_widget_uses_sanitized_marked():
    root = Path(__file__).resolve().parents[1]
    js = (root / "static" / "chat_widget.js").read_text()
    css = (root / "static" / "chat_widget.css").read_text()
    assert "new marked.Marked" in js
    assert "html:" in js
    assert "image:" in js
    assert "function visiblePageText" in js
    assert "text: visiblePageText()" in js
    assert "function setChatOff" in js
    assert "disabled_message" in js
    assert "100dvh" in css or "100vh" in css
    assert ".sh-chat-notice" in css
    assert "--sh-chat-width" in css
    assert "margin-right: var(--sh-chat-width)" in css
    assert ".sh-chat-resize" in css
    assert "pointerdown" in js
    assert "dblclick" in js
    assert 'localStorage.getItem(WIDTH_KEY)' in js
    assert 'WIDTH_KEY = "sh-chat-width"' in js
    marked = root / "static" / "vendor" / "marked.min.js"
    assert marked.is_file()
    assert "marked@18" in marked.read_text(encoding="utf-8", errors="ignore")


async def test_runtime_flag_turns_chat_off_without_touching_llm(
    config, aiohttp_server, aiohttp_client
):
    server, captured = await _stub_server(aiohttp_server)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    flag = config.data_dir / "chat_disabled"
    flag.write_text("disabled\n", encoding="utf-8")
    client = await aiohttp_client(_app_with_llm(config, server))
    await _as(client, "alice", "1111")

    history = await client.get("/api/chat/demo/history")
    assert history.status == 200
    data = await history.json()
    assert data["messages"] == []
    assert data["disabled"] is True
    assert "turned off" in data["disabled_message"]

    posted = await client.post(
        "/api/chat/demo",
        json={"message": "please answer this"},
        headers=_origin(client),
    )
    assert posted.status == 503
    body = await posted.json()
    assert body["disabled"] is True
    assert body["error"] == "Chat is turned off right now while the owner uses the computer."
    assert captured["requests"] == []

    # The rest of the site keeps working.
    assert (await client.get("/health")).status == 200
    assert (await client.get("/")).status == 200
    assert (await client.get("/api/tools")).status == 200
    page = await client.get("/t/demo/")
    assert page.status == 200
    html = await page.text()
    assert "Demo tool" in html
    cleared = await client.delete("/api/chat/demo/history", headers=_origin(client))
    assert cleared.status == 200

    # Removing the flag restores chat without a restart (same process).
    flag.unlink()
    posted = await client.post(
        "/api/chat/demo",
        json={"message": "please answer this"},
        headers=_origin(client),
    )
    assert posted.status == 200
    assert captured["requests"]


async def test_api_backend_keeps_page_context(
    config, tmp_path: Path, aiohttp_server, aiohttp_client, monkeypatch
):
    """backend=api uses the saved provider and the same assembled prompt as local."""
    captured: dict = {"requests": []}
    stub = web.Application()

    async def models(_request):
        return web.json_response(
            {
                "data": [
                    {"id": "models/gemini-3.8-flash"},
                    {"id": "models/gemini-3.5-flash-lite"},
                    {"id": "models/veo-4"},
                ]
            }
        )

    async def completions(request):
        captured["requests"].append(await request.json())
        captured["auth"] = request.headers.get("Authorization")
        return await _sse(request, ["From ", "Gemini"])

    stub.router.add_get("/v1/models", models)
    stub.router.add_post("/v1/chat/completions", completions)
    server = await aiohttp_server(stub)
    provider = API_PROVIDERS["gemini"]
    monkeypatch.setitem(
        API_PROVIDERS,
        "gemini",
        type(provider)(provider.label, provider.default_model, provider.cheap, str(server.make_url("/v1/"))),
    )
    cfg = replace(
        config,
        api_settings_path=tmp_path / "chat_api.json",
        llm_url="http://127.0.0.1:9/v1/chat/completions",
    )
    client = await aiohttp_client(make_app(cfg))
    await _as(client, "alice", "1111")

    missing = await client.post(
        "/api/chat/demo",
        json={"message": "hi", "backend": "api"},
        headers=_origin(client),
    )
    assert missing.status == 409

    saved = await client.put(
        "/api/chat/api-settings",
        json={"provider": "gemini", "api_key": "AIza-test-key-0001"},
        headers=_origin(client),
    )
    saved_text = await saved.text()
    assert saved.status == 200, saved_text
    saved_body = json.loads(saved_text)
    assert "api_key" not in saved_body
    assert saved_body["provider"] == "gemini"
    assert saved_body["model"] == "gemini-3.5-flash-lite"
    assert saved_body["key_hint"] == "…0001"
    assert saved_body["models"] == ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert cfg.api_settings_path.stat().st_mode & 0o077 == 0

    await _as(client, "bob", "2222")
    denied = await client.post(
        "/api/chat/demo",
        json={"message": "hi", "backend": "api"},
        headers=_origin(client),
    )
    assert denied.status == 403
    assert (await client.get("/api/chat/api-settings")).status == 403

    await _as(client, "alice", "1111")
    flag = cfg.data_dir / "chat_disabled"
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text("disabled\n", encoding="utf-8")
    local = await client.post(
        "/api/chat/demo",
        json={"message": "hi", "backend": "local"},
        headers=_origin(client),
    )
    assert local.status == 503

    posted = await client.post(
        "/api/chat/demo",
        json={
            "message": "help",
            "backend": "api",
            "page": {"title": "Pair sum", "text": "find two indices"},
        },
        headers=_origin(client),
    )
    body = await posted.text()
    assert posted.status == 200, body
    lines = [json.loads(line) for line in body.splitlines() if line.strip()]
    text = "".join(ev["d"] for ev in lines if ev.get("t") == "text")
    assert text == "From Gemini"
    assert lines[-1] == {"t": "done"}
    sent = captured["requests"][0]
    assert "docs" not in sent
    assert sent["model"] == "gemini-3.5-flash-lite"
    assert sent["reasoning_effort"] == "low"
    assert sent["messages"][-1] == {"role": "user", "content": "help"}
    system = sent["messages"][0]["content"]
    assert "Pair sum" in system
    assert "find two indices" in system
    assert captured["auth"] == "Bearer AIza-test-key-0001"


async def test_ask_without_a_model_says_how_to_set_it_up(config, aiohttp_client):
    client = await aiohttp_client(make_app(replace(config, llm_url="", llm_model="")))
    await _as(client, "alice", "1111")
    resp = await client.post("/api/chat/demo", json={"message": "hi"}, headers=_origin(client))
    assert resp.status == 503
    assert "HOMEBASE_LLM_URL" in (await resp.json())["error"]


async def test_no_api_key_sends_no_authorization(config, tmp_path, aiohttp_server, aiohttp_client):
    server, captured = await _stub_server(aiohttp_server)
    cfg = replace(config, llm_url=str(server.make_url("/v1/chat/completions")), llm_key_file=tmp_path / "none")
    client = await aiohttp_client(make_app(cfg))
    await _as(client, "alice", "1111")
    assert (await client.post("/api/chat/demo", json={"message": "hi"}, headers=_origin(client))).status == 200
    assert captured["auth"] is None


def test_chat_off_flag_can_live_elsewhere(config, tmp_path):
    from homebase.chat import is_chat_disabled

    flag = tmp_path / "elsewhere" / "chat_disabled"
    cfg = replace(config, chat_off_flag=flag)
    assert not is_chat_disabled(cfg)
    flag.parent.mkdir()
    flag.write_text("")
    assert is_chat_disabled(cfg)
