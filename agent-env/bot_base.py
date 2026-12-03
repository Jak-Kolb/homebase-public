"""Plan/install the M8 sandbox base. Run from a trusted release, as the installer owner."""
from __future__ import annotations

import argparse
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
import pwd
import socket
import sqlite3
import subprocess
import tempfile
import sys
import time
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
InaccessiblePaths=-/srv/code
PrivateTmp=yes
Restart=on-failure

[Install]
WantedBy=multi-user.target
"""

BOT_UNIT = """[Unit]
Description=Homebase local bot %i
BindsTo=homebase-bot-policy@%i.service homebase-bot-proxy@%i.service approverd.service agent-guard-expire.timer
After=homebase-bot-policy@%i.service homebase-bot-proxy@%i.service approverd.service agent-guard-expire.timer
StartLimitIntervalSec=300
StartLimitBurst=3

[Service]
User=agent-%i
EnvironmentFile=/etc/homebase-bots/instances/%i/environment
RuntimeDirectory=homebase-bot-%i
RuntimeDirectoryMode=0700
UMask=0077
ExecStartPre=+/usr/sbin/nft list table inet %i
ExecStart=/usr/bin/python3 -I /usr/local/libexec/homebase-bot.py --managed /var/lib/homebase-bots/homes/agent-%i/runner
MemoryHigh=8G
MemoryMax=10G
TasksMax=2048
SocketBindDeny=any
NoNewPrivileges=yes
PrivateTmp=yes
PrivateIPC=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/lib/homebase-bots/homes/agent-%i
RestrictSUIDSGID=yes
RestrictNamespaces=yes
CapabilityBoundingSet=
KillMode=control-group
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
"""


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


def plan(owner, dns=None):
    user = pwd.getpwnam(owner)
    if not user.pw_uid:
        raise ValueError("Select the unprivileged hub owner.")
    # Agent-env's config template describes legacy static agents. This path only installs the base.
    cfg = replace(agentenv.load_config(HERE / "config.example.toml"), owner=owner, agents=(),
                  approverd=True, hub_socket="/run/homebase/mcp.sock")
    resolvers = tuple(ipaddress.ip_address(d).compressed for d in dns) if dns else detect_dns(fallback=cfg.dns)
    cfg = replace(cfg, dns=resolvers)
    if STATE.exists():
        saved = json.loads(STATE.read_text())
        gid, proxy_uid = saved["gid"], saved["proxy_uid"]
    else:
        try:
            gid = grp.getgrnam(cfg.group).gr_gid
            if gid < 1000:
                raise ValueError("Existing system group cannot be adopted for sandbox access.")
        except KeyError:
            gid = first_free(range(cfg.gid, 60000), grp.getgrgid)
        proxy_uid = first_free(range(999, 199, -1), pwd.getpwuid)
    cfg = replace(cfg, gid=gid, proxy_uid=proxy_uid)
    base = agentenv.build_plan(cfg)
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
    base.commands += [["visudo", "-cf", "/etc/sudoers.d/homebase-bots"],
                      ["install", "-d", "-m", "755", BASE], ["install", "-d", "-m", "711", HOMES], ["install", "-d", "-m", "755", BASE + "/instances"],
                      ["install", "-d", "-m", "2750", "-o", owner, "-g", cfg.group, "/run/homebase"],
                      ["chown", f"{owner}:{owner}", BASE + "/hub.env"]]
    base.files["/etc/tmpfiles.d/homebase-bots.conf"] = (0o644, f"d /run/homebase 2750 {owner} {cfg.group} -\n")
    for name, unit in (("policy@", POLICY_UNIT), ("proxy@", PROXY_UNIT.format(user=cfg.proxy_user, group=cfg.group))):
        base.files[f"/etc/systemd/system/homebase-bot-{name}.service"] = 0o644, unit
    base.files["/etc/systemd/system/homebase-bot@.service"] = 0o644, BOT_UNIT
    base.files["/usr/local/bin/homebase-mcp"] = 0o755, (HERE / "homebase-mcp").read_text()
    base.files["/usr/local/libexec/homebase-bot.py"] = 0o644, (HERE.parent / "hub/src/homebase/bot_runner.py").read_text()
    data = {"schema": 1, "group": cfg.group, "gid": gid, "proxy_uid": proxy_uid, "hub_socket": cfg.hub_socket,
            "dns": list(cfg.dns), "allow": cfg.allow, "deny": cfg.deny}
    base.files[BASE + "/hub.env"] = 0o600, (
        f"HOMEBASE_MCP=1\nHOMEBASE_MCP_SOCKET={cfg.hub_socket}\nHOMEBASE_EGRESS_UID={cfg.proxy_uid}\n")
    base.files[BASE + "/base.toml"] = 0o600, "".join(f"{key} = {json.dumps(val)}\n" for key, val in data.items())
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


def prepare(base, owner):
    # A fresh base may adopt the shared group when its numeric identity matches.
    # Reusing an unrelated system UID for the egress proxy would change its firewall.
    import tomllib
    config = tomllib.loads(base.files[BASE + "/base.toml"][1])
    group, gid, proxy, uid = config["group"], config["gid"], "egress", config["proxy_uid"]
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
    special = [str(APPROVERD_DIR), str(APPROVERD_DIR / "payloads"), str(APPROVERD_DIR / "backups"),
               str(GUARD_STATE.parent), str(MIRRORS_DIR), BASE, BASE + "/instances",
               str(GUARD_LOG), str(RUN_HOMEBASE), str(RUN_APPROVERD), HOMES]
    occupied = [p for p in [*base.files, *special] if os.path.lexists(p)]
    if occupied or agentenv.STATE.exists():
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
    return {"schema": 1, "owner": owner, "gid": gid, "proxy_uid": uid, "ready": False, "files": {p: digest(s.encode()) for p, (_, s) in base.files.items()},
            "directories": sorted(paths, key=len, reverse=True), "users": base.users, "groups": base.groups,
            "join": gid not in owner_groups, "approverd_join": approverd_join}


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


def uninstall(state, *, rollback=False):
    # Verify files first before touching any service so edited-file refusal is non-destructive.
    for name, sha in state["files"].items():
        file = Path(name)
        if os.path.lexists(file):
            if file.is_symlink() or not file.is_file() or digest(file.read_bytes()) != sha:
                raise ValueError(f"Preserve the edited installation file before uninstall: {name}")
    # Quiesce approverd BEFORE checking managed_bots and verify it actually stopped.
    approverd_unit = SYSTEMD_DIR / "approverd.service"
    approverd_was_active = False
    if approverd_unit.exists():
        approverd_was_active = _is_active("approverd.service")
        stop_res = run("systemctl", "stop", "approverd.service", check=False)
        if not rollback and stop_res.returncode != 0:
            raise ValueError("Could not stop approverd.service before uninstall; aborting.")
        if _is_active("approverd.service"):
            raise ValueError("approverd.service is still active after stop; aborting uninstall.")
    db = APPROVERD_DIR / "approverd.db"
    has_bots = False
    if db.exists():
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='managed_bots'").fetchone():
                has_bots = conn.execute("SELECT 1 FROM managed_bots LIMIT 1").fetchone() is not None
    instances = Path(BASE) / "instances"
    if not has_bots and instances.is_dir() and any(instances.iterdir()):
        has_bots = True
    if has_bots:
        if approverd_was_active and not rollback:
            run("systemctl", "start", "approverd.service", check=False)
        raise ValueError("Disconnect managed bots before removing the base.")
    for unit in UNITS:
        if (SYSTEMD_DIR / unit).exists():
            run("systemctl", "disable", "--now", unit, check=not rollback)
            if _is_active(unit):
                raise ValueError(f"{unit} remained active during uninstall; aborting.")
    for name in state["users"]:
        try:
            entry = pwd.getpwnam(name)
        except KeyError:
            continue
        if name != "egress" or entry.pw_uid != state["proxy_uid"] or entry.pw_dir != "/nonexistent":
            raise ValueError("Proxy account ownership changed.")
        run("userdel", name)
    try:
        group = grp.getgrnam("agents")
    except KeyError:
        group = None
    if group and group.gr_gid == state["gid"]:
        if state["join"] and state["owner"] in group.gr_mem:
            run("gpasswd", "-d", state["owner"], "agents")
        if "agents" in state["groups"]:
            if grp.getgrnam("agents").gr_mem:
                raise ValueError("Other accounts now use the shared group.")
            run("groupdel", "agents")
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
    for name in state["files"]:
        Path(name).unlink(missing_ok=True)
    run("systemctl", "daemon-reload", check=not rollback)
    # Only known daemon-owned state generated after this fresh installation is removed.
    for name in ("approverd.db", "approverd.db-wal", "approverd.db-shm", "codes.json"):
        (APPROVERD_DIR / name).unlink(missing_ok=True)
    for path in (GUARD_STATE, GUARD_LOG):
        path.unlink(missing_ok=True)
    for name in state["directories"]:
        directory = Path(name)
        if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
            directory.rmdir()
    STATE.unlink(missing_ok=True)


def install(base, owner):
    if STATE.exists():
        state = json.loads(STATE.read_text())
        if state["owner"] != owner:
            raise ValueError("The installed base belongs to another owner.")
        if state["ready"]:
            if any(Path(p).is_symlink() or not Path(p).is_file() or Path(p).read_text() != s for p, (_, s) in base.files.items()):
                raise ValueError("Sandbox base differs from this release; review the upgrade.")
            return
        uninstall(state, rollback=True)
        base = plan(owner)
    state = prepare(base, owner)
    save(state)
    try:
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "install", "uninstall"))
    parser.add_argument("--owner", required=True)
    parser.add_argument("--dns", action="append", help="DNS resolver IP for the egress proxy (default: from /etc/resolv.conf)")
    args = parser.parse_args()
    base = plan(args.owner, dns=args.dns)
    if args.action == "plan":
        agentenv.print_plan(base)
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
            install(base, args.owner)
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
