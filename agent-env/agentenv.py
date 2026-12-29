#!/usr/bin/env python3
"""agent-env: run each AI coding agent as its own Unix user, boxed in (experimental).

    agentenv.py preflight                       checks this machine; no root needed
    agentenv.py plan    --config FILE           print every change apply would make (the default)
    agentenv.py apply   --config FILE           make the changes (root); rolls back on its own after
                                                2 minutes unless you run `confirm`
    agentenv.py confirm                         keep the changes (cancels the automatic rollback)
    agentenv.py verify  --config FILE           read-only checks of the live system against the config
    agentenv.py rollback                        undo the last apply

What it sets up, from the config (config.example.toml):
- a Unix user per agent and a shared group; your own user is the only one who may start agents
  (`sudo agent-session NAME`, a single sudoers line, with the session's output recorded);
- per agent, one systemd slice drop-in named to sort last (99-homebase-agent.conf): memory and task
  caps, and binding only to the agent port range, so no other drop-in can override them;
- an nftables table: agents may reach only their own port on a download proxy, the configured DNS
  servers and loopback ports in the agent range; the proxy's user may reach only the public internet;
- the download proxy (homebase-egress-proxy) as a system service.

Threat model: this protects the owner from the agents (credentials, home folder, network,
privileges). Separation between agents is partial, and it is not a VM or container boundary.
Standard library only (Python 3.11+).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE_DIR = Path("/var/lib/homebase-agents")
STATE = STATE_DIR / "state.json"
ROLLBACK_UNIT = "homebase-agents-rollback"
ROLLBACK_AFTER_SEC = 120
APPROVERD_GROUP = "approverd"
DEFAULT_REPOS_ROOT = "/srv/shared/code"
REPOS_ROOT_RE = re.compile(r"/[A-Za-z0-9._/@+-]+")
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,20}$")
SIZE_RE = re.compile(r"^\d+[KMGT]?$")


class ConfigError(ValueError):
    pass


# ----------------------------------------------------------------------------------------- config


@dataclass(frozen=True)
class Agent:
    name: str
    uid: int
    proxy_port: int
    memory_high: str
    memory_max: str
    command: str

    @property
    def user(self) -> str:
        return f"agent-{self.name}"


@dataclass(frozen=True)
class Config:
    owner: str
    group: str
    gid: int
    agents: tuple[Agent, ...]
    dns: tuple[str, ...]
    agent_ports: str
    proxy_user: str
    proxy_uid: int
    allow: tuple[str, ...]
    deny: tuple[str, ...]
    tasks_max: int
    hub_socket: str = ""
    approverd: bool = False
    approverd_services_user: tuple[str, ...] = ()
    approverd_services_system: tuple[str, ...] = ()
    repos_root: str = DEFAULT_REPOS_ROOT


def load_config(path: Path) -> Config:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    net, limits = data.get("network", {}), data.get("limits", {})
    agents = []
    for raw in data.get("agents") or []:
        a = Agent(name=str(raw.get("name", "")), uid=int(raw.get("uid", 0)), proxy_port=int(raw.get("proxy_port", 0)),
                  memory_high=str(raw.get("memory_high", "8G")), memory_max=str(raw.get("memory_max", "10G")),
                  command=str(raw.get("command", "bash")))
        if not NAME_RE.fullmatch(a.name):
            raise ConfigError(f"agent name {a.name!r}: lowercase letters, digits and -, starting with a letter")
        if not (1000 <= a.uid < 60000):
            raise ConfigError(f"agent {a.name}: uid must be 1000-59999")
        if not (1024 <= a.proxy_port < 20000):
            raise ConfigError(f"agent {a.name}: proxy_port must be 1024-19999 (below the agent port range)")
        for v in (a.memory_high, a.memory_max):
            if not SIZE_RE.fullmatch(v):
                raise ConfigError(f"agent {a.name}: memory sizes look like 8G or 512M")
        if not re.fullmatch(r"[A-Za-z0-9._/-]+", a.command):
            raise ConfigError(f"agent {a.name}: command must be a single program name or path")
        agents.append(a)
    if not agents:
        raise ConfigError("no [[agents]] in the config")
    for key in ("name", "uid", "proxy_port"):
        values = [getattr(a, key) for a in agents]
        if len(values) != len(set(values)):
            raise ConfigError(f"each agent needs its own {key}")
    ports = str(net.get("agent_ports", "20000-65535"))
    if not re.fullmatch(r"\d{4,5}-\d{4,5}", ports):
        raise ConfigError("network.agent_ports looks like 20000-65535")
    owner = str(data.get("owner", ""))
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", owner):
        raise ConfigError("owner must be your Unix user name")
    repos_root = str((data.get("approverd") or {}).get("repos_root", DEFAULT_REPOS_ROOT))
    if not REPOS_ROOT_RE.fullmatch(repos_root):
        raise ConfigError("approverd.repos_root must be an absolute folder path")
    return Config(
        owner=owner, group=str(data.get("group", "agents")), gid=int(data.get("gid", 1100)), agents=tuple(agents),
        dns=tuple(str(d) for d in net.get("dns", ["127.0.0.53"])), agent_ports=ports,
        proxy_user=str(net.get("proxy_user", "egress")), proxy_uid=int(net.get("proxy_uid", 999)),
        allow=tuple(str(s) for s in net.get("allow", [])), deny=tuple(str(s) for s in net.get("deny", [])),
        tasks_max=int(limits.get("tasks_max", 2048)), hub_socket=str((data.get("homebase") or {}).get("socket", "")),
        approverd=bool((data.get("approverd") or {}).get("enabled", False)),
        approverd_services_user=tuple((data.get("approverd") or {}).get("services_user", [])),
        approverd_services_system=tuple((data.get("approverd") or {}).get("services_system", [])),
        repos_root=repos_root,
    )


# ------------------------------------------------------------------------------------------- plan


@dataclass
class Plan:
    """What apply does: files to write (path -> (mode, content)) and commands, in order."""
    files: dict[str, tuple[int, str]] = field(default_factory=dict)
    commands: list[list[str]] = field(default_factory=list)
    users: list[str] = field(default_factory=list)   # users apply creates (rollback removes them)
    groups: list[str] = field(default_factory=list)


def slice_dropin(cfg: Config, a: Agent) -> str:
    return f"""# Written by homebase agent-env for {a.user}. Named 99-... so it sorts after every other drop-in
# (systemd applies drop-ins in file-name order across folders; a later file wins).
[Slice]
SocketBindAllow={cfg.agent_ports}
SocketBindDeny=any
MemoryHigh={a.memory_high}
MemoryMax={a.memory_max}
TasksMax={cfg.tasks_max}
"""


def nft_rules(cfg: Config) -> str:
    uids = ", ".join(str(a.uid) for a in cfg.agents)
    lo, hi = cfg.agent_ports.split("-")
    lines = [
        "# Written by homebase agent-env. Agents: only their proxy port, DNS and loopback agent ports.",
        "table inet homebase_agents",
        "delete table inet homebase_agents",
        "table inet homebase_agents {",
        "  # agent-guard (approverd) adds rules here while the owner has an agent's network safeguards off.",
        "  chain guard {",
        "  }",
        "  chain out {",
        "    type filter hook output priority 0; policy accept;",
        "    jump guard",
    ]
    for a in cfg.agents:
        lines.append(f"    meta skuid {a.uid} ip daddr 127.0.0.1 tcp dport {a.proxy_port} accept")
    lines.append(f"    meta skuid {{ {uids} }} ip daddr 127.0.0.1 tcp dport {lo}-{hi} accept")
    lines.append(f"    meta skuid {{ {uids} }} ip daddr 127.0.0.1 udp dport {lo}-{hi} accept")
    for dns in cfg.dns:
        family = "ip6" if ":" in dns else "ip"
        lines.append(f"    meta skuid {{ {uids} }} {family} daddr {dns} udp dport 53 accept")
        lines.append(f"    meta skuid {{ {uids} }} {family} daddr {dns} tcp dport 53 accept")
    if cfg.hub_socket:
        lines.append("    # homebase's socket door is a Unix socket: not affected by these rules")
    lines.append(f"    meta skuid {{ {uids} }} counter drop")
    ports = ", ".join(str(a.proxy_port) for a in cfg.agents)
    lines += [
        f"    meta skuid {cfg.proxy_uid} ip daddr 127.0.0.1 tcp sport {{ {ports} }} accept",
        *(f"    meta skuid {cfg.proxy_uid} {'ip6' if ':' in d else 'ip'} daddr {d} udp dport 53 accept" for d in cfg.dns),
        f"    meta skuid {cfg.proxy_uid} ip daddr {{ 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, "
        f"169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4 }} counter drop",
        f"    meta skuid {cfg.proxy_uid} ip6 daddr {{ ::1, fc00::/7, fe80::/10, ff00::/8 }} counter drop",
        "  }",
        "  chain in {",
        "    type filter hook input priority 0; policy accept;",
        '    iifname "lo" accept',
        f"    tcp dport {lo}-{hi} tcp flags & (syn | ack) == syn counter drop",
        "  }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def egress_config(cfg: Config) -> str:
    def toml_list(items):
        return "[" + ", ".join(json.dumps(i) for i in items) + "]"
    agents = "\n".join(f"{a.name} = {a.proxy_port}" for a in cfg.agents)
    return f"""# Written by homebase agent-env. The agents' download proxy (/usr/local/libexec/homebase-egress-proxy).
hub_socket = {json.dumps(cfg.hub_socket)}
log = "/var/log/homebase-egress/connections.jsonl"
ports = [443, 80]
limit_down_mb = 25
limit_up_mb = 5
limit_up_total_mb = 20
window_min = 15
allow = {toml_list(cfg.allow)}
deny = {toml_list(cfg.deny)}

[agents]
{agents}
"""


SUDOERS = """# Written by homebase agent-env (checked with visudo -c). The owner starts agents; nothing else.
Defaults!/usr/local/sbin/agent-session use_pty, log_output, iolog_dir=/var/log/sudo-io/agents
{owner} ALL=(root) NOPASSWD: /usr/local/sbin/agent-session
"""


def agent_session(cfg: Config) -> str:
    cases = "\n".join(
        f"  {a.name}) uid={a.uid}; port={a.proxy_port}; cmd={a.command} ;;" for a in cfg.agents)
    names = "|".join(a.name for a in cfg.agents)
    return f"""#!/bin/bash
# agent-session (homebase agent-env): sudo agent-session [sh] NAME [args...]
# Starts the agent's CLI (or a shell) as its own user inside its slice, with a clean environment and
# its proxy port. Arguments pass through to the CLI, which never runs as root.
set -euo pipefail
mode=cli
if [[ ${{1:-}} == sh ]]; then mode=sh; shift; fi
name=${{1:-}}
case "$name" in
{cases}
  *) echo "usage: agent-session [sh] {names} [args...]" >&2; exit 2 ;;
esac
shift
# Fail closed: without the network rules an agent would have open network access.
nft list table inet homebase_agents >/dev/null 2>&1 || {{ echo "agent-session: network rules not loaded; not starting" >&2; exit 1; }}
proxy=http://127.0.0.1:$port
run=(env -i HOME=/home/agent-$name USER=agent-$name LOGNAME=agent-$name PATH=/home/agent-$name/.local/bin:/usr/local/bin:/usr/bin:/bin
     LANG=C.UTF-8 TERM="${{TERM:-xterm-256color}}" HTTPS_PROXY=$proxy HTTP_PROXY=$proxy https_proxy=$proxy http_proxy=$proxy
     NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1)
cd /home/agent-$name
if [[ $mode == sh ]]; then set -- bash -l "$@"; else set -- "$cmd" "$@"; fi
exec systemd-run --scope --quiet --collect --slice="user-$uid.slice" --description="agent $name ($mode)" \\
  -- setpriv --reuid="$uid" --regid="$uid" --init-groups --reset-env -- "${{run[@]}}" "$@"
"""


FIREWALL_UNIT = """# Written by homebase agent-env.
[Unit]
Description=homebase agents' network rules (nftables)
Before=network-pre.target
Wants=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/homebase-agents.nft
ExecStop=/usr/sbin/nft delete table inet homebase_agents

[Install]
WantedBy=multi-user.target
"""

PROXY_UNIT = """# Written by homebase agent-env.
[Unit]
Description=homebase agents' download proxy
After=network-online.target homebase-agents-firewall.service
Requires=homebase-agents-firewall.service

[Service]
User={user}
Group={user}
ExecStart=/usr/bin/python3 /usr/local/libexec/homebase-egress-proxy /etc/homebase-egress.toml
LogsDirectory=homebase-egress
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
NoNewPrivileges=yes
Restart=on-failure

[Install]
WantedBy=multi-user.target
"""


def approverd_config(cfg: Config, owner_uid: int) -> str:
    agents = "\n".join(f'{a.uid} = {{ name = "{a.name}", user = "{a.user}" }}' for a in cfg.agents)
    return f"""# Written by homebase agent-env. Read by approverd only (root, 0600).
state_dir = "/var/lib/approverd"
socket = "/run/approverd/approverd.sock"
socket_group = "{APPROVERD_GROUP}"
mirrors_dir = "/var/lib/approverd-mirrors"
jak_uid = {owner_uid}
jak_user = "{cfg.owner}"
repos_root = "{cfg.repos_root}"
public_repos = []
data_roots = []
services_system = {json.dumps(list(cfg.approverd_services_system))}
services_user = {json.dumps(list(cfg.approverd_services_user))}

[limits]
max_pending_per_agent = 5
max_per_day = 20
auto_off_denials = 3
expire_hours = 24

[hub]
admin = "/usr/local/bin/homebase-admin"
deploy = ""
repo = "homebase"

[agents]
{agents}
"""


def guard_config(cfg: Config) -> str:
    return f"""# Written by homebase agent-env. Agents come from /etc/approverd.toml.
state_dir = "/var/lib/agent-guard"
log = "/var/log/agent-guard.log"
repos_root = "{cfg.repos_root}"
jak_user = "{cfg.owner}"
data = []
skip_repos = []
"""


def _owner_uid(owner: str) -> int:
    out = subprocess.run(["id", "-u", owner], capture_output=True, text=True).stdout.strip()
    return int(out) if out.isdigit() else 1000


def build_plan(cfg: Config, existing_users: set[str] | None = None, existing_groups: set[str] | None = None) -> Plan:
    existing_users = existing_users if existing_users is not None else _existing("passwd")
    existing_groups = existing_groups if existing_groups is not None else _existing("group")
    plan = Plan()
    if cfg.group not in existing_groups:
        plan.commands.append(["groupadd", "--gid", str(cfg.gid), cfg.group])
        plan.groups.append(cfg.group)
    if cfg.proxy_user not in existing_users:
        plan.commands.append(["useradd", "--system", "--uid", str(cfg.proxy_uid), "--user-group",
                              "--shell", "/usr/sbin/nologin", "--home-dir", "/nonexistent", cfg.proxy_user])
        plan.users.append(cfg.proxy_user)
    for a in cfg.agents:
        if a.user not in existing_users:
            plan.commands.append(["useradd", "--uid", str(a.uid), "--user-group", "--create-home",
                                  "--shell", "/bin/bash", "--groups", cfg.group, a.user])
            plan.users.append(a.user)
        plan.commands.append(["chmod", "700", f"/home/{a.user}"])
        plan.files[f"/etc/systemd/system/user-{a.uid}.slice.d/99-homebase-agent.conf"] = (0o644, slice_dropin(cfg, a))
    plan.commands.append(["usermod", "--append", "--groups", cfg.group, cfg.owner])
    plan.files["/etc/sudoers.d/homebase-agents"] = (0o440, SUDOERS.format(owner=cfg.owner))
    plan.files["/usr/local/sbin/agent-session"] = (0o755, agent_session(cfg))
    plan.files["/etc/homebase-agents.nft"] = (0o644, nft_rules(cfg))
    plan.files["/etc/systemd/system/homebase-agents-firewall.service"] = (0o644, FIREWALL_UNIT)
    plan.files["/etc/homebase-egress.toml"] = (0o644, egress_config(cfg))
    plan.files["/usr/local/libexec/homebase-egress-proxy"] = (0o755, (HERE / "egress-proxy").read_text(encoding="utf-8"))
    plan.files["/etc/systemd/system/homebase-egress-proxy.service"] = (0o644, PROXY_UNIT.format(user=cfg.proxy_user))
    if cfg.approverd:
        if APPROVERD_GROUP not in existing_groups:
            plan.commands.append(["groupadd", "--system", APPROVERD_GROUP])
            plan.groups.append(APPROVERD_GROUP)
        plan.commands.append(["usermod", "--append", "--groups", APPROVERD_GROUP, cfg.owner])
        for a in cfg.agents:
            plan.commands.append(["usermod", "--append", "--groups", APPROVERD_GROUP, a.user])
        ad = HERE / "approverd"
        for f in sorted((ad / "approverd").glob("*.py")):
            plan.files[f"/usr/local/lib/approverd/approverd/{f.name}"] = (0o644, f.read_text(encoding="utf-8"))
        for b in ("approverd", "approve", "propose"):
            plan.files[f"/usr/local/bin/{b}"] = (0o755, (ad / "bin" / b).read_text(encoding="utf-8"))
        plan.files["/usr/local/sbin/agent-guard"] = (0o755, (ad / "bin" / "agent-guard").read_text(encoding="utf-8"))
        plan.files["/etc/approverd.toml"] = (0o600, approverd_config(cfg, _owner_uid(cfg.owner)))
        plan.files["/etc/agent-guard.toml"] = (0o644, guard_config(cfg))
        for unit in ("approverd.service", "agent-guard-expire.service", "agent-guard-expire.timer"):
            plan.files[f"/etc/systemd/system/{unit}"] = (0o644, (ad / unit).read_text(encoding="utf-8"))
        plan.commands.append(["install", "-d", "-m", "750", "-o", cfg.owner, "-g", cfg.owner, "/var/lib/approverd-mirrors"])
    plan.commands += [
        ["visudo", "-cf", "/etc/sudoers.d/homebase-agents"],
        ["systemctl", "daemon-reload"],
        ["systemctl", "enable", "--now", "homebase-agents-firewall.service"],
        ["systemctl", "restart", "homebase-agents-firewall.service"],
        ["systemctl", "enable", "--now", "homebase-egress-proxy.service"],
        ["systemctl", "restart", "homebase-egress-proxy.service"],
    ]
    if cfg.approverd:
        plan.commands += [["systemctl", "enable", "--now", "approverd.service", "agent-guard-expire.timer"]]
    return plan


def _existing(db: str) -> set[str]:
    out = subprocess.run(["getent", db], capture_output=True, text=True).stdout
    return {line.split(":", 1)[0] for line in out.splitlines() if line}


def print_plan(plan: Plan, *, confirm: bool = True) -> None:
    print("== files (written with these modes; existing ones are backed up first)")
    for path, (mode, content) in plan.files.items():
        print(f"  {oct(mode)[2:]:>4} {path}  ({len(content.splitlines())} lines)")
    print("== commands, in order")
    for cmd in plan.commands:
        print("  " + " ".join(cmd))
    if confirm:
        print(f"== automatic rollback after {ROLLBACK_AFTER_SEC} s unless you run: agentenv.py confirm")


# ------------------------------------------------------------------------------------- apply/undo


def _need_root() -> None:
    if os.geteuid() != 0:
        raise SystemExit("run this with sudo (apply, confirm and rollback change the system)")


def apply(plan: Plan) -> None:
    _need_root()
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    backups = STATE_DIR / "backups"
    backups.mkdir(mode=0o700, exist_ok=True)
    state = {"files": {}, "users": plan.users, "groups": plan.groups, "confirmed": False}
    for path, (mode, content) in plan.files.items():
        p = Path(path)
        if p.exists():
            backup = backups / path.strip("/").replace("/", "__")
            shutil.copy2(p, backup)
            state["files"][path] = str(backup)
        else:
            state["files"][path] = None
        STATE.write_text(json.dumps(state, indent=1))
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".homebase-new")
        tmp.write_text(content, encoding="utf-8")
        tmp.chmod(mode)
        tmp.replace(p)
    STATE.write_text(json.dumps(state, indent=1))
    subprocess.run(["systemd-run", f"--unit={ROLLBACK_UNIT}", f"--on-active={ROLLBACK_AFTER_SEC}",
                    "--timer-property=AccuracySec=1s", sys.executable, str(Path(__file__).resolve()),
                    "rollback", "--if-unconfirmed"], check=True)
    for cmd in plan.commands:
        print("+ " + " ".join(cmd))
        subprocess.run(cmd, check=True)
    if any(p.endswith("/approverd.toml") for p in plan.files):
        print("\napproverd is installed. In a terminal (never a web page), enroll your authenticator:\n"
              "  sudo approverd enroll /etc/approverd.toml   # scan the QR code; keep the backup codes offline")
    print(f"\nApplied. Check that your sessions still work, then run within {ROLLBACK_AFTER_SEC} s:\n"
          f"  sudo {Path(__file__).resolve()} confirm\nOtherwise everything is undone automatically.")


def confirm() -> None:
    _need_root()
    state = json.loads(STATE.read_text())
    state["confirmed"] = True
    STATE.write_text(json.dumps(state, indent=1))
    subprocess.run(["systemctl", "stop", f"{ROLLBACK_UNIT}.timer"], check=False)
    print("Kept. Undo any time with: sudo agentenv.py rollback")


def rollback(if_unconfirmed: bool = False) -> None:
    _need_root()
    if not STATE.exists():
        print("nothing to roll back")
        return
    state = json.loads(STATE.read_text())
    if if_unconfirmed and state.get("confirmed"):
        return
    for unit in ("homebase-egress-proxy.service", "homebase-agents-firewall.service"):
        subprocess.run(["systemctl", "disable", "--now", unit], check=False)
    for path, backup in state["files"].items():
        p = Path(path)
        if backup:
            shutil.copy2(backup, p)
        else:
            p.unlink(missing_ok=True)
    for user in state.get("users", []):
        subprocess.run(["userdel", user], check=False)  # homes are kept; remove them yourself
    for group in state.get("groups", []):
        subprocess.run(["groupdel", group], check=False)
    subprocess.run(["systemctl", "daemon-reload"], check=False)
    STATE.rename(STATE.with_suffix(".rolled-back.json"))
    print("Rolled back: files restored or removed, services stopped, created users and groups removed "
          "(their home folders are kept).")


# ---------------------------------------------------------------------------------- checks (no root)


def _read(path: str) -> str:
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def _which(name: str) -> bool:
    """On PATH or in the sbin folders, which a normal user's PATH often lacks."""
    return bool(shutil.which(name) or any(Path(d, name).exists() for d in ("/usr/sbin", "/sbin")))


def preflight() -> list[tuple[str, str, str]]:
    """(status, check, detail) for this machine; read-only, no root needed."""
    out = []
    pid1 = _read("/proc/1/comm").strip()
    out.append(("ok" if pid1 == "systemd" else "fail", "systemd",
                "running" if pid1 == "systemd" else "PID 1 is not systemd. On WSL add [boot] systemd=true to "
                "/etc/wsl.conf, then run `wsl --shutdown` from Windows."))
    out.append(("ok" if _which("nft") else "fail", "nftables",
                "nft found" if _which("nft") else "install it: sudo apt install nftables"))
    out.append(("ok" if _which("setpriv") and _which("systemd-run") else "fail", "setpriv/systemd-run",
                "found" if _which("setpriv") else "install util-linux"))
    if Path("/proc/sys/fs/binfmt_misc/WSLInterop").exists() and "enabled" in _read("/proc/sys/fs/binfmt_misc/WSLInterop"):
        out.append(("fail", "WSL interop", "on: agents could start Windows programs outside every rule here. Add "
                    "[interop] enabled=false to /etc/wsl.conf, then `wsl --shutdown` from Windows."))
    elif "microsoft" in _read("/proc/version").lower():
        out.append(("ok", "WSL interop", "off"))
    if os.environ.get("SSH_CONNECTION"):
        out.append(("ok", "SSH", "the firewall rules apply only to agent and proxy users, not to your SSH session; "
                    "apply also rolls back on its own unless confirmed"))
    return out


def verify(cfg: Config) -> list[tuple[str, str, str]]:
    out = []
    users = _existing("passwd")
    for a in cfg.agents:
        out.append(("ok" if a.user in users else "fail", f"user {a.user}", "exists" if a.user in users else "missing"))
        shown = subprocess.run(["systemctl", "show", f"user-{a.uid}.slice", "-p", "MemoryHigh", "-p", "MemoryMax"],
                               capture_output=True, text=True).stdout
        want_high, want_max = _bytes(a.memory_high), _bytes(a.memory_max)
        got = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
        ok = got.get("MemoryHigh") == str(want_high) and got.get("MemoryMax") == str(want_max)
        out.append(("ok" if ok else "fail", f"memory caps {a.user}",
                    f"live {got.get('MemoryHigh')}/{got.get('MemoryMax')}, config {want_high}/{want_max}"
                    + ("" if ok else " (another drop-in overrides them? see `systemctl cat user-%d.slice`)" % a.uid)))
    nft = subprocess.run(["nft", "list", "table", "inet", "homebase_agents"], capture_output=True).returncode == 0
    out.append(("ok" if nft else "fail", "network rules", "loaded" if nft else "not loaded: sudo systemctl start homebase-agents-firewall"))
    proxy = subprocess.run(["systemctl", "is-active", "--quiet", "homebase-egress-proxy.service"]).returncode == 0
    out.append(("ok" if proxy else "fail", "download proxy", "active" if proxy else "not running: journalctl -u homebase-egress-proxy"))
    out.append(("ok" if Path("/etc/sudoers.d/homebase-agents").exists() else "fail", "sudoers", "present"))
    return out


def _bytes(size: str) -> int:
    units = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
    return int(size[:-1]) * units[size[-1]] if size[-1] in units else int(size)


def _report(rows) -> int:
    for status, check, detail in rows:
        print(f"[{status:^4}] {check}: {detail}")
    return 1 if any(r[0] == "fail" for r in rows) else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("preflight")
    for name in ("plan", "apply", "verify"):
        p = sub.add_parser(name)
        p.add_argument("--config", type=Path, required=True)
    sub.add_parser("confirm")
    rb = sub.add_parser("rollback")
    rb.add_argument("--if-unconfirmed", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "preflight":
        return _report(preflight())
    if a.cmd == "confirm":
        confirm()
        return 0
    if a.cmd == "rollback":
        rollback(a.if_unconfirmed)
        return 0
    try:
        cfg = load_config(a.config)
    except (ConfigError, OSError, tomllib.TOMLDecodeError) as exc:
        print(f"config: {exc}", file=sys.stderr)
        return 2
    if a.cmd == "verify":
        return _report(verify(cfg))
    plan = build_plan(cfg)
    print_plan(plan)
    if a.cmd == "apply":
        apply(plan)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
