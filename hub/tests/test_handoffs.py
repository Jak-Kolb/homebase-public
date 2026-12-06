"""Session handoffs: the store (handoffs.py), its MCP tools, the read-only page and the admin CLI."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from tests.conftest import signup
from tests.mcp_helpers import make_cfg

from homebase import api_tokens, handoffs, plugins
from homebase.db import Database
from homebase.handoffs import HandoffError, HandoffStore, StaleRevision
from homebase.mcp_server import dispatch, make_mcp_app
from homebase.notes import NotesStore
from homebase.server import DB

# Test keys are built from parts, so this file never contains anything shaped like a key.
FAKE_KEY = "sk-" + "ant-" + "fixture" + "0" * 24


@pytest.fixture
def store(tmp_path):
    db = Database(tmp_path / "hub.db")
    yield HandoffStore(db)
    db.close()


def test_create_read_and_save_with_revisions(store):
    done = store.save("b2t-decoder-study", "claude-ai", revision=0, summary="state one", title="Decoder study")
    assert done == {"name": "b2t-decoder-study", "revision": 1, "created": True, "appended_seq": None,
                    "archive_bytes": 0}
    h, _ = store.get("b2t-decoder-study")
    assert (h.title, h.summary, h.created_by, h.revision, h.state) == ("Decoder study", "state one", "claude-ai", 1, "open")
    assert h.created_at and h.updated_at and h.newest_seq is None
    with pytest.raises(HandoffError, match="already exists"):
        store.save("b2t-decoder-study", "grokbot", revision=0, summary="x")
    done = store.save("b2t-decoder-study", "grokbot", revision=1, summary="state two", append="detail one",
                      waiting_on_jak=["approve the deploy"])
    assert done["revision"] == 2 and done["appended_seq"] == 2  # #1 is the replaced summary
    with pytest.raises(StaleRevision, match="revision 2, not 1"):
        store.save("b2t-decoder-study", "claude-ai", revision=1, summary="lost update")
    h, tail = store.get("b2t-decoder-study", tail=5)
    assert h.summary == "state two" and h.updated_by == "grokbot" and h.waiting_on_jak == ["approve the deploy"]
    assert [(e.seq, e.kind, e.body) for e in tail] == [(1, "summary", "state one"), (2, "archive", "detail one")]
    assert h.newest_seq == 2 and h.archive_bytes == len("state one") + len("detail one")


def test_appends_need_no_revision_and_names_and_inputs_are_checked(store):
    store.save("homebase-handoffs", "claude-ai", revision=0, summary="s")
    assert store.save("homebase-handoffs", "grokbot", append="a")["appended_seq"] == 1
    for bad in ("Homebase", "homebase", "home base", "-x-", "a" * 70 + "-b"):
        with pytest.raises(HandoffError, match="<area>-<topic>"):
            store.save(bad, "x", revision=0, summary="s")
    with pytest.raises(HandoffError, match="no handoff named"):
        store.save("homebase-missing", "x", summary="s", revision=3)
    with pytest.raises(HandoffError, match="Nothing to save"):
        store.save("homebase-handoffs", "x", revision=2)
    with pytest.raises(HandoffError, match="summary is"):
        store.save("homebase-handoffs", "x", revision=2, summary="x" * (handoffs.MAX_SUMMARY + 1))
    with pytest.raises(HandoffError, match="append is"):
        store.save("homebase-handoffs", "x", append="x" * (handoffs.MAX_CALL + 1))
    with pytest.raises(HandoffError, match="waiting_on_jak"):
        store.save("homebase-handoffs", "x", revision=2, waiting_on_jak=["a"] * (handoffs.MAX_WAITING + 1))


def test_closed_handoffs_are_hidden_unless_asked(store):
    store.save("ops-one", "a", revision=0, summary="s")
    store.save("ops-two", "a", revision=0, summary="s", state="closed")
    assert [h.name for h in store.list()] == ["ops-one"]
    assert {h.name for h in store.list("all")} == {"ops-one", "ops-two"}
    assert [h.name for h in store.list("closed")] == ["ops-two"]
    assert [h.name for h in store.list("all", "two")] == ["ops-two"]


def test_the_archive_cap_refuses_and_says_to_shrink(store, monkeypatch):
    monkeypatch.setattr(handoffs, "ARCHIVE_CAP", 100)
    store.save("ops-cap", "a", revision=0, summary="s")
    store.save("ops-cap", "a", append="x" * 60)
    store.save("ops-cap", "a", append="y" * 40)  # exactly at the cap
    with pytest.raises(HandoffError, match="over its 100-byte cap.*rewrite_archive.*Nothing was saved"):
        store.save("ops-cap", "a", append="z")
    with pytest.raises(HandoffError, match="cap"):  # a summary change would archive the old summary
        store.save("ops-cap", "a", revision=3, summary="new")
    h, _ = store.get("ops-cap")
    assert h.archive_bytes == 100 and h.revision == 3


def test_rewrite_condenses_or_cuts_keeps_a_backup_and_never_reuses_seq(store):
    store.save("ops-shrink", "a", revision=0, summary="s")
    for i in range(1, 5):
        store.save("ops-shrink", "a", append=f"entry {i}")
    with pytest.raises(StaleRevision):
        store.rewrite("ops-shrink", "grokbot", revision=1, from_seq=1, to_seq=2, text="old")
    done = store.rewrite("ops-shrink", "grokbot", revision=1 + 4, from_seq=1, to_seq=2, text="entries 1-2, condensed")
    assert done["replaced"] == [1, 2] and done["condensed_seq"] == 5
    done = store.rewrite("ops-shrink", "grokbot", revision=done["revision"], from_seq=3, to_seq=3)
    assert done["condensed_seq"] is None
    entries, next_seq = store.archive("ops-shrink")
    assert [(e.seq, e.kind) for e in entries] == [(4, "archive"), (5, "condensed")] and next_seq is None
    backups = store.backups("ops-shrink")
    assert [b["seqs"] for b in backups] == [[3], [1, 2]] and backups[1]["author"] == "grokbot"
    with pytest.raises(HandoffError, match="no entries"):
        store.rewrite("ops-shrink", "a", revision=done["revision"], from_seq=1, to_seq=3)
    # restore puts the entries back under their own numbers
    assert store.restore(backups[1]["id"])["restored"] == [1, 2]
    entries, _ = store.archive("ops-shrink")
    assert [(e.seq, e.body) for e in entries][:2] == [(1, "entry 1"), (2, "entry 2")]
    assert len(store.backups("ops-shrink")) == 1
    store.delete_backup(backups[0]["id"])
    assert store.backups("ops-shrink") == []
    store.save("ops-shrink", "a", append="next")
    assert store.get("ops-shrink")[0].newest_seq == 6


def test_archive_pages_by_bytes_and_returns_next_seq(store):
    store.save("ops-pages", "a", revision=0, summary="s")
    for i in range(5):
        store.save("ops-pages", "a", append=str(i) * 1000)
    entries, next_seq = store.archive("ops-pages", max_bytes=2500)
    assert [e.seq for e in entries] == [1, 2] and next_seq == 3
    entries, next_seq = store.archive("ops-pages", from_seq=3, max_bytes=10)  # at least one entry
    assert [e.seq for e in entries] == [3] and next_seq == 4
    entries, next_seq = store.archive("ops-pages", from_seq=4, limit=1)
    assert [e.seq for e in entries] == [4] and next_seq == 5
    with pytest.raises(HandoffError, match="max_bytes"):
        store.archive("ops-pages", max_bytes=handoffs.READ_CAP + 1)
    _, tail = store.get("ops-pages", tail=2)
    assert [e.seq for e in tail] == [4, 5]


def test_secrets_and_plugin_checks_refuse_and_change_nothing(store, monkeypatch):
    store.save("ops-safe", "a", revision=0, summary="s")
    with pytest.raises(HandoffError, match="Anthropic API key.*Nothing was saved"):
        store.save("ops-safe", "a", append="key " + FAKE_KEY)
    assert FAKE_KEY not in str(store.get("ops-safe")[0].as_dict())
    reg = plugins.Registry()
    reg.add_text_check(lambda text: "that looks like a test sentence." if "QUOTED" in text else None)
    monkeypatch.setattr(plugins, "ACTIVE", reg)
    with pytest.raises(HandoffError, match="test sentence"):
        store.save("ops-safe", "a", revision=1, summary="has QUOTED text")
    with pytest.raises(HandoffError, match="test sentence"):
        store.save("ops-safe", "a", revision=1, waiting_on_jak=["QUOTED"])
    h, _ = store.get("ops-safe")
    assert h.revision == 1 and h.summary == "s" and h.entries == 0


def test_search_summaries_and_optionally_the_archive(store):
    store.save("b2t-decoder-study", "a", revision=0, summary="beam width sweep for the decoder")
    store.save("homebase-handoffs", "a", revision=0, summary="the store", append="paging with next_seq")
    assert [h["name"] for h in store.search("decoder beam")[0]] == ["b2t-decoder-study"]
    assert store.search("paging") == ([], True)
    hits, complete = store.search("paging", include_archive=True)
    assert complete
    assert hits[0]["name"] == "homebase-handoffs" and hits[0]["seq"] == 1


def test_delete_removes_everything(store):
    store.save("ops-gone", "a", revision=0, summary="s", append="a")
    store.delete("ops-gone")
    with pytest.raises(HandoffError, match="no handoff named"):
        store.get("ops-gone")


# ------------------------------------------------------------------ MCP


@pytest.fixture
def mcp(tmp_path):
    cfg = make_cfg(tmp_path, mcp_audit_log=tmp_path / "audit.log")
    db = Database(cfg.db_path)
    app = make_mcp_app(cfg, db, NotesStore(cfg.notes_root, cfg.notes_cache_dir))
    api_tokens.create_token(db, "writer", scopes=["handoff:read", "handoff:write"])
    api_tokens.create_token(db, "reader", scopes=["handoff:read"])
    api_tokens.create_token(db, "everything", scopes=["all"])

    async def call(who, tool, **args):
        result = await dispatch(app, "tools/call", {"name": tool, "arguments": args}, "unix:" + who,
                                api_tokens.load_agent(db, who), "socket", "fixture")
        return result["content"][0]["text"], result["isError"]

    async def names(who):
        result = await dispatch(app, "tools/list", {}, "unix:" + who, api_tokens.load_agent(db, who), "socket", "fixture")
        return {t["name"] for t in result["tools"]}

    yield db, call, names
    db.close()


HANDOFF_TOOLS = {"list_handoffs", "get_handoff", "get_archive", "search_handoffs", "save_handoff", "rewrite_archive"}


async def test_scopes_are_opt_in_and_split_read_from_write(mcp):
    _, call, names = mcp
    assert HANDOFF_TOOLS <= await names("writer")
    assert (await names("reader")) & HANDOFF_TOOLS == HANDOFF_TOOLS - {"save_handoff", "rewrite_archive"}
    assert not (await names("everything")) & HANDOFF_TOOLS  # "all" doesn't include them
    text, err = await call("reader", "save_handoff", name="ops-x", revision=0, summary="s")
    assert err and "handoff:write" in text


async def test_the_tools_round_trip_with_the_caller_as_author(mcp):
    db, call, _ = mcp
    # an author passed as an argument is ignored: the caller is the author
    text, err = await call("writer", "save_handoff", name="b2t-decoder-study", revision=0, summary="# State\nfine",
                           title="Decoder study", waiting_on_jak=["approve deploy"], updated_by="someone-else")
    assert not err and "Created b2t-decoder-study at revision 1" in text
    text, err = await call("writer", "save_handoff", name="b2t-decoder-study", append="the detail")
    assert not err and "appended as #1" in text and "1 token taken as 4 bytes" in text
    text, err = await call("reader", "get_handoff", name="b2t-decoder-study", tail=1)
    assert not err and "revision 2" in text and "newest seq 1" in text and "approve deploy" in text
    assert "# State" in text and "#1 archive by writer" in text and "the detail" in text
    text, err = await call("reader", "get_archive", name="b2t-decoder-study", max_bytes=1000)
    assert not err and "next_seq: none" in text
    text, err = await call("reader", "list_handoffs")
    assert not err and "b2t-decoder-study | Decoder study | open | revision 2" in text and "waiting on Jak: 1" in text
    text, err = await call("reader", "search_handoffs", query="detail", include_archive=True)
    assert not err and "b2t-decoder-study #1" in text
    text, err = await call("writer", "rewrite_archive", name="b2t-decoder-study", revision=2, from_seq=1, to_seq=1,
                           text="condensed")
    assert not err and "condensed into #2" in text and "backup" in text
    h, _ = HandoffStore(db).get("b2t-decoder-study")
    assert h.updated_by == h.created_by == "writer"
    text, err = await call("writer", "save_handoff", name="b2t-decoder-study", revision=1, summary="stale")
    assert err and "revision 3, not 1" in text


# ------------------------------------------------------------------ the page and its API


async def test_the_page_and_api_are_admin_only_and_read_only(client):
    assert (await signup(client, "owner", "1111")).status == 201
    store = HandoffStore(client.server.app[DB])
    store.save("b2t-decoder-study", "claude-ai", revision=0, summary="**bold** <script>x</script>",
               waiting_on_jak=["approve"])
    store.save("b2t-decoder-study", "grokbot", append="detail")
    store.rewrite("b2t-decoder-study", "grokbot", revision=2, from_seq=1, to_seq=1, text="short")
    page = await (await client.get("/handoffs")).text()
    assert "handoffs.js" in page and "How this works" in page and "<form" not in page.split("<main", 1)[1]
    assert "/handoffs" in await (await client.get("/")).text()  # the admin's header link
    listed = (await (await client.get("/api/handoffs")).json())["handoffs"]
    assert listed[0]["name"] == "b2t-decoder-study" and "summary" not in listed[0]
    assert listed[0]["waiting_on_jak"] == ["approve"] and listed[0]["archive_cap"] == handoffs.ARCHIVE_CAP
    one = await (await client.get("/api/handoffs/b2t-decoder-study")).json()
    assert one["handoff"]["summary"].startswith("**bold**") and one["backups"][0]["seqs"] == [1]
    archive = await (await client.get("/api/handoffs/b2t-decoder-study/archive")).json()
    assert [e["seq"] for e in archive["entries"]] == [2] and archive["next_seq"] is None
    assert (await client.get("/api/handoffs/ops-missing")).status == 404
    assert (await client.get("/api/handoffs/Bad Name")).status == 400
    for method in ("post", "put", "delete", "patch"):
        assert (await getattr(client, method)("/api/handoffs/b2t-decoder-study")).status in (403, 405)
    assert (await signup(client, "guest", "2222")).status == 201  # now signed in as a non-admin
    assert (await client.get("/handoffs")).status == 403
    assert (await client.get("/api/handoffs")).status == 403
    assert (await client.get("/api/handoffs/b2t-decoder-study")).status == 403


async def test_signed_out_visitors_get_nothing(client):
    assert (await client.get("/api/handoffs")).status in (401, 403)
    assert (await client.get("/handoffs", allow_redirects=False)).status == 302


# ------------------------------------------------------------------ admin CLI


def test_admin_cli(tmp_path, monkeypatch, capsys):
    from homebase import admin_cli

    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(tmp_path / "data"))
    db = Database(tmp_path / "data" / "hub.db")
    store = HandoffStore(db)
    store.save("ops-cli", "a", revision=0, summary="s", append="one")
    store.rewrite("ops-cli", "a", revision=1, from_seq=1, to_seq=1)
    backup = store.backups("ops-cli")[0]["id"]
    db.close()
    for argv in (["handoff", "list"], ["handoff", "show", "ops-cli"], ["handoff", "restore", str(backup)]):
        with pytest.raises(SystemExit) as done:
            admin_cli.main(argv)
        assert done.value.code == 0
    out = capsys.readouterr().out
    assert "ops-cli\topen" in out and json.dumps("backups") in out and "Restored entries [1]" in out
    with pytest.raises(SystemExit) as done:
        admin_cli.main(["handoff", "delete", "ops-cli"])
    assert done.value.code == 0
    with pytest.raises(SystemExit) as done:
        admin_cli.main(["handoff", "show", "ops-cli"])
    assert done.value.code == 1


def test_migration_adds_the_tables_to_an_existing_database(tmp_path):
    import sqlite3

    path = tmp_path / "hub.db"
    Database(path).close()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE handoff_backups")
    conn.execute("DROP TABLE handoff_entries")
    conn.execute("DROP TABLE handoffs")
    conn.commit()
    conn.close()
    db = Database(path)
    HandoffStore(db).save("ops-new", "a", revision=0, summary="s")
    db.close()



# ------------------------------------------------------------------ review fixes (codexbot's review)


async def test_the_audit_log_keeps_no_handoff_text(mcp, tmp_path):
    _, call, _ = mcp
    assert (await call("writer", "save_handoff", name="ops-audit", revision=0, summary="key " + FAKE_KEY))[1]
    assert not (await call("writer", "save_handoff", name="ops-audit", revision=0, summary="plain words"))[1]
    await call("writer", "rewrite_archive", name="ops-audit", revision=1, from_seq=1, to_seq=1, text=FAKE_KEY)
    await call("reader", "search_handoffs", query="distinctivequery " + FAKE_KEY, include_archive=True)
    await call("reader", "list_handoffs", query="anotherquery", state="all")
    log = (tmp_path / "audit.log").read_text()
    assert FAKE_KEY not in log and "plain words" not in log
    assert "distinctivequery" not in log and "anotherquery" not in log
    assert "save_handoff" in log and "[redacted]" in log and '"include_archive": true' in log


def test_the_name_is_checked_like_the_text(store, monkeypatch):
    with pytest.raises(HandoffError, match="Anthropic API key"):
        store.save(FAKE_KEY, "a", revision=0, summary="s")
    reg = plugins.Registry()
    reg.add_text_check(lambda text: "a test sentence." if "quoted" in text else None)
    monkeypatch.setattr(plugins, "ACTIVE", reg)
    with pytest.raises(HandoffError, match="test sentence"):
        store.save("ops-quoted-name", "a", revision=0, summary="s")
    assert store.list("all") == []


def test_backups_have_a_budget_that_refuses_the_rewrite_and_keeps_them(store, monkeypatch):
    monkeypatch.setattr(handoffs, "BACKUP_CAP", 700)  # two backups of ~316 bytes fit
    store.save("ops-budget", "a", revision=0, summary="s", append="x" * 200)
    rev = 1  # creating with an append is one save
    for _ in range(2):  # swap the entry for equally large text: backups grow, the archive doesn't
        done = store.rewrite("ops-budget", "a", revision=rev, from_seq=1, to_seq=99, text="y" * 200)
        rev = done["revision"]
    kept = store.backups("ops-budget")
    with pytest.raises(HandoffError, match="backups of ops-budget.*budget.*Nothing was changed"):
        store.rewrite("ops-budget", "a", revision=rev, from_seq=1, to_seq=99, text="z" * 200)
    assert store.backups("ops-budget") == kept and store.get("ops-budget")[0].revision == rev
    assert [e.body[0] for e in store.archive("ops-budget")[0]] == ["y"]


def test_reopening_counts_against_the_open_limit(store, monkeypatch):
    monkeypatch.setattr(handoffs, "MAX_OPEN", 1)
    store.save("ops-one", "a", revision=0, summary="s")
    store.save("ops-two", "a", revision=0, summary="s", state="closed")
    with pytest.raises(HandoffError, match="already 1 open"):
        store.save("ops-two", "a", revision=1, state="open")
    with pytest.raises(HandoffError, match="already 1 open"):
        store.save("ops-three", "a", revision=0, summary="s")
    store.save("ops-one", "a", revision=1, state="closed")
    assert store.save("ops-two", "a", revision=1, state="open")["revision"] == 2


async def test_archive_search_reads_a_bounded_amount_newest_first(mcp, monkeypatch):
    db, call, _ = mcp
    store = HandoffStore(db)
    store.save("ops-search", "a", revision=0, summary="s")
    store.save("ops-search", "a", append="oldneedle " + "o" * 400)
    store.save("ops-search", "a", append="newneedle " + "n" * 400)
    monkeypatch.setattr(handoffs, "SEARCH_SCAN_CAP", 500)
    hits, complete = store.search("needle oldneedle newneedle", include_archive=True)
    assert not complete and {h["seq"] for h in hits} == {2}
    text, err = await call("reader", "search_handoffs", query="oldneedle", include_archive=True)
    assert not err and "newest" in text and "get_archive" in text


def test_a_rewrite_text_that_isnt_text_fails_instead_of_cutting(store):
    store.save("ops-typed", "a", revision=0, summary="s", append="keep me")
    for bad in (False, 0, [], {}):
        with pytest.raises(HandoffError, match="text must be text"):
            store.rewrite("ops-typed", "a", revision=1, from_seq=1, to_seq=1, text=bad)
    assert [e.body for e in store.archive("ops-typed")[0]] == ["keep me"]
    assert store.rewrite("ops-typed", "a", revision=1, from_seq=1, to_seq=1, text="")["condensed_seq"] is None


def test_a_recreated_name_continues_its_numbers_so_old_writes_cant_touch_it(store):
    store.save("ops-again", "a", revision=0, summary="s", append="old one")
    store.save("ops-again", "a", append="old two")
    old_rev = store.get("ops-again")[0].revision  # 2
    store.delete("ops-again")
    done = store.save("ops-again", "b", revision=0, summary="new", append="new one")
    assert done["revision"] == old_rev + 1 and done["appended_seq"] == 3
    with pytest.raises(StaleRevision):  # a rewrite planned against the deleted handoff
        store.rewrite("ops-again", "a", revision=old_rev, from_seq=1, to_seq=3)
    assert [e.body for e in store.archive("ops-again")[0]] == ["new one"]
    store.save("ops-other", "a", revision=0, summary="s")  # other names still start at 1
    assert store.get("ops-other")[0].revision == 1


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="needs node to run the page's script")
def test_the_handoffs_page_renders_markdown_safely(tmp_path):
    """Run the real handoffs.js (with the vendored marked) on a stub page and look at the rendered summary."""
    static = Path(__file__).resolve().parents[1] / "static"
    summary = ("# Head\n**bold** <script>alert(1)</script> <img src=x onerror=alert(2)>\n"
               "[ok](https://example.com/a) [bad](javascript:alert(3)) ![pic](https://example.com/p.png)")
    harness = tmp_path / "run.js"
    harness.write_text(f"""
const vm = require("vm"), fs = require("fs");
const els = {{}};
const el = (id) => els[id] || (els[id] = {{ id, hidden: false, innerHTML: "", textContent: "",
  addEventListener() {{}}, insertAdjacentHTML(_, html) {{ this.innerHTML += html; }} }});
const handoff = {{ name: "ops-page", title: "Page", summary: {json.dumps(summary)}, revision: 1, state: "open",
  created_by: "a", created_at: "t", updated_by: "a", updated_at: "t", waiting_on_jak: ["<b>w</b>"],
  entries: 0, newest_seq: null, archive_bytes: 0, archive_cap: 1200000 }};
const replies = {{ "/api/handoffs/ops-page": {{ handoff, backups: [] }},
  "/api/handoffs/ops-page/archive?from_seq=1": {{ entries: [], next_seq: null }} }};
const ctx = {{ document: {{ getElementById: el }}, location: {{ search: "?name=ops-page" }}, URLSearchParams,
  fetch: async (url) => ({{ ok: true, json: async () => replies[url] }}), console }};
ctx.globalThis = ctx; ctx.window = ctx; ctx.self = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(static / "vendor" / "marked.min.js"))}, "utf8"), ctx);
vm.runInContext(fs.readFileSync({json.dumps(str(static / "handoffs.js"))}, "utf8"), ctx);
setTimeout(() => console.log(JSON.stringify({{ summary: el("detailSummary").innerHTML,
  waiting: el("waitingList").innerHTML, error: el("handoffError").textContent }})), 200);
""")
    out = subprocess.run([NODE, str(harness)], capture_output=True, text=True, timeout=30, check=True).stdout
    page = json.loads(out)
    html = page["summary"]
    assert page["error"] == "" and "<h1" in html and "<strong>bold</strong>" in html
    assert '<a href="https://example.com/a"' in html
    assert "<script" not in html and "&lt;script&gt;" in html and "<img" not in html and "onerror=alert" not in html.replace("&lt;img src=x onerror=alert(2)&gt;", "")
    assert "javascript:" not in html and "p.png" not in html
    assert page["waiting"] == "<li>&lt;b&gt;w&lt;/b&gt;</li>"
