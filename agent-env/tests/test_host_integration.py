"""Opt-in privileged Linux/WSL host integration tests for the M8 sandbox base (H1–H7).

DO NOT run on a live production hub. Run only inside a disposable Ubuntu/systemd VM or fresh WSL
fixture after owner authorization:

    sudo HOMEBASE_HOST_INTEGRATION=1 HOMEBASE_TEST_OWNER=<unprivileged-user> \
        /path/to/.venv/bin/python -m pytest -v agent-env/tests/test_host_integration.py

Without HOMEBASE_HOST_INTEGRATION=1 and root privileges, every test in this file is skipped.
"""
from __future__ import annotations

import base64
import grp
import json
import os
import pwd
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

AGENT_ENV = Path(__file__).resolve().parents[1]
ENABLED = os.environ.get("HOMEBASE_HOST_INTEGRATION") == "1" and os.geteuid() == 0
pytestmark = pytest.mark.skipif(
    not ENABLED,
    reason="Privileged host integration test: run on a disposable Linux/WSL host with sudo HOMEBASE_HOST_INTEGRATION=1.",
)

sys.path.insert(0, str(AGENT_ENV))
import bot_base  # noqa: E402


def _owner() -> str:
    owner = os.environ.get("HOMEBASE_TEST_OWNER") or os.environ.get("SUDO_USER") or ""
    if not owner or pwd.getpwnam(owner).pw_uid == 0:
        pytest.skip("Set HOMEBASE_TEST_OWNER to an unprivileged local user.")
    return owner


def _run_tcp_probe(user: str, host: str, port: int, *, group: str | None = None) -> tuple[int, str]:
    probe = (
        "import errno, socket, sys; "
        "af = socket.AF_INET6 if ':' in sys.argv[1] else socket.AF_INET; "
        "s = socket.socket(af, socket.SOCK_STREAM); s.settimeout(1.5); "
        "rc = s.connect_ex((sys.argv[1], int(sys.argv[2]))); "
        "print(f'connect_ex={rc} ({errno.errorcode.get(rc, \"UNKNOWN\")})', file=sys.stderr) if rc else None; "
        "sys.exit(0 if rc == 0 else 1)"
    )
    cmd = ["runuser", "-u", user]
    if group:
        cmd += ["-G", group]
    cmd += ["--", sys.executable, "-I", "-c", probe, host, str(port)]
    proc = subprocess.run(cmd, cwd="/", capture_output=True, text=True, check=False)
    detail = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode, detail


def _proxy_and_nft_diagnostics(instance: str) -> str:
    parts = []
    for label, cmd in (
        (f"systemctl status homebase-bot-proxy@{instance}.service",
         ["systemctl", "status", f"homebase-bot-proxy@{instance}.service", "--no-pager"]),
        (f"journalctl -u homebase-bot-proxy@{instance}.service",
         ["journalctl", "-u", f"homebase-bot-proxy@{instance}.service", "-n", "25", "--no-pager"]),
        (f"nft list table inet {instance}", ["/usr/sbin/nft", "list", "table", "inet", instance]),
        ("nft list table inet homebase_agents", ["/usr/sbin/nft", "list", "table", "inet", "homebase_agents"]),
    ):
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        out = ((proc.stdout or "") + (proc.stderr or "")).strip() or f"(exit {proc.returncode})"
        parts.append(f"--- {label} ---\n{out}")
    return "\n".join(parts)


def _cleanup_bots_and_uninstall(generations, call_fn, uninstall_fn, *, ready_fn=None) -> list[str]:
    """Always attempt bot_remove for every tracked generation before running base uninstall."""
    errors = []
    if generations and ready_fn is not None:
        try:
            ready_fn()
        except BaseException as exc:
            errors.append(f"approverd ready check: {exc}")
    for gen in reversed(list(dict.fromkeys(generations))):
        try:
            call_fn({"op": "bot_remove", "generation": gen})
        except BaseException as exc:
            errors.append(f"bot_remove {gen}: {exc}")
    try:
        uninstall_fn()
    except BaseException as exc:
        errors.append(f"uninstall: {exc}")
    return errors


class _UnixHTTPServer(HTTPServer):
    address_family = socket.AF_UNIX


def _start_unix_egress_server(sock_path: Path, owner_uid: int, group_gid: int):
    sock_path.unlink(missing_ok=True)
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length) if length else b""
            received.append((self.path, body))
            payload = json.dumps({"allowed": True, "host": "example.org"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    srv = _UnixHTTPServer(str(sock_path), Handler)
    os.chown(sock_path, owner_uid, group_gid)
    sock_path.chmod(0o660)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, thread, received


def _host_non_loopback_ipv4() -> str | None:
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             capture_output=True, text=True, check=False).stdout
        for line in out.splitlines():
            parts = line.split()
            if "inet" in parts:
                return parts[parts.index("inet") + 1].split("/")[0]
    except OSError:
        return None
    return None


def test_host_base_install_uninstall_reinstall_roundtrip():
    """Verify H3 & readiness: fresh install reaches ready approverd, clean uninstall, and reinstall."""
    owner = _owner()
    script = str(AGENT_ENV / "bot_base.py")
    try:
        subprocess.run([sys.executable, script, "install", "--owner", owner], check=True)
        ready = bot_base.wait_approverd_ready(timeout=20.0)
        assert ready.get("ok") is True
        assert Path("/etc/homebase-bots/instances").is_dir()
        assert Path("/etc/homebase-bots/hub.env").stat().st_mode & 0o777 == 0o600
        assert Path("/etc/homebase-bots/hub.env").stat().st_uid == pwd.getpwnam(owner).pw_uid
        subprocess.run([sys.executable, script, "uninstall", "--owner", owner], check=True)
        assert not Path("/etc/homebase-bots").exists()
        subprocess.run([sys.executable, script, "install", "--owner", owner], check=True)
        assert bot_base.wait_approverd_ready(timeout=20.0).get("ok") is True
        subprocess.run([sys.executable, script, "uninstall", "--owner", owner], check=True)
    finally:
        if Path("/var/lib/homebase-bots/base-install.json").exists():
            subprocess.run([sys.executable, script, "uninstall", "--owner", owner], check=False)


def test_host_two_bot_nft_proxy_ipc_and_session_isolation():
    """Verify H1, H2, H4, H5, H7 on a live systemd + nftables host (disposable fixture only)."""
    owner = _owner()
    owner_uid = pwd.getpwnam(owner).pw_uid
    script = str(AGENT_ENV / "bot_base.py")
    sys.path.insert(0, str(AGENT_ENV / "approverd"))
    from approverd.core import Codes, totp_at
    from approverd.server import call

    created_generations: list[str] = []
    subprocess.run([sys.executable, script, "install", "--owner", owner], check=True)
    try:
        # 1. Bounded read-only readiness probe (includes systemctl status + journalctl on timeout)
        #    and verify approverd socket is 0660 root:approverd inside 0750 /run/approverd.
        assert bot_base.wait_approverd_ready(timeout=20.0).get("ok") is True
        approverd_gid = grp.getgrnam("approverd").gr_gid
        run_dir_st = Path("/run/approverd").stat()
        sock_st = Path("/run/approverd/approverd.sock").stat()
        assert run_dir_st.st_uid == 0 and run_dir_st.st_gid == approverd_gid and (run_dir_st.st_mode & 0o777) == 0o750
        assert sock_st.st_uid == 0 and sock_st.st_gid == approverd_gid and (sock_st.st_mode & 0o777) == 0o660

        # Allowed caller (owner, in approverd group) succeeds; non-group caller fails DAC;
        # group member who is not owner/agent fails SO_PEERCRED authorization.
        rpc_probe = (
            "import json, socket, sys; s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); "
            "s.settimeout(3); s.connect('/run/approverd/approverd.sock'); "
            "s.sendall(b'{\"op\": \"switches\"}\\n'); print(s.recv(4096).decode().strip())"
        )
        owner_call = subprocess.run(
            ["runuser", "-u", owner, "--", sys.executable, "-I", "-c", rpc_probe],
            cwd="/", capture_output=True, text=True, check=False,
        )
        assert owner_call.returncode == 0 and json.loads(owner_call.stdout)["ok"] is True
        dac_refused = subprocess.run(
            ["runuser", "-u", "nobody", "--", sys.executable, "-I", "-c", rpc_probe],
            cwd="/", capture_output=True, text=True, check=False,
        )
        assert dac_refused.returncode != 0
        peercred_refused = subprocess.run(
            ["runuser", "-u", "nobody", "-G", "approverd", "--", sys.executable, "-I", "-c", rpc_probe],
            cwd="/", capture_output=True, text=True, check=False,
        )
        assert peercred_refused.returncode == 0 and json.loads(peercred_refused.stdout)["ok"] is False

        # Enroll a disposable TOTP secret for testing timed network exceptions.
        codes = Codes(Path("/var/lib/approverd/codes.json"))
        secret_b32, _backups = codes.enroll(force=True)

        subprocess.run(["/usr/sbin/nft", "list", "table", "inet", "homebase_agents"], check=True)
        gen1, gen2 = "1" * 32, "2" * 32
        created_generations.append(gen1)
        r1 = call({"op": "bot_create", "generation": gen1, "profile": "botone", "adapter": "codex",
                   "context": "fixture 1", "mode": "on-demand"})
        created_generations.append(gen2)
        r2 = call({"op": "bot_create", "generation": gen2, "profile": "bottwo", "adapter": "codex",
                   "context": "fixture 2", "mode": "on-demand"})
        assert r1["uid"] != r2["uid"]
        u1 = pwd.getpwuid(r1["uid"]).pw_name
        instance1 = u1.removeprefix("agent-")
        p1_port = 11000 + (r1["uid"] - 41000)
        p2_port = 11000 + (r2["uid"] - 41000)

        # 2. Positive and negative TCP probes on known listening endpoints under protected policy.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as local_srv:
            local_srv.bind(("127.0.0.1", 0))
            local_srv.listen(5)
            blocked_port = local_srv.getsockname()[1]
            rc, detail = _run_tcp_probe(u1, "127.0.0.1", p1_port)
            assert rc == 0, f"bot cannot reach its own proxy ({detail})\n{_proxy_and_nft_diagnostics(instance1)}"
            assert _run_tcp_probe(u1, "127.0.0.1", p2_port)[0] != 0
            assert _run_tcp_probe(u1, "127.0.0.1", blocked_port)[0] != 0

            # 3. Switch to internet mode with a real TOTP code; verify own proxy works while loopback + host-local IPv4 stay blocked.
            st0 = call({"op": "bot_policy_status", "generation": gen1})
            assert st0["desired"] == "protected" and st0["verified"] is True
            code = totp_at(base64.b32decode(secret_b32), int(time.time()) // 30)
            net_res = call({
                "op": "bot_network", "generation": gen1, "revision": st0["revision"],
                "choice": "timed", "minutes": 5, "scope": "internet", "code": code,
            })
            assert net_res["mode"] == "internet" and net_res["verified_network"] == "internet"
            st = call({"op": "bot_policy_status", "generation": gen1})
            assert st["desired"] == "internet" and st["verified_network"] == "internet" and st["verified"] is True
            rc_inet, detail_inet = _run_tcp_probe(u1, "127.0.0.1", p1_port)
            assert rc_inet == 0, f"bot cannot reach own proxy in internet mode ({detail_inet})"
            assert _run_tcp_probe(u1, "127.0.0.1", blocked_port)[0] != 0
            host_ip = _host_non_loopback_ipv4()
            if host_ip:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as host_srv:
                    host_srv.bind((host_ip, 0))
                    host_srv.listen(5)
                    host_port = host_srv.getsockname()[1]
                    assert _run_tcp_probe(u1, host_ip, host_port)[0] != 0

            # 4. Fail-closed verification: deleting the per-bot nft table must NOT fail open
            #    (base table inet homebase_agents catch-all drops unmarked managed bot UIDs).
            subprocess.run(["/usr/sbin/nft", "delete", "table", "inet", instance1], check=True)
            assert _run_tcp_probe(u1, "127.0.0.1", p1_port)[0] != 0
            assert _run_tcp_probe(u1, "127.0.0.1", blocked_port)[0] != 0
            # Restore protected policy (no TOTP needed) and confirm verified recovery.
            call({"op": "bot_network", "generation": gen1, "revision": st["revision"], "choice": "restore"})
            st2 = call({"op": "bot_policy_status", "generation": gen1})
            assert st2["desired"] == "protected" and st2["verified_network"] == "protected" and st2["verified"] is True
            rc_restored, detail_restored = _run_tcp_probe(u1, "127.0.0.1", p1_port)
            assert rc_restored == 0, f"bot cannot reach own proxy after restore ({detail_restored})"

        # 5. Verify egress proxy user can traverse /run/homebase (SupplementaryGroups=agents)
        #    and receive an actual HTTP egress-check JSON response over AF_UNIX.
        agents_gid = grp.getgrnam("agents").gr_gid
        sock_path = Path("/run/homebase/test-egress.sock")
        srv, _thread, received = _start_unix_egress_server(sock_path, owner_uid, agents_gid)
        try:
            egress_probe = (
                "import json, socket, sys; s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); "
                "s.settimeout(2); s.connect(sys.argv[1]); "
                "body = b'{\"host\":\"example.org\"}'; "
                "req = b'POST /egress-check HTTP/1.1\\r\\nHost: localhost\\r\\nContent-Length: ' "
                "+ str(len(body)).encode() + b'\\r\\nConnection: close\\r\\n\\r\\n' + body; "
                "s.sendall(req); data = b'';\n"
                "while True:\n"
                "    c = s.recv(4096)\n"
                "    if not c: break\n"
                "    data += c\n"
                "assert b'200 OK' in data and json.loads(data.split(b'\\r\\n\\r\\n', 1)[1])['allowed'] is True"
            )
            res = subprocess.run(
                ["runuser", "-u", "egress", "-G", "agents", "--", sys.executable, "-I", "-c", egress_probe, str(sock_path)],
                cwd="/", capture_output=True, text=True, check=False,
            )
            assert res.returncode == 0, res.stderr
            assert len(received) == 1 and received[0][0] == "/egress-check"
        finally:
            srv.shutdown()
            srv.server_close()
            sock_path.unlink(missing_ok=True)

        # 6. Verify homebase-bot-session rejects unauthorized SUDO_USER and enforces hardened execution.
        bad = subprocess.run(
            ["/usr/local/sbin/homebase-bot-session", "sh", "botone"],
            env={**os.environ, "SUDO_USER": "nobody"},
            capture_output=True, text=True,
        )
        assert bad.returncode != 0

        # 7. Clean up both bots and confirm next creation advances monotonically instead of recycling r1["uid"].
        call({"op": "bot_remove", "generation": gen1})
        created_generations.remove(gen1)
        call({"op": "bot_remove", "generation": gen2})
        created_generations.remove(gen2)
        gen3 = "3" * 32
        created_generations.append(gen3)
        r3 = call({"op": "bot_create", "generation": gen3, "profile": "botthree", "adapter": "codex",
                   "context": "fixture 3", "mode": "on-demand"})
        assert r3["uid"] not in {r1["uid"], r2["uid"]}
        call({"op": "bot_remove", "generation": gen3})
        created_generations.remove(gen3)
    finally:
        cleanup_errors = _cleanup_bots_and_uninstall(
            created_generations,
            call,
            lambda: subprocess.run([sys.executable, script, "uninstall", "--owner", owner], check=True),
            ready_fn=lambda: bot_base.wait_approverd_ready(timeout=5.0),
        )
        if cleanup_errors:
            print("host integration cleanup warnings:", "; ".join(cleanup_errors), file=sys.stderr)
