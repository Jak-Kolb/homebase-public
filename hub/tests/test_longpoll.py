"""longpoll: hold one MCP call until something is ready, with a cap on concurrent waits and a stop switch."""
from __future__ import annotations

import threading
import time

import pytest
from tests.mcp_helpers import make_cfg

from homebase import longpoll
from homebase.db import Database
from homebase.mcp_server import make_mcp_app
from homebase.notes import NotesStore


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(longpoll, "POLL_S", 0.02)
    longpoll.reset()
    yield
    longpoll.reset()


def test_returns_as_soon_as_ready():
    done_at = time.monotonic() + 0.1
    started = time.monotonic()
    assert longpoll.wait(lambda: time.monotonic() >= done_at, 5)
    assert time.monotonic() - started < 2


def test_times_out_false():
    started = time.monotonic()
    assert not longpoll.wait(lambda: False, 0.2)
    assert 0.15 < time.monotonic() - started < 2


def test_concurrent_waits_are_capped(monkeypatch):
    monkeypatch.setattr(longpoll, "_slots", threading.BoundedSemaphore(1))
    longpoll._slots.acquire()
    with pytest.raises(longpoll.Busy):
        longpoll.wait(lambda: True, 1)
    longpoll._slots.release()
    assert longpoll.wait(lambda: True, 1)


def test_stop_all_releases_a_held_wait():
    result = {}
    thread = threading.Thread(target=lambda: result.setdefault("ok", longpoll.wait(lambda: False, 60)))
    thread.start()
    time.sleep(0.1)
    longpoll.stop_all()
    thread.join(timeout=5)
    assert not thread.is_alive() and result["ok"] is False


def test_timeout_argument():
    assert longpoll.timeout_arg({}) == longpoll.DEFAULT_WAIT_S == 200  # inside claude.ai's ~240 s call limit
    assert longpoll.timeout_arg({"timeout_s": 5000}) == longpoll.MAX_WAIT_S == 200
    for bad in (0, -1, "60", 1.5, True):
        with pytest.raises(ValueError):
            longpoll.timeout_arg({"timeout_s": bad})


async def test_the_mcp_app_releases_waits_on_shutdown_and_allows_them_on_startup(tmp_path):
    cfg = make_cfg(tmp_path)
    db = Database(cfg.db_path)
    app = make_mcp_app(cfg, db, NotesStore(cfg.notes_root, cfg.notes_cache_dir))
    longpoll.stop_all()
    app.freeze()
    await app.startup()
    assert not longpoll._stop.is_set()
    await app.shutdown()
    assert longpoll._stop.is_set()
    await app.cleanup()
    db.close()
