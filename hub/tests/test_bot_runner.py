from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from homebase import bot_runner as runner
from homebase import bots


def test_child_argv_per_adapter_and_mcp_socket_override():
    # Codex requires --no-daemon and receives a validated TOML -c socket override when socket_path is set.
    assert runner.child_argv("codex") == ["codex", "--no-daemon"]
    assert runner.child_argv(
        "codex",
        socket_path="/run/homebase/mcp.sock",
    ) == [
        "codex",
        "--no-daemon",
        "-c",
        'mcp_servers.homebase.env.HOMEBASE_MCP_SOCKET="/run/homebase/mcp.sock"',
    ]
    assert runner.child_argv(
        "codex",
        socket_path="/run/study-hub/rehearsal.sock",
        mcp_server="studyhub-notes",
        socket_env="STUDYHUB_MCP_SOCKET",
    ) == [
        "codex",
        "--no-daemon",
        "-c",
        'mcp_servers.studyhub-notes.env.STUDYHUB_MCP_SOCKET="/run/study-hub/rehearsal.sock"',
    ]

    # Antigravity (agy) stays alive in a tmux PTY with plain `agy` and inherits socket env vars.
    agy = runner.child_argv("antigravity", socket_path="/run/study-hub/rehearsal.sock")
    assert agy[:2] == ["agy", "--settings"] and len(agy) == 3
    assert json.loads(agy[2]) == {"permissions": {"allow": [
        f"mcp(homebase/{tool})" for tool in runner.AGY_TOOLS]}}
    assert runner.child_argv("claude", socket_path="/run/study-hub/mcp.sock") == ["claude"]
    assert runner.child_argv("grok", socket_path="/run/homebase/mcp.sock") == ["grok"]

    with pytest.raises(ValueError):
        runner.child_argv("remote")


def test_build_child_env_strips_tmux_and_propagates_socket_env():
    env = runner.build_child_env(
        {
            "PATH": "/usr/bin:/bin",
            "TMUX": "/tmp/tmux-1000/default,123,0",
            "HOMEBASE_MCP_SOCKET": "/run/study-hub/rehearsal.sock",
            "HOMEBASE_MCP_SERVER": "studyhub-notes",
            "HOMEBASE_MCP_SOCKET_ENV": "STUDYHUB_MCP_SOCKET",
        }
    )
    assert "TMUX" not in env
    assert env["HOMEBASE_MCP_SOCKET"] == "/run/study-hub/rehearsal.sock"
    assert env["STUDYHUB_MCP_SOCKET"] == "/run/study-hub/rehearsal.sock"


@pytest.mark.parametrize(
    "bad_socket",
    [
        "relative/mcp.sock",
        "/run/study-hub/../etc/passwd",
        '/run/study-hub/mcp.sock" ; id',
        "/run/study-hub/mcp.sock\nExecStart=/bin/sh",
        "/run/study-hub/rehearsal sock",
        "/run/%i/mcp.sock",
    ],
)
def test_unsafe_socket_paths_are_refused(bad_socket):
    with pytest.raises(ValueError, match="socket"):
        runner.child_argv("codex", socket_path=bad_socket)
    with pytest.raises(ValueError, match="socket"):
        runner.build_child_env({"HOMEBASE_MCP_SOCKET": bad_socket})


@pytest.mark.parametrize("bad_server", ["", "bad server", "a.b", 'x";id', "../evil", "-leading"])
def test_unsafe_mcp_server_names_are_refused(bad_server):
    with pytest.raises(ValueError, match="MCP server"):
        runner.child_argv("codex", socket_path="/run/homebase/mcp.sock", mcp_server=bad_server)


@pytest.mark.parametrize("bad_env", ["", "lowercase", "BAD-VAR", "A B", "1STARTS_DIGIT", "FOO=BAR"])
def test_unsafe_socket_env_names_are_refused(bad_env):
    with pytest.raises(ValueError, match="environment variable"):
        runner.child_argv("codex", socket_path="/run/homebase/mcp.sock", socket_env=bad_env)


def test_service_unit_renders_readable_python_exec_and_socket_overrides():
    row = {"handle": "codexbot", "profile": "codex-jakpc", "adapter": "codex", "mode": "always-on", "uid": 23001}
    cfg = {"agents": [{"name": "codex", "uid": 23001, "proxy_port": 3103}], "approverd": {"enabled": True}}

    # Public defaults: stdlib bot_runner.py under /usr/local/libexec + homebase_agents/guard.
    public_unit = bots.service_unit(row, cfg)
    assert "ExecStart=/usr/bin/python3 -I /usr/local/libexec/homebase-bot.py --continuous /home/agent-codex/.local/share/homebase/runner" in public_unit
    assert "ExecStartPre=+/usr/sbin/nft list chain inet homebase_agents guard" in public_unit
    assert "Environment=HOMEBASE_MCP_SOCKET=/run/homebase/mcp.sock" in public_unit
    assert "Environment=HOMEBASE_MCP_SERVER=homebase" in public_unit
    assert "Environment=HOMEBASE_MCP_SOCKET_ENV=HOMEBASE_MCP_SOCKET" in public_unit
    assert "STUDYHUB_MCP_SOCKET" not in public_unit

    # Custom socket + bridge env + compiled/wrapper binary path (non-.py).
    custom_unit = bots.service_unit(
        row,
        cfg,
        firewall="agents-firewall",
        proxy_service="egress-proxy",
        table="agents",
        executable="/usr/local/bin/homebase-bot",
        socket_path="/run/study-hub/rehearsal.sock",
        mcp_server="studyhub-notes",
        socket_env="STUDYHUB_MCP_SOCKET",
    )
    assert "ExecStart=/usr/local/bin/homebase-bot --continuous /home/agent-codex/.local/share/homebase/runner" in custom_unit
    assert "ExecStartPre=+/usr/sbin/nft list chain inet agents guard" in custom_unit
    assert "Environment=HOMEBASE_MCP_SOCKET=/run/study-hub/rehearsal.sock" in custom_unit
    assert "Environment=STUDYHUB_MCP_SOCKET=/run/study-hub/rehearsal.sock" in custom_unit
    assert "Environment=HOMEBASE_MCP_SERVER=studyhub-notes" in custom_unit
    assert "Environment=HOMEBASE_MCP_SOCKET_ENV=STUDYHUB_MCP_SOCKET" in custom_unit

    # Unsafe unit inputs are rejected.
    for kwargs in (
        {"executable": "relative/homebase-bot.py"},
        {"executable": "/opt/homebase/bot.py --extra"},
        {"executable": "/usr/local/libexec/../etc/passwd"},
        {"socket_path": "/run/study-hub/bad\nExecStart=/bin/sh"},
        {"firewall": "bad unit"},
        {"table": "agents; flush ruleset"},
        {"chain": "guard; drop"},
        {"mcp_server": "bad.server"},
        {"socket_env": "bad_env"},
    ):
        with pytest.raises(ValueError):
            bots.service_unit(row, cfg, **kwargs)


def test_child_entrypoint_passes_validated_argv_and_env_to_cli(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture = tmp_path / "captured.json"

    stub_script = (
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(capture)!r}, 'w') as fh:\n"
        "    json.dump({'argv': sys.argv, 'studyhub': os.environ.get('STUDYHUB_MCP_SOCKET'), "
        "'homebase': os.environ.get('HOMEBASE_MCP_SOCKET')}, fh)\n"
        "sys.exit(0)\n"
    )
    for prog in ("codex", "agy"):
        p = bin_dir / prog
        p.write_text(stub_script, encoding="utf-8")
        p.chmod(0o755)

    runner_file = Path(runner.__file__).resolve()
    base_env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOMEBASE_MCP_SOCKET": "/run/study-hub/rehearsal.sock",
        "HOMEBASE_MCP_SERVER": "studyhub-notes",
        "HOMEBASE_MCP_SOCKET_ENV": "STUDYHUB_MCP_SOCKET",
    }

    # 1. codex receives --no-daemon + -c mcp_servers.studyhub-notes.env.STUDYHUB_MCP_SOCKET="..."
    status_codex = tmp_path / "codex.exit"
    done_codex = subprocess.run(
        [sys.executable, "-I", str(runner_file), "--child", "codex", str(status_codex)],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done_codex.returncode == 0
    assert status_codex.read_text() == "0"
    got_codex = json.loads(capture.read_text())
    assert got_codex["argv"][1:] == [
        "--no-daemon",
        "-c",
        'mcp_servers.studyhub-notes.env.STUDYHUB_MCP_SOCKET="/run/study-hub/rehearsal.sock"',
    ]
    assert got_codex["studyhub"] == "/run/study-hub/rehearsal.sock"
    assert got_codex["homebase"] == "/run/study-hub/rehearsal.sock"

    # 2. antigravity invokes plain `agy` and inherits STUDYHUB_MCP_SOCKET + HOMEBASE_MCP_SOCKET.
    status_agy = tmp_path / "agy.exit"
    done_agy = subprocess.run(
        [sys.executable, "-I", str(runner_file), "--child", "antigravity", str(status_agy)],
        env=base_env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done_agy.returncode == 0
    assert status_agy.read_text() == "0"
    got_agy = json.loads(capture.read_text())
    assert got_agy["argv"][1] == "--settings" and len(got_agy["argv"]) == 3
    settings = json.loads(got_agy["argv"][2])
    assert "mcp(studyhub-notes/receive_channel)" in settings["permissions"]["allow"]
    assert settings["trustedWorkspaces"] == [str(tmp_path)]
    assert got_agy["studyhub"] == "/run/study-hub/rehearsal.sock"
    assert got_agy["homebase"] == "/run/study-hub/rehearsal.sock"

    # 3. Unknown adapter is refused.
    bad = subprocess.run(
        [sys.executable, "-I", str(runner_file), "--child", "sh", str(tmp_path / "bad.exit")],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0


def test_command_enforces_account_and_returns_argv(monkeypatch):
    uid = os.getuid()
    row = dict(handle="worker", profile="worker", adapter="codex", uid=uid, mode="always-on")
    monkeypatch.setattr(runner.pwd, "getpwuid", lambda _: SimpleNamespace(pw_name="agent-codex"))
    got = runner.command(
        row,
        True,
        socket_path="/run/homebase/mcp.sock",
        mcp_server="homebase",
        socket_env="HOMEBASE_MCP_SOCKET",
    )
    assert got == [
        "codex",
        "--no-daemon",
        "-c",
        'mcp_servers.homebase.env.HOMEBASE_MCP_SOCKET="/run/homebase/mcp.sock"',
    ]


def test_pending_reports_paused_mailbox(monkeypatch):
    replies = {
        "tools/list": {"tools": [{"name": "check_notifications"}, {"name": "receive_channel"}]},
        "check_notifications": {"content": [{"text": json.dumps({"thread_ids": [7]})}]},
        "receive_channel": {"isError": True, "content": [{"text": runner.PAUSED}]},
    }

    class Conn:
        def __init__(self, host):
            self.sock = None
        def request(self, method, path, body, headers):
            msg = json.loads(body)
            self.key = msg["params"].get("name") or msg["method"]
        def getresponse(self):
            payload = json.dumps({"result": replies[self.key]}).encode()
            return SimpleNamespace(status=200, read=lambda n: payload)
        def close(self):
            pass

    class Sock:
        def __init__(self, *a):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def settimeout(self, t):
            pass
        def connect(self, path):
            pass

    monkeypatch.setattr(runner.http.client, "HTTPConnection", Conn)
    monkeypatch.setattr(runner.socket, "socket", Sock)
    assert runner.pending("/run/homebase/mcp.sock") == {"threads": [7], "messages": [], "state": "paused"}
    replies["receive_channel"] = {"isError": True, "content": [{"text": "Something else."}]}
    import pytest as _pytest
    with _pytest.raises(ValueError):
        runner.pending("/run/homebase/mcp.sock")
