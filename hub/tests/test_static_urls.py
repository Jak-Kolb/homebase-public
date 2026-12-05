"""Static files: versioned URLs, cache headers, and a sign-in form that works without app.js.

Found at the M7 cutover attempt: the sign-in page rendered unstyled and the plain form POST was refused
("cross-origin request refused"), so nobody could sign in. Two causes: static files were cut short behind the
jakpc TLS listener (aiohttp sendfile; see test_no_sendfile) and the plain form POST carried Origin: null."""

from __future__ import annotations

import re

import aiohttp.web_fileresponse as fileresponse
import pytest

from homebase import server
from homebase.config import COOKIE_NAME
from tests.conftest import origin_for, signup

VERSIONED = re.compile(r'(?:src|href)="(/static/[^"?]+)\?v=([0-9a-f]{12})"')


async def test_pages_version_every_static_url(client):
    html = await (await client.get("/login")).text()
    refs = VERSIONED.findall(html)
    assert {"/static/app.css", "/static/app.js"} <= {path for path, _ in refs}
    assert not re.search(r'(?:src|href)="/static/[^"?]+"', html)  # none left unversioned


async def test_versioned_static_is_immutable_plain_is_revalidated(client):
    html = await (await client.get("/login")).text()
    path, version = next(r for r in VERSIONED.findall(html) if r[0] == "/static/app.js")
    versioned = await client.get(f"{path}?v={version}")
    assert versioned.status == 200
    assert "immutable" in versioned.headers["Cache-Control"]
    plain = await client.get(path)
    assert plain.headers["Cache-Control"] == "no-cache"
    assert plain.headers.get("ETag")


def test_version_follows_the_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "STATIC_DIR", tmp_path)
    monkeypatch.setattr(server, "_static_versions", {})
    (tmp_path / "app.js").write_text("one")
    first = server.version_static('<script src="/static/app.js"></script>')
    assert first == server.version_static('<script src="/static/app.js"></script>')
    (tmp_path / "app.js").write_text("two!")
    second = server.version_static('<script src="/static/app.js"></script>')
    assert first != second and "?v=" in second


def test_version_static_leaves_other_things_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "STATIC_DIR", tmp_path)
    monkeypatch.setattr(server, "_static_versions", {})
    html = '<script src="/static/missing.js"></script><a href="/notes"></a><img src="/static/../etc/passwd">'
    assert server.version_static(html) == html


async def test_shim_versions_scripts_but_never_user_data(client):
    from homebase.auth import User
    from homebase.static_tool import inject_shim

    user = User(id=1, username="u", is_admin=False, created_at="2026-01-01")
    store = {"k": "<script src='/static/app.js'></script> src='/static/app.css'"}
    out = inject_shim("<html><head></head></html>", "demo", user, store)
    assert re.search(r'storage_shim\.js\?v=[0-9a-f]{12}"', out)
    assert "src='/static/app.css'" in out  # the user's stored text is untouched


async def test_referrer_policy_is_same_origin(client):
    resp = await client.get("/login")
    assert resp.headers["Referrer-Policy"] == "same-origin"


async def test_plain_form_post_signs_in_without_js(client):
    """What a browser sends when app.js has not run: a form POST whose Origin is the page's own."""
    await signup(client, "formuser", "1234")
    await client.post("/api/logout", json={}, headers={"Origin": origin_for(client)})
    form = {"username": "formuser", "password": "1234-test-password"}
    resp = await client.post("/login?next=/notes", data=form, headers={"Origin": origin_for(client)},
                             allow_redirects=False)
    assert resp.status == 302 and resp.headers["Location"] == "/notes"
    assert COOKIE_NAME in resp.cookies


async def test_origin_null_is_still_refused(client):
    """The fix is the header the browser sends, not a looser check."""
    await signup(client, "nulluser", "1234")
    form = {"username": "nulluser", "password": "1234-test-password"}
    for origin in ("null", None):
        headers = {"Origin": origin} if origin else {}
        resp = await client.post("/login", data=form, headers=headers, allow_redirects=False)
        assert resp.status == 403


def test_no_sendfile():
    """aiohttp's sendfile breaks behind a wrapping transport (jakpc's PROXY-protocol TLS listener): the
    response is cut short and the browser reports ERR_CONTENT_LENGTH_MISMATCH. homebase turns it off."""
    import os

    if os.environ.get("AIOHTTP_NOSENDFILE") == "":
        pytest.skip("sendfile explicitly enabled")
    assert fileresponse.NOSENDFILE is True
