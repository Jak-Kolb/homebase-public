"""Notes-grounded chat: retrieval, citations, tutor mode, and who gets it. The LLM is a stub."""

from __future__ import annotations

import json
import random
from dataclasses import replace
from pathlib import Path

from study_hub.db import Database
from study_hub.notes import NotesStore
from study_hub.notes_grounding import (
    ANSWER_RULES,
    TUTOR_RULES,
    build_grounding,
    note_url,
    resolve_subject,
)
from study_hub.server import make_app
from tests.test_chat import _as, _origin, _sse, _stub_server

NEURO = (
    "# Motor cortex\n\n"
    "## Population coding\n"
    "Neurons in motor cortex encode reach velocity as a population vector. "
    "Georgopoulos showed cosine tuning to preferred direction.\n\n"
    "## Decoders\n"
    "A Kalman filter decoder predicts cursor velocity from binned spike counts.\n"
)
STATS = "# Statistics\n\n## Tests\nA paired t-test compares two related samples by their mean difference.\n"


def _store(cfg) -> NotesStore:
    return NotesStore(cfg.notes_root, cfg.notes_cache_dir)


def _fixture_notes(cfg) -> NotesStore:
    store = _store(cfg)
    store.save_text("Neuro 101/motor.md", NEURO)
    store.save_text("Stats/tests.md", STATS)
    return store


def _events(body: str) -> list[dict]:
    return [json.loads(line) for line in body.splitlines() if line.strip()]


def _system(captured, i: int = -1) -> str:
    return captured["requests"][i]["messages"][0]["content"]


# ------------------------------------------------------------------ unit


def test_grounding_cites_matching_passages(tmp_path: Path):
    store = NotesStore(tmp_path / "notes", tmp_path / "cache")
    store.save_text("Neuro 101/motor.md", NEURO)
    store.save_text("Stats/tests.md", STATS)
    g = build_grounding(store, "how do neurons encode velocity?")
    assert g.active and g.covered
    assert g.sources[0].path == "Neuro 101/motor.md"
    assert g.sources[0].public()["url"] == "/notes#view=Neuro%20101%2Fmotor.md"
    assert ANSWER_RULES in g.prompt and "[1] Motor cortex > Population coding" in g.prompt
    assert "paired t-test" not in g.prompt
    ev = g.event()
    assert ev["covered"] is True and ev["sources"][0]["n"] == 1


def test_grounding_scopes_to_subject_and_reports_misses(tmp_path: Path):
    store = NotesStore(tmp_path / "notes", tmp_path / "cache")
    store.save_text("Neuro 101/motor.md", NEURO)
    store.save_text("Stats/tests.md", STATS)
    assert resolve_subject(store, "stats") == "Stats"
    assert resolve_subject(store, "nope", "") is None
    scoped = build_grounding(store, "neurons velocity", subject="Stats")
    assert scoped.active and not scoped.covered
    assert "don't cover this" in scoped.prompt and "in Stats" in scoped.prompt
    miss = build_grounding(store, "volcano eruption lava")
    assert miss.active and not miss.covered and miss.event()["sources"] == []


def test_no_notes_means_no_grounding(tmp_path: Path):
    store = NotesStore(tmp_path / "notes", tmp_path / "cache")
    g = build_grounding(store, "anything")
    assert not g.active and g.prompt == ""
    assert not build_grounding(store, "quiz me", tutor=True).active


def test_tutor_quizzes_from_random_passages_when_nothing_matches(tmp_path: Path):
    store = NotesStore(tmp_path / "notes", tmp_path / "cache")
    store.save_text("Neuro 101/motor.md", NEURO)
    g = build_grounding(store, "quiz me", subject="Neuro 101", tutor=True, rng=random.Random(1))
    assert g.covered and TUTOR_RULES in g.prompt
    assert all(s.subject == "Neuro 101" for s in g.sources)
    empty_subject = NotesStore(tmp_path / "notes", tmp_path / "cache")
    empty_subject.create_subject("Empty")
    e = build_grounding(empty_subject, "quiz me", subject="Empty", tutor=True)
    assert e.active and not e.covered and "no notes in Empty" in e.prompt


def test_note_url_escapes_paths():
    assert note_url("A & B/x y.md") == "/notes#view=A%20%26%20B%2Fx%20y.md"


# ------------------------------------------------------------------ chat


async def test_admin_chat_is_grounded_and_cited(config, aiohttp_server, aiohttp_client):
    _fixture_notes(config)
    server, captured = await _stub_server(aiohttp_server)
    client = await aiohttp_client(make_app(replace(config, llm_url=str(server.make_url("/v1/chat/completions")))))
    await _as(client, "jak", "1111")  # first account is the admin

    resp = await client.post("/api/chat/demo", json={"message": "how do neurons encode velocity"}, headers=_origin(client))
    assert resp.status == 200
    events = _events(await resp.text())
    assert events[0]["t"] == "notes"
    notes = events[0]["d"]
    assert notes["covered"] and notes["sources"][0]["url"] == "/notes#view=Neuro%20101%2Fmotor.md"
    assert events[-1] == {"t": "done"}
    system = _system(captured)
    assert "population vector" in system and ANSWER_RULES in system

    hist = await (await client.get("/api/chat/demo/history")).json()
    assert hist["notes"] == {"available": True, "subjects": ["Neuro 101", "Stats"], "default_subject": ""}
    assistant = [m for m in hist["messages"] if m["role"] == "assistant"]
    assert assistant[0]["notes"]["sources"][0]["path"] == "Neuro 101/motor.md"
    # The prompt history sent to the model stays plain text.
    await client.post("/api/chat/demo", json={"message": "and decoders?"}, headers=_origin(client))
    assert all(set(m) == {"role", "content"} for m in captured["requests"][-1]["messages"])


async def test_subject_picker_scopes_and_misses_are_labelled(config, aiohttp_server, aiohttp_client):
    _fixture_notes(config)
    server, captured = await _stub_server(aiohttp_server)
    client = await aiohttp_client(make_app(replace(config, llm_url=str(server.make_url("/v1/chat/completions")))))
    await _as(client, "jak", "1111")
    body = {"message": "neurons velocity", "notes_subject": "stats"}
    events = _events(await (await client.post("/api/chat/demo", json=body, headers=_origin(client))).text())
    assert events[0]["d"]["subject"] == "Stats" and events[0]["d"]["covered"] is False
    assert "don't cover this" in _system(captured)


async def test_tutor_mode_uses_last_question_for_grading(config, aiohttp_server, aiohttp_client):
    _fixture_notes(config)

    async def tutor_reply(request, body):
        return await _sse(request, ["What does a Kalman filter decoder predict? (from [1])"])

    server, captured = await _stub_server(aiohttp_server, tutor_reply)
    client = await aiohttp_client(make_app(replace(config, llm_url=str(server.make_url("/v1/chat/completions")))))
    await _as(client, "jak", "1111")
    body = {"message": "quiz me", "mode": "tutor", "notes_subject": "Neuro 101"}
    first = _events(await (await client.post("/api/chat/demo", json=body, headers=_origin(client))).text())
    assert first[0]["d"]["tutor"] is True and first[0]["d"]["covered"] is True
    assert TUTOR_RULES in _system(captured)
    # "it predicts it from spikes" alone is weak; the last question pulls in the Kalman passage.
    body["message"] = "it predicts it from spikes"
    await client.post("/api/chat/demo", json=body, headers=_origin(client))
    assert "Kalman filter decoder predicts cursor velocity" in _system(captured)


async def test_non_admin_and_opted_out_tools_get_no_notes(config, tools_dir: Path, aiohttp_server, aiohttp_client):
    _fixture_notes(config)
    toml = tools_dir / "demo" / "tool.toml"
    server, captured = await _stub_server(aiohttp_server)
    client = await aiohttp_client(make_app(replace(config, llm_url=str(server.make_url("/v1/chat/completions")))))
    await _as(client, "jak", "1111")
    await _as(client, "guest", "2222")
    events = _events(await (await client.post("/api/chat/demo", json={"message": "neurons velocity", "mode": "tutor"}, headers=_origin(client))).text())
    assert all(ev["t"] != "notes" for ev in events)
    assert "population vector" not in _system(captured)
    hist = await (await client.get("/api/chat/demo/history")).json()
    assert "notes" not in hist
    assert (await client.get("/api/chat/notes/history")).status == 404

    toml.write_text(toml.read_text() + "\n[chat]\nnotes = false\n")
    client2 = await aiohttp_client(make_app(replace(config, llm_url=str(server.make_url("/v1/chat/completions")))))
    await _as(client2, "jak", "1111")
    events = _events(await (await client2.post("/api/chat/demo", json={"message": "neurons velocity"}, headers=_origin(client2))).text())
    assert all(ev["t"] != "notes" for ev in events)


async def test_materials_page_has_its_own_tutor_chat(config, aiohttp_server, aiohttp_client):
    _fixture_notes(config)
    server, captured = await _stub_server(aiohttp_server)
    client = await aiohttp_client(make_app(replace(config, llm_url=str(server.make_url("/v1/chat/completions")))))
    await _as(client, "jak", "1111")
    page = await (await client.get("/notes")).text()
    assert 'src="/static/chat_widget.js" data-tool-id="notes"' in page
    events = _events(await (await client.post("/api/chat/notes", json={"message": "paired t-test"}, headers=_origin(client))).text())
    assert events[0]["d"]["sources"][0]["path"] == "Stats/tests.md"
    assert "Materials page" in _system(captured)


async def test_clearing_history_removes_citations(config, aiohttp_server, aiohttp_client):
    _fixture_notes(config)
    server, _ = await _stub_server(aiohttp_server)
    client = await aiohttp_client(make_app(replace(config, llm_url=str(server.make_url("/v1/chat/completions")))))
    await _as(client, "jak", "1111")
    await client.post("/api/chat/demo", json={"message": "neurons velocity"}, headers=_origin(client))
    db = Database(config.db_path)
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM chat_sources").fetchone()[0] == 1
    assert (await client.delete("/api/chat/demo/history", headers=_origin(client))).status == 200
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM chat_sources").fetchone()[0] == 0
    db.close()


def test_widget_renders_citations_as_note_links_only():
    js = (Path(__file__).resolve().parents[1] / "static" / "chat_widget.js").read_text()
    assert 'url.indexOf("/notes#view=") !== 0' in js
    assert 'payload.mode = tutorOn ? "tutor" : "ask"' in js
