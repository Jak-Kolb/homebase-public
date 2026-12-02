from __future__ import annotations

from study_hub.config import Config
from study_hub.server import AUTH, CFG
from tests.conftest import login, signup


def _with_ip_limit(app, limit: int) -> None:
    cfg = app[CFG]
    app[AUTH].config = Config(
        bind_host=cfg.bind_host,
        bind_port=cfg.bind_port,
        allowed_hosts=cfg.allowed_hosts,
        data_dir=cfg.data_dir,
        tools_dir=cfg.tools_dir,
        repo_root=cfg.repo_root,
        session_ttl_sec=cfg.session_ttl_sec,
        max_user_failures=cfg.max_user_failures,
        user_backoff_base_sec=cfg.user_backoff_base_sec,
        user_backoff_cap_sec=cfg.user_backoff_cap_sec,
        max_ip_failures=limit,
        ip_window_sec=cfg.ip_window_sec,
        ip_lock_sec=cfg.ip_lock_sec,
    )


async def test_lockout_after_five_bad_pins(client):
    await signup(client, "target", "4242")
    await client.post(
        "/api/logout",
        headers={"Origin": str(client.make_url("/")).rstrip("/"), "Content-Type": "application/json"},
        json={},
    )
    for _ in range(5):
        resp = await login(client, "target", "0000")
        assert resp.status == 401
    locked = await login(client, "target", "0000")
    assert locked.status == 429
    # Even the correct PIN is refused while locked (do not leak whether it was right).
    still = await login(client, "target", "4242")
    assert still.status == 429


async def test_ip_throttle(client, app):
    _with_ip_limit(app, 3)
    await signup(client, "one", "1111")
    await client.post(
        "/api/logout",
        headers={"Origin": str(client.make_url("/")).rstrip("/"), "Content-Type": "application/json"},
        json={},
    )
    for _ in range(3):
        assert (await login(client, "one", "0000")).status == 401
    assert (await login(client, "one", "0000")).status == 429
