"""Install Ollama for the Ask panel without root.

The official Linux build is downloaded over HTTPS, checked against the SHA-256 that Ollama
publishes with each release (when there is one), unpacked into ~/.local/ollama and run as the
systemd user service ollama.service on 127.0.0.1 only (Ollama has no authentication). Upgrade
downloads it again; uninstall removes the service and the folder, and the downloaded models only if
asked. Only an install this module made is ever upgraded or removed: an Ollama set up any other way
is detected and used as it is.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tarfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp

MARK = "# Written by homebase (Install Ollama)"
UNIT = "ollama.service"
DOWNLOAD_URL = "https://ollama.com/download/ollama-linux-{arch}.tar.zst"
LISTEN = "127.0.0.1:11434"
ARCHES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
# A release's checksums sit beside its files on GitHub: .../releases/download/<tag>/sha256sum.txt
_RELEASE_FILE = re.compile(r"^(?P<dir>/[^/]+/[^/]+/releases/download/[^/]+)/(?P<name>[^/]+)$")


class InstallError(Exception):
    pass


def unit_text(folder: Path) -> str:
    return f"""{MARK}; uninstall it from homebase's Ask panel.
[Unit]
Description=Ollama for homebase (local only)
After=network-online.target

[Service]
ExecStart={folder}/bin/ollama serve
Environment=OLLAMA_HOST={LISTEN}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    if not shutil.which("systemctl"):
        return subprocess.CompletedProcess(["systemctl", *args], 1, "", "systemctl not found")
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60,
                          check=False)


def _unpack(archive: Path, dest: Path) -> None:
    import zstandard

    with open(archive, "rb") as raw, zstandard.ZstdDecompressor().stream_reader(raw) as stream, \
            tarfile.open(fileobj=stream, mode="r|") as tar:
        tar.extractall(dest, filter="data")


class Installer:
    """Ollama in ~/.local/ollama with its user unit. Paths and side effects are swappable in tests."""

    def __init__(self, *, home: Path | None = None, units: Path | None = None,
                 systemctl: Callable[..., subprocess.CompletedProcess] | None = None,
                 machine: str | None = None, system: str | None = None, url: str | None = None,
                 probe: Callable[[], Awaitable[str | None]] | None = None, probe_wait: float = 30.0) -> None:
        from homebase.updater import unit_dir

        home = home or Path.home()
        self.folder = home / ".local" / "ollama"
        self.models = home / ".ollama" / "models"
        self.unit_path = (units or unit_dir()) / UNIT
        self.systemctl = systemctl or _systemctl
        self.arch = ARCHES.get((machine or platform.machine()).lower())
        self.system = (system or platform.system())
        self.url = url or (DOWNLOAD_URL.format(arch=self.arch) if self.arch else "")
        self.probe = probe
        self.probe_wait = probe_wait

    # ------------------------------------------------------------------ state

    def managed(self) -> str:
        try:
            text = self.unit_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return "other" if self.folder.exists() else ""
        except OSError:
            return "other"
        return "ours" if text.startswith(MARK) else "other"

    def unsupported(self) -> str:
        if self.system != "Linux":
            return "Installing Ollama from homebase works on Linux only. Get it from https://ollama.com/download."
        if not self.arch:
            return f"There is no Ollama build for this processor ({platform.machine()})."
        if os.environ.get("HOMEBASE_CONTAINER") == "1":
            return "homebase runs in a container here; install Ollama on the host instead."
        if self.systemctl("show-environment").returncode != 0:
            return ("Installing Ollama here needs systemd user services. Install it yourself from "
                    "https://ollama.com/download, then come back.")
        return ""

    def state(self, *, ollama_present: bool) -> dict[str, Any]:
        """For the Ask wizard. ollama_present: Ollama is on PATH or answering already."""
        reason = self.unsupported()
        managed = self.managed()
        return {
            "supported": not reason,
            "reason": reason,
            "managed": managed,
            "can_install": not reason and not managed and not ollama_present,
            "can_upgrade": not reason and managed == "ours",
            "folder": str(self.folder),
            "models": str(self.models),
            "system_command": "curl -fsSL https://ollama.com/install.sh | sh",
        }

    # ------------------------------------------------------------------ install

    async def info(self, session: aiohttp.ClientSession) -> dict[str, Any]:
        """What will be downloaded, and how big it is, before anything is."""
        reason = self.unsupported()
        if reason:
            raise InstallError(reason)
        size = None
        try:
            async with session.head(self.url, allow_redirects=True,
                                    timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status == 200 and resp.headers.get("Content-Length", "").isdigit():
                    size = int(resp.headers["Content-Length"])
        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
            raise InstallError(f"Couldn't reach {urlparse(self.url).hostname}: {exc.__class__.__name__}") from None
        return {"url": self.url, "size": size, "folder": str(self.folder), "models": str(self.models)}

    async def _checksum(self, session: aiohttp.ClientSession, chain: list[str]) -> str | None:
        """The published SHA-256 for the file, found from the GitHub release URL somewhere in the
        redirect chain (the last hop is a signed asset URL that doesn't name the release)."""
        for url in chain:
            parsed = urlparse(url)
            match = _RELEASE_FILE.match(parsed.path)
            if match:
                break
        else:
            return None
        sums = parsed._replace(path=match["dir"] + "/sha256sum.txt", query="").geturl()
        try:
            async with session.get(sums, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status != 200:
                    return None
                text = await resp.text()
        except (TimeoutError, aiohttp.ClientError, OSError):
            return None
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].lstrip("*").removeprefix("./") == match["name"]:
                return parts[0].lower()
        return None

    async def install(self, session: aiohttp.ClientSession,
                      progress: Callable[[dict[str, Any]], Awaitable[None]], *, upgrade: bool = False) -> str:
        reason = self.unsupported()
        if reason:
            raise InstallError(reason)
        managed = self.managed()
        if managed == "other":
            raise InstallError(f"Ollama in {self.folder} (or its {UNIT}) was set up outside homebase; "
                               "homebase leaves it alone.")
        if upgrade and managed != "ours":
            raise InstallError("There is no Ollama installed by homebase to upgrade.")
        if not upgrade and managed == "ours":
            raise InstallError("Ollama is already installed by homebase; use Upgrade.")
        work = self.folder.with_name("ollama.homebase-download")
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            archive = work / "ollama.tar.zst"
            digest = hashlib.sha256()
            async with session.get(self.url, timeout=aiohttp.ClientTimeout(total=None, sock_read=120)) as resp:
                if resp.status != 200:
                    raise InstallError(f"The download failed ({resp.status}).")
                total = resp.content_length
                done = 0
                last = -1
                out = await asyncio.to_thread(archive.open, "wb")
                try:
                    async for chunk in resp.content.iter_chunked(1 << 20):
                        await asyncio.to_thread(out.write, chunk)
                        digest.update(chunk)
                        done += len(chunk)
                        percent = int(100 * done / total) if total else None
                        if percent != last:
                            last = percent
                            await progress({"stage": "download", "completed": done, "total": total,
                                            "percent": percent})
                finally:
                    out.close()
                chain = [str(hop.url) for hop in resp.history] + [str(resp.url)]
            expected = await self._checksum(session, chain)
            if expected and expected != digest.hexdigest():
                raise InstallError("The download doesn't match Ollama's published checksum; nothing was installed.")
            await progress({"stage": "verify", "checked": bool(expected),
                            "note": "matches Ollama's published SHA-256" if expected
                            else "no published checksum found for this file (downloaded over HTTPS)"})
            await progress({"stage": "unpack"})
            unpacked = work / "ollama"
            import zstandard

            try:
                await asyncio.to_thread(_unpack, archive, unpacked)
            except (tarfile.TarError, zstandard.ZstdError, EOFError) as exc:
                raise InstallError(f"The download couldn't be unpacked ({exc.__class__.__name__}); "
                                   "nothing was installed.") from None
            if not (unpacked / "bin" / "ollama").is_file():
                raise InstallError("The download didn't contain bin/ollama; nothing was installed.")
            await progress({"stage": "service"})
            if upgrade:
                self.systemctl("stop", UNIT)
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder.parent.mkdir(parents=True, exist_ok=True)
            unpacked.rename(self.folder)
            self.unit_path.parent.mkdir(parents=True, exist_ok=True)
            self.unit_path.write_text(unit_text(self.folder), encoding="utf-8")
            for args in (("daemon-reload",), ("enable", UNIT), ("restart", UNIT)):
                if self.systemctl(*args).returncode != 0:
                    raise InstallError(f"systemctl --user {' '.join(args)} failed")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        version = await self._wait_until_up(session)
        await progress({"stage": "done", "version": version})
        return version

    async def _wait_until_up(self, session: aiohttp.ClientSession) -> str:
        probe = self.probe or (lambda: _version(session))
        loop = asyncio.get_running_loop()
        end = loop.time() + self.probe_wait
        while True:
            version = await probe()
            if version is not None:
                return version
            if loop.time() >= end:
                raise InstallError(f"Ollama was installed but didn't answer on {LISTEN}. "
                                   f"Check: systemctl --user status {UNIT}")
            await asyncio.sleep(1)

    # ------------------------------------------------------------------ uninstall

    def uninstall(self, *, delete_models: bool = False) -> None:
        if self.managed() != "ours":
            raise InstallError("Only an Ollama installed by homebase can be removed here.")
        self.systemctl("disable", "--now", UNIT)
        self.unit_path.unlink(missing_ok=True)
        self.systemctl("daemon-reload")
        shutil.rmtree(self.folder, ignore_errors=True)
        if delete_models:
            shutil.rmtree(self.models, ignore_errors=True)


async def _version(session: aiohttp.ClientSession) -> str | None:
    try:
        async with session.get(f"http://{LISTEN}/api/version", timeout=aiohttp.ClientTimeout(total=2)) as resp:
            if resp.status == 200:
                data = json.loads(await resp.text())
                return str(data.get("version") or "unknown")
    except (TimeoutError, aiohttp.ClientError, OSError, ValueError):
        pass
    return None
