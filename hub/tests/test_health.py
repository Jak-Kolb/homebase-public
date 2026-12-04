from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from homebase import health
from homebase.db import Database


def fake_systemctl(states):
    def run(argv, **kwargs):
        unit = argv[-1]
        assert ("--user" in argv) != unit.startswith("sys-")
        return SimpleNamespace(stdout="\n".join(f"{k}={v}" for k, v in states.get(unit, {}).items()))
    return run


def test_units_come_from_config_and_unsafe_names_are_dropped():
    assert health.configured_units(" homebase.service,homebase-digest.timer, system:egress.service,bad;rm,x.socket") == [
        "homebase.service", "homebase-digest.timer", "system:egress.service"]


def test_unit_rows_report_timer_last_and_next_run_and_service_result():
    run = fake_systemctl({
        "homebase.service": {"ActiveState": "active", "SubState": "running", "Result": "success"},
        "homebase-digest.timer": {"ActiveState": "active", "SubState": "waiting", "Result": "success",
                                  "LastTriggerUSec": "Fri 2026-12-04 08:00", "NextElapseUSecRealtime": "Sat 2026-12-05 08:00"},
        "homebase-digest.service": {"ActiveState": "inactive", "SubState": "dead", "Result": "exit-code"},
        "homebase-remind.timer": {"ActiveState": "inactive", "SubState": "dead", "Result": "success"},
        "sys-proxy.service": {"ActiveState": "active", "SubState": "running", "Result": "success"},
    })
    rows = {r["name"]: r for r in health.unit_rows(
        ["homebase.service", "homebase-digest.timer", "homebase-remind.timer", "system:sys-proxy.service"], run)}
    assert rows["homebase.service"]["status"] == "ok"
    assert rows["homebase-digest.timer"]["status"] == "fail"
    assert "exit-code" in rows["homebase-digest.timer"]["message"]
    assert "next Sat 2026-12-05 08:00" in rows["homebase-digest.timer"]["message"]
    assert rows["homebase-remind.timer"]["status"] == "fail"
    assert rows["system:sys-proxy.service"]["status"] == "ok"


def test_unit_rows_without_systemctl_warn():
    def run(*a, **k):
        raise FileNotFoundError
    assert health.unit_rows(["homebase.service"], run)[0]["status"] == "warn"


def test_heartbeats_flag_stale_never_seen_and_paused(tmp_path):
    db = Database(tmp_path / "hub.db")
    with db.transaction() as conn:
        for name, last in (("fresh", "2026-12-04T16:00:00+00:00"), ("stale", "2026-12-01T00:00:00+00:00"),
                           ("never", None), ("held", "2026-12-04T16:00:00+00:00")):
            conn.execute("INSERT INTO mcp_agents (name, scope, doors, created_at, last_used_at) VALUES (?,?,?,?,?)",
                         (name, "board:read", "socket", "2026-12-01T00:00:00+00:00", last))
        conn.execute("CREATE TABLE channel_pauses (target TEXT PRIMARY KEY, since INTEGER NOT NULL)")
        conn.execute("INSERT INTO channel_pauses VALUES ('held', 1)")
    with db.connect() as conn:
        rows = {r["name"]: r for r in health.heartbeat_rows(
            conn, stale_hours=24, clock=datetime(2026, 12, 4, 17, tzinfo=timezone.utc))}
    db.close()
    assert rows["fresh"]["status"] == "ok"
    assert rows["stale"]["status"] == "warn"
    assert rows["never"]["status"] == "warn"
    assert rows["held"]["status"] == "warn" and "paused" in rows["held"]["message"]


@pytest.mark.parametrize("conf,probe,status", [
    ("[interop]\nenabled=false\n", "enabled\ninterpreter /init\n", "fail"),
    ("[interop]\nenabled=false\n", None, "ok"),
    ("[boot]\nsystemd=true\n", "enabled\n", "ok"),
])
def test_wsl_interop_drift(tmp_path, conf, probe, status):
    conf_path, probe_path = tmp_path / "wsl.conf", tmp_path / "WSLInterop"
    conf_path.write_text(conf)
    if probe is not None:
        probe_path.write_text(probe)
    assert health.wsl_interop_row(conf_path, probe_path)["status"] == status


def test_no_wsl_means_no_interop_row(tmp_path):
    assert health.wsl_interop_row(tmp_path / "none.conf", tmp_path / "none") is None


async def test_strip_is_owner_only_and_green_needs_all_ok(tmp_path, config, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request
    from homebase.auth import Auth
    from homebase.config import COOKIE_NAME
    from homebase.server import CFG, DB, REQ_USER
    db = Database(tmp_path / "web.db")
    auth = Auth(db, config)
    primary = auth.create_owner("first", "a-long-fixture-password")
    secondary = auth.create_user("second", "a-long-fixture-password", admin=True)
    app = web.Application()
    app[DB], app[CFG] = db, config
    monkeypatch.setenv("HOMEBASE_HEALTH_UNITS", "homebase.service")
    monkeypatch.setattr(health.subprocess, "run", fake_systemctl(
        {"homebase.service": {"ActiveState": "active", "SubState": "running", "Result": "success"}}))
    monkeypatch.setattr(health, "wsl_interop_row", lambda: None)
    req = make_mocked_request("GET", "/api/health/strip", headers={"Cookie": f"{COOKIE_NAME}=fixture"}, app=app)
    req[REQ_USER] = secondary
    with pytest.raises(web.HTTPForbidden):
        await health.api_strip(req)
    req[REQ_USER] = primary
    import json
    body = json.loads((await health.api_strip(req)).body)
    names = [r["name"] for r in body["rows"]]
    assert "homebase.service" in names and "nftables guard" in names
    assert all(r["status"] in ("ok", "needs root", "warn", "fail") for r in body["rows"])
    assert body["green"] == all(r["status"] in ("ok", "needs root") for r in body["rows"])
    db.close()
