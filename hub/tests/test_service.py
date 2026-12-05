"""`homebase service on|off|status` and the owner's Settings switch, with a fake systemctl."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from tests.conftest import login, password_for, signup

from homebase import doctor, service, service_web
from homebase.server import AUTH, make_app


class FakeSystemd:
    """Records systemctl calls; `enabled`/`active` follow enable/start/disable/stop."""

    def __init__(self, available: bool = True, loaded_elsewhere: bool = False, fail: str = "") -> None:
        self.calls: list[tuple[str, ...]] = []
        self.available, self.loaded_elsewhere, self.fail = available, loaded_elsewhere, fail
        self.enabled = self.active = False
        self.main_pid = ""

    def __call__(self, *args: str) -> subprocess.CompletedProcess:
        self.calls.append(args)
        ok, out = 0, ""
        verb = args[0]
        if verb == self.fail:
            ok = 1
        elif verb == "show-environment":
            ok = 0 if self.available else 1
        elif verb == "show" and "LoadState" in args:
            out = "loaded" if self.loaded_elsewhere else "not-found"
        elif verb == "show" and "MainPID" in args:
            out = self.main_pid
        elif verb == "enable":
            self.enabled = True
        elif verb == "disable":
            self.enabled = False
        elif verb == "start":
            self.active = True
        elif verb == "stop":
            self.active = False
        elif verb == "is-enabled":
            ok = 0 if self.enabled else 1
        elif verb == "is-active":
            ok = 0 if self.active else 1
        return subprocess.CompletedProcess(["systemctl", *args], ok, out, "boom" if ok else "")


def make(tmp_path: Path, fake: FakeSystemd, *, linger: bool = False, run=None) -> service.Service:
    root = tmp_path / "clone"
    (root / "hub" / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    (root / "hub" / ".venv" / "bin" / "python").touch()
    linger_dir = tmp_path / "linger"
    linger_dir.mkdir(exist_ok=True)
    if linger:
        (linger_dir / "someone").touch()
    refuse = lambda argv: subprocess.CompletedProcess(argv, 1, "", "Access denied")
    return service.Service(root, folder=tmp_path / "units", systemctl=fake, user="someone",
                           linger_dir=linger_dir, run=run or refuse)


def test_on_writes_a_unit_with_the_clones_real_paths_then_enables_and_starts_it(tmp_path, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    fake = FakeSystemd()
    svc = make(tmp_path, fake)
    status = svc.on()
    text = svc.path.read_text()
    root = tmp_path / "clone"
    assert text.startswith(service.MARK)
    assert f"ExecStart={root}/hub/.venv/bin/python -m homebase" in text
    assert f"Environment=HOMEBASE_ENV_FILE={root}/.env" in text
    assert "Restart=on-failure" in text and "StartLimitIntervalSec=0" in text
    assert [c for c in fake.calls if c[0] in ("daemon-reload", "enable", "start")] == [
        ("daemon-reload",), ("enable", "homebase.service"), ("start", "homebase.service")]
    assert status["on"] and status["active"] and status["managed"] == "ours"
    assert status["linger"] is False and status["linger_command"] == "sudo loginctl enable-linger someone"
    assert "only while you're logged in" in service.describe(status)


def test_off_disables_removes_and_stops_without_blocking(tmp_path, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    fake = FakeSystemd()
    svc = make(tmp_path, fake)
    svc.on()
    status = svc.off()
    assert not svc.path.exists()
    assert ("disable", "homebase.service") in fake.calls and ("stop", "--no-block", "homebase.service") in fake.calls
    assert status["on"] is False and status["managed"] == ""
    # Asked to wait, it doesn't stop (the web hub stops itself after answering).
    svc.on()
    fake.calls.clear()
    svc.off(stop=False)
    assert not any(c[0] == "stop" for c in fake.calls)


def test_a_unit_written_some_other_way_is_never_changed(tmp_path, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    fake = FakeSystemd()
    svc = make(tmp_path, fake)
    svc.path.parent.mkdir(parents=True)
    svc.path.write_text("[Service]\nExecStart=/opt/elsewhere\n")
    for change in (svc.on, svc.off):
        with pytest.raises(service.ServiceError, match="managed outside homebase"):
            change()
    assert svc.path.read_text() == "[Service]\nExecStart=/opt/elsewhere\n"
    status = svc.status()
    assert status["managed"] == "other" and not status["supported"] and not status["on"]
    # A unit of the same name loaded from another folder counts too.
    svc.path.unlink()
    fake.loaded_elsewhere = True
    with pytest.raises(service.ServiceError, match="managed outside homebase"):
        svc.on()
    assert not svc.path.exists()


def test_without_systemd_or_in_a_container_it_explains_and_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    svc = make(tmp_path, FakeSystemd(available=False))
    status = svc.status()
    assert not status["supported"] and "systemd user services" in status["reason"]
    assert "uv run homebase" in status["reason"]
    with pytest.raises(service.ServiceError):
        svc.on()
    assert not svc.path.exists()
    monkeypatch.setenv("HOMEBASE_CONTAINER", "1")
    assert "container" in make(tmp_path, FakeSystemd()).status()["reason"]


def test_an_install_that_isnt_a_git_clone_is_left_to_its_own_tools(tmp_path, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    fake = FakeSystemd()
    svc = make(tmp_path, fake)
    (tmp_path / "clone" / ".git").rmdir()
    assert "wasn't installed from a git clone" in svc.status()["reason"]
    with pytest.raises(service.ServiceError, match="git clone"):
        svc.on()
    assert not svc.path.exists() and not any(c[0] in ("enable", "start") for c in fake.calls)


def test_on_needs_the_virtual_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    svc = make(tmp_path, FakeSystemd())
    (tmp_path / "clone" / "hub" / ".venv" / "bin" / "python").unlink()
    with pytest.raises(service.ServiceError, match="run ./setup"):
        svc.on()


def test_linger_is_tried_without_a_password_and_otherwise_shows_the_sudo_command(tmp_path):
    calls = []

    def refuse(argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "Access denied")

    svc = make(tmp_path, FakeSystemd(), run=refuse)
    assert svc.enable_linger() == (False, "sudo loginctl enable-linger someone")
    assert calls == [["loginctl", "--no-ask-password", "enable-linger", "someone"]]
    allowed = make(tmp_path, FakeSystemd(), run=lambda argv: subprocess.CompletedProcess(argv, 0, "", ""))
    assert allowed.enable_linger() == (True, "")
    assert make(tmp_path, FakeSystemd(), linger=True).linger() is True


def test_cli_on_reports_and_offers_linger(tmp_path, monkeypatch, capsys, config):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    monkeypatch.setattr(service, "_hub_answers", lambda cfg: True)
    fake = FakeSystemd()
    svc = make(tmp_path, fake, run=lambda argv: subprocess.CompletedProcess(argv, 1, "", ""))
    assert service.main(["on"], service=svc, cfg=config, ask=lambda q: True) == 0
    out = capsys.readouterr().out
    assert "background service: on: running" in out
    assert "still running in a terminal" in out and "Ctrl+C" in out
    assert "Run: sudo loginctl enable-linger someone" in out
    asked = []
    assert service.main(["on", "--linger", "no"], service=svc, cfg=config, ask=asked.append) == 0
    assert asked == [] and "To keep it running after logout: sudo loginctl" in capsys.readouterr().out
    assert service.main(["status"], service=svc, cfg=config) == 0
    assert "on: running" in capsys.readouterr().out
    assert service.main(["off"], service=svc, cfg=config) == 0
    assert "uv run homebase" in capsys.readouterr().out
    svc.path.parent.mkdir(exist_ok=True)
    svc.path.write_text("[Service]\n")
    assert service.main(["on"], service=svc, cfg=config, ask=lambda q: False) == 1
    assert "managed outside homebase" in capsys.readouterr().err


def test_doctor_shows_the_background_state(tmp_path, monkeypatch, config):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    fake = FakeSystemd()
    svc = make(tmp_path, fake, linger=True)
    monkeypatch.setattr(service, "for_config", lambda cfg, **kw: svc)
    row = doctor.check_service(config)
    assert row.status == doctor.OK and row.message.startswith("off") and row.fix == "homebase service on"
    svc.on()
    assert doctor.check_service(config).message == "on: running, starts at login"
    fake.active = False
    assert doctor.check_service(config).status == doctor.WARN
    assert "background" in {c.name for c in doctor.run(config, offline=True)}


def _origin(client) -> dict[str, str]:
    return {"Origin": str(client.make_url("/")).rstrip("/"), "Content-Type": "application/json"}


async def test_settings_switch_is_owner_only_and_hands_over_from_a_terminal_hub(tmp_path, monkeypatch, config,
                                                                                 aiohttp_client):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    fake = FakeSystemd()
    svc = make(tmp_path, fake)
    app = make_app(config)
    exits: list[float] = []
    app[service_web.SERVICE] = lambda cfg: svc
    app[service_web.EXIT_SOON] = exits.append
    client = await aiohttp_client(app)
    await signup(client, "owner", "1111")

    page = await (await client.get("/")).text()
    assert "id='serviceToggle'" in page and "/static/service.js?v=" in page

    status = await (await client.get("/api/service")).json()
    assert status["on"] is False and status["supported"] is True and status["here"] is False

    # No Origin: refused like every other change.
    assert (await client.post("/api/service", json={"on": True})).status == 403
    assert (await client.post("/api/service", json={"on": "yes"}, headers=_origin(client))).status == 400

    resp = await client.post("/api/service", json={"on": True}, headers=_origin(client))
    data = await resp.json()
    assert resp.status == 200 and data["on"] and data["handover"] is True
    assert exits == [service_web.HANDOVER_DELAY]  # the terminal hub exits so the unit can bind

    resp = await client.post("/api/service", json={"on": False}, headers=_origin(client))
    data = await resp.json()
    assert resp.status == 200 and data["on"] is False and data["stopping"] is False and not svc.path.exists()
    assert exits == [service_web.HANDOVER_DELAY]

    linger = await (await client.post("/api/service/linger", json={}, headers=_origin(client))).json()
    assert linger == {"ok": False, "command": "sudo loginctl enable-linger someone"}

    # Another admin sees no switch data and can't change the machine.
    app[AUTH].create_user("helper", password_for("2222"), admin=True)
    await client.post("/api/logout", headers=_origin(client), json={})
    assert (await login(client, "helper", "2222")).status == 200
    assert (await client.get("/api/service")).status == 403
    assert (await client.post("/api/service", json={"on": True}, headers=_origin(client))).status == 403
    assert not svc.path.exists()


async def test_settings_switch_refuses_a_foreign_unit(tmp_path, monkeypatch, config, aiohttp_client):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    svc = make(tmp_path, FakeSystemd())
    svc.path.parent.mkdir(parents=True)
    svc.path.write_text("[Service]\n")
    app = make_app(config)
    app[service_web.SERVICE] = lambda cfg: svc
    app[service_web.EXIT_SOON] = lambda delay: pytest.fail("must not exit")
    client = await aiohttp_client(app)
    await signup(client, "owner", "1111")
    resp = await client.post("/api/service", json={"on": False}, headers=_origin(client))
    assert resp.status == 409 and "managed outside homebase" in (await resp.json())["error"]
    assert svc.path.read_text() == "[Service]\n"


async def test_non_admins_get_no_switch(config, aiohttp_client):
    client = await aiohttp_client(make_app(config))
    await signup(client, "owner", "1111")
    await client.post("/api/logout", headers=_origin(client), json={})
    await signup(client, "reader", "3333")
    page = await (await client.get("/")).text()
    assert "serviceToggle" not in page
