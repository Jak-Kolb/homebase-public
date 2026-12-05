"""Install Ollama from the Ask panel: a fake download server, a fake systemctl, no network."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest
import zstandard
from aiohttp import ClientSession, web

from homebase import ollama_install, ollama_web
from homebase.server import AUTH, make_app
from tests.conftest import login, password_for, signup

RELEASE = "/ollama/ollama/releases/download/v9.9.9"
NAME = "ollama-linux-amd64.tar.zst"


def archive(members: dict[str, bytes], links: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
    return zstandard.ZstdCompressor().compress(buf.getvalue())


GOOD = archive({"bin/ollama": b"#!/bin/sh\necho fake\n", "lib/ollama/libfake.so.1.2": b"lib"},
               {"lib/ollama/libfake.so.1": "libfake.so.1.2"})


class FakeSystemd:
    def __init__(self, available: bool = True) -> None:
        self.available = available
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess:
        self.calls.append(args)
        ok = 0 if (args[0] != "show-environment" or self.available) else 1
        return subprocess.CompletedProcess(["systemctl", *args], ok, "", "")


async def serve(aiohttp_server, body: bytes = GOOD, checksum: str | None = "match", redirect: bool = True):
    async def download(request):
        if redirect:
            raise web.HTTPFound(f"{RELEASE}/{NAME}")
        return web.Response(body=body)

    async def release_file(request):  # like GitHub: on to a signed asset URL that doesn't name the release
        raise web.HTTPFound("/assets/7f3a?sig=abc&rscd=attachment")

    async def asset(request):
        return web.Response(body=body)

    async def sums(request):
        if checksum is None:
            raise web.HTTPNotFound()
        digest = hashlib.sha256(body).hexdigest() if checksum == "match" else "0" * 64
        return web.Response(text=f"{'1' * 64}  ./ollama-darwin.tgz\n{digest}  ./{NAME}\n")

    app = web.Application()
    app.add_routes([web.get(f"/download/{NAME}", download), web.get(f"{RELEASE}/{NAME}", release_file),
                    web.get("/assets/7f3a", asset),
                    web.get(f"{RELEASE}/sha256sum.txt", sums)])
    server = await aiohttp_server(app)
    return str(server.make_url(f"/download/{NAME}"))


async def _up():
    return "9.9.9"


def make(tmp_path: Path, url: str = "http://127.0.0.1:9/x", fake: FakeSystemd | None = None, **kw):
    kw = {"machine": "x86_64", "system": "Linux", "probe": _up, **kw}
    return ollama_install.Installer(home=tmp_path / "home", units=tmp_path / "units", systemctl=fake or FakeSystemd(),
                                    url=url, **kw)


async def run_install(inst, upgrade=False):
    events: list[dict] = []

    async def progress(event):
        events.append(event)

    async with ClientSession() as session:
        version = await inst.install(session, progress, upgrade=upgrade)
    return version, events


async def test_install_downloads_verifies_unpacks_and_starts_a_local_user_service(tmp_path, aiohttp_server,
                                                                                    monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    fake = FakeSystemd()
    inst = make(tmp_path, await serve(aiohttp_server), fake)
    async with ClientSession() as session:
        info = await inst.info(session)
    assert info["size"] == len(GOOD) and info["folder"] == str(tmp_path / "home" / ".local" / "ollama")
    assert inst.state(ollama_present=False)["can_install"] is True

    version, events = await run_install(inst)
    stages = [e["stage"] for e in events]
    assert version == "9.9.9" and stages[-1] == "done"
    assert stages.index("verify") < stages.index("unpack") < stages.index("service")
    assert [e for e in events if e["stage"] == "download"][-1]["percent"] == 100
    assert next(e for e in events if e["stage"] == "verify")["checked"] is True
    folder = tmp_path / "home" / ".local" / "ollama"
    assert (folder / "bin" / "ollama").is_file() and (folder / "lib" / "ollama" / "libfake.so.1").is_symlink()
    unit = (tmp_path / "units" / "ollama.service").read_text()
    assert unit.startswith(ollama_install.MARK)
    assert f"ExecStart={folder}/bin/ollama serve" in unit and "OLLAMA_HOST=127.0.0.1:11434" in unit
    assert ("enable", "ollama.service") in fake.calls and ("restart", "ollama.service") in fake.calls
    assert not (tmp_path / "home" / ".local" / "ollama.homebase-download").exists()
    state = inst.state(ollama_present=True)
    assert state["managed"] == "ours" and state["can_upgrade"] and not state["can_install"]

    # Installing again is refused; upgrading stops the service, replaces the folder and starts it again.
    with pytest.raises(ollama_install.InstallError, match="use Upgrade"):
        await run_install(inst)
    (folder / "stale").write_text("old")
    fake.calls.clear()
    await run_install(inst, upgrade=True)
    assert ("stop", "ollama.service") in fake.calls and not (folder / "stale").exists()


async def test_a_checksum_mismatch_installs_nothing(tmp_path, aiohttp_server, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    inst = make(tmp_path, await serve(aiohttp_server, checksum="wrong"))
    with pytest.raises(ollama_install.InstallError, match="published checksum"):
        await run_install(inst)
    assert not (tmp_path / "home" / ".local" / "ollama").exists()
    assert not (tmp_path / "units" / "ollama.service").exists()
    assert not (tmp_path / "home" / ".local" / "ollama.homebase-download").exists()


async def test_without_a_published_checksum_it_says_so_and_installs(tmp_path, aiohttp_server, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    inst = make(tmp_path, await serve(aiohttp_server, redirect=False))
    _, events = await run_install(inst)
    verify = next(e for e in events if e["stage"] == "verify")
    assert verify["checked"] is False and "no published checksum" in verify["note"]


async def test_unsafe_or_broken_archives_install_nothing(tmp_path, aiohttp_server, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    for body, message in ((archive({"../escape": b"x", "bin/ollama": b"x"}), "couldn't be unpacked"),
                          (b"not zstd at all", "couldn't be unpacked"),
                          (archive({"README": b"x"}), "didn't contain bin/ollama")):
        inst = make(tmp_path, await serve(aiohttp_server, body=body, checksum=None, redirect=False))
        with pytest.raises(ollama_install.InstallError, match=message):
            await run_install(inst)
        assert not (tmp_path / "home" / ".local" / "ollama").exists()
        assert not (tmp_path / "home" / ".local" / "escape").exists()


async def test_it_reports_when_ollama_doesnt_answer(tmp_path, aiohttp_server, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)

    async def never():
        return None

    inst = make(tmp_path, await serve(aiohttp_server), probe=never, probe_wait=0)
    with pytest.raises(ollama_install.InstallError, match="systemctl --user status ollama.service"):
        await run_install(inst)


async def test_an_ollama_set_up_some_other_way_is_left_alone(tmp_path, aiohttp_server, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    inst = make(tmp_path, await serve(aiohttp_server))
    inst.unit_path.parent.mkdir(parents=True)
    inst.unit_path.write_text("[Service]\nExecStart=/somewhere/ollama serve\n")
    assert inst.state(ollama_present=False)["can_install"] is False
    for upgrade in (False, True):
        with pytest.raises(ollama_install.InstallError, match="outside homebase"):
            await run_install(inst, upgrade=upgrade)
    with pytest.raises(ollama_install.InstallError, match="Only an Ollama installed by homebase"):
        inst.uninstall()
    assert inst.unit_path.read_text().startswith("[Service]")
    # The folder alone (from a hand install) counts too.
    inst.unit_path.unlink()
    (tmp_path / "home" / ".local" / "ollama" / "bin").mkdir(parents=True)
    assert inst.managed() == "other"


async def test_uninstall_keeps_models_unless_asked(tmp_path, aiohttp_server, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    fake = FakeSystemd()
    inst = make(tmp_path, await serve(aiohttp_server), fake)
    await run_install(inst)
    inst.models.mkdir(parents=True)
    (inst.models / "blob").write_text("model")
    inst.uninstall()
    assert ("disable", "--now", "ollama.service") in fake.calls
    assert not inst.folder.exists() and not inst.unit_path.exists() and (inst.models / "blob").exists()
    await run_install(inst)
    inst.uninstall(delete_models=True)
    assert not inst.models.exists()


def test_where_it_cant_install_it_says_why(tmp_path, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    assert "Linux only" in make(tmp_path, system="Darwin").unsupported()
    assert "no Ollama build" in make(tmp_path, machine="riscv64").unsupported()
    assert "systemd user services" in make(tmp_path, fake=FakeSystemd(available=False)).unsupported()
    assert make(tmp_path).url == "http://127.0.0.1:9/x"
    real = ollama_install.Installer(home=tmp_path, units=tmp_path, systemctl=FakeSystemd(), machine="aarch64",
                                    system="Linux")
    assert real.url == "https://ollama.com/download/ollama-linux-arm64.tar.zst"
    state = make(tmp_path, system="Darwin").state(ollama_present=False)
    assert state["can_install"] is False and state["reason"]


def _origin(client) -> dict[str, str]:
    return {"Origin": str(client.make_url("/")).rstrip("/"), "Content-Type": "application/json"}


async def test_web_install_is_owner_only_and_streams_progress(tmp_path, aiohttp_server, aiohttp_client, config,
                                                              monkeypatch):
    from homebase import chatbot_setup

    monkeypatch.delenv("HOMEBASE_CONTAINER", raising=False)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:9")
    monkeypatch.setattr(chatbot_setup.shutil, "which", lambda _cmd: None)
    url = await serve(aiohttp_server)
    app = make_app(config)
    app[ollama_web.INSTALLER] = lambda: make(tmp_path, url)
    client = await aiohttp_client(app)
    await signup(client, "owner", "1111")

    status = await (await client.get("/api/chat/setup/status")).json()
    assert status["ollama"]["manage"]["can_install"] is True

    info = await (await client.get("/api/ollama/install")).json()
    assert info["size"] == len(GOOD)
    assert (await client.post("/api/ollama/install", json={})).status == 403  # no Origin
    resp = await client.post("/api/ollama/install", json={}, headers=_origin(client))
    events = [json.loads(line) for line in (await resp.text()).splitlines()]
    assert resp.status == 200 and events[-1] == {"stage": "done", "version": "9.9.9"}
    again = await client.post("/api/ollama/install", json={}, headers=_origin(client))
    assert json.loads((await again.text()).splitlines()[-1])["stage"] == "error"

    status = await (await client.get("/api/chat/setup/status")).json()
    assert status["ollama"]["manage"]["can_upgrade"] is True

    app[AUTH].create_user("helper", password_for("2222"), admin=True)
    await client.post("/api/logout", headers=_origin(client), json={})
    assert (await login(client, "helper", "2222")).status == 200
    assert (await client.get("/api/ollama/install")).status == 403
    assert (await client.post("/api/ollama/uninstall", json={}, headers=_origin(client))).status == 403
    assert (tmp_path / "home" / ".local" / "ollama" / "bin" / "ollama").exists()

    await client.post("/api/logout", headers=_origin(client), json={})
    await login(client, "owner", "1111")
    removed = await client.post("/api/ollama/uninstall", json={"delete_models": False}, headers=_origin(client))
    assert (await removed.json()) == {"ok": True, "deleted_models": False}


async def test_chat_widget_has_the_install_controls(config, aiohttp_client):
    client = await aiohttp_client(make_app(config))
    js = await (await client.get("/static/chat_widget.js")).text()
    for needle in ("Install Ollama", "/api/ollama/install", "/api/ollama/uninstall", "Upgrade Ollama",
                   "Download and install", "formatBytes(info.size)"):
        assert needle in js
