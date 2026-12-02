"""agent-guard: off needs a code and always ends; on and expiry relock exactly what was opened."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from approverd.core import Refused  # noqa: E402
from approverd.guard import Guard, GuardConfig, parse_duration  # noqa: E402
from approverd.kinds import Runner  # noqa: E402
from tests.test_approverd import Clock  # noqa: E402

AGENTS = {"claude": {"uid": 1101, "user": "agent-claude", "name": "claude-this machine"},
          "grok": {"uid": 1102, "user": "agent-grok", "name": "grok-this machine"}}


class Recorder(Runner):
    def __init__(self):
        self.calls = []

    def run(self, argv, **kw):
        if argv[0] == "diff":
            return super().run(argv, **kw)
        self.calls.append(argv)
        return {"exit": 0, "output": ""}

    def take(self):
        calls, self.calls = self.calls, []
        return calls


@pytest.fixture
def env(tmp_path):
    data = tmp_path / "srv" / "repo1" / "data"
    data.mkdir(parents=True)
    git = tmp_path / "srv" / "repo1" / ".git"
    (git / "hooks").mkdir(parents=True)
    (git / "config").write_text("[core]\n")
    cfg = GuardConfig(state_dir=tmp_path / "guard", log=tmp_path / "guard.log", repos_root=tmp_path / "srv",
                      data=[str(data)])
    clock, runner, autos = Clock(), Recorder(), []

    def verify(code):
        if code != "123456":
            raise Refused("That code is not valid (or was already used).")

    guard = Guard(cfg, AGENTS, runner, verify, lambda name, sec: autos.append((name, sec)), clock=clock)
    return guard, runner, clock, autos, data, git


def test_wrong_code_changes_nothing(env):
    guard, runner, *_ = env
    with pytest.raises(Refused, match="not valid"):
        guard.off(None, 3600, ["network", "data", "git"], "internet", "000000")
    assert runner.calls == [] and guard.status() == ["All safeguards on."]


def test_off_opens_and_on_relocks_everything(env):
    guard, runner, clock, autos, data, git = env
    guard.off(None, 3600, ["network", "data", "git"], "internet", "123456")
    calls = runner.take()
    text = [" ".join(c) for c in calls]
    for uid in ("1101", "1102"):
        assert any(f"guard meta skuid {uid} ip daddr != {{ 0.0.0.0/8," in t for t in text)  # internet, not LAN
    assert f"setfacl -R -m u:agent-claude:rwX {data}" in text and f"setfacl -R -m u:agent-grok:rwX {data}" in text
    assert f"chattr -R -i {git / 'config'}" in text
    assert guard.status()[0].startswith("OFF for all: network, data, git (network: internet), 1h00m left")
    (git / "config").write_text("[core]\n\tfsmonitor = evil\n")  # an agent edits config while git is open
    guard.on(None)
    text = [" ".join(c) for c in runner.take()]
    assert f"setfacl -R -x u:agent-claude {data}" in text and f"chattr -R +i {git / 'config'}" in text
    assert text[-1] == "nft flush chain inet homebase_agents guard"  # no guard rules left
    log = [json.loads(line) for line in Path(guard.cfg.log).read_text().splitlines()]
    assert [e["event"] for e in log] == ["off", "on", "git-changes"]
    assert "+\tfsmonitor = evil" in log[-1]["diff"]  # The owner sees what changed
    assert guard.status() == ["All safeguards on."] and autos == []


def test_off_always_ends_by_itself(env):
    guard, runner, clock, *_ = env
    guard.off("claude", 1800, ["data"], "internet", "123456")
    runner.take()
    clock.t += 1700
    guard.expire()
    assert not any(c[:2] == ["setfacl", "-R"] and c[2] == "-x" for c in runner.take())  # not yet
    clock.t += 200
    guard.expire()
    assert ["setfacl", "-R", "-x", "u:agent-claude", str(env[4])] in runner.take()


def test_overlapping_offs_combine(env):
    guard, runner, clock, *_ = env
    guard.off("claude", 3600, ["data"], "internet", "123456")
    guard.off(None, 7200, ["network"], "open", "123456")
    runner.take()
    guard.on("claude")  # claude's own off ends; the all-agents network off stays
    text = [" ".join(c) for c in runner.take()]
    assert any("setfacl -R -x u:agent-claude" in t for t in text)
    assert "nft add rule inet homebase_agents guard meta skuid 1101 accept" in text  # open network still on for claude


def test_auto_approve_only_when_named(env):
    guard, _, _, autos, *_ = env
    guard.off("grok", 600, ["auto"], "internet", "123456")
    assert autos == [("grok-this machine", 600)]
    guard.on(None)
    assert autos[-1] == ("grok-this machine", None)


def test_validation():
    assert parse_duration("90m") == 5400 and parse_duration("2h") == 7200 and parse_duration("1d") == 86400
    for bad in ("2 weeks", "25h", "10s", ""):
        with pytest.raises(Refused):
            parse_duration(bad)


def test_bad_input_is_refused_before_the_code(env):
    guard, runner, *_ = env
    with pytest.raises(Refused, match="Unknown agent"):
        guard.off("mallory", 600, ["data"], "internet", "123456")
    with pytest.raises(Refused, match="Parts"):
        guard.off(None, 600, ["users"], "internet", "123456")
    assert runner.calls == []
