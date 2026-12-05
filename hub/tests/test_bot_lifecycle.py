import os
import sys
from pathlib import Path

import pytest

from homebase import api_tokens, bot_lifecycle as lifecycle
from homebase.db import Database
from homebase.mcp_tools import load_tools

KIT = Path(__file__).resolve().parents[2] / "agent-env"
sys.path.insert(0, str(KIT / "approverd"))
from approverd import bot_accounts
from approverd.core import Config, Refused, Service
from approverd.server import handle


class Host:
    def __init__(self):
        self.accounts = {}
        self.networks = {}
        self.halted = []
        self.fail = False

    def available(self, uid, name):
        return uid not in self.accounts.values()

    def port_free(self, port):
        return True

    def create(self, row, req):
        self.accounts[row["name"]] = row["uid"]
        if self.fail and req["profile"] == "second":
            raise Refused("fixture interrupted")

    def remove(self, row):
        self.accounts.pop(row["name"], None)

    def network(self, row, mode):
        self.networks[row["profile"]] = mode

    def halt(self, row):
        self.halted.append(row["profile"])


@pytest.fixture
def env(tmp_path):
    cfg = Config(tmp_path / "guard", tmp_path / "socket", 1234, "owner", {})
    svc = Service(cfg, {}, None)
    host = Host()
    def call(req):
        return bot_accounts.operation(svc, 1234, req, host)
    db = Database(tmp_path / "hub.db")
    yield db, svc, host, call
    db.close()
    svc.db.close()


def test_provision_cleanup_retry_and_default_grant(env):
    db, svc, host, call = env
    items = [{"handle": h, "adapter": "codex"} for h in ("first", "second")]
    def connect():
        lifecycle.connect(db, items, "", load_tools().values(), call)
    host.fail = True
    with pytest.raises(Refused, match="interrupted"):
        connect()
    assert not host.accounts and not lifecycle.list_managed(db) and not api_tokens.load_agent(db, "first")
    host.fail = False
    connect()
    connect()
    assert len(host.accounts) == 2
    assert api_tokens.load_agent(db, "first").scopes == {"board:read"}
    first, second = lifecycle.list_managed(db)
    assert svc.db.execute("SELECT adapter FROM managed_bots WHERE generation=?", (first["generation"],)).fetchone()[0] == "codex"
    with pytest.raises(Refused):
        handle(svc, 9999, {"op": "bot_remove", "generation": first["generation"]})
    with pytest.raises(ValueError):
        lifecycle.disconnect(db, "first", second["generation"], call)
    for _ in range(2):
        lifecycle.disconnect(db, "first", first["generation"], call)
    assert len(host.accounts) == 1 and api_tokens.load_agent(db, "first") is None
    assert lifecycle.list_managed(db) == [second]


def test_timed_permanent_and_restore_are_per_account(env):
    db, svc, host, call = env
    lifecycle.connect(db, [{"handle": h, "adapter": "claude"} for h in ("first", "second")],
                      "", load_tools().values(), call)
    first, second = lifecycle.list_managed(db)
    assert svc.db.execute("SELECT adapter FROM managed_bots WHERE generation=?", (first["generation"],)).fetchone()[0] == "claude"
    used = set()
    def verify(code):
        if code in used:
            raise Refused("replay")
        used.add(code)
    svc.check_guard_code = verify
    def policy(record, choice, revision, **extra):
        return call(dict(op="bot_network", generation=record["generation"], revision=revision, choice=choice, **extra))
    with pytest.raises(Refused):
        policy(first, "permanent", 0)
    policy(first, "timed", 0, code="122345", minutes=1)
    with pytest.raises(Refused):
        policy(first, "permanent", 0, code="123456")
    with pytest.raises(Refused, match="replay"):
        policy(second, "permanent", 0, code="122345")
    policy(second, "permanent", 0, code="233456")
    svc.clock = lambda: 10**10
    bot_accounts.reconcile(svc, host)
    assert host.networks == {"first": "protected", "second": "internet"}
    policy(second, "restore", 1)
    assert host.networks["second"] == "protected"


def test_base_plan_creates_no_bot_accounts():
    import pwd
    sys.path.insert(0, str(KIT))
    import bot_base
    plan = bot_base.plan(pwd.getpwuid(os.getuid()).pw_name)
    assert not any(cmd[0] == "useradd" and cmd[-1].startswith("agent-") for cmd in plan.commands)
    assert all("homebase-bot@" not in " ".join(cmd) for cmd in plan.commands)
    assert "{  }" not in plan.files["/etc/homebase-agents.nft"][1]


def test_cleanup_pending_revokes_access_and_retries(env):
    db, _, host, call = env
    lifecycle.connect(db, [{"handle": "helper", "adapter": "codex"}], "", load_tools().values(), call)
    row, = lifecycle.list_managed(db)
    def offline(_):
        raise OSError("offline")
    with pytest.raises(OSError):
        lifecycle.disconnect(db, "helper", row["generation"], offline)
    assert api_tokens.load_agent(db, "helper") is None
    assert lifecycle.list_managed(db)[0]["state"] == "removing"
    lifecycle.disconnect(db, "helper", row["generation"], call)
    assert not host.accounts


def test_legacy_profile_cannot_be_removed_via_lifecycle(env):
    db, _, _, call = env
    api_tokens.set_uid(db, "older", 22222)
    from homebase import bots
    bots.apply(db, {"schema": 1, "bots": [{"profile": "older", "handle": "older", "uid": 22222,
                                           "adopt": True, "adapter": "codex"}]})
    with pytest.raises(ValueError):
        lifecycle.disconnect(db, "older", "a" * 32, call)
    assert api_tokens.uid_agent(db, 22222) == "older"


def test_host_plan_isolates_users_and_never_accepts_a_command(tmp_path, monkeypatch):
    from types import SimpleNamespace
    host = object.__new__(bot_accounts.LinuxHost)
    host.policy = {"proxy_uid": 902, "hub_socket": "/run/homebase/mcp.sock", "allow": [], "deny": [], "group": "agents"}
    monkeypatch.setattr(bot_accounts, "BASE", tmp_path / "base")
    monkeypatch.setattr(bot_accounts, "HOMES", tmp_path / "homes")
    (bot_accounts.BASE / "instances").mkdir(parents=True)
    observed = []
    row = {"uid": 41666, "port": 11666, "generation": "a" * 32, "instance": "hb123", "name": "agent-hb123"}
    account = SimpleNamespace(pw_gid=os.getgid())
    monkeypatch.setattr(host, "identity", lambda record: account)
    monkeypatch.setattr(bot_accounts.os, "chown", lambda *args: None)
    def runner(*argv, user=None):
        observed.append((argv, user))
        if "--install" in argv:
            import json
            assert json.loads(Path(argv[-1]).read_text())["uid"] == row["uid"]
    monkeypatch.setattr(host, "run", runner)
    spec = {"profile": "sample", "adapter": "codex", "mode": "on-demand", "context": "fixture context"}
    host.create(row, spec)
    assert observed[-1][1] == row["name"]
    folder = bot_accounts.BASE / "instances" / row["instance"]
    assert not (folder / "enrollment.json").exists()
    import tomllib
    proxy_cfg = tomllib.loads((folder / "proxy.toml").read_text())
    assert proxy_cfg["agents"] == {"sample": row["port"]}
    assert proxy_cfg["log"] == "/var/log/homebase-egress/connections.jsonl"
    assert all("start" not in cmd or "homebase-bot@" not in " ".join(cmd) for cmd, _ in observed)
    assert "meta skuid 41666 counter drop" in (folder / "policy.nft").read_text()
    host.network(row, "open")
    assert "meta skuid 41666 counter drop" in (folder / "policy.nft").read_text()  # never persist an open boot policy
    assert "meta skuid 41666 counter drop" not in (folder / "effective.nft").read_text()
    with pytest.raises(Refused):
        bot_accounts.validate(dict(spec, op="bot_create", generation="a"*32, command="true"))


def test_web_owner_and_csrf(tmp_path, config):
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request
    from homebase.auth import Auth
    from homebase.bots_web import owner
    from homebase.config import COOKIE_NAME
    from homebase.server import DB, REQ_USER
    db = Database(tmp_path / "web.db")
    auth = Auth(db, config)
    primary = auth.create_owner("first", "a-long-fixture-password")
    secondary = auth.create_user("second", "a-long-fixture-password", admin=True)
    app = web.Application()
    app[DB] = db
    req = make_mocked_request("GET", "/api/bots", headers={"Cookie": f"{COOKIE_NAME}=fixture"}, app=app)
    req[REQ_USER] = primary
    assert len(owner(req)) == 64
    req[REQ_USER] = secondary
    with pytest.raises(web.HTTPForbidden):
        owner(req)
    db.close()



async def test_bots_page_uses_the_shared_header_and_only_the_owner_sees_it(tmp_path, config):
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request
    from homebase.auth import Auth
    from homebase.bots_web import page
    from homebase.config import COOKIE_NAME
    from homebase.server import CFG, DB, REQ_USER
    db = Database(tmp_path / "page.db")
    auth = Auth(db, config)
    primary = auth.create_owner("first", "a-long-fixture-password")
    secondary = auth.create_user("second", "a-long-fixture-password", admin=True)
    app = web.Application()
    app[DB], app[CFG] = db, config
    req = make_mocked_request("GET", "/bots", headers={"Cookie": f"{COOKIE_NAME}=fixture"}, app=app)
    req[REQ_USER] = primary
    html = (await page(req)).text
    assert "<span>first</span>" in html and "{{" not in html
    assert 'id="connect"' in html and 'id="health-rows"' in html and "/static/bots.css" in html
    req[REQ_USER] = secondary
    with pytest.raises(web.HTTPForbidden):
        await page(req)
    db.close()

async def test_web_connect_and_disconnect_check_origin_owner_and_generation(env, config, monkeypatch):
    import json
    from dataclasses import replace
    from aiohttp import web
    from homebase import bots_web
    from homebase.auth import Auth
    from homebase.config import COOKIE_NAME
    from homebase.server import CFG, DB, REQ_USER
    db, _, _, call = env
    cfg = replace(config, mcp_on=True, mcp_socket=Path("/run/homebase/mcp.sock"))
    auth = Auth(db, cfg)
    primary = auth.create_owner("primary", "long-fixture-password")
    class Request(dict):
        scheme, host = "http", "localhost"
        headers = {"Origin": "http://localhost"}
        cookies = {COOKIE_NAME: "session-for-test"}
        app = {CFG: cfg, DB: db}
        match_info = {"action": "connect"}
        body = {"bots": [{"handle": "reviewer", "adapter": "codex"}]}
        async def json(self):
            return self.body

    req = Request()
    req[REQ_USER] = primary
    monkeypatch.setattr(bots_web.approverd_client, "call", lambda path, msg, timeout: call(msg))
    with pytest.raises(web.HTTPForbidden):
        await bots_web.change(req)
    req.headers["X-Bot-CSRF"] = bots_web.owner(req)
    req.headers["Origin"] = "http://elsewhere"
    with pytest.raises(web.HTTPForbidden):
        await bots_web.change(req)
    req.headers["Origin"] = "http://localhost"
    assert (await bots_web.change(req)).status == 200
    record, = json.loads((await bots_web.listing(req)).text)["bots"]
    assert not {"uid", "user", "home"} & record.keys()
    req.match_info = {"action": "disconnect"}
    req.body = {"handle": record["handle"], "generation": record["generation"]}
    assert (await bots_web.change(req)).status == 200
    assert not lifecycle.list_managed(db)


def test_failed_remove_relocks_firewall_and_reconcile_isolates_errors(env, tmp_path, monkeypatch):
    from types import SimpleNamespace

    db, svc, host, call = env
    lifecycle.connect(db, [{"handle": h, "adapter": "codex"} for h in ("first", "second")],
                      "", load_tools().values(), call)
    first, second = lifecycle.list_managed(db)
    assert svc.db.execute("SELECT adapter FROM managed_bots WHERE generation=?", (first["generation"],)).fetchone()[0] == "codex"
    svc.check_guard_code = lambda code: True
    call({"op": "bot_network", "generation": first["generation"], "revision": 0, "choice": "timed", "minutes": 1, "code": "111111"})
    call({"op": "bot_network", "generation": second["generation"], "revision": 0, "choice": "timed", "minutes": 1, "code": "222222"})

    def fail_remove(row):
        raise Refused("busy uid")

    host.remove = fail_remove
    with pytest.raises(Refused, match="busy uid"):
        call({"op": "bot_remove", "generation": first["generation"]})
    assert host.networks["first"] == "protected"
    row = svc.db.execute("SELECT state, network, expires FROM managed_bots WHERE generation=?", (first["generation"],)).fetchone()
    assert tuple(row) == ("removing", "protected", None)

    # Even if a 'removing' row was left open before a crash, reconcile forces it protected and isolates per-row failures.
    svc.db.execute("UPDATE managed_bots SET network='open', expires=? WHERE generation=?", (svc.clock() + 3600, first["generation"]))
    host.networks["first"] = "open"
    svc.clock = lambda: 10**10
    real_network = host.network

    def fail_first_network(r, mode):
        if r["profile"] == "first":
            raise Refused("nft transient error")
        real_network(r, mode)

    host.network = fail_first_network
    errors = bot_accounts.reconcile(svc, host)
    assert errors == [("first", "nft transient error")]
    assert "first" in host.halted
    assert host.networks["second"] == "protected"
    st_first = call({"op": "bot_policy_status", "generation": first["generation"]})
    assert st_first["desired"] == "protected" and st_first["verified_network"] == "error"
    assert st_first["verified"] is False and "nft transient error" in st_first["enforcement_error"]
    st_second = call({"op": "bot_policy_status", "generation": second["generation"]})
    assert st_second["desired"] == "protected" and st_second["verified_network"] == "protected" and st_second["verified"] is True

    # On retry after transient error clears, the 'removing' row is locked down and status becomes verified.
    host.network = real_network
    assert bot_accounts.reconcile(svc, host) == []
    assert host.networks["first"] == "protected"
    st_first = call({"op": "bot_policy_status", "generation": first["generation"]})
    assert st_first["verified"] is True and st_first["verified_network"] == "protected" and st_first["enforcement_error"] is None

    # Failed re-lock inside change_network halts the bot and marks verified_network='error'.
    host.halted.clear()
    host.network = lambda r, mode: (_ for _ in ()).throw(Refused("nft down"))
    with pytest.raises(Refused, match="nft down"):
        call({"op": "bot_network", "generation": second["generation"], "revision": st_second["revision"],
              "choice": "timed", "minutes": 5, "code": "333333"})
    assert "second" in host.halted
    st_bad = call({"op": "bot_policy_status", "generation": second["generation"]})
    assert st_bad["desired"] == "protected" and st_bad["verified_network"] == "error" and st_bad["verified"] is False
    host.network = real_network

    # Missing home directory during LinuxHost.remove raises Refused, never an uncaught FileNotFoundError.
    lhost = object.__new__(bot_accounts.LinuxHost)
    monkeypatch.setattr(bot_accounts, "HOMES", tmp_path / "homes")
    monkeypatch.setattr(lhost, "identity", lambda r: SimpleNamespace(pw_uid=41000))
    stopped = []
    monkeypatch.setattr(lhost, "run_optional", lambda *a: stopped.append(a))
    monkeypatch.setattr(lhost, "run", lambda *a, **kw: None)
    with pytest.raises(Refused, match="missing"):
        lhost.remove({"name": "agent-hb1", "instance": "hb1", "uid": 41000})
    assert ("systemctl", "stop", "homebase-bot-session-hb1.service") in stopped

    # Stopping the bot runner also stops any interactive homebase-bot-session unit.
    stopped.clear()
    lhost.runner({"name": "agent-hb1", "instance": "hb1", "uid": 41000, "mode": "on-demand"}, start=False)
    assert ("systemctl", "stop", "homebase-bot-session-hb1.service") in stopped


def test_network_internet_default_open_opt_in_totp_lockout_and_audit(env, tmp_path, monkeypatch):
    import base64
    from approverd.core import totp_at

    db, svc, host, call = env
    now = [10_000.0]
    svc.clock = lambda: now[0]
    svc.codes.clock = lambda: now[0]
    secret_b32, _ = svc.codes.enroll()
    secret = base64.b32decode(secret_b32)
    def fresh_code():
        now[0] += 30
        return totp_at(secret, int(now[0]) // 30)

    lifecycle.connect(db, [{"handle": "worker", "adapter": "codex"}], "", load_tools().values(), call)
    worker, = lifecycle.list_managed(db)
    code1 = fresh_code()
    reply = call({"op": "bot_network", "generation": worker["generation"], "revision": 0, "choice": "timed",
                  "minutes": 5, "code": code1})
    assert reply["mode"] == "internet" and host.networks["worker"] == "internet"
    # Replay of the same real TOTP code is refused.
    with pytest.raises(Refused, match="not valid"):
        call({"op": "bot_network", "generation": worker["generation"], "revision": 1, "choice": "permanent",
              "scope": "open", "code": code1})
    # Explicit scope="open" succeeds with a fresh code.
    code2 = fresh_code()
    reply2 = call({"op": "bot_network", "generation": worker["generation"], "revision": 1, "choice": "permanent",
                   "scope": "open", "code": code2})
    assert reply2["mode"] == "open" and host.networks["worker"] == "open"
    # Verify real 5-miss lockout on check_guard_code.
    for _ in range(5):
        with pytest.raises(Refused, match="not valid"):
            call({"op": "bot_network", "generation": worker["generation"], "revision": 2, "choice": "timed",
                  "minutes": 5, "code": "000001"})
    with pytest.raises(Refused, match="Too many wrong codes"):
        call({"op": "bot_network", "generation": worker["generation"], "revision": 2, "choice": "timed",
              "minutes": 5, "code": fresh_code()})
    # Restore still works without a code even while TOTP is locked out.
    call({"op": "bot_network", "generation": worker["generation"], "revision": 2, "choice": "restore"})
    assert host.networks["worker"] == "protected"
    # Exercise start/stop, timed expiry reconciliation, and remove so every lifecycle op is audited.
    host.runner = lambda row, start: None
    call({"op": "bot_start", "generation": worker["generation"]})
    call({"op": "bot_stop", "generation": worker["generation"]})
    now[0] += 1000  # clear lockout window
    code3 = fresh_code()
    call({"op": "bot_network", "generation": worker["generation"], "revision": 3, "choice": "timed",
          "minutes": 1, "code": code3})
    now[0] += 120
    assert bot_accounts.reconcile(svc, host) == []
    call({"op": "bot_remove", "generation": worker["generation"]})

    # Verify audit records cover every lifecycle/expiry op and never leak TOTP codes.
    entries = bot_accounts.audit_entries(svc.db, limit=50)
    ops = {e["op"] for e in entries}
    assert {"bot_create", "bot_start", "bot_stop", "bot_network", "bot_expire", "bot_remove"} <= ops
    dump = "\n".join(e["detail"] + e["outcome"] for e in entries)
    assert code1 not in dump and code2 not in dump and code3 not in dump and "000001" not in dump

    # Verify internet-mode nft rules keep loopback/host-local/LAN/tailnet blocked while allowing narrow DNS + public internet.
    lhost = object.__new__(bot_accounts.LinuxHost)
    lhost.policy = {"proxy_uid": 902, "dns": ["10.255.255.254", "fd00::53"]}
    monkeypatch.setattr(bot_accounts, "BASE", tmp_path / "base")
    (tmp_path / "base" / "instances" / "hb9").mkdir(parents=True)
    lhost.write_policy({"uid": 41009, "port": 11009, "instance": "hb9"}, "internet", "effective.nft")
    rules = (tmp_path / "base" / "instances" / "hb9" / "effective.nft").read_text()
    assert "127.0.0.0/8" in rules and "100.64.0.0/10" in rules and "::ffff:0:0/96" in rules
    dns4_pos = rules.index("meta skuid 41009 ip daddr 10.255.255.254 udp dport 53 meta mark set 0x48420001 accept")
    dns6_pos = rules.index("meta skuid 41009 ip6 daddr fd00::53 tcp dport 53 meta mark set 0x48420001 accept")
    lo_pos = rules.index('meta skuid 41009 oifname "lo" counter drop')
    fib_pos = rules.index("meta skuid 41009 fib daddr type { local, broadcast, anycast, multicast } counter drop")
    pub4_pos = rules.index("meta skuid 41009 ip daddr !=")
    pub6_pos = rules.index("meta skuid 41009 ip6 daddr !=")
    assert dns4_pos < lo_pos < fib_pos < pub4_pos < pub6_pos and dns6_pos < lo_pos
    assert "meta skuid 41009 counter drop" in rules
    lhost.write_policy({"uid": 41009, "port": 11009, "instance": "hb9"}, "open", "effective.nft")
    open_rules = (tmp_path / "base" / "instances" / "hb9" / "effective.nft").read_text()
    assert "meta skuid 41009 meta mark set 0x48420001 accept" in open_rules


def test_monotonic_uid_allocation_and_mcp_uid_collision_protection(env):
    db, svc, host, call = env
    # An orphaned/pre-existing mcp_uids mapping at 41000 must never be handed to a newly created bot.
    api_tokens.set_uid(db, "privileged", 41000)
    lifecycle.connect(db, [{"handle": "first", "adapter": "codex"}], "", load_tools().values(), call)
    first, = lifecycle.list_managed(db)
    uid1 = api_tokens.agent_uids(db)["first"]
    assert uid1 == 41001
    assert api_tokens.uid_agent(db, 41000) == "privileged"

    # Disconnecting 'first' and creating 'second' must not immediately recycle UID 41001.
    lifecycle.disconnect(db, "first", first["generation"], call)
    lifecycle.connect(db, [{"handle": "second", "adapter": "codex"}], "", load_tools().values(), call)
    second, = lifecycle.list_managed(db)
    uid2 = api_tokens.agent_uids(db)["second"]
    assert uid2 == 41002

    # CLI set_uid must refuse to steal an active managed bot's UID or rebind the managed profile.
    with pytest.raises(api_tokens.TokenError, match="managed bot"):
        api_tokens.set_uid(db, "reassigned", uid2)
    with pytest.raises(api_tokens.TokenError, match="managed bot"):
        api_tokens.set_uid(db, "second", 41999)

    # CLI set_uid must also refuse to steal a UID reserved by a pending (in-flight) enrollment.
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO bot_enrollments VALUES ('inflight', ?, 'batch-inflight', '{}', 'pending', 41055)",
            ("f" * 32,),
        )
    with pytest.raises(api_tokens.TokenError, match="managed bot"):
        api_tokens.set_uid(db, "stealer", 41055)
    with pytest.raises(api_tokens.TokenError, match="managed bot"):
        api_tokens.set_uid(db, "inflight", 41056)

    # Retrying an existing root 'creating' row must still enforce exclude_uids.
    retry_gen = "e" * 32
    def fail_once(row, req):
        raise RuntimeError("transient create error")
    real_create = host.create
    host.create = fail_once
    with pytest.raises(RuntimeError, match="transient"):
        call({"op": "bot_create", "generation": retry_gen, "profile": "retrybot",
              "adapter": "codex", "context": "ctx", "mode": "on-demand"})
    host.create = real_create
    creating_uid = svc.db.execute("SELECT uid FROM managed_bots WHERE generation=?", (retry_gen,)).fetchone()[0]
    with pytest.raises(Refused, match="conflicts with an existing MCP profile"):
        call({"op": "bot_create", "generation": retry_gen, "profile": "retrybot",
              "adapter": "codex", "context": "ctx", "mode": "on-demand", "exclude_uids": [creating_uid]})

    # Defense in depth: even if mcp_uids is altered out-of-band, disconnect refuses to delete the OS UID.
    api_tokens.set_uid(db, "reassigned", 41099)
    with db.transaction() as conn:
        conn.execute("DELETE FROM mcp_uids WHERE name='reassigned'")
        conn.execute("UPDATE mcp_uids SET name='reassigned' WHERE uid=?", (uid2,))
    with pytest.raises(ValueError, match="belongs to another profile"):
        lifecycle.disconnect(db, "second", second["generation"], call)
    assert uid2 in host.accounts.values()


def test_setup_owner_is_immutable_on_delete_and_legacy_cascade_migrates(tmp_path, config):
    import sqlite3
    from homebase.auth import Auth, AuthError

    db = Database(tmp_path / "owner.db")
    try:
        auth = Auth(db, config)
        primary = auth.create_owner("first", "a-long-fixture-password")
        second = auth.create_user("second", "a-long-fixture-password", admin=True)
        with pytest.raises(AuthError, match="setup owner"):
            auth.delete_user("first")
        with pytest.raises(sqlite3.IntegrityError):
            with db.transaction() as conn:
                conn.execute("DELETE FROM users WHERE id=?", (primary.id,))
        # Non-owner admin can still be deleted, and setup_owner stays bound to primary.
        auth.delete_user("second")
        with db.connect() as conn:
            assert conn.execute("SELECT user_id FROM setup_owner").fetchone()[0] == primary.id
        with pytest.raises(AuthError, match="already bound"):
            with db.transaction() as conn:
                auth.db_owner(conn, second.id)
    finally:
        db.close()

    # Existing DB with ON DELETE CASCADE migrates cleanly to ON DELETE RESTRICT.
    legacy_path = tmp_path / "legacy.db"
    raw = sqlite3.connect(legacy_path)
    raw.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, pin_salt BLOB, pin_hash BLOB, is_admin INTEGER, created_at TEXT)")
    raw.execute("CREATE TABLE setup_owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE)")
    raw.execute("INSERT INTO users VALUES (1, 'orig', X'00', X'00', 1, '2026-01-01T00:00:00+00:00')")
    raw.execute("INSERT INTO setup_owner VALUES (1, 1)")
    raw.commit()
    raw.close()
    migrated = Database(legacy_path)
    try:
        with migrated.connect() as conn:
            assert conn.execute("SELECT user_id FROM setup_owner").fetchone()[0] == 1
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='setup_owner_old'").fetchone() is None
        with pytest.raises(sqlite3.IntegrityError):
            with migrated.transaction() as conn:
                conn.execute("DELETE FROM users WHERE id=1")
    finally:
        migrated.close()

    # Recovery from an interrupted rebuild (empty setup_owner alongside setup_owner_old) restores the owner.
    interrupted_path = tmp_path / "interrupted.db"
    raw = sqlite3.connect(interrupted_path)
    raw.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, pin_salt BLOB, pin_hash BLOB, is_admin INTEGER, created_at TEXT)")
    raw.execute("CREATE TABLE setup_owner_old (singleton INTEGER PRIMARY KEY CHECK(singleton=1), user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE)")
    raw.execute("CREATE TABLE setup_owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE RESTRICT)")
    raw.execute("INSERT INTO users VALUES (1, 'orig', X'00', X'00', 1, '2026-01-01T00:00:00+00:00')")
    raw.execute("INSERT INTO setup_owner_old VALUES (1, 1)")
    raw.commit()
    raw.close()
    recovered = Database(interrupted_path)
    try:
        with recovered.connect() as conn:
            assert conn.execute("SELECT user_id FROM setup_owner").fetchone()[0] == 1
            assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='setup_owner_old'").fetchone() is None
        with pytest.raises(sqlite3.IntegrityError):
            with recovered.transaction() as conn:
                conn.execute("DELETE FROM users WHERE id=1")
    finally:
        recovered.close()

    # Atomicity: a failure mid-rebuild rolls back the whole migration without dropping setup_owner or leaving setup_owner_old.
    broken_path = tmp_path / "broken.db"
    raw = sqlite3.connect(broken_path)
    raw.execute("PRAGMA foreign_keys = OFF")
    raw.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE, pin_salt BLOB, pin_hash BLOB, is_admin INTEGER, created_at TEXT)")
    raw.execute("CREATE TABLE setup_owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE)")
    raw.execute("INSERT INTO setup_owner VALUES (1, 999)")  # dangling FK triggers failure on INSERT into new table
    raw.commit()
    raw.close()
    with pytest.raises(sqlite3.IntegrityError):
        Database(broken_path)
    check = sqlite3.connect(broken_path)
    try:
        assert check.execute("SELECT user_id FROM setup_owner").fetchone()[0] == 999
        assert check.execute("SELECT 1 FROM sqlite_master WHERE name='setup_owner_old'").fetchone() is None
    finally:
        check.close()


def test_connect_and_disconnect_do_not_hold_db_lock_during_approverd_calls(env):
    from concurrent.futures import ThreadPoolExecutor

    db, _, _, call = env
    seen_unblocked = []

    def probe_db():
        with db.connect() as conn:
            return conn.execute("SELECT 1").fetchone()[0]

    def checking_call(req):
        with ThreadPoolExecutor(max_workers=1) as pool:
            # Would deadlock if Database._lock were held across approverd calls.
            assert pool.submit(probe_db).result(timeout=2) == 1
        seen_unblocked.append(req["op"])
        return call(req)

    lifecycle.connect(db, [{"handle": "nonblocking", "adapter": "codex"}], "", load_tools().values(), checking_call)
    row, = lifecycle.list_managed(db)
    lifecycle.disconnect(db, "nonblocking", row["generation"], checking_call)
    assert seen_unblocked == ["bot_create", "bot_remove"]


def test_envfile_sandbox_defaults_require_implicit_env_and_owner_private_file(tmp_path, monkeypatch):
    from homebase import envfile

    defaults = tmp_path / "hub.env"
    defaults.write_text("HOMEBASE_MCP=1\nHOMEBASE_EGRESS_UID=999\n")
    monkeypatch.setattr(envfile, "SANDBOX_DEFAULTS", defaults)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(envfile, "PROJECT_ROOT", tmp_path / "empty_root")
    monkeypatch.delenv("HOMEBASE_MCP", raising=False)
    monkeypatch.delenv("HOMEBASE_EGRESS_UID", raising=False)
    monkeypatch.delenv("HOMEBASE_ENV_FILE", raising=False)

    # World-readable sandbox defaults are ignored.
    defaults.chmod(0o644)
    envfile.load()
    assert "HOMEBASE_MCP" not in os.environ

    # Explicit HOMEBASE_ENV_FILE skips SANDBOX_DEFAULTS even when 0600 and owner-owned.
    defaults.chmod(0o600)
    explicit = tmp_path / "custom.env"
    explicit.write_text("HOMEBASE_PORT=9999\n")
    monkeypatch.setenv("HOMEBASE_ENV_FILE", str(explicit))
    envfile.load()
    assert os.environ.get("HOMEBASE_PORT") == "9999" and "HOMEBASE_MCP" not in os.environ
    monkeypatch.delenv("HOMEBASE_PORT", raising=False)
    monkeypatch.delenv("HOMEBASE_ENV_FILE", raising=False)

    # Implicit load applies owner-owned 0600 defaults, while .env still wins on conflicts.
    (tmp_path / ".env").write_text("HOMEBASE_MCP=0\n")
    envfile.load()
    assert os.environ.get("HOMEBASE_MCP") == "0"
    assert os.environ.get("HOMEBASE_EGRESS_UID") == "999"
