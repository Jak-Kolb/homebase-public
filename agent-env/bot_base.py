"""Plan/install the M8 sandbox base. Run from a trusted release, as the installer owner."""
from __future__ import annotations

import argparse
import fcntl
import grp
import hashlib
import importlib.util
import ipaddress
import json
import os
import pwd
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import sys
import time
import tomllib
from dataclasses import replace
from pathlib import Path

import agentenv

HERE = Path(__file__).resolve().parent
BASE = "/etc/homebase-bots"
HOMES = "/var/lib/homebase-bots/homes"

POLICY_UNIT = """[Unit]
Description=Homebase bot network policy %i
Before=homebase-bot-proxy@%i.service homebase-bot@%i.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/homebase-bots/instances/%i/policy.nft
ExecStop=/usr/sbin/nft delete table inet %i

[Install]
WantedBy=multi-user.target
"""

PROXY_UNIT = """[Unit]
Description=Homebase bot download proxy %i
BindsTo=homebase-bot-policy@%i.service homebase-agents-firewall.service
After=homebase-bot-policy@%i.service homebase-agents-firewall.service network-online.target

[Service]
Type=notify
TimeoutStartSec=15
User={user}
Group={user}
SupplementaryGroups={group}
LogsDirectory=homebase-egress
LogsDirectoryMode=0750
ExecStartPre=+/usr/sbin/nft list table inet homebase_agents
ExecStart=/usr/bin/python3 -I /usr/local/libexec/homebase-egress-proxy /etc/homebase-bots/instances/%i/proxy.toml
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
{hidden}
PrivateTmp=yes
Restart=on-failure

[Install]
WantedBy=multi-user.target
"""

_BOT_UNIT = """[Unit]
Description=Homebase local bot %i
BindsTo=homebase-bot-policy@%i.service homebase-bot-proxy@%i.service approverd.service agent-guard-expire.timer
After=homebase-bot-policy@%i.service homebase-bot-proxy@%i.service approverd.service agent-guard-expire.timer
StartLimitIntervalSec=300
StartLimitBurst=3

[Service]
User=agent-%i
{shared_env}EnvironmentFile=/etc/homebase-bots/instances/%i/environment
RuntimeDirectory=homebase-bot-%i
RuntimeDirectoryMode=0700
{umask}
ExecStartPre=+/usr/sbin/nft list table inet %i
ExecStart=/usr/bin/python3 -I /usr/local/libexec/homebase-bot.py --managed /var/lib/homebase-bots/homes/agent-%i/runner
{sandbox}KillMode=control-group
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
"""

# Without an access file: a bot sees its own folder and nothing shared.
_STRICT = """MemoryHigh=8G
MemoryMax=10G
TasksMax=2048
SocketBindDeny=any
NoNewPrivileges=yes
PrivateTmp=yes
PrivateIPC=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
{hidden}
ReadWritePaths=/var/lib/homebase-bots/homes/agent-%i
RestrictSUIDSGID=yes
RestrictNamespaces=yes
CapabilityBoundingSet=
"""

GIT_SERVICE = """[Unit]
Description=List the shared repos and their worktrees for the bots' git

[Service]
Type=oneshot
TimeoutStartSec=30
ExecStart=/usr/bin/python3 -I /usr/local/libexec/homebase-bot-access.py git-list
NoNewPrivileges=yes
CapabilityBoundingSet=CAP_DAC_READ_SEARCH
ProtectSystem=strict
ReadWritePaths=/etc/homebase-bots
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
PrivateNetwork=yes
"""

GIT_TIMER = """[Unit]
Description=Refresh the bots' list of repos and worktrees

[Timer]
OnBootSec=30
OnUnitActiveSec=60
AccuracySec=5

[Install]
WantedBy=timers.target
"""


GUARD_CONFIGS = (Path("/etc/agent-guard.toml"), Path("/etc/approverd.toml"))


def adopted_repos_root():
    """The shared repos folder an adopted approverd is configured with, or None."""
    for file in GUARD_CONFIGS:
        try:
            root = tomllib.loads(file.read_text()).get("repos_root")
        except OSError:
            continue
        if root:
            return str(root)
    return None


def hidden_line(paths):
    """The InaccessiblePaths line of the strict units: the given folders, then the Windows drives."""
    for path in paths:
        if not agentenv.REPOS_ROOT_RE.fullmatch(path):
            raise ValueError(f"Cannot hide {path!r}: give an absolute folder path.")
    return "InaccessiblePaths=" + " ".join(f"-{path}" for path in dict.fromkeys([*paths, "/mnt/c", "/mnt/wslg"]))


def bot_unit(access=None, hidden=(agentenv.DEFAULT_REPOS_ROOT,)):
    """The strict unit, or with an access file the one that gives a bot what every bot on this machine has.

    sudo, the shared folders and the tools under the owner's home need the strict lines gone, so those bots are
    held by what holds the others: their own Unix user, folder permissions, network rules and memory limits.
    """
    if access is None:
        umask, shared_env, sandbox = "0077", "", _STRICT.replace("{hidden}", hidden_line(hidden))
    else:
        limits, paths = access["limits"], access["paths"]
        umask, shared_env = access["umask"], "EnvironmentFile=/etc/homebase-bots/bot.env\n"
        sandbox = (f"MemoryHigh={limits['memory_high']}\nMemoryMax={limits['memory_max']}\nTasksMax={limits['tasks']}\n"
                   f"SocketBindAllow={access['network']['ports']}\nSocketBindDeny=any\n"
                   + "".join(f"TemporaryFileSystem={path}:ro\n" for path in paths["empty"])
                   + "".join(f"InaccessiblePaths=-{path}\n" for path in paths["hidden"]))
    return (_BOT_UNIT.replace("{umask}", f"UMask={umask}").replace("{shared_env}", shared_env)
            .replace("{sandbox}", sandbox))


SUDOERS_BOTS = """# Written by homebase bot_base (checked with visudo -c). Owner reaches managed bots; nothing else.
# Keep use_pty (blocks TIOCSTI), omit log_output so interactive CLI sign-in codes/tokens are never logged.
Defaults!/usr/local/sbin/homebase-bot-session use_pty
{owner} ALL=(root) NOPASSWD: /usr/local/sbin/homebase-bot-session
"""


def detect_dns(resolv_path=Path("/etc/resolv.conf"), fallback=("127.0.0.53",)):
    """Read valid nameserver IPs from resolv.conf (handles WSL2 resolvers like 10.255.255.254)."""
    found = []
    try:
        text = Path(resolv_path).read_text(encoding="utf-8")
    except OSError:
        return tuple(fallback)
    for line in text.splitlines():
        parts = line.split("#", 1)[0].split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            raw = parts[1].split("%", 1)[0]
            try:
                addr = ipaddress.ip_address(raw).compressed
            except ValueError:
                continue
            if addr not in found:
                found.append(addr)
    return tuple(found) if found else tuple(fallback)


def first_free(candidates, lookup):
    for value in candidates:
        try:
            lookup(value)
        except KeyError:
            return value
    raise ValueError("No free numeric identity for the sandbox base.")


APPROVERD_MANAGED_FILES = (
    "/etc/approverd.toml",
    "/etc/systemd/system/approverd.service",
    "/etc/systemd/system/agent-guard-expire.service",
    "/etc/systemd/system/agent-guard-expire.timer",
    "/usr/local/bin/approverd",
    "/usr/local/bin/propose",
    "/usr/local/bin/approve",
    "/usr/local/sbin/agent-guard",
)

RUNNER = "/usr/local/libexec/homebase-bot.py"
# The dc3b9e7 runner can be installed with a stale base-install record. Only this exact release may differ.
RELEASED_RUNNER_SHA256 = "115716446d978b3934f5aa27e4519f33f3ae8a292c2a615b1f6e66ef1dedfa8f"

# Files an adopted install may replace, by the SHA-256 of the exact contents an earlier release put there.
# The old file is backed up beside the install record, and uninstall puts it back.
REPLACEABLE = {
    RUNNER: {
        "0136040cbca8912644f5ec696124e270c36cbd7d13cf6292fcef90134afe0c28",
        "0de69c7024d1276c377ffc31f99f3295a0866ce6627a1e785003ff786e8a5e87",
        "5e0344e475970945beb5c40f968681d5ecaf59f2883b1bc80d2288a1af4346aa",
        "8aeb6ee10096f05cea853c1ad4e7b0d0572ea406c0af529262f8405d294a1ccd",
        "7ccc2f7f1744596985773aa23ced1ec85e50693ca15953b09b1d5aa183c9f77e",
        "43d20f1cfba2210bf22a5e444c598d9cde7e47cb238ae8e9682f8790751c0399",
        "19275c464138df6fc8613e0944947665acaf51b3286063f99903d8eb30f9eb49",
        "78295e9a0890ac30323ac35c6d4c40f27844f26ac001b5916b572937f6c20332",
    },
}


ACCESS_SOURCE = HERE.parent / "hub/src/homebase/bot_access.py"


def load_access(file):
    spec = importlib.util.spec_from_file_location("homebase_bot_access", ACCESS_SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    access = module.load(file)
    if access is None:
        raise ValueError(f"There is no access file at {file}.")
    return module, access


def git_identity(owner):
    """The name and email every bot commits with: the owner's own."""
    file = Path(pwd.getpwnam(owner).pw_dir) / ".gitconfig"
    out = [subprocess.run(["git", "config", "--file", str(file), "--no-includes", "--get", key],
                          capture_output=True, text=True).stdout.strip() for key in ("user.name", "user.email")]
    if not all(out) or any(c in "".join(out) for c in '"\\\n'):
        raise ValueError(f"Set user.name and user.email in {file} first; the bots commit with them.")
    return tuple(out)


def plan(owner, dns=None, *, group=None, proxy_user=None, hub_socket=None, adopt_existing=False, access=None, hide=()):
    module, shared = load_access(access) if access else (None, None)
    user = pwd.getpwnam(owner)
    if not user.pw_uid:
        raise ValueError("Select the unprivileged hub owner.")
    # Agent-env's config template describes legacy static agents. This path only installs the base.
    base_cfg = agentenv.load_config(HERE / "config.example.toml")
    target_group = group or base_cfg.group
    target_proxy_user = proxy_user or base_cfg.proxy_user
    target_socket = hub_socket or "/run/homebase/mcp.sock"
    cfg = replace(base_cfg, owner=owner, group=target_group, proxy_user=target_proxy_user, agents=(),
                  approverd=not adopt_existing, hub_socket=target_socket)
    resolvers = tuple(ipaddress.ip_address(d).compressed for d in dns) if dns else detect_dns(fallback=cfg.dns)
    cfg = replace(cfg, dns=resolvers)
    if STATE.exists():
        saved = json.loads(STATE.read_text())
        gid, proxy_uid = saved["gid"], saved["proxy_uid"]
    else:
        try:
            gid = grp.getgrnam(cfg.group).gr_gid
            if gid == 0 or (gid < 1000 and not group):
                raise ValueError("Existing system group cannot be adopted for sandbox access.")
        except KeyError:
            gid = first_free(range(cfg.gid, 60000), grp.getgrgid)
        proxy_uid = first_free(range(999, 199, -1), pwd.getpwuid)
    cfg = replace(cfg, gid=gid, proxy_uid=proxy_uid)
    base = agentenv.build_plan(cfg)
    if adopt_existing:
        for path in list(base.files):
            if path in APPROVERD_MANAGED_FILES or path.startswith("/usr/local/lib/approverd"):
                base.files.pop(path, None)
        base.commands = [
            cmd for cmd in base.commands
            if not any(tok in ("approverd.service", "agent-guard-expire.timer", "/var/lib/approverd",
                               "/var/lib/approverd-mirrors", "/var/lib/agent-guard",
                               agentenv.APPROVERD_GROUP) for tok in cmd)
        ]
        base.groups = [g for g in base.groups if g[0] != agentenv.APPROVERD_GROUP]
    # Dynamic accounts have no static login helper or global agent policy. The proxy service
    # is instantiated per connection. The global table protects the shared outbound proxy UID.
    for name in ("/etc/sudoers.d/homebase-agents", "/usr/local/sbin/agent-session", "/etc/homebase-egress.toml",
                 "/etc/systemd/system/homebase-egress-proxy.service"):
        base.files.pop(name)
    # Keep the existing proxy UID restrictions. Dynamic bot UIDs get independent
    # nft tables at enrollment. No host-wide inbound port rule is needed here.
    rules = agentenv.nft_rules(cfg).splitlines()
    end = rules.index("  chain in {")
    rules = [line for line in rules[:end] if "{  }" not in line] + ["}"]
    idx = next(i for i, line in enumerate(rules) if f"meta skuid {cfg.proxy_uid} " in line)
    tcp_dns = [f"    meta skuid {cfg.proxy_uid} {'ip6' if ':' in d else 'ip'} daddr {d} tcp dport 53 accept" for d in cfg.dns]
    rules[idx:idx] = [
        f"    meta skuid {cfg.proxy_uid} ip daddr 127.0.0.1 tcp sport 11000-18999 tcp flags & (syn | ack) != syn counter accept",
        *tcp_dns,
    ]
    rules = [
        line.replace("ip6 daddr { ::1, fc00::/7,", "ip6 daddr { ::, ::1, ::ffff:0:0/96, fc00::/7,")
        for line in rules
    ]
    # Also block host-local routes (including globally routable host IPv4/IPv6) for proxy_uid after its
    # established loopback reply and narrow DNS port-53 rules.
    drop4_idx = next(i for i, line in enumerate(rules) if f"meta skuid {cfg.proxy_uid} ip daddr {{" in line)
    rules[drop4_idx:drop4_idx] = [
        f'    meta skuid {cfg.proxy_uid} oifname "lo" counter drop',
        f"    meta skuid {cfg.proxy_uid} fib daddr type {{ local, broadcast, anycast, multicast }} counter drop",
    ]
    # Fail-closed catch-all for managed bot UIDs (41000-48999): if a per-bot table disappears,
    # packets lack the kernel-only allow mark (0x48420001) and are dropped here at priority 0.
    close_idx = len(rules) - 1 - rules[::-1].index("  }")
    rules[close_idx:close_idx] = [
        "    meta skuid 41000-48999 meta mark 0x48420001 counter accept",
        "    meta skuid 41000-48999 counter drop",
    ]
    base.files["/etc/homebase-agents.nft"] = 0o644, "\n".join(rules) + "\n"
    base.commands = [cmd for cmd in base.commands if cmd[0] != "visudo" and
                     "homebase-egress-proxy.service" not in cmd]
    base.files["/usr/local/sbin/homebase-bot-session"] = 0o755, (HERE / "homebase-bot-session").read_text()
    base.files["/etc/sudoers.d/homebase-bots"] = 0o440, SUDOERS_BOTS.format(owner=owner)
    sock_dir = str(Path(cfg.hub_socket).parent)
    base.commands += [["visudo", "-cf", "/etc/sudoers.d/homebase-bots"],
                      ["install", "-d", "-m", "755", BASE], ["install", "-d", "-m", "711", HOMES], ["install", "-d", "-m", "755", BASE + "/instances"]]
    if not adopt_existing:
        base.commands.append(["install", "-d", "-m", "2750", "-o", owner, "-g", cfg.group, sock_dir])
        base.files["/etc/tmpfiles.d/homebase-bots.conf"] = (0o644, f"d {sock_dir} 2750 {owner} {cfg.group} -\n")
    base.commands.append(["chown", f"{owner}:{owner}", BASE + "/hub.env"])
    repos_root = adopted_repos_root() if adopt_existing else cfg.repos_root
    hidden = [*([repos_root] if repos_root else []), *hide]
    proxy = PROXY_UNIT.format(user=cfg.proxy_user, group=cfg.group, hidden=hidden_line(hidden))
    for name, unit in (("policy@", POLICY_UNIT), ("proxy@", proxy)):
        base.files[f"/etc/systemd/system/homebase-bot-{name}.service"] = 0o644, unit
    base.files["/etc/systemd/system/homebase-bot@.service"] = 0o644, bot_unit(shared, hidden)
    base.files["/usr/local/bin/homebase-mcp"] = 0o755, (HERE / "homebase-mcp").read_text()
    base.files[RUNNER] = 0o644, (HERE.parent / "hub/src/homebase/bot_runner.py").read_text()
    base.files["/usr/local/libexec/homebase-bot-usage.py"] = 0o644, (HERE.parent / "hub/src/homebase/bot_usage.py").read_text()
    data = {"schema": 1, "group": cfg.group, "gid": gid, "proxy_user": cfg.proxy_user, "proxy_uid": proxy_uid,
            "hub_socket": cfg.hub_socket, "adopted_approverd": bool(adopt_existing),
            "dns": list(cfg.dns), "allow": cfg.allow, "deny": cfg.deny}
    if hide:
        data["hide"] = list(hide)
    if adopt_existing:
        # The adopted host already has its own proxy UID in HOMEBASE_EGRESS_UID. The new per-bot proxy
        # goes in a separate variable that older hub releases ignore, so a rollback still starts.
        egress_line = f"HOMEBASE_BOT_EGRESS_UID={proxy_uid}\n"
    else:
        egress_line = f"HOMEBASE_EGRESS_UID={cfg.proxy_uid}\n"
    base.files[BASE + "/hub.env"] = 0o600, (
        f"HOMEBASE_MCP=1\nHOMEBASE_MCP_SOCKET={cfg.hub_socket}\n" + egress_line)
    base.files[BASE + "/base.toml"] = 0o600, "".join(f"{key} = {json.dumps(val)}\n" for key, val in data.items())
    if shared:
        base.files[BASE + "/access.toml"] = 0o644, Path(access).read_text()
        base.files[BASE + "/bot.env"] = 0o644, module.env_text(shared, cfg.hub_socket)
        base.files[BASE + "/gitconfig"] = 0o644, module.gitconfig_text(shared, *git_identity(owner))
        base.files["/usr/local/libexec/homebase-bot-access.py"] = 0o644, ACCESS_SOURCE.read_text()
        base.files["/etc/systemd/system/homebase-bot-git.service"] = 0o644, GIT_SERVICE
        base.files["/etc/systemd/system/homebase-bot-git.timer"] = 0o644, GIT_TIMER
    return base


STATE = Path("/var/lib/homebase-bots/base-install.json")
SYSTEMD_DIR = Path("/etc/systemd/system")
APPROVERD_DIR = Path("/var/lib/approverd")
MIRRORS_DIR = Path("/var/lib/approverd-mirrors")
RUN_HOMEBASE = Path("/run/homebase")
RUN_APPROVERD = Path("/run/approverd")
GUARD_STATE = Path("/var/lib/agent-guard/state.json")
GUARD_LOG = Path("/var/log/agent-guard.log")
UNITS = ("agent-guard-expire.timer", "approverd.service", "homebase-agents-firewall.service")


def save(state):
    with tempfile.NamedTemporaryFile(dir=STATE.parent, mode="w", delete=False) as file:
        json.dump(state, file)
        file.flush()
        os.fsync(file.fileno())
    os.replace(file.name, STATE)


def run(*argv, check=True):
    return subprocess.run(argv, check=check)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def adopt_preflight(base):
    """List every file an --adopt-existing install would create or replace.

    A file that already exists and is byte-identical is kept ("identical"). A file that exists with
    different content, or is a symlink or not a regular file, is "unexpected" and aborts the install,
    unless it is exactly the older file listed in REPLACEABLE. Returns (lines, unexpected, identical).
    """
    lines, unexpected, identical = [], [], []
    for name in sorted(base.files):
        _, content = base.files[name]
        file = Path(name)
        if not os.path.lexists(file):
            lines.append(f"create        {name}")
        elif file.is_symlink() or not file.is_file():
            lines.append(f"unexpected    {name} (exists and is not a regular file)")
            unexpected.append(name)
        elif file.read_bytes() == content.encode():
            lines.append(f"identical     {name} (already present, kept)")
            identical.append(name)
        elif digest(file.read_bytes()) in REPLACEABLE.get(name, ()):
            lines.append(f"back up + replace {name} (known older version; uninstall puts it back)")
        else:
            lines.append(f"would replace {name} (exists with different content)")
            unexpected.append(name)
    return lines, unexpected, identical


def prepare(base, owner):
    # A fresh base may adopt the shared group when its numeric identity matches.
    # Reusing an unrelated system UID for the egress proxy would change its firewall.
    config = tomllib.loads(base.files[BASE + "/base.toml"][1])
    group, gid = config["group"], config["gid"]
    proxy, uid = config.get("proxy_user", "egress"), config["proxy_uid"]
    adopted_approverd = bool(config.get("adopted_approverd", False))
    try:
        existing = grp.getgrnam(group)
        if existing.gr_gid != gid:
            raise ValueError("Existing shared group has a different GID.")
    except KeyError:
        try:
            grp.getgrgid(gid)
        except KeyError:
            pass
        else:
            raise ValueError("Shared group GID is occupied.")
    try:
        pwd.getpwnam(proxy)
    except KeyError:
        pass
    else:
        raise ValueError("Existing proxy account needs explicit adoption.")
    try:
        pwd.getpwuid(uid)
    except KeyError:
        pass
    else:
        raise ValueError("Proxy UID is occupied.")
    if adopted_approverd:
        special = [BASE, BASE + "/instances", HOMES]
    else:
        special = [str(APPROVERD_DIR), str(APPROVERD_DIR / "payloads"), str(APPROVERD_DIR / "backups"),
                   str(GUARD_STATE.parent), str(MIRRORS_DIR), BASE, BASE + "/instances",
                   str(GUARD_LOG), str(RUN_HOMEBASE), str(RUN_APPROVERD), HOMES]
    occupied = [p for p in [*base.files, *special] if os.path.lexists(p)]
    preexisting, replaced = [], {}
    if adopted_approverd:
        lines, unexpected, identical = adopt_preflight(base)
        special_occupied = [p for p in special if os.path.lexists(p)]
        if unexpected or special_occupied:
            raise ValueError("Existing sandbox resources differ from this release; review them first. "
                             "No installation performed.\n" + "\n".join(lines)
                             + "".join(f"\nunexpected directory {d}" for d in special_occupied))
        preexisting = identical
        occupied = []
        replaced = {name: {"sha256": digest(Path(name).read_bytes()), "backup": str(STATE.parent / f"{Path(name).name}.replaced")}
                    for name in base.files if name not in identical and os.path.lexists(name)}
    if occupied or (not adopted_approverd and agentenv.STATE.exists()):
        raise ValueError("Existing sandbox resources need an adoption plan. No installation performed.")
    paths = set()
    for name in [*base.files, *special]:
        p = Path(name) if name in special and not name.endswith(".log") else Path(name).parent
        while not p.exists():
            paths.add(str(p))
            p = p.parent
    owner_groups = os.getgrouplist(owner, pwd.getpwnam(owner).pw_gid)
    try:
        approverd_join = grp.getgrnam(agentenv.APPROVERD_GROUP).gr_gid not in owner_groups
    except KeyError:
        approverd_join = True
    preexisting_approverd = any(p.exists() for p in (APPROVERD_DIR / "approverd.db", APPROVERD_DIR / "codes.json"))
    return {"schema": 1, "owner": owner, "group": group, "gid": gid, "proxy_user": proxy, "proxy_uid": uid,
            "adopted_approverd": adopted_approverd, "preserve_approverd_state": adopted_approverd or preexisting_approverd,
            "ready": False, "files": {p: digest(s.encode()) for p, (_, s) in base.files.items()},
            "directories": sorted(paths, key=len, reverse=True), "users": base.users, "groups": base.groups,
            "preexisting_files": sorted(preexisting), "replaced": replaced,
            "join": gid not in owner_groups, "approverd_join": False if adopted_approverd else approverd_join}


def _is_active(unit):
    return run("systemctl", "is-active", "--quiet", unit, check=False).returncode == 0


def _approverd_diagnostics():
    parts = []
    for label, cmd in (
        ("systemctl status approverd.service", ["systemctl", "status", "approverd.service", "--no-pager"]),
        ("journalctl -u approverd.service", ["journalctl", "-u", "approverd.service", "-n", "40", "--no-pager"]),
    ):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            output = ((proc.stdout or "") + (proc.stderr or "")).strip() or f"(exit {proc.returncode}, no output)"
        except OSError as exc:
            output = f"(failed to collect: {exc})"
        parts.append(f"--- {label} ---\n{output}")
    return "\n".join(parts)


def _probe_approverd(socket_path, timeout=2.0):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(socket_path))
        sock.sendall(b'{"op": "switches"}\n')
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    if not data:
        raise ValueError("empty reply from approverd")
    return json.loads(data)


def wait_approverd_ready(socket_path=None, *, timeout=15.0, interval=0.2,
                         probe=None, collect_diagnostics=None,
                         clock=time.monotonic, sleep=time.sleep):
    """Wait for approverd to accept a read-only RPC probe; include unit status and logs on failure."""
    sock_path = Path(socket_path) if socket_path is not None else (RUN_APPROVERD / "approverd.sock")
    probe_fn = probe or _probe_approverd
    diag_fn = collect_diagnostics or _approverd_diagnostics
    deadline = clock() + timeout
    last_error = "not attempted"
    while True:
        remaining = deadline - clock()
        try:
            reply = probe_fn(sock_path, max(0.2, min(2.0, remaining if remaining > 0 else 0.2)))
            if isinstance(reply, dict) and reply.get("ok") is True:
                return reply
            last_error = f"unexpected reply: {reply!r}"
            if isinstance(reply, dict) and reply.get("ok") is False:
                break
        except (OSError, ValueError) as exc:
            last_error = str(exc)
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(interval, remaining))
    raise RuntimeError(f"approverd not ready at {sock_path} within {timeout:.1f}s ({last_error})\n{diag_fn()}")


def _has_bots():
    db = APPROVERD_DIR / "approverd.db"
    if db.exists():
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='managed_bots'").fetchone() and conn.execute(
                    "SELECT 1 FROM managed_bots LIMIT 1").fetchone():
                return True
    instances = Path(BASE) / "instances"
    return instances.is_dir() and any(instances.iterdir())


def uninstall(state, *, rollback=False):
    if state.get("upgrade"):
        raise ValueError("Run undo-upgrade first, so the files the upgrade replaced are put back.")
    replaced = state.get("replaced") or {}
    # Verify files first before touching any service so edited-file refusal is non-destructive.
    for name, sha in state["files"].items():
        file = Path(name)
        if os.path.lexists(file):
            # A half-finished install can still have the older file it was about to replace.
            known = {sha, replaced.get(name, {}).get("sha256", sha)}
            if file.is_symlink() or not file.is_file() or digest(file.read_bytes()) not in known:
                raise ValueError(f"Preserve the edited installation file before uninstall: {name}")
    adopted = bool(state.get("adopted_approverd"))
    preserve_approverd = adopted or bool(state.get("preserve_approverd_state"))
    proxy_name = state.get("proxy_user", "egress")
    group_name = state.get("group", "agents")
    # Quiesce approverd BEFORE checking managed_bots when this base owns approverd.
    approverd_unit = SYSTEMD_DIR / "approverd.service"
    approverd_was_active = False
    if not adopted and approverd_unit.exists():
        approverd_was_active = _is_active("approverd.service")
        stop_res = run("systemctl", "stop", "approverd.service", check=False)
        if not rollback and stop_res.returncode != 0:
            raise ValueError("Could not stop approverd.service before uninstall; aborting.")
        if _is_active("approverd.service"):
            raise ValueError("approverd.service is still active after stop; aborting uninstall.")
    if _has_bots():
        if approverd_was_active and not rollback:
            run("systemctl", "start", "approverd.service", check=False)
        raise ValueError("Disconnect managed bots before removing the base.")
    units_to_stop = ("homebase-agents-firewall.service",) if adopted else UNITS
    for unit in units_to_stop:
        if (SYSTEMD_DIR / unit).exists():
            run("systemctl", "disable", "--now", unit, check=not rollback)
            if _is_active(unit):
                raise ValueError(f"{unit} remained active during uninstall; aborting.")
    for name in state["users"]:
        try:
            entry = pwd.getpwnam(name)
        except KeyError:
            continue
        if name != proxy_name or entry.pw_uid != state["proxy_uid"] or entry.pw_dir != "/nonexistent":
            raise ValueError("Proxy account ownership changed.")
        run("userdel", name)
    try:
        group = grp.getgrnam(group_name)
    except KeyError:
        group = None
    if group and group.gr_gid == state["gid"]:
        if state["join"] and state["owner"] in group.gr_mem:
            run("gpasswd", "-d", state["owner"], group_name)
        if group_name in state["groups"]:
            if grp.getgrnam(group_name).gr_mem:
                raise ValueError("Other accounts now use the shared group.")
            run("groupdel", group_name)
    if not adopted:
        try:
            approverd_grp = grp.getgrnam(agentenv.APPROVERD_GROUP)
        except KeyError:
            approverd_grp = None
        if approverd_grp:
            if state.get("approverd_join") and state["owner"] in approverd_grp.gr_mem:
                run("gpasswd", "-d", state["owner"], agentenv.APPROVERD_GROUP)
            if agentenv.APPROVERD_GROUP in state["groups"]:
                if grp.getgrnam(agentenv.APPROVERD_GROUP).gr_mem:
                    raise ValueError("Other accounts now use the approverd group.")
                run("groupdel", agentenv.APPROVERD_GROUP)
    preexisting = set(state.get("preexisting_files") or ())
    for name in state["files"]:
        if name in preexisting:
            continue  # identical file that existed before an adopted install; leave it
        if name in replaced:
            backup = Path(replaced[name]["backup"])
            if backup.exists():
                shutil.copy2(backup, name)
                backup.unlink()
            continue
        Path(name).unlink(missing_ok=True)
    run("systemctl", "daemon-reload", check=not rollback)
    # Never delete pre-existing or adopted approverd/guard state (authenticator codes, proposals).
    if not preserve_approverd:
        for name in ("approverd.db", "approverd.db-wal", "approverd.db-shm", "codes.json"):
            (APPROVERD_DIR / name).unlink(missing_ok=True)
        for path in (GUARD_STATE, GUARD_LOG):
            path.unlink(missing_ok=True)
    protected_roots = (str(APPROVERD_DIR), str(GUARD_STATE.parent), str(MIRRORS_DIR), str(RUN_APPROVERD))
    for name in state["directories"]:
        if preserve_approverd and any(name == r or name.startswith(r + "/") for r in protected_roots):
            continue
        directory = Path(name)
        if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
            directory.rmdir()
    STATE.unlink(missing_ok=True)


def install(base, owner, options=None):
    if STATE.exists():
        state = json.loads(STATE.read_text())
        if state["owner"] != owner:
            raise ValueError("The installed base belongs to another owner.")
        if state["ready"]:
            if any(Path(p).is_symlink() or not Path(p).is_file() or Path(p).read_text() != s for p, (_, s) in base.files.items()):
                raise ValueError("Sandbox base differs from this release; review the upgrade.")
            return
        uninstall(state, rollback=True)
        base = plan(owner, **(options or {}))
    state = prepare(base, owner)
    save(state)
    try:
        for name, old in state["replaced"].items():
            shutil.copy2(name, old["backup"])
        for name, (mode, content) in base.files.items():
            file = Path(name)
            file.parent.mkdir(parents=True, exist_ok=True)
            tmp_name = None
            try:
                with tempfile.NamedTemporaryFile(dir=file.parent, mode="w", delete=False) as tmp:
                    tmp_name = tmp.name
                    tmp.write(content)
                    os.fchmod(tmp.fileno(), mode)
                os.replace(tmp_name, file)
            except Exception:
                if tmp_name:
                    Path(tmp_name).unlink(missing_ok=True)
                raise
        for directory in ("/usr/local/lib/approverd", "/usr/local/lib/approverd/approverd", "/usr/local/libexec"):
            if directory in state["directories"]:
                Path(directory).chmod(0o755)
        for cmd in base.commands:
            run(*cmd)
        wait_approverd_ready()
        state["ready"] = True
        save(state)
    except Exception:
        uninstall(state, rollback=True)
        raise


def _overlay(access):
    """Files outside the base that follow the same list, such as the older bots' start script: name -> (mode, text)."""
    data, out = tomllib.loads(Path(access).read_text()), {}
    for item in data.get("files", []):
        if set(item) != {"to", "from", "mode"} or not Path(item["to"]).is_absolute() or int(item["mode"], 8) & 0o022:
            raise ValueError(f"access.toml: check [[files]] {item}.")
        out[item["to"]] = int(item["mode"], 8), (Path(access).parent / item["from"]).read_text()
    return out


def upgrade_steps(base, access, state):
    """What an upgrade would write: [(line to print, name, mode, content)], and the files that stop it."""
    overlay, steps, refused = _overlay(access), [], []
    for name, (mode, content) in sorted({**base.files, **overlay}.items()):
        file = Path(name)
        if not os.path.lexists(file):
            steps.append((f"create   {name}", name, mode, content))
        elif file.is_symlink() or not file.is_file():
            refused.append(name)
        elif (current := file.read_bytes()) == content.encode():
            continue
        elif (name in overlay or digest(current) == state["files"].get(name)
              or (name == RUNNER and name in state["files"] and digest(current) == RELEASED_RUNNER_SHA256)):
            steps.append((f"replace  {name} (a copy is kept)", name, mode, content))
        else:
            refused.append(name)
    return steps, refused


def _put(name, data, mode, owner):
    """Write one file in one step, with the owner the file it replaces had."""
    file = Path(name)
    file.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as tmp:
        tmp.write(data)
        os.fchmod(tmp.fileno(), mode)
        os.fchown(tmp.fileno(), *owner)
    os.replace(tmp.name, file)


def _sites_from(file):
    """The shared site list a page-made bot's proxy read at its start, if it has one."""
    return tomllib.loads(file.read_text()).get("sites_from") if file.is_file() else None


def _activate(names):
    """Load what changed, and only that."""
    if any("/etc/systemd/system/" in n for n in names):
        run("systemctl", "daemon-reload")
    if any(n.endswith("/etc/homebase-agents.nft") for n in names):
        run("systemctl", "restart", "homebase-agents-firewall.service")
    if any("/etc/audit/rules.d/" in n for n in names):
        try:
            loaded = run("augenrules", "--load", check=False).returncode == 0
        except OSError:
            loaded = False
        if not loaded:  # auditd does not start on every kernel; nothing else depends on it
            print("The new audit rule is in place but could not be loaded. Is auditd running?")
    instances = Path(BASE) / "instances"
    bots = sorted(instances.iterdir()) if instances.is_dir() else []
    services = [f"homebase-bot-proxy@{p.name}.service" for p in bots if _sites_from(p / "proxy.toml") in names]
    if any("/usr/local/lib/approverd/" in n or n.endswith("/approverd.service") for n in names):
        services.append("approverd.service")
    if services:
        # Page-made bots are bound to approverd and to their own proxy: systemd restarts them with it. This makes sure.
        running = [u for u in (f"homebase-bot@{p.name}.service" for p in bots)
                   if run("systemctl", "is-active", "--quiet", u, check=False).returncode == 0]
        for service in services:
            # A stopped bot's proxy stays stopped.
            run("systemctl", "restart" if service == "approverd.service" else "try-restart", service)
        if "approverd.service" in services:
            wait_approverd_ready()
        for unit in running:
            run("systemctl", "start", unit, check=False)


def upgrade(base, access, owner):
    """Replace the base's own files and the ones access.toml names. Everything replaced is kept for undo_upgrade."""
    state = json.loads(STATE.read_text())
    steps, refused = upgrade_steps(base, access, state)
    if refused:
        raise ValueError("Nothing was changed. These files were edited since they were installed: " + ", ".join(refused))
    if not (Path(BASE) / "access.toml").exists() and _has_bots():
        raise ValueError("Disconnect the bots made on the Bots page first; they were set up without shared access.")
    if not steps:
        return
    folder = Path(tempfile.mkdtemp(prefix="upgrade-", dir=STATE.parent))
    changes = {}
    for number, (_, name, _, content) in enumerate(steps):
        changes[name] = {"sha256": digest(content.encode()), "old": None}
        if os.path.lexists(name):
            info, copy = os.stat(name), folder / str(number)
            shutil.copy2(name, copy)
            changes[name]["old"] = {"copy": str(copy), "sha256": digest(copy.read_bytes()),
                                    "mode": info.st_mode & 0o777, "owner": [info.st_uid, info.st_gid]}
    save({**state, "files": {**state["files"], **{n: digest(text.encode()) for n, (_, text) in base.files.items()}},
          "upgrade": {"before": state, "folder": str(folder), "changes": changes}})
    try:
        for _, name, mode, content in steps:
            old = changes[name]["old"]
            _put(name, content.encode(), mode, old["owner"] if old else (os.geteuid(), os.getegid()))
        _activate(list(changes))
        if any(n.endswith("/homebase-bot-git.timer") for n in changes):
            run("systemctl", "start", "homebase-bot-git.service")
            run("systemctl", "enable", "--now", "homebase-bot-git.timer")
    except Exception:
        undo_upgrade(rollback=True)
        raise


def undo_upgrade(*, rollback=False):
    state = json.loads(STATE.read_text())
    done = state.get("upgrade")
    if not done:
        raise ValueError("There is no upgrade to undo.")
    changes = done["changes"]
    edited = [name for name, c in changes.items() if os.path.lexists(name)
              and digest(Path(name).read_bytes()) not in {c["sha256"], (c["old"] or c)["sha256"]}]
    if edited:
        raise ValueError("Nothing was undone. These files were edited since the upgrade: " + ", ".join(edited))
    turns_off = any(n.endswith("/homebase-bots/access.toml") and not c["old"] for n, c in changes.items())
    if turns_off and not rollback and _has_bots():
        raise ValueError("Disconnect the bots made on the Bots page first; they use the shared access.")
    if turns_off:
        run("systemctl", "disable", "--now", "homebase-bot-git.timer", check=False)
        (Path(BASE) / "git-safe").unlink(missing_ok=True)
    for name, change in changes.items():
        old = change["old"]
        if old:
            _put(name, Path(old["copy"]).read_bytes(), old["mode"], old["owner"])
        else:
            Path(name).unlink(missing_ok=True)
    _activate(list(changes))
    save(done["before"])
    shutil.rmtree(done["folder"])


def _kept(chain, uid, gid):
    """May only root and the user UID (alone in group GID) change the last file of CHAIN, the folders from / down to it?"""
    closed = False  # below a folder nobody else can enter, only who owns the rest matters
    for info in chain:
        others = 0o007 if info.st_gid in (0, gid) else 0o077
        if info.st_uid not in (0, uid) or (not closed and info.st_mode & others & 0o022):
            return False
        closed = closed or not info.st_mode & others & 0o011
    return True


def only_owner_can_change(path, owner):
    """Root installs what this file says. The owner's deployed copy is as good as this script, which is in it too."""
    path, user = Path(path).resolve(), pwd.getpwnam(owner)
    alone = not set(grp.getgrgid(user.pw_gid).gr_mem) - {owner}
    return _kept([p.stat() for p in (*reversed(path.parents), path)], user.pw_uid, user.pw_gid if alone else -1)


def _upgrade_main(args):
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if not state.get("ready"):
        raise ValueError("Install the sandbox base first.")
    if state["owner"] != args.owner:
        raise ValueError("The installed base belongs to another owner.")
    if args.action == "undo-upgrade":
        undo_upgrade()
        print("The files from before the upgrade are back.")
        return
    if not args.access:
        raise ValueError("Give --access, the file that says what every bot may reach.")
    sources = [args.access, *(Path(args.access).parent / f["from"]
                              for f in tomllib.loads(Path(args.access).read_text()).get("files", []))]
    for file in sources:
        if not only_owner_can_change(file, args.owner):
            raise ValueError(f"{file} or a folder above it can be changed by someone other than you and root. Use the "
                             "deployed copy.")
    saved = tomllib.loads((Path(BASE) / "base.toml").read_text())
    base = plan(args.owner, dns=saved["dns"], group=saved["group"], proxy_user=saved["proxy_user"],
                hub_socket=saved["hub_socket"], adopt_existing=saved["adopted_approverd"], access=args.access,
                **({"hide": saved["hide"]} if saved.get("hide") else {}))
    steps, refused = upgrade_steps(base, args.access, state)
    print("\n".join([line for line, *_ in steps] + [f"edited   {name} (stops the upgrade)" for name in refused]
                    or ["Everything is up to date."]))
    if args.dry_run:
        print("Nothing was changed.")
        return
    upgrade(base, args.access, args.owner)
    print("Done. A bot follows the new list from its next start." if steps else "Nothing was changed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "install", "uninstall", "upgrade", "undo-upgrade"))
    parser.add_argument("--owner", required=True)
    parser.add_argument("--dns", action="append", help="DNS resolver IP for the egress proxy (default: from /etc/resolv.conf)")
    parser.add_argument("--group", help="Shared group for sandboxed bots (e.g. hubdoor)")
    parser.add_argument("--proxy-user", help="Dedicated Unix user for per-bot egress proxies (e.g. homebase-egress)")
    parser.add_argument("--hub-socket", help="Existing hub MCP Unix socket path (default: /run/homebase/mcp.sock)")
    parser.add_argument("--adopt-existing", action="store_true",
                        help="Adopt an existing approverd and firewall without touching /etc/approverd.toml or /var/lib/approverd")
    parser.add_argument("--hide", action="append",
                        help="Another folder the strict bot and proxy units hide, besides the configured repos_root")
    parser.add_argument("--access", type=Path,
                        help="With upgrade: what every bot on this machine may reach (see access.example.toml)")
    parser.add_argument("--dry-run", action="store_true", help="With upgrade: print what would change, and stop")
    args = parser.parse_args()
    if args.action in ("upgrade", "undo-upgrade"):
        agentenv._need_root()
        lock = os.open(STATE.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _upgrade_main(args)
        finally:
            os.close(lock)
        return
    options = dict(dns=args.dns, group=args.group, proxy_user=args.proxy_user,
                   hub_socket=args.hub_socket, adopt_existing=args.adopt_existing)
    if args.hide:
        options["hide"] = args.hide
    base = plan(args.owner, **options)
    if args.action == "plan":
        agentenv.print_plan(base, confirm=False)
        if args.adopt_existing:
            lines, unexpected, _ = adopt_preflight(base)
            print("\n--adopt-existing preflight (files this install would create or replace):")
            print("\n".join(lines))
            if unexpected:
                print("Unexpected existing files; install would abort: " + ", ".join(unexpected))
        return
    agentenv._need_root()
    if not STATE.parent.exists():
        STATE.parent.mkdir(mode=0o711)
        STATE.parent.chmod(0o711)
    info = STATE.parent.lstat()
    if STATE.parent.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("Expected a root-owned sandbox state directory.")
    # Lock the root-owned directory itself so uninstall has no lockfile to remove.
    lock = os.open(STATE.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action == "install":
            if args.adopt_existing and not STATE.exists():
                lines, unexpected, _ = adopt_preflight(base)
                print("--adopt-existing preflight (files this install would create or replace):")
                print("\n".join(lines))
                if unexpected:
                    raise ValueError("Unexpected existing files; nothing installed: " + ", ".join(unexpected))
            install(base, args.owner, options)
            if sys.stdin.isatty() and not Path("/var/lib/approverd/codes.json").exists():
                if input("Enroll an authenticator for future safeguard exceptions now? [Y/n] ").strip().lower() != "n":
                    run("/usr/local/bin/approverd", "enroll", "/etc/approverd.toml")
        elif STATE.exists():
            uninstall(json.loads(STATE.read_text()))
        if args.action == "uninstall" and not any(STATE.parent.iterdir()):
            STATE.parent.rmdir()
    finally:
        os.close(lock)


if __name__ == "__main__":
    main()
