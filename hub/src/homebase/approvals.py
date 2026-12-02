"""the owner's approvals inbox: requests that only the admin can grant.

Two kinds of request arrive here from callers that can't approve anything themselves:
- oauth: a claude.ai connector asking to connect (oauth.py). The connect page names the
  request number; the owner approves it on /approvals (or with homebase-admin approvals), then
  presses Continue on the connect page.
- egress: an agent's download proxy hit the size limit with a site beyond its built-in
  allowlist (any site may be read; a large download or upload needs approval). The proxy
  asks with POST /egress/check on the socket door (mcp_server.py). the owner allows the site for an
  hour, a day, or always, for that agent or for every agent; then it has no limit.

Deciding needs an admin web session (server.py) or the admin CLI, which only the owner can run.
Requests are deduplicated by key, so a retrying agent bumps one request instead of
filling the inbox.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import timedelta

from homebase.auth import iso, now, parse_iso
from homebase.db import Database

KINDS = ("oauth", "egress")
DURATIONS = {"hour": timedelta(hours=1), "day": timedelta(days=1), "always": None}
DENY_HOLD = timedelta(days=1)  # a denied site stays denied this long before the agent can ask again
HOST_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")
EVERYONE = "*"


class ApprovalError(ValueError):
    """Bad input or state. The message is safe to show."""


@dataclass(frozen=True)
class Approval:
    id: int
    kind: str
    subject: str  # what is asked for: a connector's name or a host
    requester: str  # who asks: an agent name, or claude.ai
    status: str  # pending | approved | denied | used (an OAuth approval that issued its code)
    created_at: str
    last_asked_at: str
    asks: int
    decided_at: str | None
    decided_by: str | None
    note: str | None  # what was granted, e.g. "for a day, every agent"

    def public(self) -> dict:
        return asdict(self)


def _approval(row) -> Approval:
    return Approval(**{k: row[k] for k in Approval.__dataclass_fields__})


def check_host(host: str) -> str:
    host = str(host or "").strip().lower().rstrip(".")
    if not HOST_RE.fullmatch(host) or host.replace(".", "").isdigit():
        raise ApprovalError(f"{host[:80]!r} is not a host name (IP addresses are never approved).")
    return host


class ApprovalStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------- asking

    def ask(self, kind: str, key: str, subject: str, requester: str) -> Approval:
        """File a request, or bump the pending one with the same key. A decided request is
        returned as it is (status approved, denied or used)."""
        if kind not in KINDS:
            raise ApprovalError(f"kind must be one of: {', '.join(KINDS)}.")
        stamp = iso(now())
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE key = ?", (key,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO approvals (kind, key, subject, requester, created_at, last_asked_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (kind, key, subject[:200], requester[:64], stamp, stamp),
                )
            elif row["status"] == "pending":
                conn.execute("UPDATE approvals SET asks = asks + 1, last_asked_at = ? WHERE key = ?", (stamp, key))
            return _approval(conn.execute("SELECT * FROM approvals WHERE key = ?", (key,)).fetchone())

    def by_key(self, key: str) -> Approval | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE key = ?", (key,)).fetchone()
        return _approval(row) if row else None

    def mark_used(self, approval_id: int) -> bool:
        """An approved OAuth request issued its code; it can't issue another."""
        with self.db.transaction() as conn:
            return conn.execute(
                "UPDATE approvals SET status = 'used' WHERE id = ? AND status = 'approved'", (approval_id,)
            ).rowcount == 1

    def egress_check(self, agent: str, host: str, file: bool = True) -> tuple[str, int | None]:
        """Is HOST approved for AGENT without limits? ("allow", None) under an unexpired rule.
        With file=False (the proxy only checking), anything else is ("limited", None) and
        nothing is filed. With file=True (a size limit was hit): ("pending", id) after filing or
        bumping a request, or ("denied", id) while a recent denial holds. An expired approval or
        a lapsed denial asks the owner again."""
        host = check_host(host)
        ts = now()
        stamp = iso(ts)
        key = f"egress:{agent}:{host}"
        with self.db.transaction() as conn:
            rule = conn.execute(
                "SELECT 1 FROM egress_rules WHERE host = ? AND agent IN (?, ?) AND (until IS NULL OR until > ?)",
                (host, agent, EVERYONE, stamp),
            ).fetchone()
            if rule:
                return "allow", None
            if not file:
                return "limited", None
            row = conn.execute("SELECT * FROM approvals WHERE key = ?", (key,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO approvals (kind, key, subject, requester, created_at, last_asked_at)"
                    " VALUES ('egress', ?, ?, ?, ?, ?)",
                    (key, host, agent, stamp, stamp),
                )
                return "pending", cur.lastrowid
            decided = parse_iso(row["decided_at"]) if row["decided_at"] else None
            if row["status"] == "denied" and decided and ts - decided < DENY_HOLD:
                return "denied", row["id"]
            conn.execute(
                "UPDATE approvals SET status = 'pending', decided_at = NULL, decided_by = NULL, note = NULL,"
                " asks = asks + 1, last_asked_at = ? WHERE id = ?",
                (stamp, row["id"]),
            )
            return "pending", row["id"]

    # ------------------------------------------------------------- deciding (the owner only)

    def list(self, status: str | None = None, limit: int = 100) -> list[Approval]:
        where, args = "", []
        if status:
            where, args = "WHERE status = ?", [status]
        sql = (
            f"SELECT * FROM approvals {where} ORDER BY status = 'pending' DESC, last_asked_at DESC LIMIT ?"
        )
        with self.db.connect() as conn:
            return [_approval(r) for r in conn.execute(sql, (*args, max(1, min(int(limit), 500))))]

    def get(self, approval_id: int) -> Approval:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (int(approval_id),)).fetchone()
        if row is None:
            raise ApprovalError(f"No approval request #{approval_id}.")
        return _approval(row)

    def decide(
        self, approval_id: int, decision: str, *, duration: str = "day", everyone: bool = False, by: str = "owner"
    ) -> Approval:
        """Approve or deny a pending request. For a site (egress), duration is hour, day or
        always, and everyone=True opens it to every agent instead of only the one that asked."""
        if decision not in ("approve", "deny"):
            raise ApprovalError("decision must be approve or deny.")
        ts = now()
        stamp = iso(ts)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (int(approval_id),)).fetchone()
            if row is None:
                raise ApprovalError(f"No approval request #{approval_id}.")
            if row["status"] != "pending":
                raise ApprovalError(f"Request #{approval_id} is already {row['status']}.")
            note = None
            if decision == "approve" and row["kind"] == "egress":
                if duration not in DURATIONS:
                    raise ApprovalError(f"duration must be one of: {', '.join(DURATIONS)}.")
                span = DURATIONS[duration]
                who = EVERYONE if everyone else row["requester"]
                conn.execute(
                    "INSERT OR REPLACE INTO egress_rules (host, agent, until, approval_id, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (row["subject"], who, iso(ts + span) if span else None, row["id"], stamp),
                )
                note = {"hour": "for an hour", "day": "for a day", "always": "always"}[duration]
                note += ", every agent" if everyone else f", {row['requester']} only"
            conn.execute(
                "UPDATE approvals SET status = ?, decided_at = ?, decided_by = ?, note = ? WHERE id = ?",
                ("approved" if decision == "approve" else "denied", stamp, by, note, row["id"]),
            )
            return _approval(conn.execute("SELECT * FROM approvals WHERE id = ?", (row["id"],)).fetchone())

    def rules(self) -> list[dict]:
        """Unexpired site rules, for the admin page and CLI."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT host, agent, until, approval_id, created_at FROM egress_rules"
                " WHERE until IS NULL OR until > ? ORDER BY host, agent",
                (iso(now()),),
            ).fetchall()
        return [dict(r) for r in rows]

    def set_rule(self, host: str, agent: str, duration: str, everyone: bool) -> dict:
        """Edit an approved site: how long it lasts from now, and whether it covers every agent or
        only one (the agent that asked, when narrowing an every-agent rule)."""
        host = check_host(host)
        if duration not in DURATIONS:
            raise ApprovalError(f"duration must be one of: {', '.join(DURATIONS)}.")
        ts = now()
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM egress_rules WHERE host = ? AND agent = ?", (host, agent)).fetchone()
            if row is None:
                raise ApprovalError(f"No approved site {host} for {agent}.")
            target = EVERYONE if everyone else agent
            if not everyone and agent == EVERYONE:  # narrowing an every-agent rule: back to who asked
                asked = conn.execute("SELECT requester FROM approvals WHERE id = ?", (row["approval_id"],)).fetchone()
                if asked is None:
                    raise ApprovalError("This rule covers every agent and has no requester to narrow it to.")
                target = asked["requester"]
            span = DURATIONS[duration]
            conn.execute("DELETE FROM egress_rules WHERE host = ? AND agent = ?", (host, agent))
            conn.execute(
                "INSERT OR REPLACE INTO egress_rules (host, agent, until, approval_id, created_at) VALUES (?, ?, ?, ?, ?)",
                (host, target, iso(ts + span) if span else None, row["approval_id"], iso(ts)),
            )
        return {"host": host, "agent": target, "until": iso(ts + span) if span else None}

    def blocks(self) -> list[Approval]:
        """Sites whose large transfers the owner denied and that are still refused (DENY_HOLD)."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM approvals WHERE kind = 'egress' AND status = 'denied' AND decided_at > ?"
                " ORDER BY decided_at DESC",
                (iso(now() - DENY_HOLD),),
            ).fetchall()
        return [_approval(r) for r in rows]

    def lift_block(self, approval_id: int) -> bool:
        """Forget a denial: the site is limited again, and a new large transfer asks the owner afresh."""
        with self.db.transaction() as conn:
            return conn.execute(
                "DELETE FROM approvals WHERE id = ? AND kind = 'egress' AND status = 'denied'", (int(approval_id),)
            ).rowcount > 0

    def revoke_rule(self, host: str, agent: str) -> bool:
        with self.db.transaction() as conn:
            return conn.execute(
                "DELETE FROM egress_rules WHERE host = ? AND agent = ?", (check_host(host), agent)
            ).rowcount > 0
