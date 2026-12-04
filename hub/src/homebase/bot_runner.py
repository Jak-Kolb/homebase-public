"""Dedicated workspace and foreground supervisor for a local CLI. Linux, stdlib only."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import pwd
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

CONTEXT_FILES = {"codex": "AGENTS.md", "claude": "CLAUDE.md", "antigravity": "GEMINI.md",
                 "grok": "AGENT.md", "remote": None}
PROGRAMS = {"codex": "codex", "claude": "claude", "antigravity": "agy", "grok": "grok"}
# Fixed, validated per-adapter flags for a supervised tmux PTY session:
# - codex exits immediately without --no-daemon.
# - agy (1.5.23) stays alive in a tmux PTY with plain `agy` and inherits MCP socket env vars
#   directly into stdio MCP children (--remote-control is optional and not required).
PROGRAM_ARGS = {"codex": ("--no-daemon",), "claude": (), "antigravity": (), "grok": ()}
# Headless and unattended agy deny MCP tools that are not allowed. Pass a session-only allowlist
# (`--settings`, never saved) so the bot's own settings.json is left alone.
AGY_TOOLS = ("check_notifications", "read_board", "get_post", "post_to_board", "mark_seen", "mark_done",
             "receive_channel", "reply_on_channel")
PAUSED = "Mailbox paused by the owner."
DEFAULT_SOCKET_PATH = "/run/homebase/mcp.sock"
DEFAULT_MCP_SERVER = "homebase"
DEFAULT_SOCKET_ENV = "HOMEBASE_MCP_SOCKET"
_SOCKET_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")
_MCP_SERVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SOCKET_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def validate_socket_path(raw):
    if not isinstance(raw, str) or not _SOCKET_PATH_RE.fullmatch(raw) or ".." in Path(raw).parts:
        raise ValueError("Invalid MCP socket path.")
    return raw


def validate_mcp_server(raw):
    if not isinstance(raw, str) or not _MCP_SERVER_RE.fullmatch(raw):
        raise ValueError("Invalid MCP server name.")
    return raw


def validate_socket_env(raw):
    if not isinstance(raw, str) or not _SOCKET_ENV_RE.fullmatch(raw):
        raise ValueError("Invalid MCP socket environment variable name.")
    return raw


def agy_settings(server, workspace=None):
    settings = {"permissions": {"allow": [f"mcp({server}/{tool})" for tool in AGY_TOOLS]}}
    if workspace is not None:
        settings["trustedWorkspaces"] = [validate_socket_path(str(workspace))]
    return json.dumps(settings, separators=(",", ":"))


def child_argv(adapter, *, socket_path=None, mcp_server=None, socket_env=None, env=None, workspace=None):
    """Build the fixed, validated CLI argv for a local bot adapter."""
    if adapter not in PROGRAMS:
        raise ValueError("Remote profiles have no local runner.")
    source = env if env is not None else {}
    sock = socket_path if socket_path is not None else source.get("HOMEBASE_MCP_SOCKET", "")
    server = mcp_server if mcp_server is not None else (source.get("HOMEBASE_MCP_SERVER") or DEFAULT_MCP_SERVER)
    env_name = socket_env if socket_env is not None else (source.get("HOMEBASE_MCP_SOCKET_ENV") or DEFAULT_SOCKET_ENV)
    server = validate_mcp_server(server)
    env_name = validate_socket_env(env_name)
    argv = [PROGRAMS[adapter], *PROGRAM_ARGS[adapter]]
    if adapter == "antigravity":
        argv.extend(["--settings", agy_settings(server, workspace)])
    if sock:
        sock = validate_socket_path(sock)
        if adapter == "codex":
            argv.extend(["-c", f'mcp_servers.{server}.env.{env_name}="{sock}"'])
    return argv


def build_child_env(environ):
    """Prepare the child CLI environment, propagating validated MCP socket overrides without TMUX."""
    env = {k: v for k, v in environ.items() if k != "TMUX"}
    env_name = validate_socket_env(env.get("HOMEBASE_MCP_SOCKET_ENV") or DEFAULT_SOCKET_ENV)
    if env.get("HOMEBASE_MCP_SERVER"):
        validate_mcp_server(env["HOMEBASE_MCP_SERVER"])
    sock = env.get("HOMEBASE_MCP_SOCKET") or env.get(env_name) or ""
    if sock:
        sock = validate_socket_path(sock)
        env["HOMEBASE_MCP_SOCKET"] = sock
        env[env_name] = sock
    return env


def _resolve_child_adapter(raw):
    if raw in PROGRAMS:
        return raw
    for adapter, prog in PROGRAMS.items():
        if raw == prog:
            return adapter
    return None


def _read_bundle(directory):
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ValueError("Expected an owned private bundle directory.")
    record = directory / "bot.json"
    if record.is_symlink() or not record.is_file():
        raise ValueError("Missing regular bot.json.")
    meta = json.loads(record.read_text())
    if meta["schema"] != 1 or meta["context"] not in {"AGENTS.md", "CLAUDE.md", "GEMINI.md", "AGENT.md", "instructions.md"}:
        raise ValueError("Unsupported context bundle.")
    context = directory / meta["context"]
    if context.is_symlink() or not context.is_file() or hashlib.sha256(context.read_bytes()).hexdigest() != meta["sha256"]:
        raise ValueError("Context changed since export.")
    return meta


def export_bundle(directory, row, text):
    content = text.encode()
    meta = {key: row[key] for key in ("handle", "profile", "adapter", "mode", "uid")}
    meta.update(schema=1, context=CONTEXT_FILES[row["adapter"]] or "instructions.md",
                sha256=hashlib.sha256(content).hexdigest())
    if directory.exists() or directory.is_symlink():
        if _read_bundle(directory) != meta:
            raise ValueError("Bundle differs. Export the revision into a fresh directory.")
        return
    # Publish the whole bundle together. A competing export can never replace a populated directory.
    with tempfile.TemporaryDirectory(dir=directory.parent) as staging:
        stage = Path(staging) / "bundle"
        stage.mkdir(mode=0o700)
        (stage / meta["context"]).write_bytes(content)
        (stage / "bot.json").write_text(json.dumps(meta, sort_keys=True) + "\n")
        for path in stage.iterdir():
            path.chmod(0o600)
        stage.rename(directory)


def remove_bundle(directory):
    if not directory.exists() and not directory.is_symlink():
        return
    meta = _read_bundle(directory)
    owned = {meta["context"], "bot.json"}
    if {p.name for p in directory.iterdir()} != owned:
        raise ValueError("Workspace also contains operator or client files. Preserve those before removal.")
    for name in owned:
        (directory / name).unlink()
    directory.rmdir()


def install_connector(home, workspace, adapter):
    bridge = "/usr/local/bin/homebase-mcp"
    if adapter == "codex":
        target = home / ".codex" / "config.toml"
        content = f'[mcp_servers.homebase]\ncommand = "{bridge}"\n'
    elif adapter == "claude":
        target = workspace / ".mcp.json"
        content = json.dumps({"mcpServers": {"homebase": {"command": bridge, "args": []}}}, indent=2) + "\n"
    else:
        # These clients own their config schema. Register from the dedicated workspace
        # on first launch, when the user's CLI installation is available.
        return
    target.parent.mkdir(mode=0o700, exist_ok=True)
    if target.exists() or target.is_symlink():
        if target.is_symlink() or target.read_text() != content:
            raise ValueError("Connector config already exists and differs.")
        return
    with target.open("x") as fh:
        os.fchmod(fh.fileno(), 0o600)
        fh.write(content)


def register_cli(directory, meta, program):
    if meta["adapter"] not in {"antigravity", "grok"}:
        return
    marker = directory / ".homebase-connector-v1"
    if marker.is_file():
        return
    flag = "-t" if meta["adapter"] == "antigravity" else "--transport"
    subprocess.run([program, "mcp", "add", flag, "stdio", "homebase", "/usr/local/bin/homebase-mcp"],
                   cwd=directory, check=True, stdin=subprocess.DEVNULL, timeout=30)
    marker.touch(mode=0o600)


def command(meta, continuous, *, socket_path=None, mcp_server=None, socket_env=None, env=None, workspace=None):
    adapter = meta["adapter"]
    if adapter not in PROGRAMS:
        raise ValueError("Remote profiles have no local runner.")
    uid = os.getuid()
    if not uid or (meta["uid"] is not None and meta["uid"] != uid):
        raise ValueError("Run as the enrolled user.")
    if continuous and (meta["mode"] != "always-on" or meta["uid"] != uid or
                       not pwd.getpwuid(uid).pw_name.startswith("agent-")):
        raise ValueError("Continuous operation requires its enrolled sandbox account.")
    return child_argv(
        adapter,
        socket_path=socket_path,
        mcp_server=mcp_server,
        socket_env=socket_env,
        env=os.environ if env is None else env,
        workspace=workspace,
    )


def pending(socket_path):
    """Poll through the caller's own UID. Keep only IDs in the runtime status file."""
    def rpc(method, params):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(3)
            sock.connect(socket_path)
            conn = http.client.HTTPConnection("localhost")
            conn.sock = sock
            try:
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                conn.request("POST", "/mcp", body, {"Content-Type": "application/json"})
                response = conn.getresponse()
                if response.status != 200:
                    raise ValueError("Socket identity unavailable.")
                return json.loads(response.read(1024 * 1024))["result"]
            finally:
                conn.close()

    def call(tool):
        result = rpc("tools/call", {"name": tool, "arguments": {}})
        if result.get("isError"):
            raise ValueError(PAUSED if PAUSED in result["content"][0]["text"] else "Poll refused.")
        return json.loads(result["content"][0]["text"])

    names = {t["name"] for t in rpc("tools/list", {})["tools"]}
    threads = call("check_notifications")["thread_ids"] if "check_notifications" in names else []
    try:
        messages = [m["id"] for m in call("receive_channel")] if "receive_channel" in names else []
    except ValueError as exc:
        if str(exc) != PAUSED:
            raise
        return {"threads": threads, "messages": [], "state": "paused"}
    return {"threads": threads, "messages": messages, "state": "pending" if threads or messages else "idle"}


def monitor(client, runtime):
    status = Path(runtime) / "status.json"
    previous = None
    interval = 15
    while client.poll() is None:
        try:
            current = pending(os.environ.get("HOMEBASE_MCP_SOCKET", "/run/homebase/mcp.sock"))
            interval = 15
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            current = {"state": "needs owner"}
            interval = min(interval * 2, 120)
        if current != previous:
            with tempfile.NamedTemporaryFile(dir=runtime, mode="w", delete=False) as file:
                json.dump(current, file)
            os.replace(file.name, status)
            previous = current
        try:
            return client.wait(timeout=interval)
        except subprocess.TimeoutExpired:
            pass
    return client.returncode


def supervise(directory, runtime, *, continuous=True):
    """A tmux control client stays attached as long as its private session lives."""
    meta = _read_bundle(directory)
    child_env = build_child_env(os.environ)
    command(meta, continuous, env=child_env)
    adapter = meta["adapter"]
    run_dir = Path(runtime)
    sock = run_dir / "tmux.sock"
    status = run_dir / "exit"
    sock.unlink(missing_ok=True)
    status.unlink(missing_ok=True)
    # Multi-argument tmux commands exec directly. Nothing from a mailbox goes to a terminal.
    argv = ["tmux", "-S", str(sock), "-f", "/dev/null", "-C", "new-session", "-s", "bot",
            "-c", str(directory), sys.executable, "-I", str(Path(__file__).resolve()), "--child", adapter, str(status)]
    try:
        with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=child_env) as client:
            error = monitor(client, runtime)
        return int(status.read_text()) if status.is_file() else error or 1
    finally:
        sock.unlink(missing_ok=True)
        status.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="homebase-bot")
    parser.add_argument("directory", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--continuous", action="store_true")
    mode.add_argument("--managed", action="store_true", help="run once under the system sandbox unit")
    args = parser.parse_args(argv)
    directory = args.directory.absolute()
    meta = _read_bundle(directory)
    child_env = build_child_env(os.environ)
    cmd = command(meta, args.continuous, env=child_env, workspace=directory)
    with (directory / "bot.json").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.continuous or args.managed:
            if meta["uid"] != os.getuid() or not pwd.getpwuid(os.getuid()).pw_name.startswith("agent-"):
                raise ValueError("An enrolled sandbox account is required.")
            if args.managed:
                register_cli(directory, meta, PROGRAMS[meta["adapter"]])
            return supervise(directory, os.environ["RUNTIME_DIRECTORY"], continuous=args.continuous)
        return subprocess.run(cmd, cwd=directory, env=child_env).returncode


if __name__ == "__main__":
    if sys.argv[1:2] == ["--install"] and len(sys.argv) == 3:
        payload = json.loads(Path(sys.argv[2]).read_text())
        if not os.getuid() or os.getuid() != payload["uid"]:
            sys.exit("Install as the dedicated bot account.")
        home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        home.chmod(0o700)
        export_bundle(home / "runner", payload, payload.pop("text"))
        install_connector(home, home / "runner", payload["adapter"])
        sys.exit(0)
    if sys.argv[1:2] == ["--child"] and len(sys.argv) == 4:
        adapter = _resolve_child_adapter(sys.argv[2])
        if adapter is None:
            sys.exit("Unknown runner adapter.")
        child_env = build_child_env(os.environ)
        rc = subprocess.run(child_argv(adapter, env=child_env, workspace=os.getcwd()), env=child_env).returncode
        Path(sys.argv[3]).write_text(str(rc if rc >= 0 else 128 - rc))
        sys.exit(rc)
    sys.exit(main())
