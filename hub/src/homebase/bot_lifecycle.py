"""Owner's durable enrollment intents. Only a confirmed host batch acquires MCP identities."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid

from homebase import api_tokens, bots
from homebase.secret_scan import find_secret

_LOCK = threading.Lock()


def install(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_enrollments (
        profile TEXT PRIMARY KEY, generation TEXT UNIQUE NOT NULL, batch TEXT NOT NULL,
        spec TEXT NOT NULL, state TEXT NOT NULL, uid INTEGER)""")


def validate(items, shared, tools):
    if not isinstance(items, list) or not 1 <= len(items) <= 32:
        raise ValueError("Select 1–32 local bots.")
    specs = {}
    for item in items:
        if not isinstance(item, dict) or not {"handle", "adapter"} <= item.keys() or set(item) - {
            "handle", "adapter", "purpose", "mode"
        }:
            raise ValueError("Expected handle, adapter, optional purpose and mode.")
        handle = item["handle"]
        if not isinstance(handle, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,31}", handle):
            raise ValueError("Invalid handle.")
        adapter, purpose, mode = item["adapter"], item.get("purpose", ""), item.get("mode", "on-demand")
        if adapter not in bots.ADAPTERS or adapter == "remote" or mode not in ("on-demand", "always-on"):
            raise ValueError("Invalid local adapter or runner mode.")
        if handle in {"everyone", "all", api_tokens.OAUTH_PROFILE} or handle in specs:
            raise ValueError("Duplicate or reserved handle.")
        if not isinstance(purpose, str) or len(purpose) > 2000 or find_secret(purpose):
            raise ValueError("Invalid bot purpose.")
        agent = api_tokens.Agent(handle, frozenset({"board:read"}), frozenset({"socket"}), (), False)
        row = dict(handle=handle, profile=handle, adapter=adapter, purpose=purpose, mode=mode)
        specs[handle] = dict(row, context=bots.context(row, agent, tools, shared))
    return specs


def records(conn, batch):
    return conn.execute("SELECT * FROM bot_enrollments WHERE batch=? ORDER BY profile", (batch,)).fetchall()


def clear_inactive(db, rows, call):
    for row in rows:
        call({"op": "bot_remove", "generation": row["generation"]})
        with db.transaction() as conn:
            conn.execute("DELETE FROM bot_enrollments WHERE generation=?", (row["generation"],))


def connect(db, items, shared, tools, call):
    specs = validate(items, shared, tools)
    batch = hashlib.sha256(json.dumps(specs, sort_keys=True).encode()).hexdigest()
    with _LOCK:
        # Commit generation IDs in short transactions; never hold Database._lock across approverd calls.
        to_clear = []
        with db.transaction() as conn:
            install(conn)
            old = [dict(r) for r in records(conn, batch)]
            if old and all(r["state"] == "ready" for r in old) and {r["profile"] for r in old} == specs.keys():
                return
            if old and any(r["state"] != "pending" for r in old):
                if all(r["state"] == "rollback" for r in old):
                    to_clear = old
                else:
                    raise ValueError("Batch changed; select only the new bots.")
        if to_clear:
            clear_inactive(db, to_clear, call)
        with db.transaction() as conn:
            install(conn)
            rows = [dict(r) for r in records(conn, batch)]
            if not rows:
                for name, spec in sorted(specs.items()):
                    api_tokens.check_not_impersonating(conn, name)
                    if conn.execute("SELECT 1 FROM mcp_agents WHERE name=?", (name,)).fetchone():
                        raise ValueError("Profile already exists. Use the adoption importer.")
                    conn.execute("INSERT INTO bot_enrollments VALUES(?,?,?,?,'pending',NULL)",
                                 (name, uuid.uuid4().hex, batch, json.dumps(spec)))
                rows = [dict(r) for r in records(conn, batch)]
            if {r["profile"] for r in rows} != specs.keys():
                raise ValueError("Enrollment changed; review the batch.")
            if all(r["state"] == "ready" for r in rows):
                return
            if any(r["state"] != "pending" for r in rows):
                raise ValueError("Enrollment is being removed.")
            mapped_uids = sorted(
                {r[0] for r in conn.execute("SELECT uid FROM mcp_uids")}
                | {r[0] for r in conn.execute("SELECT uid FROM bot_enrollments WHERE uid IS NOT NULL")}
            )

        # Provision on approverd outside any DB transaction so web/MCP/CLI DB access stays unblocked.
        entries = []
        allocated = []
        failure = None
        try:
            for row in rows:
                spec = json.loads(row["spec"])
                name = row["profile"]
                uid = call({"op": "bot_create", "generation": row["generation"], "profile": name,
                            "adapter": spec["adapter"], "context": spec.pop("context"), "mode": spec["mode"],
                            "exclude_uids": mapped_uids})["uid"]
                if uid in mapped_uids:
                    raise ValueError("Host allocated a UID already mapped to another MCP profile.")
                with db.transaction() as conn:
                    if (conn.execute("SELECT 1 FROM mcp_uids WHERE uid=?", (uid,)).fetchone()
                            or conn.execute("SELECT 1 FROM bot_enrollments WHERE uid=? AND profile!=?", (uid, name)).fetchone()):
                        raise ValueError("Host allocated a UID already mapped to another MCP profile.")
                    conn.execute("UPDATE bot_enrollments SET uid=? WHERE profile=? AND state='pending'", (uid, name))
                mapped_uids.append(uid)
                allocated.append((uid, name))
                entries.append(dict(spec, uid=uid))
        except Exception as exc:
            failure = exc

        if failure is None:
            with db.transaction() as conn:
                current = records(conn, batch)
                if {r["profile"] for r in current} != specs.keys() or any(r["state"] != "pending" for r in current):
                    failure = ValueError("Enrollment changed during provisioning.")
                else:
                    conn.execute("SAVEPOINT activate")
                    try:
                        for uid, name in allocated:
                            if conn.execute("SELECT 1 FROM mcp_uids WHERE uid=?", (uid,)).fetchone():
                                raise ValueError("Host allocated a UID already mapped to another MCP profile.")
                            conn.execute("UPDATE bot_enrollments SET state='ready',uid=? WHERE profile=?", (uid, name))
                        bots.import_batch(conn, {"schema": 1, "bots": entries})
                    except Exception as exc:
                        conn.execute("ROLLBACK TO activate")
                        failure = exc
                    conn.execute("RELEASE activate")

        if failure is not None:
            with db.transaction() as conn:
                conn.execute("UPDATE bot_enrollments SET state='rollback' WHERE batch=? AND state='pending'", (batch,))
                to_rollback = [dict(r) for r in records(conn, batch) if r["state"] == "rollback"]
            clear_inactive(db, to_rollback, call)
            raise failure


def disconnect(db, profile, generation, call):
    with _LOCK:
        to_clear = []
        with db.transaction() as conn:
            install(conn)
            row = conn.execute("SELECT * FROM bot_enrollments WHERE generation=?", (generation,)).fetchone()
            if row is None:
                if conn.execute("SELECT 1 FROM bot_profiles WHERE profile=?", (profile,)).fetchone():
                    raise ValueError("Enrollment differs or was adopted. Review this bot.")
                return
            if row["profile"] != profile:
                raise ValueError("Enrollment differs; review this bot.")
            if row["state"] in {"pending", "rollback"}:
                unfinished = [dict(r) for r in records(conn, row["batch"])]
                if any(r["state"] not in {"pending", "rollback"} for r in unfinished):
                    raise ValueError("Batch changed; review before cleanup.")
                to_clear = unfinished
            elif row["state"] == "ready":
                bound = conn.execute("SELECT uid FROM mcp_uids WHERE name=?", (profile,)).fetchone()
                by_uid = conn.execute("SELECT name FROM mcp_uids WHERE uid=?", (row["uid"],)).fetchone()
                owner = conn.execute("SELECT uid,adopted FROM bot_profiles WHERE profile=?", (profile,)).fetchone()
                agent = conn.execute("SELECT 1 FROM mcp_agents WHERE name=?", (profile,)).fetchone()
                if agent and (not owner or owner["adopted"] or owner["uid"] != row["uid"]):
                    raise ValueError("Profile ownership changed; review before removal.")
                if bound and bound[0] != row["uid"]:
                    raise ValueError("Socket binding changed; review before removal.")
                if by_uid and by_uid[0] != profile:
                    raise ValueError("Socket UID belongs to another profile; review before removal.")
                conn.execute("DELETE FROM mcp_api_tokens WHERE name=?", (profile,))
                conn.execute("DELETE FROM mcp_agents WHERE name=?", (profile,))
                conn.execute("UPDATE bot_enrollments SET state='removing' WHERE generation=?", (generation,))
                to_clear = [dict(row)]
            else:
                to_clear = [dict(row)]
        # Access is revoked even if the host is offline or cleanup must be retried.
        clear_inactive(db, to_clear, call)


def list_managed(db):
    with db.transaction() as conn:
        install(conn)
        return [dict(handle=r["profile"], generation=r["generation"], state=r["state"],
                     adapter=json.loads(r["spec"])["adapter"]) for r in conn.execute(
                         "SELECT * FROM bot_enrollments ORDER BY profile")]
