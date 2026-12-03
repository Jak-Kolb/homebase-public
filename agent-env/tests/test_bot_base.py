"""Unit tests for bot_base.py install/uninstall, TOCTOU stop order, cleanup, and rollback."""
from __future__ import annotations

import json
import os
import pwd
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

AGENT_ENV = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT_ENV))

import agentenv  # noqa: E402
import bot_base  # noqa: E402


@pytest.fixture
def sandbox_base(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    base_dir = root / "etc" / "homebase-bots"
    homes_dir = root / "var" / "lib" / "homebase-bots" / "homes"
    state_file = root / "var" / "lib" / "homebase-bots" / "base-install.json"
    state_file.parent.mkdir(parents=True)
    systemd_dir = root / "etc" / "systemd" / "system"
    approverd_dir = root / "var" / "lib" / "approverd"
    mirrors_dir = root / "var" / "lib" / "approverd-mirrors"
    run_homebase = root / "run" / "homebase"
    run_approverd = root / "run" / "approverd"
    guard_state = root / "var" / "lib" / "agent-guard" / "state.json"
    guard_log = root / "var" / "log" / "agent-guard.log"

    monkeypatch.setattr(bot_base, "BASE", str(base_dir))
    monkeypatch.setattr(bot_base, "HOMES", str(homes_dir))
    monkeypatch.setattr(bot_base, "STATE", state_file)
    monkeypatch.setattr(bot_base, "SYSTEMD_DIR", systemd_dir)
    monkeypatch.setattr(bot_base, "APPROVERD_DIR", approverd_dir)
    monkeypatch.setattr(bot_base, "MIRRORS_DIR", mirrors_dir)
    monkeypatch.setattr(bot_base, "RUN_HOMEBASE", run_homebase)
    monkeypatch.setattr(bot_base, "RUN_APPROVERD", run_approverd)
    monkeypatch.setattr(bot_base, "GUARD_STATE", guard_state)
    monkeypatch.setattr(bot_base, "GUARD_LOG", guard_log)
    monkeypatch.setattr(agentenv, "STATE", root / "var" / "lib" / "homebase-agents" / "state.json")
    monkeypatch.setattr(bot_base, "wait_approverd_ready", lambda *a, **kw: {"ok": True, "switches": [], "enrolled": False})

    owner = pwd.getpwuid(os.getuid()).pw_name
    monkeypatch.setattr(bot_base.grp, "getgrnam", lambda name: (_ for _ in ()).throw(KeyError(name)))
    monkeypatch.setattr(bot_base.grp, "getgrgid", lambda gid: (_ for _ in ()).throw(KeyError(gid)))
    real_getpwnam = pwd.getpwnam
    monkeypatch.setattr(bot_base.pwd, "getpwnam",
                        lambda name: real_getpwnam(name) if name == owner else (_ for _ in ()).throw(KeyError(name)))
    monkeypatch.setattr(bot_base.pwd, "getpwuid", lambda uid: (_ for _ in ()).throw(KeyError(uid)))

    def make_plan():
        p = agentenv.Plan(
            files={
                str(base_dir / "base.toml"): (0o600, json.dumps({"schema": 1, "group": "agents", "gid": 4200, "proxy_uid": 990})),
                str(systemd_dir / "approverd.service"): (0o644, "[Unit]\n"),
                str(systemd_dir / "agent-guard-expire.timer"): (0o644, "[Timer]\n"),
                str(systemd_dir / "homebase-agents-firewall.service"): (0o644, "[Unit]\n"),
            },
            commands=[
                ["mkdir_instances", str(base_dir / "instances")],
                ["mkdir_homes", str(homes_dir)],
                ["mkdir_approverd", str(approverd_dir)],
            ],
            users=["egress"],
            groups=["agents"],
        )
        # base.toml must be valid TOML for prepare()
        p.files[str(base_dir / "base.toml")] = (
            0o600,
            'schema = 1\ngroup = "agents"\ngid = 4200\nproxy_uid = 990\n',
        )
        return p

    return SimpleNamespace(
        owner=owner, root=root, base_dir=base_dir, homes_dir=homes_dir, state_file=state_file,
        systemd_dir=systemd_dir, approverd_dir=approverd_dir, make_plan=make_plan,
    )


def test_uninstall_stops_approverd_before_checking_managed_bots_and_allows_clean_reinstall(sandbox_base, monkeypatch):
    env = sandbox_base
    events = []
    active_units = {"approverd.service": False}

    def fake_run(*argv, check=True):
        events.append(argv)
        if argv[0] in ("mkdir_instances", "mkdir_homes", "mkdir_approverd"):
            Path(argv[1]).mkdir(parents=True, exist_ok=True)
            if argv[0] == "mkdir_approverd":
                active_units["approverd.service"] = True
            return SimpleNamespace(returncode=0)
        if argv[:3] == ("systemctl", "is-active", "--quiet"):
            return SimpleNamespace(returncode=0 if active_units.get(argv[3], False) else 3)
        if argv[:2] == ("systemctl", "stop"):
            active_units[argv[2]] = False
            return SimpleNamespace(returncode=0)
        if argv[:2] == ("systemctl", "start"):
            active_units[argv[2]] = True
            return SimpleNamespace(returncode=0)
        if argv[:3] == ("systemctl", "disable", "--now"):
            active_units[argv[3]] = False
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=0)

    real_connect = sqlite3.connect
    def traced_connect(*args, **kwargs):
        events.append(("journal_read", active_units["approverd.service"]))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(bot_base, "run", fake_run)
    monkeypatch.setattr(bot_base.sqlite3, "connect", traced_connect)
    monkeypatch.setattr(bot_base, "plan", lambda owner: env.make_plan())

    # 1. Fresh install creates /etc/homebase-bots/instances.
    bot_base.install(env.make_plan(), env.owner)
    assert env.state_file.exists()
    assert (env.base_dir / "instances").is_dir()

    # 2. If a managed bot exists in approverd.db, uninstall stops approverd FIRST, verifies it is
    #    inactive BEFORE reading the journal, restarts approverd, and refuses without deleting files.
    db_path = env.approverd_dir / "approverd.db"
    with real_connect(db_path) as conn:
        conn.execute("CREATE TABLE managed_bots (generation TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO managed_bots VALUES ('a')")
    events.clear()
    with pytest.raises(ValueError, match="Disconnect managed bots"):
        bot_base.uninstall(json.loads(env.state_file.read_text()))
    stop_idx = events.index(("systemctl", "stop", "approverd.service"))
    read_idx = events.index(("journal_read", False))  # approverd observed inactive at journal read time
    start_idx = events.index(("systemctl", "start", "approverd.service"))
    assert stop_idx < read_idx < start_idx
    assert (env.base_dir / "base.toml").is_file()

    # 3. Once managed_bots is empty, uninstall removes /etc/homebase-bots/instances AND /etc/homebase-bots,
    #    so a subsequent install succeeds cleanly.
    with real_connect(db_path) as conn:
        conn.execute("DELETE FROM managed_bots")
    events.clear()
    bot_base.uninstall(json.loads(env.state_file.read_text()))
    assert not (env.base_dir / "instances").exists()
    assert not env.base_dir.exists()
    assert not env.state_file.exists()

    # Clean reinstall succeeds (would fail if instances/ lingered).
    bot_base.install(env.make_plan(), env.owner)
    assert json.loads(env.state_file.read_text())["ready"] is True


def test_normal_uninstall_refuses_when_approverd_stop_fails_or_stays_active(sandbox_base, monkeypatch):
    env = sandbox_base
    journal_opened = []

    def install_run(*argv, check=True):
        if argv[0] in ("mkdir_instances", "mkdir_homes", "mkdir_approverd"):
            Path(argv[1]).mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(bot_base, "run", install_run)
    bot_base.install(env.make_plan(), env.owner)
    db_path = env.approverd_dir / "approverd.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE managed_bots (generation TEXT PRIMARY KEY)")

    real_connect = sqlite3.connect
    monkeypatch.setattr(bot_base.sqlite3, "connect", lambda *a, **kw: (journal_opened.append(True), real_connect(*a, **kw))[1])

    # Case A: systemctl stop returns non-zero -> must abort before reading journal or deleting files.
    def fail_stop(*argv, check=True):
        if argv[:2] == ("systemctl", "stop"):
            return SimpleNamespace(returncode=1)
        if argv[:3] == ("systemctl", "is-active", "--quiet"):
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(bot_base, "run", fail_stop)
    with pytest.raises(ValueError, match="Could not stop approverd.service"):
        bot_base.uninstall(json.loads(env.state_file.read_text()))
    assert not journal_opened and (env.base_dir / "base.toml").is_file()

    # Case B: systemctl stop returns 0, but is-active still reports active -> must abort.
    def still_active(*argv, check=True):
        if argv[:3] == ("systemctl", "is-active", "--quiet"):
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(bot_base, "run", still_active)
    with pytest.raises(ValueError, match="still active"):
        bot_base.uninstall(json.loads(env.state_file.read_text()))
    assert not journal_opened and (env.base_dir / "base.toml").is_file()


def test_bot_accounts_synchronizes_with_base_directory_lock(tmp_path, monkeypatch):
    import fcntl
    sys.path.insert(0, str(AGENT_ENV / "approverd"))
    from approverd import bot_accounts
    from approverd.core import Config, Refused, Service

    lock_dir = tmp_path / "base-state"
    lock_dir.mkdir()
    monkeypatch.setattr(bot_accounts, "STATE_DIR", lock_dir)
    svc = Service(Config(tmp_path / "ad", tmp_path / "a.sock", 1000, "owner", {}), {}, None)
    try:
        fd = os.open(lock_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with pytest.raises(Refused, match="in progress"):
                bot_accounts.operation(svc, 1000, {"op": "bot_remove", "generation": "a" * 32})
        finally:
            os.close(fd)
    finally:
        svc.db.close()


def test_failed_install_rollback_tolerates_unloaded_systemd_units(sandbox_base, monkeypatch):
    env = sandbox_base

    def fake_run(*argv, check=True):
        if argv[0] == "mkdir_homes":
            raise subprocess.CalledProcessError(1, argv)
        if argv[:3] == ("systemctl", "is-active", "--quiet"):
            return SimpleNamespace(returncode=3)
        if argv[:2] == ("systemctl", "disable"):
            if check:
                raise subprocess.CalledProcessError(1, argv)
            return SimpleNamespace(returncode=1)
        if argv[0] == "mkdir_instances":
            Path(argv[1]).mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(bot_base, "run", fake_run)
    with pytest.raises(subprocess.CalledProcessError):
        bot_base.install(env.make_plan(), env.owner)
    assert not env.state_file.exists()
    assert not (env.base_dir / "instances").exists()
    assert not env.base_dir.exists()


def test_proxy_unit_socket_access_firewall_binding_and_wsl_dns(tmp_path, monkeypatch):
    import tomllib

    resolv = tmp_path / "resolv.conf"
    resolv.write_text("# WSL2 resolver\nnameserver 10.255.255.254\nnameserver 10.255.255.254\n")
    assert bot_base.detect_dns(resolv) == ("10.255.255.254",)

    owner = pwd.getpwuid(os.getuid()).pw_name
    plan = bot_base.plan(owner, dns=["10.255.255.254"])
    proxy_unit = plan.files["/etc/systemd/system/homebase-bot-proxy@.service"][1]
    assert "Type=notify" in proxy_unit and "TimeoutStartSec=15" in proxy_unit
    assert "BindsTo=homebase-bot-policy@%i.service homebase-agents-firewall.service" in proxy_unit
    assert "SupplementaryGroups=agents" in proxy_unit
    assert "InaccessiblePaths=-/srv/code" in proxy_unit
    assert "LogsDirectory=homebase-egress" in proxy_unit
    assert "ExecStartPre=+/usr/sbin/nft list table inet homebase_agents" in proxy_unit

    bot_unit = plan.files["/etc/systemd/system/homebase-bot@.service"][1]
    assert "ExecStartPre=+/usr/sbin/nft list table inet %i" in bot_unit
    assert "PrivateIPC=yes" in bot_unit
    approverd_unit = plan.files["/etc/systemd/system/approverd.service"][1]
    assert "Type=notify" in approverd_unit and "RuntimeDirectoryMode=0750" in approverd_unit
    approverd_cfg = plan.files["/etc/approverd.toml"][1]
    assert 'socket_group = "approverd"' in approverd_cfg
    assert ["usermod", "--append", "--groups", "approverd", owner] in plan.commands

    nft = plan.files["/etc/homebase-agents.nft"][1]
    assert "ip daddr 10.255.255.254 udp dport 53 accept" in nft
    assert "ip daddr 10.255.255.254 tcp dport 53 accept" in nft
    assert "::ffff:0:0/96" in nft
    out_block = nft.split("chain out {", 1)[1]
    assert 'oifname "lo" counter drop' in out_block
    assert "fib daddr type { local, broadcast, anycast, multicast } counter drop" in out_block
    assert "meta skuid 41000-48999 meta mark 0x48420001 counter accept" in out_block
    assert "meta skuid 41000-48999 counter drop" in out_block
    assert out_block.index("meta skuid 41000-48999 meta mark 0x48420001 counter accept") < out_block.index("meta skuid 41000-48999 counter drop")
    assert "41000-48999" not in nft.split("chain out {", 1)[0]

    base_cfg = tomllib.loads(plan.files["/etc/homebase-bots/base.toml"][1])
    assert base_cfg["dns"] == ["10.255.255.254"]
    assert "/usr/local/sbin/homebase-bot-session" in plan.files
    sudoers_mode, sudoers_body = plan.files["/etc/sudoers.d/homebase-bots"]
    assert sudoers_mode == 0o440 and f"{owner} ALL=(root) NOPASSWD: /usr/local/sbin/homebase-bot-session" in sudoers_body
    active_sudoers = "\n".join(ln for ln in sudoers_body.splitlines() if not ln.lstrip().startswith("#"))
    assert "use_pty" in active_sudoers and "log_output" not in active_sudoers
    assert ["visudo", "-cf", "/etc/sudoers.d/homebase-bots"] in plan.commands
    hub_mode, hub_env = plan.files["/etc/homebase-bots/hub.env"]
    assert hub_mode == 0o600 and "HOMEBASE_PLUGINS" not in hub_env
    assert ["chown", f"{owner}:{owner}", "/etc/homebase-bots/hub.env"] in plan.commands


def _load_session_module():
    import importlib.machinery
    import importlib.util

    path = AGENT_ENV / "homebase-bot-session"
    loader = importlib.machinery.SourceFileLoader("homebase_bot_session", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_bot_session_helper_enforces_owner_journal_firewall_and_sandbox(tmp_path, monkeypatch):
    mod = _load_session_module()
    cfg = tmp_path / "approverd.toml"
    cfg.write_text('jak_user = "alice"\n')
    with pytest.raises(mod.SessionError, match="sudo"):
        mod.verify_caller(cfg, euid=1000, sudo_user="alice")
    with pytest.raises(mod.SessionError, match="setup owner"):
        mod.verify_caller(cfg, euid=0, sudo_user="mallory")
    assert mod.verify_caller(cfg, euid=0, sudo_user="alice") == "alice"

    db_path = tmp_path / "approverd.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("""CREATE TABLE managed_bots (
            generation TEXT PRIMARY KEY, profile TEXT UNIQUE, digest TEXT, instance TEXT,
            name TEXT, uid INTEGER, port INTEGER, state TEXT, mode TEXT, adapter TEXT)""")
        conn.execute("INSERT INTO managed_bots VALUES ('" + "a" * 32 + "', 'reviewer', 'd', 'hb1', 'agent-hb1', 41001, 11001, 'ready', 'on-demand', 'codex')")
    row = mod.load_bot("reviewer", db_path)
    with pytest.raises(mod.SessionError, match="Invalid"):
        mod.load_bot("../bad", db_path)

    monkeypatch.setattr(mod, "HOMES", tmp_path / "homes")
    monkeypatch.setattr(mod, "BASE", tmp_path / "base")
    monkeypatch.setattr(mod, "RUN", tmp_path / "run")
    home = tmp_path / "homes" / "agent-hb1"
    workspace = home / "runner"
    workspace.mkdir(parents=True)
    # Tampering bot-writable bot.json must NOT affect adapter resolution (read only from root journal).
    (workspace / "bot.json").write_text(json.dumps({"adapter": "claude"}))
    acct = SimpleNamespace(pw_name="agent-hb1", pw_uid=41001, pw_gid=41001, pw_dir=str(home), pw_gecos="homebase-" + "a" * 32)
    assert mod.verify_identity(row, getpwnam=lambda n: acct) is acct
    bad_acct = SimpleNamespace(**{**acct.__dict__, "pw_gecos": "other"})
    with pytest.raises(mod.SessionError, match="ownership journal"):
        mod.verify_identity(row, getpwnam=lambda n: bad_acct)

    # Firewall must fail closed if either table is missing.
    with pytest.raises(mod.SessionError, match="not loaded"):
        mod.verify_firewall("hb1", runner=lambda *a, **kw: SimpleNamespace(returncode=1))
    mod.verify_firewall("hb1", runner=lambda *a, **kw: SimpleNamespace(returncode=0))

    env_dir = tmp_path / "base" / "instances" / "hb1"
    env_dir.mkdir(parents=True)
    env_file = env_dir / "environment"
    env_file.write_text(f"HOME={home}\nHTTPS_PROXY=http://127.0.0.1:11001\n")
    env_file.chmod(0o644)
    with pytest.raises(mod.SessionError, match="permissions"):
        mod.verify_env_file("hb1", owner_uid=os.getuid())
    env_file.chmod(0o600)
    assert mod.verify_env_file("hb1", owner_uid=os.getuid()) == env_file

    required_props = {
        "User=agent-hb1", "Group=agent-hb1", f"EnvironmentFile={env_file}",
        "ProtectSystem=strict", "ProtectHome=yes", f"ReadWritePaths={home}",
        "SocketBindDeny=any", "NoNewPrivileges=yes", "PrivateTmp=yes", "PrivateIPC=yes",
        "PrivateDevices=yes", "RestrictSUIDSGID=yes", "RestrictNamespaces=yes",
        "CapabilityBoundingSet=", "KillMode=control-group",
        "ExecStartPre=+/usr/sbin/nft list table inet hb1",
        "ExecStartPre=+/usr/sbin/nft list table inet homebase_agents",
    }
    cmd_cli = mod.build_command("cli", row, acct, env_file, term="xterm-256color")
    assert cmd_cli[:2] == ["systemd-run", "--pty"] and "--scope" not in cmd_cli
    assert "--unit=homebase-bot-session-hb1" in cmd_cli and cmd_cli[-1] == "codex"
    assert required_props <= set(cmd_cli)
    assert any(p.startswith("BindsTo=") and "homebase-bot-policy@hb1.service" in p for p in cmd_cli)

    with pytest.raises(mod.SessionError, match="Root journal"):
        mod.build_command("cli", {**row, "adapter": ""}, acct, env_file)

    cmd_sh = mod.build_command("sh", row, acct, env_file)
    assert cmd_sh[-3:] == ["/bin/bash", "--noprofile", "--norc"]
    assert required_props <= set(cmd_sh)

    # attach verifies private tmux socket ownership and binds lifetime to homebase-bot@hb1.service.
    sock_path = tmp_path / "run" / "homebase-bot-hb1" / "tmux.sock"
    sock_path.parent.mkdir(parents=True)
    sock_path.write_text("")
    with pytest.raises(mod.SessionError, match="ownership"):
        mod.build_command("attach", row, acct, env_file)
    monkeypatch.setattr(Path, "lstat", lambda p: SimpleNamespace(st_mode=0o140600, st_uid=41001) if p == sock_path else os.lstat(p))
    cmd_attach = mod.build_command("attach", row, acct, env_file)
    assert required_props <= set(cmd_attach)
    assert any(p.startswith("BindsTo=") and "homebase-bot@hb1.service" in p for p in cmd_attach)
    assert "tmux" in cmd_attach and str(sock_path) in cmd_attach and "=bot" in cmd_attach


def test_wait_approverd_ready_retries_and_reports_diagnostics(tmp_path):
    now = [0.0]
    sleeps = []
    attempts = [
        FileNotFoundError(2, "No such file or directory"),
        ConnectionRefusedError(111, "Connection refused"),
        {"ok": True, "switches": [], "enrolled": False},
    ]

    def fake_probe(path, timeout):
        item = attempts.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def fake_sleep(dt):
        sleeps.append(dt)
        now[0] += dt

    reply = bot_base.wait_approverd_ready(
        tmp_path / "approverd.sock", timeout=5.0, interval=0.25,
        probe=fake_probe, collect_diagnostics=lambda: "DIAG",
        clock=lambda: now[0], sleep=fake_sleep,
    )
    assert reply["ok"] is True and len(sleeps) == 2

    # Timeout reports last error plus unit status and journal output.
    now[0] = 0.0
    with pytest.raises(RuntimeError) as exc:
        bot_base.wait_approverd_ready(
            tmp_path / "approverd.sock", timeout=0.5, interval=0.2,
            probe=lambda p, t: (_ for _ in ()).throw(FileNotFoundError("ENOENT")),
            collect_diagnostics=lambda: "--- systemctl status approverd.service ---\ninactive\n--- journalctl ---\nboom",
            clock=lambda: now[0], sleep=fake_sleep,
        )
    msg = str(exc.value)
    assert "ENOENT" in msg and "systemctl status approverd.service" in msg and "boom" in msg

    # Definitive daemon refusal fails fast without waiting the full timeout.
    now[0] = 0.0
    calls = []
    with pytest.raises(RuntimeError, match=r"(?s)Only the owner.*UNIT-LOG"):
        bot_base.wait_approverd_ready(
            tmp_path / "approverd.sock", timeout=10.0, interval=0.2,
            probe=lambda p, t: (calls.append(1), {"ok": False, "error": "Only the owner"})[1],
            collect_diagnostics=lambda: "UNIT-LOG",
            clock=lambda: now[0], sleep=fake_sleep,
        )
    assert len(calls) == 1


def test_install_waits_for_approverd_readiness_before_marking_ready(sandbox_base, monkeypatch):
    env = sandbox_base
    order = []

    def fake_run(*argv, check=True):
        order.append(("run", argv[0]))
        if argv[0] in ("mkdir_instances", "mkdir_homes", "mkdir_approverd"):
            Path(argv[1]).mkdir(parents=True, exist_ok=True)
        if argv[:3] == ("systemctl", "is-active", "--quiet"):
            return SimpleNamespace(returncode=3)
        return SimpleNamespace(returncode=0)

    def ready_probe():
        # Must run AFTER commands and BEFORE state["ready"] flips to True.
        assert json.loads(env.state_file.read_text())["ready"] is False
        order.append(("ready_probe", None))
        return {"ok": True}

    monkeypatch.setattr(bot_base, "run", fake_run)
    monkeypatch.setattr(bot_base, "wait_approverd_ready", ready_probe)
    bot_base.install(env.make_plan(), env.owner)
    assert order[-1] == ("ready_probe", None)
    assert json.loads(env.state_file.read_text())["ready"] is True

    # Reset and verify readiness timeout triggers rollback and propagates diagnostics.
    bot_base.uninstall(json.loads(env.state_file.read_text()))
    monkeypatch.setattr(bot_base, "wait_approverd_ready",
                        lambda: (_ for _ in ()).throw(RuntimeError("approverd not ready\njournal: failed")))
    with pytest.raises(RuntimeError, match="journal: failed"):
        bot_base.install(env.make_plan(), env.owner)
    assert not env.state_file.exists() and not (env.base_dir / "base.toml").exists()


def test_uninstall_cleans_up_approverd_group_and_refuses_if_other_members_remain(sandbox_base, monkeypatch):
    env = sandbox_base
    members = [env.owner]
    commands = []

    def fake_getgrnam(name):
        if name == "approverd":
            return SimpleNamespace(gr_gid=950, gr_mem=list(members))
        raise KeyError(name)

    def fake_run(*argv, check=True):
        commands.append(argv)
        if argv[0] in ("mkdir_instances", "mkdir_homes", "mkdir_approverd"):
            Path(argv[1]).mkdir(parents=True, exist_ok=True)
        elif argv[:2] == ("gpasswd", "-d") and argv[3] == "approverd":
            if argv[2] in members:
                members.remove(argv[2])
        elif argv[:3] == ("systemctl", "is-active", "--quiet"):
            return SimpleNamespace(returncode=3)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(bot_base, "run", fake_run)
    p = env.make_plan()
    p.groups.append("approverd")
    bot_base.install(p, env.owner)
    monkeypatch.setattr(bot_base.grp, "getgrnam", fake_getgrnam)

    # If another account joined approverd, uninstall refuses to delete the group.
    members.append("other-client")
    with pytest.raises(ValueError, match="approverd group"):
        bot_base.uninstall(json.loads(env.state_file.read_text()))
    assert ("gpasswd", "-d", env.owner, "approverd") in commands
    assert ("groupdel", "approverd") not in commands

    # Once no other members remain, uninstall removes approverd group cleanly.
    members[:] = [env.owner]
    commands.clear()
    bot_base.uninstall(json.loads(env.state_file.read_text()))
    assert ("gpasswd", "-d", env.owner, "approverd") in commands
    assert ("groupdel", "approverd") in commands


def test_nft_loopback_proxy_handshake_and_egress_readiness(tmp_path, monkeypatch):
    import importlib.machinery
    import importlib.util
    import tomllib

    sys.path.insert(0, str(AGENT_ENV / "approverd"))
    from approverd import bot_accounts

    owner = pwd.getpwuid(os.getuid()).pw_name
    plan = bot_base.plan(owner, dns=["10.255.255.254"])
    base_cfg = tomllib.loads(plan.files["/etc/homebase-bots/base.toml"][1])
    proxy_uid = base_cfg["proxy_uid"]

    # 1. Base table chain out (priority 0): proxy loopback replies use stateless TCP non-SYN flag match
    #    (never fragile loopback ct state established) BEFORE lo/fib/127.0.0.0/8 drops, and bot catch-all
    #    accepts ALLOW_MARK before dropping unmarked 41000-48999 packets.
    base_nft = plan.files["/etc/homebase-agents.nft"][1]
    out_block = base_nft.split("chain out {", 1)[1]
    assert "type filter hook output priority 0; policy accept;" in out_block
    reply_rule = f"meta skuid {proxy_uid} ip daddr 127.0.0.1 tcp sport 11000-18999 tcp flags & (syn | ack) != syn counter accept"
    assert reply_rule in out_block
    assert "ct state established" not in out_block
    lo_drop = f'meta skuid {proxy_uid} oifname "lo" counter drop'
    fib_drop = f"meta skuid {proxy_uid} fib daddr type {{ local, broadcast, anycast, multicast }} counter drop"
    priv4_drop = f"meta skuid {proxy_uid} ip daddr {{"
    assert out_block.index(reply_rule) < out_block.index(lo_drop) < out_block.index(fib_drop) < out_block.index(priv4_drop)
    mark_accept = f"meta skuid 41000-48999 meta mark {bot_accounts.ALLOW_MARK} counter accept"
    bot_drop = "meta skuid 41000-48999 counter drop"
    assert out_block.index(mark_accept) < out_block.index(bot_drop)

    # 2. Per-bot policy tables (priority -5 < 0): across all 3 modes, the bot's own proxy port rule
    #    sets the exact same ALLOW_MARK BEFORE the port reject, lo/fib drops, and per-UID catch-all drop.
    monkeypatch.setattr(bot_accounts, "BASE", tmp_path / "base")
    (tmp_path / "base" / "instances" / "hb1").mkdir(parents=True)
    lhost = object.__new__(bot_accounts.LinuxHost)
    lhost.policy = base_cfg
    row = {"uid": 41000, "port": 11000, "instance": "hb1"}
    for mode in ("protected", "internet", "open"):
        lhost.write_policy(row, mode, f"{mode}.nft")
        rules = (tmp_path / "base" / "instances" / "hb1" / f"{mode}.nft").read_text()
        assert "type filter hook output priority -5; policy accept;" in rules
        spoof_rule = f"ip saddr 127.0.0.1 tcp sport 11000 meta skuid != {proxy_uid} reject"
        own_proxy_rule = f"meta skuid 41000 ip daddr 127.0.0.1 tcp dport 11000 meta mark set {bot_accounts.ALLOW_MARK} counter accept"
        other_reject = "ip daddr 127.0.0.1 tcp dport 11000 reject"
        assert rules.index(spoof_rule) < rules.index(own_proxy_rule) < rules.index(other_reject)
        if mode == "internet":
            assert rules.index(own_proxy_rule) < rules.index('meta skuid 41000 oifname "lo" counter drop')
            assert rules.index(own_proxy_rule) < rules.index("meta skuid 41000 fib daddr type")
        if mode == "protected":
            assert rules.index(own_proxy_rule) < rules.index("meta skuid 41000 counter drop")

    # 3. egress-proxy sends READY=1 via NOTIFY_SOCKET so Type=notify proxy unit blocks until bound.
    loader = importlib.machinery.SourceFileLoader("homebase_egress_proxy_test", str(AGENT_ENV / "egress-proxy"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert mod.sd_notify("READY=1") is False
    sent = []
    class FakeSock:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def sendto(self, data, addr):
            sent.append((data, addr))
            return len(data)
    monkeypatch.setenv("NOTIFY_SOCKET", "@/run/systemd/notify")
    monkeypatch.setattr(mod.socket, "socket", lambda *a, **kw: FakeSock())
    assert mod.sd_notify("READY=1") is True
    assert sent == [(b"READY=1", "\0/run/systemd/notify")]


def test_host_integration_cleanup_removes_all_bots_before_uninstall_even_on_error():
    import importlib.util

    spec = importlib.util.spec_from_file_location("host_integration_helper", AGENT_ENV / "tests" / "test_host_integration.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    events = []

    def fake_call(req):
        events.append(("bot_remove", req["generation"]))
        if req["generation"] == "2" * 32:
            raise SystemExit("refused: simulated busy bot")
        return {"ok": True, "removed": True}

    errors = mod._cleanup_bots_and_uninstall(
        ["1" * 32, "2" * 32, "1" * 32],
        fake_call,
        lambda: events.append(("uninstall", None)),
        ready_fn=lambda: events.append(("ready", None)),
    )
    assert events == [
        ("ready", None),
        ("bot_remove", "2" * 32),
        ("bot_remove", "1" * 32),
        ("uninstall", None),
    ]
    assert len(errors) == 1 and "simulated busy bot" in errors[0]
