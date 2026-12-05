"""Sign in with a real browser (headless Chromium), the way the M7 cutover attempt failed.

On the same origin an older app (Study Hub before cutover) left /static/app.css and /static/app.js in the browser
cache; then homebase served its own sign-in page. These tests warm that cache with a stand-in that caches hard, load
homebase over TLS, sign in with and without JavaScript, and open Materials and the Board.

Skipped unless playwright and a Chromium are available:  uv pip install playwright && playwright install chromium
(the checked-in suite does not depend on them)."""

from __future__ import annotations

import asyncio
import shutil
import ssl
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from aiohttp import web

pytest.importorskip("playwright")
from playwright.sync_api import sync_playwright  # noqa: E402

from homebase.auth import Auth  # noqa: E402
from homebase.server import AUTH, make_app  # noqa: E402

PORT = 24763
BASE = f"https://127.0.0.1:{PORT}"
PASSWORD = "correct horse battery"

OLD_LOGIN = (
    "<!doctype html><title>Study Hub</title><link rel=stylesheet href=/static/app.css>"
    "<form id=form method=post action=/login><input name=username><input name=pin type=password>"
    "<button>Sign in</button></form><script src=/static/app.js></script>"
)


@pytest.fixture(scope="module")
def tls(tmp_path_factory) -> ssl.SSLContext:
    if not shutil.which("openssl"):
        pytest.skip("openssl is needed for a throwaway certificate")
    d = tmp_path_factory.mktemp("tls")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(d / "k.pem"), "-out",
         str(d / "c.pem"), "-days", "2", "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True,
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(d / "c.pem", d / "k.pem")
    return ctx


@pytest.fixture
def origin_server(tls):
    """Serve apps over TLS on one fixed port, one after the other, from a background event loop."""
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    runners: list[web.AppRunner] = []

    def run(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(30)

    async def serve(app: web.Application) -> None:
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", PORT, ssl_context=tls).start()
        runners.append(runner)

    async def stop() -> None:
        while runners:
            await runners.pop().cleanup()

    class Origin:
        def start(self, make) -> None:
            async def go() -> None:
                await serve(make())
            run(go())

        def stop(self) -> None:
            run(stop())

    yield Origin()
    run(stop())
    loop.call_soon_threadsafe(loop.stop)


def old_app() -> web.Application:
    """Study Hub as the browser remembers it: its files cached for an hour with no revalidation."""
    async def login(_):
        return web.Response(text=OLD_LOGIN, content_type="text/html")

    def cached(body: str, kind: str):
        async def handler(_):
            return web.Response(text=body, content_type=kind, headers={"Cache-Control": "max-age=3600", "ETag": '"old"'})
        return handler

    app = web.Application()
    app.add_routes([
        web.get("/login", login),
        web.get("/static/app.css", cached("body{background:#fff}", "text/css")),
        web.get("/static/app.js", cached("window.__oldStudyHub = true;", "application/javascript")),
    ])
    return app


@pytest.fixture
def chromium():
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch()
        except Exception as exc:  # no browser downloaded
            pytest.skip(f"no Chromium for playwright: {exc}")
        yield browser
        browser.close()


def new_homebase(config, tmp_path: Path):
    cfg = replace(config, bind_port=PORT)
    app = make_app(cfg)
    app[AUTH].create_owner("jakrig", PASSWORD)
    return app


def watch(page):
    problems: list[str] = []
    page.on("requestfailed", lambda r: problems.append(f"failed {r.url} {r.failure}"))
    page.on("response", lambda r: problems.append(f"{r.status} {r.url}") if r.status >= 400 else None)
    page.on("pageerror", lambda e: problems.append(f"js error {e}"))
    return problems


def sign_in(page, problems):
    page.goto(f"{BASE}/login")
    page.wait_for_load_state("networkidle")
    page.fill("input[name=username]", "jakrig")
    page.fill("input[name=password]", PASSWORD)
    with page.expect_navigation(wait_until="networkidle"):
        page.press("input[name=password]", "Enter")
    assert page.url == f"{BASE}/", problems
    assert "Materials" in page.inner_text("body")


@pytest.mark.parametrize("javascript", [True, False], ids=["with-js", "without-js"])
def test_sign_in_after_old_app_cached_the_same_urls(origin_server, chromium, config, tmp_path, javascript):
    context = chromium.new_context(ignore_https_errors=True, java_script_enabled=javascript)
    page = context.new_page()
    problems = watch(page)

    origin_server.start(old_app)
    if javascript:  # warm the cache with the old app's files
        page.goto(f"{BASE}/login")
        assert page.evaluate("window.__oldStudyHub") is True
    origin_server.stop()

    origin_server.start(lambda: new_homebase(config, tmp_path))
    sign_in(page, problems)
    if javascript:
        assert page.evaluate("typeof window.__oldStudyHub") == "undefined"  # not the cached old app.js
    for path, title in (("/notes", "Materials"), ("/board", "Agent board")):
        assert page.goto(f"{BASE}{path}").status == 200
        assert title in page.title()
        page.wait_for_load_state("networkidle")
    assert problems == []
    context.close()
