"""One file says what every bot on this machine may reach. This reads it, links it into a bot, and checks they match.

/etc/homebase-bots/access.toml is that file (agent-env/access.example.toml explains it). The installer writes it,
root-owned and readable by all. Without it a bot made on the Bots page stays strict: its own folder, nothing shared.
Linux, standard library only. The installer puts a copy at /usr/local/libexec/homebase-bot-access.py:

  link CLI     as the bot, at every start: point its global rules and skills at the shared ones
  probe CLI    as the bot: print what it can reach, as JSON (reads only)
  compare      as the owner: run that probe as every bot and print only the differences
  git-list     as root, every minute: the listed repos and their worktrees, for git's safe.directory
"""
from __future__ import annotations

import argparse
import grp
import hashlib
import http.client
import json
import os
import pwd
import random
import re
import socket
import stat
import subprocess
import sys
import tempfile
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ETC = Path("/etc/homebase-bots")
INSTALLED = "/usr/local/libexec/homebase-bot-access.py"
SESSION = ("sudo", "-n", "/usr/local/sbin/homebase-bot-session")
APPROVALS_SOCKET = "/run/approverd/approverd.sock"
# Where each CLI looks for its global rules and for a user's skills.
RULES = {"claude": ".claude/CLAUDE.md", "codex": ".codex/AGENTS.md", "grok": ".grok/AGENT.md",
         "antigravity": ".gemini/AGENTS.md"}
SKILLS = {"claude": ".claude/skills", "codex": ".agents/skills", "grok": ".agents/skills",
          "antigravity": ".agents/skills"}
SITE_KEYS = ("allow", "deny", "limit_down_mb", "limit_up_mb", "limit_up_total_mb", "window_min", "ports")
# Answers of the probe that say who a bot is, not what it can reach. Everything else a probe returns is compared.
MEANT_TO_DIFFER = {"cli"}

_NAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
_PATH = re.compile(r"/[A-Za-z0-9._/@+-]*")
_VALUE = re.compile(r"[A-Za-z0-9._/:@%+=,-]*")
_KEYS = {
    "": {"schema", "reference", "groups", "umask", "limits", "paths", "network", "env", "mcp", "instructions", "claude",
         "git", "existing", "files"},
    "limits": {"memory_high", "memory_max", "tasks"},
    "paths": {"work", "write", "read", "closed", "empty", "hidden"},
    "network": {"sites_from", "ports", "check_site"},
    "mcp": {"server", "scopes", "never", "own_tools"},
    "instructions": {"file", "skills"},
    "claude": {"deny"},
    "git": {"root", "repos", "config"},
}


SCOPE_ALIASES = {
    "handoff:read": "memory:read",
    "memory:read": "handoff:read",
    "handoff:write": "memory:write",
    "memory:write": "handoff:write",
}


def effective_scopes(scopes) -> frozenset[str]:
    """Expand renamed scope aliases (stdlib-only copy of api_tokens.effective_scopes)."""
    out = set(scopes)
    for s in list(out):
        alias = SCOPE_ALIASES.get(s)
        if alias:
            out.add(alias)
    return frozenset(out)


def load(path=None):
    """The shared access, or None when this machine keeps the strict default."""
    try:
        data = tomllib.loads(Path(path or ETC / "access.toml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None

    def need(ok, what):
        if not ok:
            raise ValueError(f"access.toml: check {what}.")

    def words(value, pattern):
        return isinstance(value, list) and all(isinstance(v, str) and pattern.fullmatch(v) for v in value)

    need(data.get("schema") == 1, "schema (this release reads 1)")
    for table, keys in _KEYS.items():
        found = data if not table else data.get(table, {})
        need(isinstance(found, dict), table)
        extra = sorted(set(found) - keys)
        need(not extra, f"{table} {extra}".strip())
        need(not (keys - {"files", "never", "own_tools", "config"}) - set(found), f"{table or 'the file'}, a key is missing")
    need(words(data["groups"], _NAME) and data["groups"], "groups")
    need(isinstance(data["umask"], str) and re.fullmatch(r"0[0-7]{3}", data["umask"]), "umask")
    limits = data["limits"]
    need(all(re.fullmatch(r"\d+[MG]", str(limits[k])) for k in ("memory_high", "memory_max"))
         and type(limits["tasks"]) is int, "limits")
    for key, value in data["paths"].items():
        need(words(value, _PATH), f"paths.{key}")
    net = data["network"]
    ports = re.fullmatch(r"(\d+)-(\d+)", str(net["ports"]))
    need(ports and 1024 <= int(ports[1]) < int(ports[2]) <= 65535, "network.ports")
    need(net["sites_from"] == "" or _PATH.fullmatch(str(net["sites_from"])), "network.sites_from")
    need(re.fullmatch(r"[a-z0-9.-]+", str(net["check_site"])), "network.check_site")
    need(all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and isinstance(v, str) and _VALUE.fullmatch(v)
             for k, v in data["env"].items()), "env")
    mcp = data["mcp"]
    need(isinstance(mcp["server"], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", mcp["server"]), "mcp.server")
    scope = re.compile(r"[a-z0-9_-]+:[a-z0-9_-]+")
    mcp.setdefault("never", [])
    mcp.setdefault("own_tools", {})
    need(words(mcp["scopes"], scope) and words(mcp["never"], scope), "mcp.scopes")
    both = sorted(effective_scopes(mcp["scopes"]) & effective_scopes(mcp["never"]))
    need(not both, f"mcp.scopes, {both} is also in mcp.never")
    need(_PATH.fullmatch(str(data["instructions"]["file"])) and words(data["instructions"]["skills"], _PATH), "instructions")
    need(isinstance(data["claude"]["deny"], list) and all(isinstance(v, str) for v in data["claude"]["deny"]), "claude.deny")
    git = data["git"]
    git.setdefault("config", {})
    need(_PATH.fullmatch(str(git["root"])) and words(git["repos"], _PATH), "git.repos (full paths, no wildcards)")
    need(all(re.fullmatch(r"[A-Za-z]+(\.[A-Za-z]+)+", k) and isinstance(v, str) and _VALUE.fullmatch(v)
             for k, v in git["config"].items()), "git.config")
    for name, bot in data["existing"].items():
        need(_NAME.fullmatch(name) and isinstance(bot, dict) and {"profile", "cli", "run"} <= set(bot)
             and not set(bot) - {"profile", "cli", "run", "memory_high", "memory_max"} and bot["cli"] in RULES,
             f"existing.{name}")
    need(data["reference"] in data["existing"], "reference")
    return data


def env_text(access, hub_socket):
    """The environment every bot starts with. Bare values, so systemd's EnvironmentFile and bash read them alike."""
    values = {**access["env"], "GIT_CONFIG_SYSTEM": "/etc/homebase-bots/gitconfig", "HOMEBASE_BOT_SHARED": "1",
              "HOMEBASE_BOT_DIRS": ":".join(access["paths"]["work"]), "HOMEBASE_MCP_SERVER": access["mcp"]["server"],
              "HOMEBASE_MCP_SOCKET": str(hub_socket)}
    return "".join(f"{key}={value}\n" for key, value in values.items())


def write_file(path, text, mode):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        tmp.write(text)
        os.fchmod(tmp.fileno(), mode)
    os.replace(tmp.name, path)


# ---------------------------------------------------------------- rules and skills, as the bot


def _shared_skills(access):
    """name -> folder. The first source that has a name wins."""
    found = {}
    for source in access["instructions"]["skills"]:
        try:
            folders = sorted(Path(source).iterdir())
        except OSError:
            continue  # nothing shared there yet
        for folder in folders:
            if (folder / "SKILL.md").is_file():
                found.setdefault(folder.name, folder)
    return found


def link(access, cli, home):
    """Links, never copies, so a change to the shared files reaches every bot. The bot's own files stay."""
    target, source = home / RULES[cli], Path(access["instructions"]["file"])
    own_claude_file = cli == "claude" and target.is_file() and not target.is_symlink()  # it imports the shared files
    if not own_claude_file and not (target.is_symlink() and os.readlink(target) == str(source)):
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            target.rename(target.with_name(target.name + ".before-link"))
        target.symlink_to(source)

    folder, shared = home / SKILLS[cli], _shared_skills(access)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for item in folder.iterdir():
        if item.is_symlink() and str(Path(os.readlink(item)).parent) in access["instructions"]["skills"] and (
                shared.get(item.name) != Path(os.readlink(item))):
            item.unlink()
    for name, skill in shared.items():
        if not os.path.lexists(folder / name):
            (folder / name).symlink_to(skill)

    if cli == "claude" and (missing := _refusals_missing(access, home)):
        settings = home / ".claude/settings.json"
        data = json.loads(settings.read_text()) if settings.is_file() else {}
        data.setdefault("permissions", {}).setdefault("deny", []).extend(missing)
        write_file(settings, json.dumps(data, indent=2) + "\n", 0o600)


def _refusals_missing(access, home):
    settings = home / ".claude/settings.json"
    data = json.loads(settings.read_text()) if settings.is_file() else {}
    have = data.get("permissions", {}).get("deny", [])
    return [rule for rule in access["claude"]["deny"] if rule not in have]


def _loaded(path, home, imports, depth=0):
    """What a CLI reads from PATH. Only Claude Code follows a line that is an @import."""
    lines = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        found = re.fullmatch(r"@(\S+)", line.strip()) if imports and depth < 5 else None
        if found:
            other = Path(found[1].replace("~", str(home), 1) if found[1].startswith("~") else found[1])
            other = other if other.is_absolute() else path.resolve().parent / other
            if other.is_file():
                lines += _loaded(other, home, imports, depth + 1)
                continue
        lines.append(line.strip())
    return lines


def rules_state(access, cli, home):
    target = home / RULES[cli]
    if not target.is_file():
        return "missing"
    have = set(_loaded(target, home, cli == "claude"))
    lines = [line.strip() for line in Path(access["instructions"]["file"]).read_text(encoding="utf-8").splitlines()]
    missing = [line for line in lines if line and not line.startswith("<!--") and line not in have]
    return f"stale ({len(missing)} line{'s' * (len(missing) != 1)} missing)" if missing else "current"


def skills_state(access, cli, home):
    out = {}
    for name, skill in sorted(_shared_skills(access).items()):
        item = home / SKILLS[cli] / name
        out[name] = ("missing" if not item.exists() else "linked" if item.resolve() == skill.resolve() else "its own copy")
    return out


# ---------------------------------------------------------------- git


def gitconfig_text(access, name, email):
    """Bots read this as git's system config (GIT_CONFIG_SYSTEM). The owner's own git never does."""
    sections = {"user": {"name": name, "email": email}}
    for key, value in access["git"]["config"].items():
        section, _, option = key.rpartition(".")
        sections.setdefault(section, {})[option] = value
    text = "# Written by homebase's bot installer from access.toml. Bots use it; nobody else's git does.\n"
    for section, options in sections.items():
        text += f"[{section}]\n" + "".join(f'\t{key} = "{value}"\n' for key, value in options.items())
    return text + f"# The listed repos and their worktrees, refreshed every minute.\n[include]\n\tpath = {ETC / 'git-safe'}\n"


def _line(path):
    """The one line of a small plain file. Bots can write here and root reads it: no links, pipes or devices."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a plain file")
        return os.read(fd, 4096).decode().removesuffix("\n")
    finally:
        os.close(fd)


def git_paths(access):
    """The listed repos, and each worktree they have registered below the shared folder.

    Git refuses a folder another user owns unless its exact path is listed. A worktree counts only while its .git
    is a file that points back into the listed repo: git then reads that repo's config, never one planted there.
    """
    root, out = Path(access["git"]["root"]), []
    for repo in access["git"]["repos"]:
        if not Path(repo, ".git").is_dir():
            continue
        out.append(repo)
        for entry in sorted(Path(repo, ".git/worktrees").glob("*/gitdir")):
            try:
                dotgit = _line(entry)
                tree = Path(dotgit).parent
                if (_PATH.fullmatch(dotgit) and dotgit.endswith("/.git") and root in tree.parents
                        and tree.resolve() == tree and _line(dotgit) == f"gitdir: {entry.parent}"
                        and _line(entry.parent / "commondir") == "../.."):
                    out.append(str(tree))
            except (OSError, UnicodeDecodeError):
                continue  # removed, or not ours to list
    return out


def write_git_list(access):
    """True when the list changed."""
    target = ETC / "git-safe"
    text = "[safe]\n" + "".join(f"\tdirectory = {path}\n" for path in git_paths(access))
    if target.is_file() and target.read_text() == text:
        return False
    write_file(target, text, 0o644)
    return True


# ---------------------------------------------------------------- the probe, as the bot


def path_state(path):
    """write, read or closed. A folder with nothing in it that can't be written counts as closed."""
    try:
        folder = stat.S_ISDIR(os.stat(path).st_mode)
        read, write, enter = (os.access(path, mode) for mode in (os.R_OK, os.W_OK, os.X_OK))
        if folder and read and not write and not any(os.scandir(path)):
            return "closed"
    except OSError:
        return "closed"
    if write and (enter or not folder):
        return "write"
    return "read" if read or (folder and enter) else "closed"


def _limits():
    """The tightest limit on this process, whichever of its groups sets it."""
    group = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::"))
    folder, seen = Path("/sys/fs/cgroup") / group.strip("/"), {}
    for level in (folder, *folder.parents):
        if level == Path("/sys/fs"):
            break
        for key, name in (("memory_high", "memory.high"), ("memory_max", "memory.max"), ("tasks", "pids.max")):
            try:
                value = (level / name).read_text().strip()
            except OSError:
                continue
            if value.isdigit():
                seen[key] = min(int(value), seen.get(key, int(value)))
    out = {}
    for key in ("memory_high", "memory_max", "tasks"):
        value = seen.get(key)
        out[key] = ("none" if value is None else f"{value // 1024**3}G" if key != "tasks" and value % 1024**3 == 0
                    else f"{value // 1024**2}M" if key != "tasks" else str(value))
    return out


def _sudo():
    """What this account may run as someone else, as sudo itself lists it."""
    done = subprocess.run(["sudo", "-n", "-l"], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    if done.returncode:
        return ["sudo does not work here: " + (done.stderr.strip().splitlines() or ["no reason given"])[-1]]
    lines, rules = done.stdout.splitlines(), []
    for line in lines:
        if line.startswith("    (") or line.startswith("\t("):
            rules.append(line.strip())
        elif rules and line.startswith((" " * 8, "\t")):  # a long rule goes on
            rules[-1] += " " + line.strip()
    return sorted(rules)


def _sites(access):
    """The site list and size limits of this bot's own download proxy."""
    name = pwd.getpwuid(os.getuid()).pw_name
    own = ETC / "instances" / name.removeprefix("agent-") / "proxy.toml"
    source = own if own.is_file() else Path(access["network"]["sites_from"])
    if not source.is_file():
        return {}
    data = tomllib.loads(source.read_text())
    if data.get("sites_from"):
        shared = tomllib.loads(Path(data["sites_from"]).read_text())
        data = {**{k: shared[k] for k in SITE_KEYS if k in shared}, **data}
    return {k: data[k] for k in SITE_KEYS if k in data}


def network(access):
    site, out = access["network"]["check_site"], {}
    proxy = re.fullmatch(r"http://127\.0\.0\.1:(\d+)", os.environ.get("HTTPS_PROXY", ""))
    try:
        with socket.create_connection(("127.0.0.1", int(proxy[1]) if proxy else 1), timeout=15) as sock:
            sock.sendall(f"CONNECT {site}:443 HTTP/1.1\r\nHost: {site}:443\r\n\r\n".encode())
            out["listed site"] = "ok" if b" 200" in sock.recv(4096).split(b"\r\n")[0] else "refused"
    except OSError as exc:
        out["listed site"] = f"no proxy ({type(exc).__name__})"
    try:
        found = socket.getaddrinfo(site, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4]
        out["names"] = "ok"
    except OSError:
        found, out["names"] = ("192.0.2.1", 443), "blocked"
    try:
        socket.create_connection(found, timeout=2).close()
        out["without the proxy"] = "open"
    except OSError:
        out["without the proxy"] = "blocked"
    first, last = (int(n) for n in access["network"]["ports"].split("-"))
    for label, ports in (("low port", range(first - 1, first - 30, -1)),
                         ("shared port", (random.randint(first, last) for _ in range(30)))):
        out[label] = "in use"
        for port in ports:
            try:
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", port))
                out[label] = "ok"
                break
            except PermissionError:
                out[label] = "blocked"
                break
            except OSError:
                continue
    return out


def _tools():
    """The tools the hub gives this account, asked the way its CLI asks."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            sock.connect(os.environ.get("HOMEBASE_MCP_SOCKET", "/run/homebase/mcp.sock"))
            conn = http.client.HTTPConnection("localhost")
            conn.sock = sock
            conn.request("POST", "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}),
                         {"Content-Type": "application/json", "Accept": "application/json"})
            return sorted(tool["name"] for tool in json.loads(conn.getresponse().read())["result"]["tools"])
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        return [f"no answer from the hub ({type(exc).__name__})"]


def _approvals():
    """May this account ask for approvals? Lists its own requests, which changes nothing."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            sock.connect(APPROVALS_SOCKET)
            sock.sendall(b'{"op": "mine"}\n')
            with sock.makefile("rb") as reply:
                answer = json.loads(reply.readline())
        return "ok" if answer.get("ok") else "refused"
    except (OSError, ValueError) as exc:
        return f"no answer ({type(exc).__name__})"


def _git(*argv):
    return subprocess.run(["git", *argv], capture_output=True, text=True, timeout=30, cwd="/")


def _git_settings(access):
    out = {}
    for key in ("user.name", "user.email", *access["git"]["config"]):
        value = _git("config", "--get", key).stdout.strip()
        out[key] = hashlib.sha256(value.encode()).hexdigest()[:12] if key == "user.email" and value else value or "not set"
    return out


def probe(access, cli):
    home = Path(os.environ["HOME"])
    name, umask = pwd.getpwuid(os.getuid()).pw_name, os.umask(0o077)
    os.umask(umask)
    groups = {grp.getgrgid(gid).gr_name for gid in {os.getgid(), *os.getgroups()}} - {name}
    paths = access["paths"]
    others = [str(p) for base in ("/home", "/var/lib/homebase-bots/homes") for p in Path(base).glob("agent-*") if p != home] \
        if os.access("/home", os.R_OK) else []
    others += [f"/var/lib/homebase-bots/homes/agent-{p.name}" for p in (ETC / "instances").glob("*")
               if f"agent-{p.name}" != name]
    open_homes = [p for p in others if path_state(p) != "closed"]
    sites = _sites(access)
    trees = git_paths(access)
    with ThreadPoolExecutor(8) as pool:
        works = list(pool.map(lambda tree: _git("-C", tree, "rev-parse", "HEAD").returncode == 0, trees))
    return {
        "cli": cli, "groups": sorted(groups), "umask": f"{umask:04o}",
        "paths": {**{p: path_state(p) for p in [*paths["read"], *paths["write"], *paths["closed"]]},
                  **{p: "read" for p in open_homes}},
        "limits": _limits(), "env": {key: os.environ.get(key, "not set") for key in access["env"]}, "sudo": _sudo(),
        "sites": sorted(sites.get("allow", [])), "refused sites": sorted(sites.get("deny", [])),
        "size limits": sorted(f"{k}={v}" for k, v in sites.items() if k not in ("allow", "deny")),
        "network": network(access), "tools": _tools(), "approvals": _approvals(),
        "rules": rules_state(access, cli, home), "skills": skills_state(access, cli, home),
        "git refused": [tree for tree, ok in zip(trees, works, strict=True) if not ok],
        "git settings": _git_settings(access),
        "refusals missing": _refusals_missing(access, home) if cli == "claude" else [],
    }


# ---------------------------------------------------------------- the comparison, as the owner


def open_paths(access, reply):
    """Closed folders this bot can open, and other bots' homes."""
    known = {*access["paths"]["read"], *access["paths"]["write"]}
    return [path for path, state in reply["paths"].items() if path not in known and state != "closed"]


def _expected(access, name):
    """What access.toml itself promises, so that a gap all bots share is reported too."""
    own = access["existing"].get(name, {})
    limits = {key: own.get(key, str(value)) for key, value in access["limits"].items()}
    return {"groups": sorted(access["groups"]), "umask": access["umask"], "limits": limits, "env": access["env"],
            "rules": "current",
            "paths": {**dict.fromkeys(access["paths"]["read"], "read"), **dict.fromkeys(access["paths"]["write"], "write")}}


def _one(label, want, have, other):
    """Lines for one answer: OTHER is what the wanted value comes from."""
    if isinstance(want, dict) and isinstance(have, dict):
        return [line for key in sorted({*want, *have}) for line in
                _one(f"{label} {key}", want.get(key, "not there"), have.get(key, "not there"), other)]
    if want == have:
        return []
    if isinstance(want, list) and isinstance(have, list):
        extra, missing = sorted(set(have) - set(want)), sorted(set(want) - set(have))
        parts = [f"has {', '.join(extra)}"] * bool(extra) + [f"lacks {', '.join(missing)}"] * bool(missing)
        return [f"{label}: {'; '.join(parts) or 'different'} (compared with {other})"]
    return [f"{label}: {have} (expected {want}, as {other})"]


def differences(access, replies):
    """name -> what is different about that bot. A reply that is text says why there is none."""
    name = access["reference"] if isinstance(replies.get(access["reference"]), dict) else next(
        (n for n, r in replies.items() if isinstance(r, dict)), "")
    first = replies.get(name, {})
    out = {}
    for bot, reply in replies.items():
        if not isinstance(reply, dict):
            out[bot] = [f"could not be checked: {reply}"]
            continue
        lines = []
        expected = _expected(access, bot)
        for key in sorted({*first, *reply} - MEANT_TO_DIFFER):
            if key == "paths" and isinstance(reply.get(key), dict):
                have = reply["paths"]
                lines += _one("folder", expected["paths"], {p: have.get(p, "not checked") for p in expected["paths"]},
                              "access.toml")
                lines += [f"folder {path}: {have[path]}, but it should be closed" for path in open_paths(access, reply)]
            elif key in expected:
                lines += _one(key, expected[key], reply.get(key, "no answer"), "access.toml")
            elif key == "tools" and isinstance(reply.get(key), list):
                own = access["mcp"]["own_tools"]
                want, have = (sorted(set(r.get(key, [])) - set(own.get(n, []))) for n, r in ((name, first), (bot, reply)))
                lines += _one(key, want, have, name)
            else:
                lines += _one(key, first.get(key, "no answer"), reply.get(key, "no answer"), name)
        out[bot] = lines
    return out


def meant(access):
    """The differences that are there on purpose."""
    out = ["name, login, chat history, CLI, model and effort"]
    for name, bot in access["existing"].items():
        if "memory_high" in bot:
            out.append(f"{name}'s memory limit ({bot['memory_high']}/{bot['memory_max']}, others "
                       f"{access['limits']['memory_high']}/{access['limits']['memory_max']})")
    out += [f"{', '.join(tools)} for {name} only" for name, tools in access["mcp"]["own_tools"].items()]
    if access["paths"]["hidden"]:
        out.append(f"{', '.join(access['paths']['hidden'])}, sealed for bots made on the page")
    return out


def managed():
    """Profiles of the bots made on the Bots page, from the installer's own folder."""
    found = []
    for file in sorted((ETC / "instances").glob("*/proxy.toml")):
        found += tomllib.loads(file.read_text()).get("agents", {})
    return found


def ask(argv, run=subprocess.run):
    """One bot's probe, run by the owner. Its answer, or why there is none."""
    try:
        done = run(argv, capture_output=True, text=True, timeout=90, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return type(exc).__name__
    for line in reversed((done.stdout or "").splitlines()):
        if line.strip().startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                break
    return ((done.stderr or done.stdout or "").strip().splitlines() or ["no answer"])[-1][:300]


def probe_command(access, name):
    bot = access["existing"].get(name)
    if bot:
        return [*bot["run"], "/usr/bin/python3", "-I", INSTALLED, "probe", bot["cli"]]
    return [*SESSION, "probe", name]


def check(access, *, only=None, run=subprocess.run):
    """Probe every bot (or ONLY one, and the one it is compared with), at the same time."""
    names = [*access["existing"], *managed()]
    if only is not None:
        names = [n for n in names if n in (only, access["reference"])]
    with ThreadPoolExecutor(8) as pool:
        replies = dict(zip(names, pool.map(lambda n: ask(probe_command(access, n), run), names), strict=True))
    return differences(access, replies)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="homebase-bot-access", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    for action, text in (("link", "as the bot: link the shared rules and skills"),
                         ("probe", "as the bot: print what it can reach")):
        sub.add_parser(action, help=text).add_argument("cli", choices=sorted(RULES))
    sub.add_parser("compare", help="as the owner: print the differences between the bots")
    sub.add_parser("git-list", help="as root: refresh the list of repos and worktrees")
    args = parser.parse_args(argv)
    access = load()
    if access is None:
        print("This machine has no shared access file, so bots made on the page stay strict.", file=sys.stderr)
        return 0 if args.action == "link" else 1
    if args.action == "link":
        link(access, args.cli, Path(os.environ["HOME"]))
    elif args.action == "probe":
        print(json.dumps(probe(access, args.cli)))
    elif args.action == "git-list":
        write_git_list(access)
    else:
        found = check(access)
        for name, lines in found.items():
            for line in lines:
                print(f"{name}: {line}")
        if not any(found.values()):
            print(f"All {len(found)} bots have the same access: {', '.join(found)}.")
        print("Meant to differ: " + "; ".join(meant(access)) + ".")
        return int(any(found.values()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
