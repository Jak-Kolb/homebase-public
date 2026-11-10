from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from study_hub.retrieval import (
    build_index,
    chunks_from_data,
    load_chunks_from_file,
    retrieve,
    select_chunks,
    format_chunk,
)
from study_hub.server import make_app
from tests.conftest import signup
from tests.test_chat import _app_with_llm, _as, _origin, _stub_server

REAL_CONTENT = Path.home() / ".local/share/study_hub/tool_content/sci101-exam-3/content.js"
REAL_HTML = Path.home() / ".local/share/study_hub/tool_content/sci101-exam-3/sci101-exam-3.html"
REAL_TOOL_DIR = REAL_CONTENT.parent

FIXTURE_JS = """
const CARDS = [
  [8, "Alpha widget", "The alpha widget glows when it is primed."],
  [8, "Beta gadget", "The beta gadget only clicks, never glows."]
];
const QUIZ = [
  [8, "What does the alpha widget do?",
    ["It glows when primed", "It clicks twice"], 0,
    "Alpha widgets glow; beta gadgets click.", "summary", "8a",
    ["Correct: glowing is the alpha widget.", "That describes the beta gadget."]]
];
"""


def test_chunk_and_retrieve_from_fixture(tmp_path: Path):
    path = tmp_path / "content.js"
    path.write_text(FIXTURE_JS)
    chunks = load_chunks_from_file(path)
    kinds = {c.kind for c in chunks}
    assert "card" in kinds
    assert "quiz" in kinds
    index = build_index([path])
    picked = select_chunks(index, "what does the alpha widget do when primed?", 500)
    blob = "\n".join(format_chunk(c) for c in picked)
    assert "alpha widget" in blob.lower()
    assert "glows" in blob.lower()
    assert "beta gadget" not in blob.split("alpha widget", 1)[0].lower() or "glows" in blob.lower()
    text = retrieve("demo", tmp_path, ["content.js"], "alpha widget primed", 400)
    assert "Alpha widget" in text or "alpha widget" in text.lower()


def test_chunks_from_plain_json():
    data = {"chunks": [{"id": "c1", "title": "Hello", "text": "world of retrieval"}]}
    chunks = chunks_from_data(data, source="x")
    assert chunks
    assert any("world of retrieval" in c.text or "world of retrieval" in c.title for c in chunks)


@pytest.mark.skipif(not REAL_CONTENT.is_file(), reason="sci101 content.js is not installed on this machine")
@pytest.mark.parametrize(
    ("query", "required"),
    [
        (
            "what does PRC do for horses vs donkeys",
            ("PRC", "horses", "donkeys"),
        ),
        (
            "dual coding vs context availability",
            ("Dual Coding", "Context Availability"),
        ),
        (
            "Shtyrov 2014 timing",
            ("Shtyrov", "100"),
        ),
    ],
)
def test_real_sci_retrieval_selects_relevant_chunks(query: str, required: tuple[str, ...]):
    index = build_index([REAL_CONTENT])
    picked = select_chunks(index, query, 9000)
    assert picked, query
    blob = "\n".join(format_chunk(c) for c in picked)
    for needle in required:
        assert needle.lower() in blob.lower(), (query, needle, [c.title for c in picked[:6]])
    # Keep the prompt budget in the documented range.
    tokens = sum((len(format_chunk(c)) + 3) // 4 for c in picked)
    assert tokens <= 9500


async def test_extra_dir_registers_a_tool(config, tmp_path: Path, aiohttp_client):
    extra = tmp_path / "extra" / "bonus"
    www = extra / "www"
    www.mkdir(parents=True)
    (www / "index.html").write_text("<!doctype html><title>Bonus</title><p>hi</p>")
    (extra / "tool.toml").write_text(
        "id = 'bonus'\n"
        "name = 'Bonus tool'\n"
        "description = 'From the extra dir.'\n"
        "kind = 'static'\n"
        "root = 'www'\n"
        "sort = 50\n"
    )
    cfg = replace(config, tools_extra_dirs=(tmp_path / "extra",))
    client = await aiohttp_client(make_app(cfg))
    await _as(client, "alice", "1111")
    listed = await (await client.get("/api/tools")).json()
    ids = {t["id"] for t in listed["tools"]}
    assert "bonus" in ids
    assert "demo" in ids
    page = await client.get("/t/bonus/")
    assert page.status == 200
    html = await page.text()
    assert "chat_widget.js" in html


async def test_retrieval_is_added_to_the_system_prompt(
    config, tmp_path: Path, tools_dir: Path, aiohttp_server, aiohttp_client
):
    tool = tools_dir / "retriever"
    tool.mkdir()
    (tool / "content.js").write_text(FIXTURE_JS)
    (tool / "tool.toml").write_text(
        "id = 'retriever'\n"
        "name = 'Retriever'\n"
        "description = 'Has retrieval files.'\n"
        "kind = 'app'\n"
        "[chat]\n"
        "enabled = true\n"
        "system_prompt = 'Tutor the retriever tool.'\n"
        "retrieval_files = ['content.js']\n"
        "retrieval_budget_tokens = 800\n"
    )
    captured = {"requests": []}
    server, captured = await _stub_server(aiohttp_server)
    client = await aiohttp_client(_app_with_llm(config, server))
    await _as(client, "alice", "1111")
    posted = await client.post(
        "/api/chat/retriever",
        json={"message": "what does the alpha widget do?", "page": {"text": "alpha widget on screen"}},
        headers=_origin(client),
    )
    assert posted.status == 200, await posted.text()
    system = captured["requests"][0]["messages"][0]["content"]
    assert "Tutor the retriever tool." in system
    assert "alpha widget" in system.lower()
    assert "glows" in system.lower()
    assert "alpha widget on screen" in system


def test_widget_sends_visible_page_text():
    js = (Path(__file__).resolve().parents[1] / "static" / "chat_widget.js").read_text()
    assert "function visiblePageText" in js
    assert "text: visiblePageText()" in js


@pytest.mark.skipif(not REAL_HTML.is_file(), reason="sci101 html is not installed on this machine")
async def test_sci_localstorage_key_isolated_between_users(config, aiohttp_client):
    cfg = replace(config, tools_extra_dirs=(REAL_TOOL_DIR.parent,))
    client = await aiohttp_client(make_app(cfg))
    key = "sci101_exam_3_v1"
    alice_progress = '{"cards":{"alice-token-7f3c":true},"quiz":{},"ev":{},"claim":{}}'
    bob_progress = '{"cards":{"bob-token-9a21":true},"quiz":{},"ev":{},"claim":{}}'

    await _as(client, "alice", "1111")
    put = await client.put(
        "/api/tools/sci101-exam-3/store",
        json={"keys": {key: alice_progress}},
        headers=_origin(client),
    )
    assert put.status == 200
    page = await client.get("/t/sci101-exam-3/")
    assert page.status == 200
    html = await page.text()
    assert "chat_widget.js" in html
    assert key in html
    assert "alice-token-7f3c" in html
    assert "bob-token-9a21" not in html
    store = await (await client.get("/api/tools/sci101-exam-3/store")).json()
    assert store["keys"][key] == alice_progress

    await _as(client, "bob", "2222")
    page_b = await client.get("/t/sci101-exam-3/")
    html_b = await page_b.text()
    assert "alice-token-7f3c" not in html_b
    put_b = await client.put(
        "/api/tools/sci101-exam-3/store",
        json={"keys": {key: bob_progress}},
        headers=_origin(client),
    )
    assert put_b.status == 200
    store_b = await (await client.get("/api/tools/sci101-exam-3/store")).json()
    assert store_b["keys"][key] == bob_progress
    assert "alice-token-7f3c" not in store_b["keys"][key]

    await client.post("/api/logout", headers=_origin(client), json={})
    from tests.conftest import login

    assert (await login(client, "alice", "1111")).status == 200
    store_a = await (await client.get("/api/tools/sci101-exam-3/store")).json()
    assert store_a["keys"][key] == alice_progress
    html_a = await (await client.get("/t/sci101-exam-3/")).text()
    assert "alice-token-7f3c" in html_a
    assert "bob-token-9a21" not in html_a
