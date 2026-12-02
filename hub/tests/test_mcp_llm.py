"""ask_local_llm: needs the llm:ask scope; limits and gateway errors. The gateway is a stub."""

from __future__ import annotations

import logging
from dataclasses import replace

import pytest
from aiohttp import web

from study_hub.api_tokens import create_token, set_binding
from study_hub.chat import GENERIC_TUTOR
from study_hub.db import Database
from study_hub.mcp_server import make_mcp_app
from study_hub.mcp_tools import llm
from study_hub.notes import NotesStore
from study_hub.notes_grounding import ANSWER_RULES
from study_hub.ratelimit import SlidingWindowLimiter
from tests.test_mcp_tokens import FUNNEL, TAILNET, make_cfg, rpc

LLM = ["llm:ask"]
PROMPT = "summarize quokkafluxcapacitor in one line"
GROUNDED = ["llm:ask", "notes:read"]
# Made-up notes (never real course material).
NOTES = {
    "Bio 101/Chapter 8.md": (
        "# Chapter 8\n\n## Zorbel glands\nZorbel glands secrete frimase, which breaks down quibbles "
        "in the lower gut. Without frimase the quibbles pile up and cause blorting.\n\n"
        "## Frimase regulation\nFrimase output rises after meals and falls during sleep; the vagal "
        "zorbel reflex controls it.\n"
    ),
    "Bio 101/Chapter 1.md": "# Chapter 1\n\n## Cells\nCells are the basic unit of life; each has a membrane.\n",
    "Stats/tests.md": "# Tests\n\n## Paired tests\nA paired t-test compares two related samples by their mean difference.\n",
}


@pytest.fixture(autouse=True)
def fresh_llm_state(monkeypatch):
    monkeypatch.setattr(llm, "LIMITER", SlidingWindowLimiter(llm.RATE_PER_MIN))
    monkeypatch.setattr(llm, "_models_cache", None)


async def gateway(aiohttp_server, mode: str = "ok"):
    seen: dict = {"bodies": [], "auth": []}

    async def models(request: web.Request) -> web.Response:
        if mode == "off":
            return web.json_response({"error": {"code": "llm_disabled"}}, status=503)
        return web.json_response({"data": [{"id": "osgilai"}, {"id": "gpt-oss:20b"}]})

    async def chat(request: web.Request) -> web.Response:
        seen["bodies"].append(await request.json())
        seen["auth"].append(request.headers.get("Authorization"))
        if mode == "off":
            return web.json_response({"error": {"message": "off", "code": "llm_disabled"}}, status=503)
        if mode == "empty":
            return web.json_response({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})
        return web.json_response({"choices": [{"message": {"content": "A short answer."}, "finish_reason": "stop"}]})

    app = web.Application()
    app.router.add_get("/v1/models", models)
    app.router.add_post("/v1/chat/completions", chat)
    return await aiohttp_server(app), seen


async def setup(tmp_path, aiohttp_server, aiohttp_client, mode="ok", notes=None):
    server, seen = await gateway(aiohttp_server, mode)
    tmp_path.mkdir(parents=True, exist_ok=True)
    key = tmp_path / "llm.key"
    key.write_text("gw-secret\n")
    cfg = make_cfg(tmp_path, llm_url=str(server.make_url("/v1/chat/completions")), llm_key_file=key)
    db = Database(cfg.db_path)
    store = NotesStore(cfg.notes_root, cfg.notes_cache_dir)
    for path, text in (notes or {}).items():
        store.save_text(path, text)
    client = await aiohttp_client(make_mcp_app(cfg, db, store))
    return client, db, seen


async def call(client, token, args, host=TAILNET, extra=None):
    resp = await rpc(client, token, "tools/call", {"name": "ask_local_llm", "arguments": args}, host=host, extra=extra)
    return await resp.json()


async def test_needs_the_llm_scope_on_any_door(tmp_path, aiohttp_server, aiohttp_client):
    client, db, seen = await setup(tmp_path, aiohttp_server, aiohttp_client)
    reader = create_token(db, "claude-mac")  # notes:read only
    listed = (await (await rpc(client, reader, "tools/list")).json())["result"]["tools"]
    assert "ask_local_llm" not in [t["name"] for t in listed]
    refused = (await call(client, reader, {"prompt": PROMPT}))["result"]
    assert refused["isError"] and "llm:ask" in refused["content"][0]["text"]
    assert seen["bodies"] == []
    # With the scope it is listed and works, through Funnel too when the agent is bound there.
    asker = create_token(db, "grokbot", scopes=LLM)
    set_binding(db, "grokbot", ["funnel"])
    listed = (await (await rpc(client, asker, "tools/list", host=FUNNEL)).json())["result"]["tools"]
    assert [t["name"] for t in listed] == ["ask_local_llm"]
    answered = (await call(client, asker, {"prompt": PROMPT}, host=FUNNEL))["result"]
    assert not answered["isError"] and len(seen["bodies"]) == 1


async def test_tailnet_call_forwards_with_caps(tmp_path, aiohttp_server, aiohttp_client, caplog):
    caplog.set_level(logging.INFO)
    client, db, seen = await setup(tmp_path, aiohttp_server, aiohttp_client)
    token = create_token(db, "claude-homebox", scopes=LLM)
    out = await call(client, token, {"prompt": PROMPT, "max_tokens": 200})
    result = out["result"]
    assert not result["isError"] and result["content"][0]["text"].startswith("A short answer.")
    body = seen["bodies"][0]
    assert body["model"] == "osgilai" and body["max_tokens"] == 200 and body["stream"] is False
    assert body["docs"] is False and body["messages"] == [{"role": "user", "content": PROMPT}]
    assert seen["auth"][0] == "Bearer gw-secret"
    assert "gw-secret" not in str(out)
    assert "quokkafluxcapacitor" not in caplog.text

    other = await call(client, token, {"prompt": PROMPT, "model": "gpt-oss:20b"})
    assert not other["result"]["isError"] and seen["bodies"][-1]["model"] == "gpt-oss:20b"


@pytest.mark.parametrize(
    "args, needle",
    [
        ({"prompt": ""}, "prompt is required"),
        ({"prompt": "x", "max_tokens": 2048}, "max_tokens must be"),
        ({"prompt": "x", "max_tokens": True}, "max_tokens must be"),
        ({"prompt": "x" * 40_000}, "too long"),
        ({"prompt": "x", "model": "llama-huge"}, "Unknown model. Available: osgilai, gpt-oss:20b"),
    ],
)
async def test_bad_arguments(tmp_path, aiohttp_server, aiohttp_client, args, needle):
    client, db, seen = await setup(tmp_path, aiohttp_server, aiohttp_client)
    token = create_token(db, "claude-homebox", scopes=LLM)
    result = (await call(client, token, args))["result"]
    assert result["isError"] and needle in result["content"][0]["text"]
    assert seen["bodies"] == []


async def test_rate_limit_per_token(tmp_path, aiohttp_server, aiohttp_client, monkeypatch):
    monkeypatch.setattr(llm, "LIMITER", SlidingWindowLimiter(2))
    client, db, seen = await setup(tmp_path, aiohttp_server, aiohttp_client)
    a = create_token(db, "claude-homebox", scopes=LLM)
    b = create_token(db, "grok-homebox", scopes=LLM)
    for _ in range(2):
        assert not (await call(client, a, {"prompt": "hi"}))["result"]["isError"]
    limited = (await call(client, a, {"prompt": "hi"}))["result"]
    assert limited["isError"] and "Rate limit" in limited["content"][0]["text"]
    assert not (await call(client, b, {"prompt": "hi"}))["result"]["isError"]


async def test_gateway_off_and_empty_answers_are_explained(tmp_path, aiohttp_server, aiohttp_client):
    client, db, _ = await setup(tmp_path, aiohttp_server, aiohttp_client, mode="off")
    token = create_token(db, "claude-homebox", scopes=LLM)
    off = (await call(client, token, {"prompt": "hi"}))["result"]
    assert off["isError"] and off["content"][0]["text"] == llm.OFF_MESSAGE

    client2, db2, _ = await setup(tmp_path / "b", aiohttp_server, aiohttp_client, mode="empty")
    token2 = create_token(db2, "claude-homebox", scopes=LLM)
    empty = (await call(client2, token2, {"prompt": "hi"}))["result"]
    assert empty["isError"] and "raise max_tokens" in empty["content"][0]["text"]


async def test_unreachable_gateway(tmp_path, aiohttp_client, monkeypatch):
    monkeypatch.setattr(llm, "TIMEOUT_SEC", 1.0)
    monkeypatch.setattr(llm, "MODELS_TIMEOUT_SEC", 1.0)
    key = tmp_path / "llm.key"
    key.write_text("k\n")
    cfg = make_cfg(tmp_path, llm_url="http://127.0.0.1:9/v1/chat/completions", llm_key_file=key)
    db = Database(cfg.db_path)
    client = await aiohttp_client(make_mcp_app(cfg, db, NotesStore(cfg.notes_root, cfg.notes_cache_dir)))
    token = create_token(db, "claude-homebox", scopes=LLM)
    result = (await call(client, token, {"prompt": "hi"}))["result"]
    assert result["isError"] and "Couldn't reach" in result["content"][0]["text"]


def text_of(out) -> str:
    return out["result"]["content"][0]["text"]


async def test_grounded_like_the_ask_tab(tmp_path, aiohttp_server, aiohttp_client):
    client, db, seen = await setup(tmp_path, aiohttp_server, aiohttp_client, notes=NOTES)
    token = create_token(db, "claude-homebox", scopes=GROUNDED)
    out = await call(client, token, {"prompt": "Write 3 MCQs on chapter 8 of Bio 101"})
    assert not out["result"]["isError"]
    system, user = seen["bodies"][0]["messages"]
    assert system["role"] == "system" and system["content"].startswith(GENERIC_TUTOR)
    assert ANSWER_RULES in system["content"] and "frimase" in system["content"]
    assert "Cells are the basic unit" not in system["content"]  # only the material the prompt names
    assert user == {"role": "user", "content": "Write 3 MCQs on chapter 8 of Bio 101"}
    text = text_of(out)
    assert text.startswith("A short answer.") and "Notes passages used:\n[1] Bio 101/Chapter 8.md > " in text
    assert "Bio 101/Chapter 1.md" not in text and text.endswith("(model: osgilai)")

    # No material named: the best BM25 passages across subjects, as in the Ask tab.
    out = await call(client, token, {"prompt": "how does a paired t-test work?"})
    assert "mean difference" in seen["bodies"][-1]["messages"][0]["content"]
    assert "[1] Stats/tests.md > " in text_of(out)


async def test_subject_narrows_and_misses_are_said(tmp_path, aiohttp_server, aiohttp_client):
    client, db, seen = await setup(tmp_path, aiohttp_server, aiohttp_client, notes=NOTES)
    token = create_token(db, "claude-homebox", scopes=GROUNDED)
    out = await call(client, token, {"prompt": "how does a paired t-test work?", "subject": "bio 101"})
    assert "matched this prompt" in text_of(out) and "No notes in Bio 101" in text_of(out)
    system = seen["bodies"][0]["messages"][0]["content"]
    assert "none of them match this question in Bio 101" in system and "mean difference" not in system
    bad = (await call(client, token, {"prompt": "x", "subject": "Chemistry"}))["result"]
    assert bad["isError"] and "Unknown subject. Subjects: Bio 101, Stats" in bad["content"][0]["text"]
    assert len(seen["bodies"]) == 1


async def test_plain_prompt_without_notes_scope_or_with_notes_false(tmp_path, aiohttp_server, aiohttp_client):
    client, db, seen = await setup(tmp_path, aiohttp_server, aiohttp_client, notes=NOTES)
    asker = create_token(db, "grokbot", scopes=LLM)  # no notes:read: never sees notes text
    reader = create_token(db, "claude-homebox", scopes=GROUNDED)
    prompt = "Write 3 MCQs on chapter 8 of Bio 101"
    for token, args in ((asker, {"prompt": prompt}), (reader, {"prompt": prompt, "notes": False})):
        out = await call(client, token, args)
        assert seen["bodies"][-1]["messages"] == [{"role": "user", "content": prompt}]
        assert "Notes passages" not in text_of(out) and "Bio 101/" not in text_of(out)
    bad = (await call(client, reader, {"prompt": "x", "notes": "yes"}))["result"]
    assert bad["isError"] and "notes must be true or false" in bad["content"][0]["text"]
    assert len(seen["bodies"]) == 2
