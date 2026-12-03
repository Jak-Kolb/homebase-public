"""approverd: codes, policy, kill switches, every proposal kind, and the socket."""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from approverd import server  # noqa: E402
from approverd.core import Codes, Config, Refused, Service, totp_at  # noqa: E402
from approverd.kinds import KINDS, Runner  # noqa: E402

OWNER, CLAUDE, GROK, STRANGER = 5000, 5101, 5102, 5999
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "The owner", "GIT_AUTHOR_EMAIL": "owner@example.com",
           "GIT_COMMITTER_NAME": "The owner", "GIT_COMMITTER_EMAIL": "owner@example.com"}


class FakeRunner(Runner):
    """Runs harmless commands as the test user (no runuser); records root-only ones instead."""

    RECORD = ("systemctl", "chattr", "/usr/local/bin/homebase-admin", "")

    def __init__(self):
        self.calls = []

    def run(self, argv, *, user=None, env=None, **kw):
        self.calls.append({"argv": list(argv), "user": user, "env": env})
        if argv[0] in self.RECORD:
            return {"exit": 0, "output": "recorded"}
        return super().run(argv, env={**os.environ, **(env or {})}, **kw)


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


def code_now(svc) -> str:
    import json
    state = json.loads((svc.cfg.state_dir / "codes.json").read_text())
    return totp_at(base64.b32decode(state["secret"]), int(svc.clock()) // 30)


@pytest.fixture
def env(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    repos = tmp_path / "srv"
    repos.mkdir()
    cfg = Config(
        state_dir=tmp_path / "state", socket=tmp_path / "approverd.sock", jak_uid=OWNER, jak_user="owner",
        agents={CLAUDE: {"name": "claude-box", "user": "agent-claude"},
                GROK: {"name": "grok-this machine", "user": "agent-grok"}},
        data_roots=[str(data)], services_system=["example-viewer.service"], services_user=["homebase.service"],
        repos_root=str(repos), public_repos=["openrepo"],
    )
    clock = Clock()
    svc = Service(cfg, KINDS, FakeRunner(), clock=clock)
    svc.codes.enroll()
    return svc, clock, tmp_path


def approve(svc, p):
    clock = svc.clock
    clock.t += 30  # each code step can be used once; move to the next step
    return svc.approve(OWNER, p.id, p.fingerprint, code_now(svc))


# ----------------------------------------------------------------- codes


def test_totp_matches_rfc_6238():
    assert totp_at(b"12345678901234567890", 1) == "287082"  # RFC 6238 T=59, last six digits


def test_codes_are_single_use_and_backups_work_once(tmp_path):
    clock = Clock()
    codes = Codes(tmp_path / "codes.json", clock)
    secret, backups = codes.enroll()
    current = totp_at(base64.b32decode(secret), int(clock()) // 30)
    assert codes.check(current) and not codes.check(current)  # replay refused
    assert codes.check(backups[0]) and not codes.check(backups[0])
    with pytest.raises(Refused):
        codes.enroll()
    assert (tmp_path / "codes.json").stat().st_mode & 0o777 == 0o600


# ----------------------------------------------------------------- policy


def test_root_command_runs_only_after_a_valid_code(env):
    svc, clock, _ = env
    p = svc.submit(CLAUDE, "root", {"argv": ["echo", "hello"]}, "need it")
    assert p.status == "pending" and "echo hello" in p.review and p.reason == "need it"
    assert "root command" in p.flags[0]
    with pytest.raises(Refused, match="not valid"):
        svc.approve(OWNER, p.id, p.fingerprint, "123456")
    with pytest.raises(Refused, match="fingerprint"):
        svc.approve(OWNER, p.id, "0" * 64, code_now(svc))
    done = approve(svc, p)
    assert done.status == "done" and done.result["output"].strip() == "hello"
    with pytest.raises(Refused, match="not pending"):
        approve(svc, p)  # runs once


def test_who_may_do_what(env):
    svc, _, _ = env
    with pytest.raises(Refused, match="not an agent"):
        svc.submit(STRANGER, "root", {"argv": ["id"]})
    p = svc.submit(CLAUDE, "root", {"argv": ["id"]})
    for uid in (CLAUDE, GROK, STRANGER):
        with pytest.raises(Refused, match="Only the owner"):
            svc.approve(uid, p.id, p.fingerprint, code_now(svc))
        with pytest.raises(Refused, match="Only the owner"):
            svc.list(uid)
    with pytest.raises(Refused, match="not yours"):
        svc.mine(GROK, p.id)
    assert [x.id for x in svc.mine(CLAUDE)] == [p.id]
    assert svc.list(OWNER)[0].id == p.id and svc.list(0)[0].id == p.id  # root (sudo approve) too


def test_kill_switch(env):
    svc, _, _ = env
    p = svc.submit(CLAUDE, "root", {"argv": ["id"]})
    out = svc.set_switch(OWNER, "all", False)  # off needs no code
    assert out["cancelled"] == 1 and svc.get(p.id).status == "cancelled"
    with pytest.raises(Refused, match="switched off"):
        svc.submit(CLAUDE, "root", {"argv": ["id"]})
    with pytest.raises(Refused, match="needs a valid code"):
        svc.set_switch(OWNER, "all", True, "")
    svc.set_switch(OWNER, "all", True, code_now(svc))
    svc.set_switch(OWNER, "kind:root", False)
    with pytest.raises(Refused, match="kind:root"):
        svc.submit(CLAUDE, "root", {"argv": ["id"]})
    with pytest.raises(Refused, match="Only the owner"):
        svc.set_switch(CLAUDE, "all", True, code_now(svc))


def test_three_denials_switch_an_agent_off(env):
    svc, _, _ = env
    for _ in range(3):
        svc.deny(OWNER, svc.submit(CLAUDE, "root", {"argv": ["id"]}).id, "no")
    with pytest.raises(Refused, match="agent:claude-box.*3 denials"):
        svc.submit(CLAUDE, "root", {"argv": ["id"]})
    assert svc.submit(GROK, "root", {"argv": ["id"]}).status == "pending"  # others unaffected


def test_limits_and_expiry(env):
    svc, clock, _ = env
    ps = [svc.submit(CLAUDE, "root", {"argv": ["true"]}) for _ in range(5)]
    with pytest.raises(Refused, match="already has 5"):
        svc.submit(CLAUDE, "root", {"argv": ["true"]})
    clock.t += 25 * 3600
    assert svc.get(ps[0].id).status == "pending"  # expiry is applied on the next request
    with pytest.raises(Refused, match="expired"):
        approve(svc, ps[0])


# ----------------------------------------------------------------- kinds


def test_as_agent_is_labelled(env):
    svc, _, _ = env
    p = svc.submit(CLAUDE, "as-agent", {"agent": "grok-this machine", "argv": ["env"]})
    assert "proposed by claude-box" in p.review and "acts as another agent" in p.flags[0]
    done = approve(svc, p)
    call = svc.runner.calls[-1]
    assert call["user"] == "agent-grok" and call["env"]["APPROVERD_PROPOSED_BY"] == "claude-box"
    assert "APPROVERD_APPROVED_BY=owner" in done.result["output"]


def test_service_and_profile(env, tmp_path):
    svc, _, _ = env
    with pytest.raises(Refused, match="not on approverd's system service list"):
        svc.submit(CLAUDE, "service", {"action": "restart", "unit": "sshd.service"})
    approve(svc, svc.submit(CLAUDE, "service", {"action": "restart", "unit": "homebase.service", "scope": "user"}))
    assert svc.runner.calls[-1]["argv"] == ["systemctl", "--user", "-M", "owner@", "restart", "homebase.service"]

    p = svc.submit(CLAUDE, "profile", {"agent": "claude-box", "changes": [["grant", "llm:ask"], ["honor", "on"]]})
    assert p.review.splitlines() == ["homebase-admin mcp-token grant claude-box llm:ask",
                                     "homebase-admin mcp-token honor claude-box on"]
    assert any("own access" in f for f in p.flags) and any("honor on" in f for f in p.flags)
    approve(svc, p)
    assert svc.runner.calls[-1] == {"argv": ["/usr/local/bin/homebase-admin", "mcp-token", "honor", "claude-box", "on"],
                                    "user": "owner", "env": None}
    with pytest.raises(Refused):
        svc.submit(CLAUDE, "profile", {"agent": "claude-box", "changes": [["revoke", "x"]]})


def test_data_write_freezes_content_and_refuses_changed_targets(env):
    svc, _, tmp = env
    target = tmp / "data" / "labels.txt"
    target.write_text("old line\n")
    source = tmp / "new.txt"
    source.write_text("new line\n")
    p = svc.submit(CLAUDE, "data-write", {"dest": str(target), "source": str(source)})
    assert "-old line" in p.review and "+new line" in p.review and "overwrites research data" in p.flags[0]
    source.write_text("swapped after review\n")  # the agent's file changing later doesn't matter
    assert approve(svc, p).status == "done" and target.read_text() == "new line\n"
    assert list((svc.cfg.state_dir / "backups").rglob("labels.txt"))[0].read_text() == "old line\n"

    p2 = svc.submit(CLAUDE, "data-write", {"dest": str(target), "source": str(source)})
    target.write_text("someone else changed it\n")
    failed = approve(svc, p2)
    assert failed.status == "failed" and "changed since" in failed.result["output"]
    with pytest.raises(Refused, match="protected data folder"):
        svc.submit(CLAUDE, "data-write", {"dest": str(tmp / "elsewhere.txt"), "source": str(source)})
    (tmp / "data" / "link").symlink_to(tmp / "elsewhere.txt")
    with pytest.raises(Refused, match="symlink"):
        svc.submit(CLAUDE, "data-write", {"dest": str(tmp / "data" / "link"), "source": str(source)})
    assert svc.runner.calls[0]["user"] == "agent-claude"  # the content was read as the agent


def test_git_file(env):
    svc, _, tmp = env
    git_dir = tmp / "srv" / "repo1" / ".git"
    (git_dir / "hooks").mkdir(parents=True)
    (git_dir / "config").write_text("[core]\n\tbare = false\n")
    new = tmp / "config.new"
    new.write_text("[core]\n\tbare = false\n[remote \"origin\"]\n\turl = x\n")
    p = svc.submit(CLAUDE, "git-file", {"repo": "repo1", "path": "config", "source": str(new)})
    assert '+[remote "origin"]' in p.review
    assert approve(svc, p).status == "done" and "origin" in (git_dir / "config").read_text()
    assert [c["argv"][:2] for c in svc.runner.calls if c["argv"][0] == "chattr"] == [["chattr", "-i"], ["chattr", "+i"]]
    hook = svc.submit(CLAUDE, "git-file", {"repo": "repo1", "path": "hooks/pre-commit", "source": str(new)})
    assert "runs as everyone" in hook.flags[0]
    with pytest.raises(Refused):
        svc.submit(CLAUDE, "git-file", {"repo": "repo1", "path": "../../etc/passwd", "source": str(new)})


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True)


@pytest.fixture
def repos(env):
    svc, _, tmp = env
    remote = tmp / "github" / "openrepo.git"
    remote.parent.mkdir()
    git("init", "-q", "--bare", str(remote), cwd=tmp)
    shared = tmp / "srv" / "openrepo"
    git("clone", "-q", str(remote), str(shared), cwd=tmp)
    (shared / "a.txt").write_text("one\n")
    git("add", "a.txt", cwd=shared)
    git("commit", "-q", "-m", "first", cwd=shared)
    git("push", "-q", "origin", "HEAD:main", cwd=shared)
    git("checkout", "-q", "-b", "agent/claude/x", cwd=shared)
    (shared / "a.txt").write_text("two\n")
    git("commit", "-q", "-am", "second", cwd=shared)
    return svc, remote, shared


def test_push_reviews_commits_and_pushes_exactly_the_frozen_commit(repos):
    svc, remote, shared = repos
    p = svc.submit(CLAUDE, "push", {"repo": "openrepo", "ref": "agent/claude/x", "branch": "main"})
    assert "1 commit(s):" in p.review and "second" in p.review and "a.txt" in p.review
    assert "PUBLIC repo" in p.flags[0]
    (shared / "a.txt").write_text("three\n")
    git("commit", "-q", "-am", "third, after review", cwd=shared)  # the agent moves on; only 'second' goes out
    assert approve(svc, p).status == "done"
    pushed = subprocess.run(["git", "--git-dir", str(remote), "log", "--format=%s", "main"],
                            capture_output=True, text=True).stdout.split("\n")
    assert pushed[:2] == ["second", "first"]


def test_push_refuses_attribution_lines_and_secrets(repos):
    svc, _, shared = repos
    # The owner's global commit-msg hook already refuses such a message; commit-tree (plumbing) builds one anyway,
    # standing in for a commit made somewhere the hook doesn't run.
    out = subprocess.run(["git", "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m",
                          "tweak\n\nCo-Authored-By: Some AI <ai@example.com>"],
                         cwd=shared, env=GIT_ENV, capture_output=True, text=True, check=True).stdout.strip()
    git("update-ref", "refs/heads/agent/claude/attr", out, cwd=shared)
    with pytest.raises(Refused, match="attribution"):
        svc.submit(CLAUDE, "push", {"repo": "openrepo", "ref": "agent/claude/attr", "branch": "main"})
    (shared / "env").write_text("GH=ghp_" + "x" * 36 + "\n")
    git("add", "env", cwd=shared)
    git("commit", "-q", "-m", "config", cwd=shared)
    with pytest.raises(Refused, match="GitHub token"):
        svc.submit(CLAUDE, "push", {"repo": "openrepo", "ref": "agent/claude/x", "branch": "main"})


def test_deploy_hub(env):
    svc, _, tmp = env
    hub = tmp / "srv" / "homebase"
    hub.mkdir()
    git("init", "-q", cwd=hub)
    git("commit", "-q", "--allow-empty", "-m", "release", cwd=hub)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=hub, capture_output=True, text=True).stdout.strip()
    with pytest.raises(Refused, match="40-character"):
        svc.submit(CLAUDE, "deploy-hub", {"commit": "HEAD"})
    p = svc.submit(CLAUDE, "deploy-hub", {"commit": sha})
    assert "release" in p.review
    approve(svc, p)
    assert svc.runner.calls[-1]["argv"] == ["", "--commit", sha, "--yes"]


# ----------------------------------------------------------------- socket


def test_socket_round_trip(tmp_path):
    me = os.getuid()
    cfg = Config(state_dir=tmp_path / "state", socket=tmp_path / "a.sock", jak_uid=me, jak_user="owner",
                 agents={me: {"name": "claude-box", "user": "agent-claude"}})
    svc = Service(cfg, KINDS, FakeRunner())
    svc.codes.enroll()

    async def run():
        srv = await server.serve(svc, str(cfg.socket))
        try:
            call = lambda req: asyncio.to_thread(server.call, req, str(cfg.socket))  # noqa: E731
            p = (await call({"op": "submit", "kind": "root", "spec": {"argv": ["echo", "via socket"]}}))["proposal"]
            listed = (await call({"op": "list"}))["proposals"]
            assert listed[0]["id"] == p["id"] and "spec" not in listed[0]
            done = (await call({"op": "approve", "id": p["id"], "fingerprint": p["fingerprint"],
                                "code": code_now(svc)}))["proposal"]
            with pytest.raises(SystemExit, match="refused: .*not pending"):
                await call({"op": "approve", "id": p["id"], "fingerprint": p["fingerprint"], "code": "1"})
            assert cfg.socket.stat().st_mode & 0o777 == 0o660
            return done
        finally:
            srv.close()

    done = asyncio.run(run())
    assert done["status"] == "done" and done["result"]["output"].strip() == "via socket"


# ----------------------------------------------------------------- agent-guard support


def test_verify_code_is_root_only_and_throttled(env):
    svc, clock, _ = env
    with pytest.raises(Refused, match="Only root"):
        svc.verify_code(OWNER, code_now(svc))
    for _ in range(5):
        with pytest.raises(Refused, match="not valid"):
            svc.verify_code(0, "000001")
    with pytest.raises(Refused, match="Too many"):
        svc.verify_code(0, code_now(svc))  # locked even with the right code
    clock.t += 901
    assert svc.verify_code(0, code_now(svc)) is True


def test_auto_approve_runs_proposals_without_a_code_until_it_ends(env):
    svc, clock, _ = env
    with pytest.raises(Refused, match="Only root"):
        svc.set_auto(OWNER, "claude-box", 600)
    svc.set_auto(0, "claude-box", 600)
    p = svc.submit(CLAUDE, "root", {"argv": ["echo", "auto"]})
    assert p.status == "done" and p.decided_by == "auto (agent-guard)" and p.result["output"].strip() == "auto"
    assert svc.submit(GROK, "root", {"argv": ["true"]}).status == "pending"  # only the named agent
    clock.t += 601
    assert svc.submit(CLAUDE, "root", {"argv": ["true"]}).status == "pending"  # it ended


def test_agent_withdraws_only_its_own_pending_proposal(env):
    svc, _, _ = env
    p = svc.submit(CLAUDE, "root", {"argv": ["id"]})
    with pytest.raises(Refused, match="your own"):
        svc.withdraw(GROK, p.id)
    assert svc.withdraw(CLAUDE, p.id).status == "cancelled"
    with pytest.raises(Refused, match="not pending"):
        svc.withdraw(CLAUDE, p.id)
    with pytest.raises(Refused, match="not pending"):
        svc.approve(OWNER, p.id, p.fingerprint, code_now(svc))


def test_newer_push_supersedes_the_older_one_it_contains(repos):
    svc, remote, shared = repos
    old = svc.submit(CLAUDE, "push", {"repo": "openrepo", "ref": "agent/claude/x", "branch": "main"})
    (shared / "a.txt").write_text("three\n")
    git("commit", "-q", "-am", "third", cwd=shared)
    other_branch = svc.submit(CLAUDE, "push", {"repo": "openrepo", "ref": "agent/claude/x", "branch": "other"})
    new = svc.submit(CLAUDE, "push", {"repo": "openrepo", "ref": "agent/claude/x", "branch": "main"})
    assert svc.get(old.id).status == "cancelled" and f"#{new.id}" in svc.get(old.id).note
    assert svc.get(other_branch.id).status == "pending"  # another branch: not the same push
    assert svc.get(new.id).status == "pending"


def test_another_agents_push_is_never_superseded(repos):
    svc, remote, shared = repos
    theirs = svc.submit(GROK, "push", {"repo": "openrepo", "ref": "agent/claude/x", "branch": "main"})
    (shared / "a.txt").write_text("four\n")
    git("commit", "-q", "-am", "fourth", cwd=shared)
    svc.submit(CLAUDE, "push", {"repo": "openrepo", "ref": "agent/claude/x", "branch": "main"})
    assert svc.get(theirs.id).status == "pending"


def test_sd_notify_sends_ready_when_notify_socket_set(monkeypatch):
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    assert server.sd_notify("READY=1") is False

    sent = []

    class FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def sendto(self, data, addr):
            sent.append((data, addr))
            return len(data)

    monkeypatch.setenv("NOTIFY_SOCKET", "@/run/systemd/notify")
    monkeypatch.setattr(server.socket, "socket", lambda *a, **kw: FakeSock())
    assert server.sd_notify("READY=1") is True
    assert sent == [(b"READY=1", "\0/run/systemd/notify")]


def test_socket_permissions_0660_group_and_peercred_allowed_vs_refused(env, tmp_path):
    svc, _, _ = env
    # 1. Config.load reads socket_group and apply_socket_permissions enforces 0750 parent / 0660 socket.
    toml_path = tmp_path / "approverd.toml"
    toml_path.write_text(
        f'state_dir = "{tmp_path / "s"}"\nsocket = "{tmp_path / "run" / "approverd.sock"}"\n'
        'socket_group = "approverd"\njak_uid = 5000\njak_user = "owner"\n'
    )
    loaded = Config.load(str(toml_path))
    assert loaded.socket_group == "approverd"

    ops = []
    class FakeGroup:
        gr_gid = 987
    server.apply_socket_permissions(
        "/run/approverd/approverd.sock",
        "approverd",
        getgrnam=lambda name: FakeGroup() if name == "approverd" else (_ for _ in ()).throw(KeyError(name)),
        chown=lambda p, u, g: ops.append(("chown", p, u, g)),
        chmod=lambda p, m: ops.append(("chmod", p, oct(m))),
    )
    assert ops == [
        ("chown", "/run/approverd", -1, 987),
        ("chmod", "/run/approverd", "0o750"),
        ("chown", "/run/approverd/approverd.sock", -1, 987),
        ("chmod", "/run/approverd/approverd.sock", "0o660"),
    ]
    with pytest.raises(KeyError):
        server.apply_socket_permissions(
            "/run/approverd/approverd.sock", "missing-group",
            getgrnam=lambda name: (_ for _ in ()).throw(KeyError(name)),
            chown=lambda *a: None, chmod=lambda *a: None,
        )

    # 2. Even for a client that passes 0660 group DAC, SO_PEERCRED UID checks authorize every op.
    assert server.handle(svc, OWNER, {"op": "switches"})["enrolled"] is True
    assert server.handle(svc, 0, {"op": "switches"})["enrolled"] is True
    submitted = server.handle(svc, CLAUDE, {"op": "submit", "kind": "root", "spec": {"argv": ["id"]}})
    assert submitted["proposal"]["agent"] == "claude-box"
    assert server.handle(svc, CLAUDE, {"op": "mine"})["proposals"][0]["id"] == submitted["proposal"]["id"]

    # Unauthorized UIDs (stranger or static agent attempting owner/bot/root-only ops) are refused.
    for uid, req in (
        (STRANGER, {"op": "switches"}),
        (STRANGER, {"op": "submit", "kind": "root", "spec": {"argv": ["id"]}}),
        (STRANGER, {"op": "bot_policy_status", "generation": "a" * 32}),
        (CLAUDE, {"op": "switches"}),
        (CLAUDE, {"op": "list"}),
        (CLAUDE, {"op": "bot_policy_status", "generation": "a" * 32}),
        (CLAUDE, {"op": "bot_expire"}),
        (OWNER, {"op": "bot_expire"}),
    ):
        with pytest.raises(Refused):
            server.handle(svc, uid, req)
