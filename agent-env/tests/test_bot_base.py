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

    def fake_run(*argv, check=True):
        events.append(argv)
        if argv[0] in ("mkdir_instances", "mkdir_homes", "mkdir_approverd"):
            Path(argv[1]).mkdir(parents=True, exist_ok=True)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(bot_base, "run", fake_run)
    monkeypatch.setattr(bot_base, "plan", lambda owner: env.make_plan())

    # 1. Fresh install creates /etc/homebase-bots/instances.
    bot_base.install(env.make_plan(), env.owner)
    assert env.state_file.exists()
    assert (env.base_dir / "instances").is_dir()

    # 2. If a managed bot exists in approverd.db, uninstall stops approverd FIRST, checks DB,
    #    restarts approverd, and refuses without deleting files.
    db_path = env.approverd_dir / "approverd.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE managed_bots (generation TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO managed_bots VALUES ('a')")
    events.clear()
    with pytest.raises(ValueError, match="Disconnect managed bots"):
        bot_base.uninstall(json.loads(env.state_file.read_text()))
    stop_idx = events.index(("systemctl", "stop", "approverd.service"))
    start_idx = events.index(("systemctl", "start", "approverd.service"))
    assert stop_idx < start_idx
    assert (env.base_dir / "base.toml").is_file()

    # 3. Once managed_bots is empty, uninstall removes /etc/homebase-bots/instances AND /etc/homebase-bots,
    #    so a subsequent install succeeds cleanly.
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM managed_bots")
    events.clear()
    bot_base.uninstall(json.loads(env.state_file.read_text()))
    assert not (env.base_dir / "instances").exists()
    assert not env.base_dir.exists()
    assert not env.state_file.exists()

    # Clean reinstall succeeds (would fail if instances/ lingered).
    bot_base.install(env.make_plan(), env.owner)
    assert json.loads(env.state_file.read_text())["ready"] is True


def test_failed_install_rollback_tolerates_unloaded_systemd_units(sandbox_base, monkeypatch):
    env = sandbox_base

    def fake_run(*argv, check=True):
        if argv[0] == "mkdir_homes":
            raise subprocess.CalledProcessError(1, argv)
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
    assert "BindsTo=homebase-bot-policy@%i.service homebase-agents-firewall.service" in proxy_unit
    assert "SupplementaryGroups=agents" in proxy_unit
    assert "InaccessiblePaths=-/srv/code" in proxy_unit
    assert "LogsDirectory=homebase-egress" in proxy_unit
    assert "ExecStartPre=+/usr/sbin/nft list table inet homebase_agents" in proxy_unit

    bot_unit = plan.files["/etc/systemd/system/homebase-bot@.service"][1]
    assert "ExecStartPre=+/usr/sbin/nft list table inet %i" in bot_unit
    assert "PrivateIPC=yes" in bot_unit

    nft = plan.files["/etc/homebase-agents.nft"][1]
    assert "ip daddr 10.255.255.254 udp dport 53 accept" in nft
    assert "ip daddr 10.255.255.254 tcp dport 53 accept" in nft
    assert "::ffff:0:0/96" in nft

    base_cfg = tomllib.loads(plan.files["/etc/homebase-bots/base.toml"][1])
    assert base_cfg["dns"] == ["10.255.255.254"]
