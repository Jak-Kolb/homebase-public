"""One setup step inside a connected bot's sandbox, as the bot's own user. bot_setup.py sends this file there.

Standard library only. Its one argument is base64 JSON built from the hub's own constants, never from the page.
Exit codes: 0 done, 10 installed and already signed in, 20 install failed, 21 MCP check failed,
22 model check failed, 30 not signed in, 31 a new sign-in failed and the earlier one is still there,
32 + a bit per folder that should be hidden but is not.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BRIDGE = "/usr/local/bin/homebase-mcp"


def visible(paths):
    """A bit for each folder this bot can see. The sandbox seals a hidden one to mode 000."""
    seen = 0
    for bit, path in enumerate(paths):
        try:
            sealed = os.stat(path).st_mode & 0o777 == 0 and not os.access(path, os.R_OK | os.X_OK)
        except FileNotFoundError:
            sealed = True
        except OSError:
            sealed = False
        seen |= (not sealed) << bit
    return seen


def _write(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        os.fchmod(tmp.fileno(), 0o600)
        tmp.write(text)
    os.replace(tmp.name, path)  # a temporary file is private (0600) from the start


def _merge_json(path, change):
    data = json.loads(path.read_text()) if path.is_file() else {}
    change(data)
    _write(path, json.dumps(data, indent=2) + "\n")


def _add_table(path, header, body):
    text = path.read_text() if path.is_file() else ""
    if header not in text.splitlines():
        _write(path, text.rstrip("\n") + ("\n\n" if text.strip() else "") + f"{header}\n{body}\n")


_TOML_HEADER = re.compile(r"^\s*\[\[?([^\[\]]*)\]\]?\s*(?:#.*)?$")
_TOML_ENV_KEY = re.compile(r"^\s*[\"']?" + "HOMEBASE_MCP_SOCKET" + r"[\"']?\s*=")
_TOML_INLINE_ENV = re.compile(r"^(\s*env\s*=\s*\{)(.*)(\}\s*(?:#.*)?)$")
_TOML_COMMAND = re.compile(r"^\s*command\s*=")
_TOML_DOTTED_ENV = re.compile(r"^\s*[\"']?env[\"']?\s*\.\s*(.*)$")  # env.NAME = "..." in the server's own table


def _toml_key_path(line):
    """Dotted key path of a TOML table header (quotes removed), or None when the line is not a header."""
    m = _TOML_HEADER.match(line)
    if not m:
        return None
    parts, buf, quote = [], "", ""
    for ch in m.group(1):
        if quote:
            if ch == quote:
                quote = ""
            else:
                buf += ch
        elif ch in "\"'" or ch == "'":
            quote = ch
        elif ch == ".":
            parts.append(buf.strip())
            buf = ""
        else:
            buf += ch
    parts.append(buf.strip())
    return parts


def _toml_inline_env(prefix, inner, suffix, socket_path):
    """Inline env table with HOMEBASE_MCP_SOCKET set, keeping every other entry."""
    entries, buf, quote = [], "", ""
    for ch in inner:
        if quote:
            buf += ch
            if ch == quote:
                quote = ""
        elif ch in "\"'" or ch == "'":
            quote = ch
            buf += ch
        elif ch == ",":
            entries.append(buf)
            buf = ""
        else:
            buf += ch
    entries.append(buf)
    kept = [e.strip() for e in entries if e.strip() and not _TOML_ENV_KEY.match(e)]
    kept.append(f'{"HOMEBASE_MCP_SOCKET"} = "{socket_path}"')
    return prefix + " " + ", ".join(kept) + " " + suffix.lstrip()


def _upsert_toml_mcp(path, server, socket_path):
    """Ensure [mcp_servers.<server>] runs the bridge with env HOMEBASE_MCP_SOCKET.

    Edits that one table in place. Other keys in it (args, enabled, ...), other entries of an
    [mcp_servers.<server>.env] table, and every other table stay as they are, so a hand-made env line
    is never duplicated, and a second Install or a Restart leaves the same file.
    """
    if path.is_symlink():
        raise ValueError("Connector config must not be a symlink.")
    existing = path.read_text() if path.is_file() else ""
    lines = existing.splitlines()
    paths, current = [], None
    for line in lines:
        key = _toml_key_path(line)
        if key is not None:
            current = key
        paths.append(current)
    server_path = ["mcp_servers", server]
    env_path = [*server_path, "env"]
    has_server = server_path in paths
    has_env_table = env_path in paths
    inline_env = any(p == server_path and _TOML_INLINE_ENV.match(l) for l, p in zip(lines, paths))
    dotted_env = any(p == server_path and _TOML_DOTTED_ENV.match(l) for l, p in zip(lines, paths))

    out, seen_command, seen_env_key = [], False, False
    for line, table in zip(lines, paths):
        header = _toml_key_path(line) is not None
        if table == server_path and not header:
            if _TOML_COMMAND.match(line):
                if not seen_command:
                    out.append(f'command = "{BRIDGE}"')
                    seen_command = True
                continue
            m = _TOML_INLINE_ENV.match(line)
            if m and not has_env_table:
                out.append(_toml_inline_env(m.group(1), m.group(2), m.group(3), socket_path))
                continue
            m = _TOML_DOTTED_ENV.match(line)
            if m and _TOML_ENV_KEY.match(m.group(1)):
                if not seen_env_key:
                    out.append(f'env.HOMEBASE_MCP_SOCKET = "{socket_path}"')
                    seen_env_key = True
                continue
        if table == env_path and not header and _TOML_ENV_KEY.match(line):
            if not seen_env_key:
                out.append(f'HOMEBASE_MCP_SOCKET = "{socket_path}"')
                seen_env_key = True
            continue
        out.append(line)

    def table_end(path_wanted):
        """Index just after the last line of the table (its header included)."""
        end = None
        for i, line in enumerate(out):
            key = _toml_key_path(line)
            if key == path_wanted:
                end = i + 1
            elif end is not None and key is None:
                end = i + 1
            elif end is not None:
                break
        while end is not None and end > 0 and not out[end - 1].strip():
            end -= 1
        return end

    if not has_server:
        while out and not out[-1].strip():
            out.pop()
        if out:
            out.append("")
        out.append(f"[mcp_servers.{server}]")
        out.append(f'command = "{BRIDGE}"')
        seen_command = True
        if not has_env_table:
            out.append(f'env = {{ HOMEBASE_MCP_SOCKET = "{socket_path}" }}')
            inline_env = True
    if not seen_command:
        header_at = next(i for i, l in enumerate(out) if _toml_key_path(l) == server_path)
        out.insert(header_at + 1, f'command = "{BRIDGE}"')
    if has_env_table:
        if not seen_env_key:
            out.insert(table_end(env_path), f'HOMEBASE_MCP_SOCKET = "{socket_path}"')
    elif dotted_env:
        if not seen_env_key:
            out.insert(table_end(server_path), f'env.HOMEBASE_MCP_SOCKET = "{socket_path}"')
    elif not inline_env:
        out.insert(table_end(server_path), f'env = {{ HOMEBASE_MCP_SOCKET = "{socket_path}" }}')
    _write(path, "\n".join(out).rstrip("\n") + "\n")


def _ensure_mcp_env(adapter, home, workspace):
    socket_path = os.environ.get("HOMEBASE_MCP_SOCKET", "").strip()
    if not socket_path:
        return
    server = os.environ.get("HOMEBASE_MCP_SERVER", "homebase").strip() or "homebase"
    if adapter == "grok":
        _upsert_toml_mcp(home / ".grok" / "config.toml", server, socket_path)
    elif adapter == "codex":
        _upsert_toml_mcp(home / ".codex" / "config.toml", server, socket_path)
    elif adapter == "claude":
        def put_mcp(data):
            data.setdefault("mcpServers", {})[server] = {
                "command": BRIDGE, "args": [], "env": {"HOMEBASE_MCP_SOCKET": socket_path},
            }
        _merge_json(workspace / ".mcp.json", put_mcp)
    elif adapter == "antigravity" and shutil.which("agy"):
        subprocess.run(
            ["agy", "mcp", "add", "-t", "stdio", "-e", f"HOMEBASE_MCP_SOCKET={socket_path}", server, BRIDGE],
            cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )


def _set_notice(path):
    """Hide Codex model-migration and rate-limit model-switch notices."""
    text = path.read_text() if path.is_file() else ''
    lines = text.splitlines()
    if "[notice]" not in lines:
        if text.strip():
            lines.extend(["", "[notice]"])
        else:
            lines = ["[notice]"]
    start = lines.index("[notice]")
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("["):
            end = i
            break
    block = lines[start + 1:end]
    wanted = [
        "hide_gpt5_1_migration_prompt = true",
        '"hide_gpt-5.1-codex-max_migration_prompt" = true',
        "hide_rate_limit_model_nudge = true",
    ]
    present = chr(10).join(block)
    for line in wanted:
        key = line.split("=", 1)[0].strip()
        if key not in present:
            block.append(line)
    if "[notice.model_migrations]" not in lines:
        block.extend([
            "",
            "[notice.model_migrations]",
            '"gpt-5.6-sol" = "gpt-6-sol"',
            '"gpt-5.6-terra" = "gpt-6-sol"',
            '"gpt-5.6-luna" = "gpt-6-luna"',
            '"gpt-5.5" = "gpt-6-sol"',
        ])
    lines[start + 1:end] = block
    _write(path, chr(10).join(lines).rstrip(chr(10)) + chr(10))

def preset(adapter, home, workspace):
    """Answer the welcome and folder-trust questions in the CLI's own settings: for the bot's own workspace, and the
    shared folders where all bots on this machine work in the same ones (both come from the root-owned bot.env)."""
    folders = [str(workspace), *filter(None, os.environ.get("HOMEBASE_BOT_DIRS", "").split(":"))]
    if adapter == "claude":
        def seen(data):
            data["hasCompletedOnboarding"] = True
            if not data.get("theme"):
                data["theme"] = "dark"
            for folder in folders:
                data.setdefault("projects", {}).setdefault(folder, {})["hasTrustDialogAccepted"] = True
        _merge_json(home / ".claude.json", seen)
        # The homebase connector in the workspace's .mcp.json is ours; Claude Code asks about it otherwise.
        # It reads that answer from the user's settings only, not from the project's settings.local.json (2.1.358).
        server = os.environ.get("HOMEBASE_MCP_SERVER", "homebase")

        def approve(data):
            servers = data.setdefault("enabledMcpjsonServers", [])
            if server not in servers:
                servers.append(server)
        _merge_json(home / ".claude" / "settings.json", approve)
    elif adapter == "codex":
        for folder in folders:
            _add_table(home / ".codex" / "config.toml", f'[projects."{folder}"]', 'trust_level = "trusted"')
        # Documented notice keys. model_migrations records an acknowledged upgrade so that
        # migration prompt is not shown again. These are not permission settings.
        _set_notice(home / ".codex" / "config.toml")
    elif adapter == "grok":
        for folder in folders:
            _add_table(home / ".grok" / "trusted_folders.toml", f'[folders."{folder}"]',
                       f"trusted = true\ndecided_at = {int(time.time())}")
    # Antigravity gets its trusted workspace from the runner on every start.
    if adapter == "antigravity":
        def survey(data):
            data["showFeedbackSurvey"] = False
        _merge_json(home / ".gemini" / "antigravity-cli" / "settings.json", survey)
    _ensure_mcp_env(adapter, home, workspace)


def signed_in(cfg, home):
    """True or False, or None when this CLI has no way to ask."""
    if cfg.get("check_file"):
        return (home / cfg["check_file"]).is_file()
    if cfg.get("check"):
        return subprocess.run(cfg["check"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    return None


def install(cfg, home):
    program = cfg["program"]
    if shutil.which(program):
        print(f"{program} is already installed.", flush=True)
    else:
        print(f"Downloading the installer from {cfg['url']}", flush=True)
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "install.sh")
            if subprocess.run(["curl", "-fsSL", "--proto", "=https", "--max-time", "120", "-o", script,
                               cfg["url"]]).returncode:
                return 20
            subprocess.run([cfg["shell"], script], stdin=subprocess.DEVNULL, env={**os.environ, **cfg["env"]})
    if not shutil.which(program) or subprocess.run([program, "--version"], stdin=subprocess.DEVNULL).returncode:
        return 20
    return 0


def _first_error_line(text, fallback):
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line:
            return line[:280]
    return fallback


def _bridge_error():
    """Codex and Antigravity only list the connector, so ask the connector itself for its first answer."""
    hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "bot-setup", "version": "1"}}}
    res = subprocess.run([BRIDGE], input=json.dumps(hello) + "\n", capture_output=True, text=True, timeout=20)
    try:
        if "result" in json.loads(res.stdout.splitlines()[0]):
            return ""
    except (ValueError, IndexError):
        pass
    return _first_error_line(res.stderr or res.stdout, "homebase did not answer")


def verify_mcp(adapter, program, home, workspace):
    """Test the homebase MCP connection from inside the CLI's own MCP client."""
    server = os.environ.get("HOMEBASE_MCP_SERVER", "homebase").strip() or "homebase"
    try:
        if adapter == "grok":
            res = subprocess.run([program, "mcp", "doctor", "--json"], cwd=workspace,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25)
            try:
                data = json.loads(res.stdout or "{}")
            except ValueError:
                return False, _first_error_line(res.stderr or res.stdout, "grok mcp doctor returned invalid output")
            entry = next((s for s in (data.get("servers") or []) if s.get("name") == server), None)
            if entry is None:
                return False, f"MCP server {server!r} is not configured in Grok Build."
            if entry.get("healthy"):
                return True, ""
            failed = [c for c in (entry.get("checks") or []) if not c.get("passed")]
            detail = "; ".join(f"{c.get('label', 'check')}: {c.get('detail', '')}".strip(": ") for c in failed)
            return False, detail or f"MCP server {server!r} failed health check."
        if adapter == "claude":
            res = subprocess.run([program, "mcp", "list"], cwd=workspace,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=25)
            out = (res.stdout or "") + "\n" + (res.stderr or "")
            if res.returncode != 0:
                return False, _first_error_line(out, "claude mcp list failed")
            for line in out.splitlines():
                if line.strip().startswith(f"{server}:"):
                    if "connected" in line.lower() and "failed" not in line.lower():
                        return True, ""
                    return False, line.strip()[:280]
            return False, f"MCP server {server!r} is not connected in Claude Code."
        if adapter == "codex":
            res = subprocess.run([program, "mcp", "list"], cwd=workspace,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            out = (res.stdout or "") + "\n" + (res.stderr or "")
            if res.returncode != 0:
                return False, _first_error_line(out, "codex mcp list failed")
            for line in out.splitlines():
                parts = line.split()
                if parts and parts[0] == server and "enabled" in line.lower():
                    err = _bridge_error()
                    return not err, err
            return False, f"MCP server {server!r} is not enabled in Codex."
        if adapter == "antigravity":
            res = subprocess.run([program, "mcp", "list"], cwd=workspace,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
            out = (res.stdout or "") + "\n" + (res.stderr or "")
            if res.returncode != 0:
                return False, _first_error_line(out, "agy mcp list failed")
            for line in out.splitlines():
                parts = line.split()
                if parts and parts[0] == server and "enabled" in line.lower():
                    err = _bridge_error()
                    return not err, err
            return False, f"MCP server {server!r} is not enabled in Antigravity."
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"MCP check could not run: {exc}"
    return True, ""


def _configured_model(cfg, workspace):
    if cfg.get("model"):
        return str(cfg["model"]).strip()
    meta = workspace / "bot.json"
    if meta.is_file() and not meta.is_symlink():
        try:
            return str(json.loads(meta.read_text()).get("model") or "").strip()
        except (OSError, ValueError):
            return ""
    return ""


def verify_model(adapter, program, workspace, cfg):
    """Test the bot's chosen model with a tiny single-turn prompt and surface any real refusal."""
    model = _configured_model(cfg, workspace)
    if not model:
        return True, ""
    if adapter == "grok":
        argv = [program, "-p", "--model", model, "--no-memory", "Reply with just: ok"]
    elif adapter == "claude":
        argv = [program, "-p", "--model", model, "Reply with just: ok"]
    elif adapter == "codex":
        argv = [program, "exec", "--skip-git-repo-check", "-m", model, "Reply with just: ok"]
    elif adapter == "antigravity":
        # agy takes whatever follows -p as the prompt, so the flags go first.
        argv = [program, "--model", model, "-p", "Reply with just: ok"]
    else:
        return True, ""
    try:
        res = subprocess.run(argv, cwd=workspace, stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=35)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Model {model!r} check could not run: {exc}"
    combined = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()
    # A CLI can print a refusal and still exit 0. An answer settles it: other messages are then harmless.
    answered = (res.stdout or "").strip().lower().strip(".!") == "ok"
    if res.returncode != 0 or (not answered and any(tok in combined.lower() for tok in (
        "error:", "not included in your weekly usage", "not available", "invalid model", "model not found",
    ))):
        return False, _first_error_line(combined, f"Model {model!r} was refused (exit {res.returncode}).")
    return True, ""


def run_verify(cfg, home, workspace):
    adapter, program = cfg["adapter"], cfg["program"]
    _ensure_mcp_env(adapter, home, workspace)
    ok_mcp, err_mcp = verify_mcp(adapter, program, home, workspace)
    if not ok_mcp:
        print(f"MCP check failed: {err_mcp}", flush=True)
        return 21
    ok_model, err_model = verify_model(adapter, program, workspace, cfg)
    if not ok_model:
        print(f"Model check failed: {err_model}", flush=True)
        return 22
    print("MCP and model checks passed.", flush=True)
    return 0


def main():
    cfg = json.loads(base64.b64decode(sys.argv[1]))
    home, workspace = Path(os.environ["HOME"]), Path.cwd()
    print("\x1b[2J\x1b[H", end="", flush=True)
    if seen := visible(cfg["hidden"]):
        return 32 + seen
    if cfg["step"] == "install":
        if code := install(cfg, home):
            return code
        preset(cfg["adapter"], home, workspace)
        if os.environ.get("HOMEBASE_BOT_SHARED") == "1":  # the runner does this at every start too
            subprocess.run(["/usr/bin/python3", "-I", "/usr/local/libexec/homebase-bot-access.py", "link", cfg["adapter"]],
                           stdin=subprocess.DEVNULL)
        if not signed_in(cfg, home):
            return 0
        # Already signed in (a repeated Install): check the MCP connection and the model once, here.
        code = run_verify(cfg, home, workspace)
        return 10 if code == 0 else code
    if cfg["step"] == "verify":
        if signed_in(cfg, home) is False:
            return 30
        return run_verify(cfg, home, workspace)
    if not cfg["again"] and signed_in(cfg, home):
        return run_verify(cfg, home, workspace)
    code = subprocess.run(cfg["login"]).returncode
    known = signed_in(cfg, home)
    if cfg["again"] and code and known is not False:
        return 31
    if not (code == 0 if known is None else known):
        return 30
    return run_verify(cfg, home, workspace)


if __name__ == "__main__":
    sys.exit(main())
