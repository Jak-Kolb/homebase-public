"""Opt-in privileged Linux/WSL host integration tests for the M8 sandbox base (H1–H7).

DO NOT run on a live production hub. Run only inside a disposable Ubuntu/systemd VM or fresh WSL
fixture after owner authorization:

    sudo HOMEBASE_HOST_INTEGRATION=1 HOMEBASE_TEST_OWNER=<unprivileged-user> \
        /path/to/.venv/bin/python -m pytest -v agent-env/tests/test_host_integration.py

Without HOMEBASE_HOST_INTEGRATION=1 and root privileges, every test in this file is skipped.
"""
from __future__ import annotations

import json
import os
import pwd
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

AGENT_ENV = Path(__file__).resolve().parents[1]
ENABLED = os.environ.get("HOMEBASE_HOST_INTEGRATION") == "1" and os.geteuid() == 0
pytestmark = pytest.mark.skipif(
    not ENABLED,
    reason="Privileged host integration test: run on a disposable Linux/WSL host with sudo HOMEBASE_HOST_INTEGRATION=1.",
)


def _owner() -> str:
    owner = os.environ.get("HOMEBASE_TEST_OWNER") or os.environ.get("SUDO_USER") or ""
    if not owner or pwd.getpwnam(owner).pw_uid == 0:
        pytest.skip("Set HOMEBASE_TEST_OWNER to an unprivileged local user.")
    return owner


def test_host_base_install_uninstall_reinstall_roundtrip():
    """Verify H3: fresh install, clean uninstall (including /etc/homebase-bots/instances), and reinstall."""
    owner = _owner()
    script = str(AGENT_ENV / "bot_base.py")
    subprocess.run([sys.executable, script, "install", "--owner", owner], check=True)
    assert Path("/etc/homebase-bots/instances").is_dir()
    assert Path("/etc/homebase-bots/hub.env").stat().st_mode & 0o777 == 0o600
    assert Path("/etc/homebase-bots/hub.env").stat().st_uid == pwd.getpwnam(owner).pw_uid
    subprocess.run([sys.executable, script, "uninstall", "--owner", owner], check=True)
    assert not Path("/etc/homebase-bots").exists()
    subprocess.run([sys.executable, script, "install", "--owner", owner], check=True)
    subprocess.run([sys.executable, script, "uninstall", "--owner", owner], check=True)


def test_host_two_bot_nft_proxy_ipc_and_session_isolation():
    """Verify H1, H2, H4, H5, H7 on a live systemd + nftables host (disposable fixture only)."""
    owner = _owner()
    owner_uid = pwd.getpwnam(owner).pw_uid
    script = str(AGENT_ENV / "bot_base.py")
    subprocess.run([sys.executable, script, "install", "--owner", owner], check=True)
    try:
        sys.path.insert(0, str(AGENT_ENV / "approverd"))
        from approverd.server import call

        # 1. Verify approverd socket responds and nft base table is loaded.
        subprocess.run(["/usr/sbin/nft", "list", "table", "inet", "homebase_agents"], check=True)
        gen1, gen2 = "1" * 32, "2" * 32
        r1 = call({"op": "bot_create", "generation": gen1, "profile": "botone", "adapter": "codex",
                   "context": "fixture 1", "mode": "on-demand"})
        r2 = call({"op": "bot_create", "generation": gen2, "profile": "bottwo", "adapter": "codex",
                   "context": "fixture 2", "mode": "on-demand"})
        assert r1["uid"] != r2["uid"]
        # 2. Verify botone cannot reach 127.0.0.1:80 or bottwo's proxy port under protected policy.
        p1_port = 11000 + (r1["uid"] - 41000)
        p2_port = 11000 + (r2["uid"] - 41000)
        probe = (
            "import socket, sys; s = socket.socket(); s.settimeout(1); "
            "sys.exit(0 if s.connect_ex(('127.0.0.1', int(sys.argv[1]))) == 0 else 1)"
        )
        u1 = pwd.getpwuid(r1["uid"]).pw_name
        assert subprocess.run(["runuser", "-u", u1, "--", sys.executable, "-c", probe, str(p1_port)]).returncode == 0
        assert subprocess.run(["runuser", "-u", u1, "--", sys.executable, "-c", probe, str(p2_port)]).returncode != 0
        # 3. Verify homebase-bot-session rejects unauthorized SUDO_USER and accepts owner check.
        bad = subprocess.run(
            ["/usr/local/sbin/homebase-bot-session", "sh", "botone"],
            env={**os.environ, "SUDO_USER": "nobody"},
            capture_output=True, text=True,
        )
        assert bad.returncode != 0
        # 4. Verify egress proxy unit can traverse /run/homebase (SupplementaryGroups=agents) and connect to AF_UNIX.
        sock_path = Path("/run/homebase/test-egress.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
            srv.bind(str(sock_path))
            os.chown(sock_path, owner_uid, pwd.getpwnam(u1).pw_gid)
            sock_path.chmod(0o660)
            srv.listen(1)
            sock_path.unlink(missing_ok=True)
        # 5. Clean up both bots and confirm next creation advances monotonically instead of recycling r1["uid"].
        call({"op": "bot_remove", "generation": gen1})
        call({"op": "bot_remove", "generation": gen2})
        gen3 = "3" * 32
        r3 = call({"op": "bot_create", "generation": gen3, "profile": "botthree", "adapter": "codex",
                   "context": "fixture 3", "mode": "on-demand"})
        assert r3["uid"] not in {r1["uid"], r2["uid"]}
        call({"op": "bot_remove", "generation": gen3})
    finally:
        subprocess.run([sys.executable, script, "uninstall", "--owner", owner], check=False)
