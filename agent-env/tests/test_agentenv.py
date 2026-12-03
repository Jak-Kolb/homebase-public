import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("agentenv", HERE / "agentenv.py")
agentenv = importlib.util.module_from_spec(spec)
sys.modules["agentenv"] = agentenv
spec.loader.exec_module(agentenv)


def cfg(tmp_path, extra=""):
    p = tmp_path / "c.toml"
    p.write_text((HERE / "config.example.toml").read_text() + extra)
    return agentenv.load_config(p)


def test_example_config_loads(tmp_path):
    c = cfg(tmp_path)
    assert [a.user for a in c.agents] == ["agent-claude", "agent-codex"] and c.owner == "alice"


def test_plan_writes_one_last_sorting_dropin_per_agent(tmp_path):
    plan = agentenv.build_plan(cfg(tmp_path), existing_users=set(), existing_groups=set())
    dropins = [p for p in plan.files if p.endswith("99-homebase-agent.conf")]
    assert dropins == ["/etc/systemd/system/user-1101.slice.d/99-homebase-agent.conf",
                       "/etc/systemd/system/user-1102.slice.d/99-homebase-agent.conf"]
    text = plan.files[dropins[0]][1]
    assert "MemoryHigh=8G" in text and "MemoryMax=10G" in text and "SocketBindAllow=20000-65535" in text
    assert plan.users == ["egress", "agent-claude", "agent-codex"] and plan.groups == ["agents"]
    assert plan.files["/etc/sudoers.d/homebase-agents"][0] == 0o440


def test_firewall_allows_only_proxy_dns_and_agent_ports(tmp_path):
    rules = agentenv.nft_rules(cfg(tmp_path))
    assert "meta skuid 1101 ip daddr 127.0.0.1 tcp dport 3101 accept" in rules
    assert "meta skuid { 1101, 1102 } counter drop" in rules
    assert "daddr 127.0.0.53 udp dport 53 accept" in rules
    assert "100.64.0.0/10" in rules  # the proxy can't reach private or tailnet ranges


def test_existing_users_are_not_recreated(tmp_path):
    plan = agentenv.build_plan(cfg(tmp_path), existing_users={"agent-claude", "egress"}, existing_groups={"agents"})
    assert plan.users == ["agent-codex"] and not plan.groups


@pytest.mark.parametrize("bad, message", [
    ('\n[[agents]]\nname = "claude"\nuid = 1200\nproxy_port = 3200\n', "own name"),
    ('\n[[agents]]\nname = "Bad Name"\nuid = 1200\nproxy_port = 3200\n', "agent name"),
    ('\n[[agents]]\nname = "late"\nuid = 1200\nproxy_port = 25000\n', "proxy_port"),
])
def test_bad_configs_are_refused(tmp_path, bad, message):
    with pytest.raises(agentenv.ConfigError, match=message):
        cfg(tmp_path, bad)


def test_agent_session_lists_only_configured_agents(tmp_path):
    script = agentenv.agent_session(cfg(tmp_path))
    assert "claude) uid=1101; port=3101; cmd=claude ;;" in script and "usage: agent-session [sh] claude|codex" in script


def test_plan_command_prints_without_root(tmp_path, capsys, monkeypatch):
    p = tmp_path / "c.toml"
    p.write_text((HERE / "config.example.toml").read_text())
    monkeypatch.setattr(agentenv, "_existing", lambda db: set())
    assert agentenv.main(["plan", "--config", str(p)]) == 0
    out = capsys.readouterr().out
    assert "/etc/homebase-agents.nft" in out and "automatic rollback after 120 s" in out


def test_firewall_has_the_guard_chain(tmp_path):
    rules = agentenv.nft_rules(cfg(tmp_path))
    assert "chain guard {" in rules and "    jump guard" in rules


def test_approverd_is_optional_and_configured_from_the_agents(tmp_path, monkeypatch):
    monkeypatch.setattr(agentenv, "_owner_uid", lambda owner: 1000)
    off = agentenv.build_plan(cfg(tmp_path), existing_users=set(), existing_groups=set())
    assert "/etc/approverd.toml" not in off.files
    on = agentenv.build_plan(cfg(tmp_path, ""), existing_users=set(), existing_groups=set())
    c = cfg(tmp_path)
    c = agentenv.Config(**{**c.__dict__, "approverd": True})
    plan = agentenv.build_plan(c, existing_users=set(), existing_groups=set())
    mode, text = plan.files["/etc/approverd.toml"]
    assert mode == 0o600 and 'jak_user = "alice"' in text and 'socket_group = "approverd"' in text
    assert '1101 = { name = "claude", user = "agent-claude" }' in text
    assert "/usr/local/lib/approverd/approverd/core.py" in plan.files and "/usr/local/sbin/agent-guard" in plan.files
    assert "RuntimeDirectoryMode=0750" in plan.files["/etc/systemd/system/approverd.service"][1]
    assert "approverd" in plan.groups
    assert ["groupadd", "--system", "approverd"] in plan.commands
    assert ["usermod", "--append", "--groups", "approverd", "alice"] in plan.commands
    assert ["usermod", "--append", "--groups", "approverd", "agent-claude"] in plan.commands
    assert ["usermod", "--append", "--groups", "approverd", "agent-codex"] in plan.commands
    assert ["systemctl", "enable", "--now", "approverd.service", "agent-guard-expire.timer"] in plan.commands
