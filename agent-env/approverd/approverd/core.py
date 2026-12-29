"""approverd core: the owner's codes, the proposal store, and who may do what.

Agents propose privileged actions; nothing runs until the owner approves a proposal with a code
from their phone (TOTP, RFC 6238) or a backup code. The secret lives only in approverd's
state directory (root, 0700), never in the hub's database or the owner's home, so neither an agent
nor agent-written code that the owner runs as himself can approve anything.

A proposal is frozen when it is submitted: kinds.py copies what will run (argv, file
contents, commits) into approverd's storage and the fingerprint covers all of it. The owner
approves a fingerprint, so what they reviewed is exactly what runs, once.

Kill switches: "all", "agent:<name>" and "kind:<kind>". Turning one off needs no code (and
cancels matching pending proposals); turning it on needs a code. An agent's proposals turn
off by themselves after too many denials in a day.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import socket
import sqlite3
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

STEP_SEC = 30
DIGITS = 6
BACKUP_CODES = 10
DAY = 24 * 3600
VERIFY_FAILS = 5          # agent-guard code checks: this many misses ...
VERIFY_LOCK_SEC = 900     # ... lock code checks for 15 minutes
MAX_AUTO_SEC = 24 * 3600  # auto-approve never lasts longer than a day


class Refused(Exception):
    """A request approverd turns down. The message is safe to show to the caller."""


# ----------------------------------------------------------------- codes


def totp_at(secret: bytes, counter: int) -> str:
    digest = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % 10**DIGITS).zfill(DIGITS)


class Codes:
    """The TOTP secret, its replay guard, and single-use backup codes (state_dir/codes.json, 0600)."""

    def __init__(self, path: Path, clock=time.time) -> None:
        self.path = path
        self.clock = clock

    def enrolled(self) -> bool:
        return self.path.exists()

    def enroll(self, *, force: bool = False) -> tuple[str, list[str]]:
        """New secret and backup codes. Returns (base32 secret, backup codes) to show the owner once."""
        if self.path.exists() and not force:
            raise Refused("Already enrolled; pass --force to replace the secret (the old one stops working).")
        secret = secrets.token_bytes(20)
        backups = [secrets.token_hex(5) for _ in range(BACKUP_CODES)]
        self._save({
            "secret": base64.b32encode(secret).decode(),
            "last_counter": 0,
            "backups": [hashlib.sha256(c.encode()).hexdigest() for c in backups],
        })
        return base64.b32encode(secret).decode(), backups

    def check(self, code: str) -> bool:
        """True once per valid code: the current 30 s step (or one either side), never a step
        at or before the last one accepted, or an unused backup code."""
        code = "".join(str(code or "").split()).lower()
        if not self.path.exists() or not code:
            return False
        state = json.loads(self.path.read_text())
        if code.isdigit() and len(code) == DIGITS:
            secret = base64.b32decode(state["secret"])
            now = int(self.clock()) // STEP_SEC
            for counter in (now - 1, now, now + 1):
                if counter > state["last_counter"] and hmac.compare_digest(totp_at(secret, counter), code):
                    state["last_counter"] = counter
                    self._save(state)
                    return True
            return False
        digest = hashlib.sha256(code.encode()).hexdigest()
        if digest in state["backups"]:
            state["backups"].remove(digest)
            self._save(state)
            return True
        return False

    def uri(self, secret_b32: str, label: str = "") -> str:
        label = label or f"approverd:{socket.gethostname()}"
        return f"otpauth://totp/{label}?secret={secret_b32}&issuer=approverd&digits={DIGITS}&period={STEP_SEC}"

    def _save(self, state: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(state, fh)
        os.replace(tmp, self.path)


# ----------------------------------------------------------------- config


@dataclass
class Config:
    state_dir: Path
    socket: Path
    jak_uid: int
    jak_user: str
    agents: dict[int, dict]  # uid -> {"name": profile name, "user": Unix user}
    max_pending_per_agent: int = 5
    max_per_day: int = 20
    auto_off_denials: int = 3
    expire_hours: int = 24
    data_roots: list[str] = field(default_factory=list)
    services_system: list[str] = field(default_factory=list)
    services_user: list[str] = field(default_factory=list)
    repos_root: str = "/srv/shared/code"
    public_repos: list[str] = field(default_factory=list)
    mirrors_dir: Path | None = None
    hub_admin: str = "/usr/local/bin/homebase-admin"
    hub_deploy: str = ""
    hub_repo: str = "homebase"
    max_payload_bytes: int = 4 * 1024**3
    socket_group: str = ""

    @classmethod
    def load(cls, path: str) -> Config:
        import tomllib

        raw = tomllib.loads(Path(path).read_text())
        limits, hub = raw.pop("limits", {}), raw.pop("hub", {})
        agents = {int(uid): dict(v) for uid, v in raw.pop("agents", {}).items()}
        return cls(
            state_dir=Path(raw.pop("state_dir")), socket=Path(raw.pop("socket")), agents=agents,
            mirrors_dir=Path(raw.pop("mirrors_dir")) if raw.get("mirrors_dir") else None,
            hub_admin=hub.get("admin", cls.hub_admin), hub_deploy=hub.get("deploy", cls.hub_deploy),
            hub_repo=hub.get("repo", cls.hub_repo),
            **{k: v for k, v in raw.items() if k != "mirrors_dir"}, **limits,
        )


# ----------------------------------------------------------------- store


SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL,
    kind TEXT NOT NULL,
    spec TEXT NOT NULL,           -- the frozen spec (JSON)
    review TEXT NOT NULL,         -- what the owner reads, built from the frozen spec
    flags TEXT NOT NULL,          -- JSON list of warnings (PUBLIC repo, root command, ...)
    reason TEXT NOT NULL,         -- the agent's explanation: its claim, shown apart
    fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,         -- pending | approved | denied | done | failed | cancelled | expired
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    decided_at REAL,
    decided_by TEXT,
    note TEXT,
    result TEXT                   -- JSON {exit, output} after it ran
);
CREATE TABLE IF NOT EXISTS switches (scope TEXT PRIMARY KEY, enabled INTEGER NOT NULL, changed_at REAL NOT NULL, why TEXT);
"""


@dataclass
class Proposal:
    id: int
    agent: str
    kind: str
    spec: dict
    review: str
    flags: list[str]
    reason: str
    fingerprint: str
    status: str
    created_at: float
    expires_at: float
    decided_at: float | None
    decided_by: str | None
    note: str | None
    result: dict | None

    def public(self, full: bool = True) -> dict:
        data = {k: getattr(self, k) for k in self.__dataclass_fields__}
        if not full:
            data.pop("spec")
        return data


def _proposal(row) -> Proposal:
    return Proposal(
        id=row["id"], agent=row["agent"], kind=row["kind"], spec=json.loads(row["spec"]), review=row["review"],
        flags=json.loads(row["flags"]), reason=row["reason"], fingerprint=row["fingerprint"], status=row["status"],
        created_at=row["created_at"], expires_at=row["expires_at"], decided_at=row["decided_at"],
        decided_by=row["decided_by"], note=row["note"], result=json.loads(row["result"]) if row["result"] else None,
    )


def fingerprint(kind: str, spec: dict) -> str:
    return hashlib.sha256(json.dumps([kind, spec], sort_keys=True).encode()).hexdigest()


class Service:
    """Everything approverd does, by caller uid. The socket server only parses and forwards."""

    def __init__(self, cfg: Config, kinds: dict, runner, clock=time.time) -> None:
        self.cfg = cfg
        self.kinds = kinds
        self.runner = runner
        self.clock = clock
        cfg.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.codes = Codes(cfg.state_dir / "codes.json", clock)
        self.db = sqlite3.connect(cfg.state_dir / "approverd.db", isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        os.chmod(cfg.state_dir / "approverd.db", 0o600)
        self._fails: list[float] = []

    # ------------------------------------------------------------- who

    def is_jak(self, uid: int) -> bool:
        return uid in (0, self.cfg.jak_uid)

    def agents(self) -> dict[int, dict]:
        """Who may propose: the config's agents and, where all bots share one access list, those made on the Bots page."""
        from approverd.bot_accounts import managed_agents

        return {**managed_agents(self.db), **self.cfg.agents}

    def agent_named(self, name: str) -> dict | None:
        return next((a for a in self.agents().values() if a["name"] == name), None)

    def _agent(self, uid: int) -> dict:
        agent = self.agents().get(uid)
        if agent is None:
            raise Refused(f"Unix user {uid} is not an agent that may propose.")
        return agent

    # ------------------------------------------------------------- switches

    def enabled(self, scope: str) -> bool:
        row = self.db.execute("SELECT enabled FROM switches WHERE scope = ?", (scope,)).fetchone()
        return True if row is None else bool(row["enabled"])

    def allowed(self, agent: str, kind: str) -> str | None:
        """Why proposals of KIND from AGENT are switched off, or None."""
        for scope in ("all", f"agent:{agent}", f"kind:{kind}"):
            if not self.enabled(scope):
                row = self.db.execute("SELECT why FROM switches WHERE scope = ?", (scope,)).fetchone()
                return f"proposals are switched off ({scope}{': ' + row['why'] if row['why'] else ''})"
        return None

    def set_switch(self, uid: int, scope: str, on: bool, code: str = "", why: str = "") -> dict:
        if not self.is_jak(uid):
            raise Refused("Only the owner can switch proposals on or off.")
        if not (scope == "all" or scope.startswith("agent:") or (scope.startswith("kind:") and scope[5:] in self.kinds)):
            raise Refused("scope must be all, agent:<name> or kind:<kind>.")
        if on and not self.codes.check(code):
            raise Refused("Turning proposals on needs a valid code.")
        self._switch(scope, on, why or ("on" if on else "off by the owner"))
        return {"scope": scope, "enabled": on, "cancelled": 0 if on else self._cancel_matching(scope)}

    def _switch(self, scope: str, on: bool, why: str) -> None:
        self.db.execute(
            "INSERT INTO switches (scope, enabled, changed_at, why) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(scope) DO UPDATE SET enabled = excluded.enabled, changed_at = excluded.changed_at, why = excluded.why",
            (scope, int(on), self.clock(), why),
        )

    def _cancel_matching(self, scope: str) -> int:
        where, args = "status = 'pending'", []
        if scope.startswith("agent:"):
            where, args = where + " AND agent = ?", [scope[6:]]
        elif scope.startswith("kind:"):
            where, args = where + " AND kind = ?", [scope[5:]]
        return self.db.execute(
            f"UPDATE proposals SET status = 'cancelled', decided_at = ?, note = ? WHERE {where}",
            (self.clock(), f"switched off ({scope})", *args),
        ).rowcount

    def switches(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM switches ORDER BY scope")]

    # ------------------------------------------------------------- agent-guard (root only)

    def verify_code(self, uid: int, code: str) -> bool:
        """agent-guard (root) checks the owner's code here, so codes stay single-use across both tools.
        Misses are throttled: VERIFY_FAILS in a row lock code checks for VERIFY_LOCK_SEC."""
        if uid != 0:
            raise Refused("Only root (sudo agent-guard) may check codes.")
        return self.check_guard_code(code)

    def check_guard_code(self, code: str) -> bool:
        """Verify once, with a shared retry limit, after the caller and action have been authorized."""
        now = self.clock()
        self._fails = [t for t in self._fails if now - t < VERIFY_LOCK_SEC]
        if len(self._fails) >= VERIFY_FAILS:
            raise Refused("Too many wrong codes; try again in 15 minutes.")
        if self.codes.check(code):
            self._fails.clear()
            return True
        self._fails.append(now)
        raise Refused("That code is not valid (or was already used).")

    def set_auto(self, uid: int, agent: str, seconds: int | None) -> dict:
        """Auto-approve AGENT's proposals ("*" = every agent) for SECONDS, or stop (None).
        Only root, i.e. agent-guard after it checked the owner's code."""
        if uid != 0:
            raise Refused("Only root (sudo agent-guard) may turn auto-approve on or off.")
        scope = f"auto:{agent}"
        if seconds is None:
            self.db.execute("DELETE FROM switches WHERE scope = ?", (scope,))
            return {"scope": scope, "until": None}
        until = self.clock() + max(1, min(int(seconds), MAX_AUTO_SEC))
        self._switch(scope, True, str(until))
        return {"scope": scope, "until": until}

    def auto_until(self, agent: str) -> float | None:
        now, best = self.clock(), None
        for scope in (f"auto:{agent}", "auto:*"):
            row = self.db.execute("SELECT why FROM switches WHERE scope = ? AND enabled = 1", (scope,)).fetchone()
            if row and float(row["why"]) > now:
                best = max(best or 0, float(row["why"]))
        return best

    # ------------------------------------------------------------- proposals

    def _expire(self) -> None:
        self.db.execute(
            "UPDATE proposals SET status = 'expired' WHERE status = 'pending' AND expires_at < ?", (self.clock(),)
        )

    def submit(self, uid: int, kind: str, spec: dict, reason: str = "") -> Proposal:
        agent = self._agent(uid)
        if kind not in self.kinds:
            raise Refused(f"Unknown kind {kind!r}; kinds: {', '.join(self.kinds)}.")
        off = self.allowed(agent["name"], kind)
        if off:
            raise Refused(f"Not accepted: {off}.")
        self._expire()
        now = self.clock()
        today = self.db.execute(
            "SELECT COUNT(*) FROM proposals WHERE agent = ? AND created_at > ?", (agent["name"], now - DAY)
        ).fetchone()[0]
        if today >= self.cfg.max_per_day:
            raise Refused(f"{agent['name']} reached {self.cfg.max_per_day} proposals in a day.")
        frozen, review, flags = self.kinds[kind].freeze(spec, agent, self)
        superseded = self._superseded(agent["name"], kind, frozen)
        pending = self.db.execute(
            "SELECT COUNT(*) FROM proposals WHERE agent = ? AND status = 'pending'", (agent["name"],)
        ).fetchone()[0] - len(superseded)
        if pending >= self.cfg.max_pending_per_agent:
            raise Refused(f"{agent['name']} already has {pending} proposals waiting for the owner.")
        cur = self.db.execute(
            "INSERT INTO proposals (agent, kind, spec, review, flags, reason, fingerprint, status, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (agent["name"], kind, json.dumps(frozen, sort_keys=True), review, json.dumps(flags),
             str(reason or "")[:2000], fingerprint(kind, frozen), now, now + self.cfg.expire_hours * 3600),
        )
        for old in superseded:
            self.db.execute(
                "UPDATE proposals SET status = 'cancelled', decided_at = ?, note = ? WHERE id = ? AND status = 'pending'",
                (now, f"superseded by #{cur.lastrowid}, which contains its commits", old),
            )
        if self.auto_until(agent["name"]):
            return self._run(self.get(cur.lastrowid), "auto (agent-guard)")
        return self.get(cur.lastrowid)

    def _superseded(self, agent_name: str, kind: str, frozen: dict) -> list[int]:
        """The same agent's pending proposals this one makes unnecessary (a push whose commits the new
        push contains). Only the agent's own; never anyone else's."""
        check = getattr(self.kinds.get(kind), "contains", None)
        if check is None:
            return []
        rows = self.db.execute(
            "SELECT id, spec FROM proposals WHERE agent = ? AND kind = ? AND status = 'pending'", (agent_name, kind)
        ).fetchall()
        return [r["id"] for r in rows if check(json.loads(r["spec"]), frozen, self)]

    def get(self, pid: int) -> Proposal:
        row = self.db.execute("SELECT * FROM proposals WHERE id = ?", (int(pid),)).fetchone()
        if row is None:
            raise Refused(f"No proposal #{pid}.")
        return _proposal(row)

    def mine(self, uid: int, pid: int | None = None) -> list[Proposal]:
        agent = self._agent(uid)
        self._expire()
        if pid is not None:
            p = self.get(pid)
            if p.agent != agent["name"]:
                raise Refused(f"Proposal #{pid} is not yours.")
            return [p]
        rows = self.db.execute(
            "SELECT * FROM proposals WHERE agent = ? ORDER BY id DESC LIMIT 20", (agent["name"],)
        ).fetchall()
        return [_proposal(r) for r in rows]

    def list(self, uid: int, status: str | None = None, limit: int = 50) -> list[Proposal]:
        if not self.is_jak(uid):
            raise Refused("Only the owner can list every proposal.")
        self._expire()
        where, args = ("WHERE status = ?", [status]) if status else ("", [])
        rows = self.db.execute(
            f"SELECT * FROM proposals {where} ORDER BY status = 'pending' DESC, id DESC LIMIT ?", (*args, int(limit))
        ).fetchall()
        return [_proposal(r) for r in rows]

    def withdraw(self, uid: int, pid: int) -> Proposal:
        """An agent takes back its own pending proposal (e.g. a push that a newer one supersedes), so
        the owner never spends a code on it."""
        agent = self._agent(uid)
        p = self._pending(pid)
        if p.agent != agent["name"]:
            raise Refused("You can only withdraw your own proposals.")
        self.db.execute(
            "UPDATE proposals SET status = 'cancelled', decided_at = ?, note = ? WHERE id = ?",
            (self.clock(), "withdrawn by the agent", p.id),
        )
        return self.get(p.id)

    def deny(self, uid: int, pid: int, note: str = "") -> Proposal:
        if not self.is_jak(uid):
            raise Refused("Only the owner can deny proposals.")
        p = self._pending(pid)
        self.db.execute(
            "UPDATE proposals SET status = 'denied', decided_at = ?, decided_by = 'owner', note = ? WHERE id = ?",
            (self.clock(), str(note or "")[:500] or None, p.id),
        )
        denials = self.db.execute(
            "SELECT COUNT(*) FROM proposals WHERE agent = ? AND status = 'denied' AND decided_at > ?",
            (p.agent, self.clock() - DAY),
        ).fetchone()[0]
        if denials >= self.cfg.auto_off_denials and self.enabled(f"agent:{p.agent}"):
            self._switch(f"agent:{p.agent}", False, f"{denials} denials in a day")
            self._cancel_matching(f"agent:{p.agent}")
        return self.get(p.id)

    def approve(self, uid: int, pid: int, fp: str, code: str) -> Proposal:
        """Check everything, then run the frozen proposal once and record the outcome."""
        if not self.is_jak(uid):
            raise Refused("Only the owner can approve proposals.")
        p = self._pending(pid)
        if not hmac.compare_digest(str(fp or ""), p.fingerprint) or fingerprint(p.kind, p.spec) != p.fingerprint:
            raise Refused("The fingerprint doesn't match what you reviewed; reload the proposal.")
        off = self.allowed(p.agent, p.kind)
        if off:
            raise Refused(f"Can't approve: {off}.")
        if not self.codes.check(code):
            raise Refused("That code is not valid (or was already used).")
        return self._run(p, "jak")

    def _run(self, p: Proposal, by: str) -> Proposal:
        # Claim it before running, so a second approval of the same proposal can't run it twice.
        claimed = self.db.execute(
            "UPDATE proposals SET status = 'approved', decided_at = ?, decided_by = ? WHERE id = ? AND status = 'pending'",
            (self.clock(), by, p.id),
        ).rowcount
        if claimed != 1:
            raise Refused(f"Proposal #{p.id} is no longer pending.")
        try:
            result = self.kinds[p.kind].execute(p.spec, self)
            status = "done" if result.get("exit", 1) == 0 else "failed"
        except Exception as exc:  # recorded for the owner and the agent, never raised past here
            result, status = {"exit": -1, "output": f"{type(exc).__name__}: {exc}"}, "failed"
        result["output"] = str(result.get("output", ""))[-20000:]
        self.db.execute("UPDATE proposals SET status = ?, result = ? WHERE id = ?", (status, json.dumps(result), p.id))
        return self.get(p.id)

    def _pending(self, pid: int) -> Proposal:
        self._expire()
        p = self.get(pid)
        if p.status != "pending":
            raise Refused(f"Proposal #{p.id} is {p.status}, not pending.")
        return p

    def payload_dir(self, pid_hint: str) -> Path:
        path = self.cfg.state_dir / "payloads" / pid_hint
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path
