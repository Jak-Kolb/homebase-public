"""Owner's durable enrollment intents. Only a confirmed host batch acquires MCP identities.

ACCESS is the machine's shared access list (bot_access.load), or None where each bot's scopes are chosen by hand.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import uuid

from homebase import api_tokens, bot_runner, bots
from homebase.auth import iso, now

CONNECT_SCOPES = (
    "board:read",
    "board:write",
    "memory:read",
    "memory:write",
    "handoff:read",
    "handoff:write",
    "channel:send",
    "channel:reply",
    "notes:read",
)
from homebase.secret_scan import find_secret

log = logging.getLogger(__name__)
_LOCK = threading.Lock()


def check_catalog(adapter, model, effort, catalog=None, *, current_model="", current_effort=""):
    """Model and effort must come from the list read from that CLI.

    The bot's current model and effort may stay when they are no longer in that list.
    """
    cat = (catalog or bots.live_catalog()).get(adapter)
    if cat is None:
        raise ValueError("Unknown CLI adapter.")
    if model:
        bot_runner.validate_model(model)
        if model not in cat.get("models", ()) and model != current_model:
            raise ValueError(f"Model {model!r} is not in the list for this CLI.")
    if effort:
        allowed = cat.get("efforts", ())
        by_map = cat.get("efforts_by_model") or {}
        by_model = by_map.get(model) if model else None
        if by_model is None and model:
            from homebase import bot_model_lists
            alias = bot_model_lists.match_saved_model(model, cat.get("models", ()))
            if alias:
                by_model = by_map.get(alias)
        if by_model:
            allowed = by_model
        if effort not in allowed and effort != current_effort:
            raise ValueError(f"Effort {effort!r} is not in the list for this CLI.")


def install(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_enrollments (
        profile TEXT PRIMARY KEY, generation TEXT UNIQUE NOT NULL, batch TEXT NOT NULL,
        spec TEXT NOT NULL, state TEXT NOT NULL, uid INTEGER)""")
    # How far the owner got with a bot on the Bots page (bot_setup.py). No codes, links or screens.
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_setup (
        generation TEXT PRIMARY KEY, installed INTEGER NOT NULL DEFAULT 0, signed_in INTEGER NOT NULL DEFAULT 0,
        ready INTEGER NOT NULL DEFAULT 0, isolation TEXT, verified INTEGER NOT NULL DEFAULT 0, check_error TEXT)""")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(bot_setup)")}
    if "verified" not in cols:
        conn.execute("ALTER TABLE bot_setup ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
    if "check_error" not in cols:
        conn.execute("ALTER TABLE bot_setup ADD COLUMN check_error TEXT")


def offered_scopes():
    """The scopes a bot can be given here: only those this hub has registered."""
    active = api_tokens.active_scopes()
    return [s for s in CONNECT_SCOPES if s in active]


def normalize_scopes(raw_scopes, *, backchannel=False):
    if raw_scopes is None:
        chosen = ["board:read"]
    elif isinstance(raw_scopes, list) and all(isinstance(s, str) for s in raw_scopes):
        chosen = [s.strip() for s in raw_scopes if s.strip()]
    else:
        raise ValueError("Scopes must be a list of scope names.")
    unknown = [s for s in chosen if s not in offered_scopes()]
    if unknown:
        raise ValueError(f"Unsupported bot scope: {unknown[0]}")
    ordered = ["board:read"]
    for s in chosen:
        if s not in ordered:
            ordered.append(s)
    if backchannel and "channel:reply" not in ordered:
        ordered.append("channel:reply")
    return ordered


def shared_scopes(access):
    """The one scope set of every bot on this machine: those of the list that this hub has registered."""
    active = api_tokens.active_scopes()
    return [s for s in access["mcp"]["scopes"] if s in active]


def level_scopes(db, access):
    """Give every bot on this machine the shared scopes. Takes away only what the list says none of them may have."""
    wanted, never, changed = shared_scopes(access), access["mcp"]["never"], {}
    with _LOCK, db.transaction() as conn:
        install(conn)
        managed = {r["profile"]: json.loads(r["spec"])
                   for r in conn.execute("SELECT profile, spec FROM bot_enrollments WHERE state='ready'")}
        for name in [*(bot["profile"] for bot in access["existing"].values()), *managed]:
            row = conn.execute("SELECT scope FROM mcp_agents WHERE name=?", (name,)).fetchone()
            if row is None:
                continue
            have = (row[0] or "").split()
            from homebase.api_tokens import effective_scopes
            eff_have, eff_never = effective_scopes(have), effective_scopes(never)
            added = [s for s in wanted if s not in eff_have]
            removed = [s for s in have if s in eff_never]
            if not added and not removed:
                continue
            scopes = [s for s in have if s not in never] + added
            conn.execute("UPDATE mcp_agents SET scope=? WHERE name=?", (" ".join(scopes), name))
            if name in managed:
                conn.execute("UPDATE bot_enrollments SET spec=? WHERE profile=?",
                             (json.dumps({**managed[name], "scopes": scopes}), name))
            changed[name] = added, removed
            log.info("bot %s now has the shared scopes: added %s, removed %s", name, added, removed)
    return changed


def own_sites(db, names):
    """Sites the owner approved for one bot only, for good or for a while. name -> hosts."""
    with db.connect() as conn:
        rows = conn.execute("SELECT agent, host FROM egress_rules WHERE approval_id IS NOT NULL AND"
                            " (until IS NULL OR until > ?) ORDER BY host", (iso(now()),)).fetchall()
    return {name: hosts for name in names if (hosts := [r["host"] for r in rows if r["agent"] == name])}


def validate(items, shared, tools, access=None):
    if not isinstance(items, list) or not 1 <= len(items) <= 32:
        raise ValueError("Select 1–32 local bots.")
    specs = {}
    for item in items:
        if not isinstance(item, dict) or not {"handle", "adapter"} <= item.keys() or set(item) - {
            "handle", "adapter", "purpose", "mode", "scopes", "model", "effort", "backchannel"
        }:
            raise ValueError("Expected handle, adapter, optional purpose, mode, scopes, model, effort and backchannel.")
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
        if access is not None and {"scopes", "backchannel"} & item.keys():
            raise ValueError("Every bot on this machine has the same access, so there is nothing to choose for one.")
        backchannel = access is not None or (bool(item.get("backchannel", True)) if "backchannel" in item else False)
        scopes = shared_scopes(access) if access else normalize_scopes(item.get("scopes"), backchannel=backchannel)
        model = bot_runner.validate_model(item.get("model") or "")
        effort = bot_runner.validate_effort(item.get("effort") or "")
        check_catalog(adapter, model, effort, bots.live_catalog())
        agent = api_tokens.Agent(handle, frozenset(scopes), frozenset({"socket"}), (), False)
        row = dict(handle=handle, profile=handle, adapter=adapter, purpose=purpose, mode=mode,
                   scopes=scopes, model=model, effort=effort, backchannel=backchannel)
        specs[handle] = dict(row, context=bots.context(row, agent, tools, shared))
    return specs


def records(conn, batch):
    return conn.execute("SELECT * FROM bot_enrollments WHERE batch=? ORDER BY profile", (batch,)).fetchall()


def clear_inactive(db, rows, call):
    for row in rows:
        call({"op": "bot_remove", "generation": row["generation"]})
        with db.transaction() as conn:
            conn.execute("DELETE FROM bot_enrollments WHERE generation=?", (row["generation"],))
            conn.execute("DELETE FROM bot_setup WHERE generation=?", (row["generation"],))
            # Sites its setup opened (no approval number). The owner's own approvals stay.
            conn.execute("DELETE FROM egress_rules WHERE agent=? AND approval_id IS NULL", (row["profile"],))


def connect(db, items, shared, tools, call, access=None):
    specs = validate(items, shared, tools, access)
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
                create_req = {"op": "bot_create", "generation": row["generation"], "profile": name,
                              "adapter": spec["adapter"], "context": spec.pop("context"), "mode": spec["mode"],
                              "exclude_uids": mapped_uids}
                if spec.get("model"):
                    create_req["model"] = spec["model"]
                if spec.get("effort"):
                    create_req["effort"] = spec["effort"]
                uid = call(create_req)["uid"]
                if uid in mapped_uids:
                    raise ValueError("Host allocated a UID already mapped to another MCP profile.")
                with db.transaction() as conn:
                    if (conn.execute("SELECT 1 FROM mcp_uids WHERE uid=?", (uid,)).fetchone()
                            or conn.execute("SELECT 1 FROM bot_enrollments WHERE uid=? AND profile!=?", (uid, name)).fetchone()):
                        raise ValueError("Host allocated a UID already mapped to another MCP profile.")
                    conn.execute("UPDATE bot_enrollments SET uid=? WHERE profile=? AND state='pending'", (uid, name))
                mapped_uids.append(uid)
                allocated.append((uid, name))
                entry = {k: v for k, v in spec.items() if k in ("handle", "profile", "adapter", "purpose", "mode", "scopes")}
                entry["uid"] = uid
                if spec.get("backchannel"):
                    entry["_backchannel"] = True
                entries.append(entry)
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
                        cloud_senders = [
                            r[0] for r in conn.execute("SELECT name, scope, doors FROM mcp_agents")
                            if "duet:chat" in (r[1] or "").split() or "channel:send" in (r[1] or "").split()
                            if "funnel" in (r[2] or "").split()
                        ]
                        clean_entries = []
                        for e in entries:
                            ce = dict(e)
                            if ce.pop("_backchannel", False) and cloud_senders:
                                ce["senders"] = cloud_senders
                            clean_entries.append(ce)
                        bots.import_batch(conn, {"schema": 1, "bots": clean_entries})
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


def update_scopes(db, profile, raw_scopes):
    scopes = normalize_scopes(raw_scopes)
    scope_str = " ".join(scopes)
    with _LOCK:
        with db.transaction() as conn:
            install(conn)
            row = conn.execute("SELECT * FROM bot_enrollments WHERE profile=? AND state='ready'", (profile,)).fetchone()
            if row is None:
                raise ValueError("Unknown managed bot.")
            conn.execute("UPDATE mcp_agents SET scope=? WHERE name=?", (scope_str, profile))
            spec = json.loads(row["spec"])
            spec["scopes"] = scopes
            conn.execute("UPDATE bot_enrollments SET spec=? WHERE profile=?", (json.dumps(spec), profile))
    return scopes


def update_config(db, profile, generation, model, effort, call):
    m = bot_runner.validate_model(model or "")
    e = bot_runner.validate_effort(effort or "")
    with _LOCK:
        with db.transaction() as conn:
            install(conn)
            row = conn.execute("SELECT * FROM bot_enrollments WHERE profile=? AND generation=? AND state='ready'",
                               (profile, generation)).fetchone()
            if row is None:
                raise ValueError("Unknown managed bot.")
            spec = json.loads(row["spec"])
            adapter = spec.get("adapter", "")
            current_model, current_effort = spec.get("model", ""), spec.get("effort", "")
        reported = bots.runner_model_list(db, profile)
        # Until this bot's runner reports, use the same CLI list Connect already accepted.
        catalog = {adapter: reported} if reported else bots.live_catalog(db=db)
        check_catalog(adapter, m, e, catalog, current_model=current_model, current_effort=current_effort)
        if adapter == "antigravity" and m and e:
            normalized = bot_runner.normalize_agy_model(m, e)
            if normalized != m and normalized in ((catalog.get(adapter) or {}).get("models") or ()):
                m = normalized
        with db.transaction() as conn:
            row = conn.execute("SELECT * FROM bot_enrollments WHERE profile=? AND generation=? AND state='ready'",
                               (profile, generation)).fetchone()
            if row is None:
                raise ValueError("Unknown managed bot.")
        call({"op": "bot_update_config", "generation": generation, "model": m, "effort": e})
        with db.transaction() as conn:
            row = conn.execute("SELECT spec FROM bot_enrollments WHERE profile=? AND generation=?", (profile, generation)).fetchone()
            if row:
                spec = json.loads(row["spec"])
                spec["model"] = m
                spec["effort"] = e
                conn.execute("UPDATE bot_enrollments SET spec=? WHERE profile=? AND generation=?",
                             (json.dumps(spec), profile, generation))
    return {"model": m, "effort": e}


def list_managed(db, *, display_map=None):
    display_map = display_map or {}
    with db.transaction() as conn:
        install(conn)
        out = []
        for r in conn.execute("SELECT * FROM bot_enrollments ORDER BY profile"):
            spec = json.loads(r["spec"])
            agent_row = conn.execute("SELECT scope FROM mcp_agents WHERE name=?", (r["profile"],)).fetchone()
            scopes = (agent_row[0].split() if agent_row and agent_row[0] else spec.get("scopes") or ["board:read"])
            adapter = spec["adapter"]
            out.append(dict(
                handle=r["profile"],
                display_name=display_map.get(r["profile"], r["profile"]),
                generation=r["generation"],
                state=r["state"],
                adapter=adapter,
                mode=spec.get("mode", "on-demand"),
                model=spec.get("model", ""),
                effort=spec.get("effort", ""),
                scopes=scopes,
                backchannel=bool(spec.get("backchannel", False)),
                managed=True,
            ))
        return out


def list_existing(db, *, display_map=None, alias_map=None):
    display_map = display_map or {}
    alias_map = alias_map or {}
    with db.transaction() as conn:
        install(conn)
        managed = {r[0] for r in conn.execute("SELECT profile FROM bot_enrollments")}
        out = []
        for r in conn.execute("SELECT name, scope, doors FROM mcp_agents ORDER BY name"):
            name = r[0]
            if name in managed:
                continue
            doors = (r[2] or "").split()
            kind = "cli" if "socket" in doors else "cloud"
            out.append(dict(
                handle=name,
                display_name=display_map.get(name, name),
                aliases=list(alias_map.get(name, ())),
                kind=kind,
                scopes=(r[1] or "").split(),
            ))
        return out
