"""Admin tasks: list users, reset a password, delete a user, grant admin, manage MCP connector and agent tokens,
decide approval requests, export the agent board, and manage session handoffs."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

from homebase import connections, mcp_access, plugins, spaces, tabs
from homebase.api_tokens import (
    revoke_oauth,
    DOORS,
    OAUTH_PROFILE,
    SCOPES,
    Agent,
    TokenError,
    agent_uids,
    check_name,
    create_token,
    list_agents,
    load_agent,
    opt_in_scopes,
    revoke_all_api,
    revoke_token,
    set_binding,
    set_honor,
    set_scopes,
    set_uid,
    write_secret_file,
)
from homebase.approvals import DURATIONS, ApprovalError, ApprovalStore
from homebase.auth import MIN_PASSWORD_LEN, Auth, AuthError
from homebase.board import BoardStore
from homebase.config import Config, read_paths_file
from homebase.db import Database


def _auth() -> tuple[Auth, Config, Database]:
    from homebase import board

    cfg = Config.from_env()
    board.set_owner(cfg.owner_handle)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.data_dir.chmod(0o700)  # the database and everyone's files live here
    db = Database(cfg.db_path)
    return Auth(db, cfg), cfg, db


def cmd_list(_: argparse.Namespace) -> int:
    auth, _, db = _auth()
    try:
        users = auth.list_users()
    finally:
        db.close()
    if not users:
        print("No users.")
        return 0
    print(f"{'id':<6} {'username':<32} {'admin':<6} {'access':<36} created")
    for user in users:
        access = "everything" if user.is_admin else _access_words(user)
        print(f"{user.id:<6} {user.username:<32} {'yes' if user.is_admin else 'no':<6} {access:<36} {user.created_at}")
    return 0


def _access_words(user) -> str:
    return " ".join(a.id for a in tabs.all_areas() if a.id in user.access) or "nothing"


def _password_from_args(args: argparse.Namespace) -> str:
    if getattr(args, "password_stdin", False):
        return sys.stdin.readline().rstrip("\n")
    password = getpass.getpass(f"New password (at least {MIN_PASSWORD_LEN} characters): ")
    confirm = getpass.getpass("Again: ")
    if password != confirm:
        raise SystemExit("Passwords did not match.")
    return password


def cmd_create_owner(args: argparse.Namespace) -> int:
    auth, _, db = _auth()
    try:
        user = auth.create_owner(args.username, _password_from_args(args))
        print(f"Created the owner account {user.username}. Sign in on the web page with it.")
        return 0
    except AuthError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    finally:
        db.close()


def cmd_invite(args: argparse.Namespace) -> int:
    auth, cfg, db = _auth()
    try:
        token = auth.create_invite(args.access or ())
    except AuthError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    finally:
        db.close()
    base = args.base_url or f"http://{cfg.bind_host}:{cfg.bind_port}"
    print(f"{base.rstrip('/')}/signup?invite={token}")
    print("Single use, valid for 7 days. Access: " + (", ".join(args.access) if args.access else "nothing yet"))
    return 0


def cmd_access(args: argparse.Namespace) -> int:
    auth, _, db = _auth()
    try:
        user = None
        for area in args.areas:
            user = auth.set_access(args.username, area, allowed=not args.revoke)
        assert user is not None
        print(f"{user.username}: " + _access_words(user))
        return 0
    except AuthError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    finally:
        db.close()


def cmd_reset_password(args: argparse.Namespace) -> int:
    auth, _, db = _auth()
    try:
        auth.set_password(args.username, _password_from_args(args))
        print(f"Reset the password for {args.username} and ended their sessions.")
        return 0
    except AuthError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    finally:
        db.close()


def cmd_delete(args: argparse.Namespace) -> int:
    auth, cfg, db = _auth()
    try:
        user = auth.delete_user(args.username)
    except AuthError as exc:
        print(exc.message, file=sys.stderr)
        db.close()
        return 1
    aside = _set_aside(cfg, db, user.username)
    db.close()
    user_dir = cfg.data_dir / "users" / str(user.id)
    if user_dir.is_dir():
        shutil.rmtree(user_dir)
    print(f"Deleted user {user.username} (id {user.id}) and their data dir.")
    if aside:
        print(aside)
    if connections.forget(cfg, user.account_uid):
        print("Their logins at outside services (GitHub) are deleted.")
    if space := spaces.set_aside(cfg, user):
        print(f"Their Board, Bot talk and memory are in {space} (spaces-removed); remove it when you like.")
    return 0


def _set_aside(cfg: Config, db: Database, username: str) -> str:
    """Move what a deleted account left in Materials out of the hub. It is hidden either way."""
    from homebase.materials import Materials
    from homebase.notes import NotesStore

    left = "Their Materials stay where they are, hidden from everyone"
    if read_paths_file(cfg.instance) is not None and (problem := hub_paths_problem(cfg)):
        return f"{left}: {problem}"
    try:
        where = Materials(db, NotesStore(cfg.notes_root, cfg.notes_cache_dir)).set_aside(username)
    except OSError as exc:
        return f"{left}: couldn't move them ({type(exc).__name__})."
    return f"Their Materials are in {cfg.notes_root / where}, outside the hub; remove them when you like." if where else ""


def cmd_materials(args: argparse.Namespace) -> int:
    if args.target in ("copy", "move", "claim"):
        return cmd_materials_transfer(args)
    if args.subject or args.file or args.to or args.apply:
        print("--subject, --file, --to and --apply go with 'materials copy' or 'materials move' (--apply with 'claim' too).", file=sys.stderr)
        return 2
    auth, _, db = _auth()
    try:
        user = auth.set_materials(args.target, allowed=not args.revoke)
        state = "can now read" if "materials" in user.access else "can no longer read"
        print(f"{user.username} {state} Materials (with their own highlights, notes and tutor chat).")
        return 0
    except AuthError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    finally:
        db.close()


def _mb(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


def cmd_materials_transfer(args: argparse.Namespace) -> int:
    """As the hub's owner: copy or move one of its own subjects (or one file in it) into an account's
    library, through the same code as the Materials page; or claim the files in the Materials folder that
    belong to nobody. A dry run by default; --apply needs the hub stopped (its lock)."""
    from homebase.db import hub_lock
    from homebase.materials import Materials
    from homebase.notes import NoteError, NotesStore

    if args.target != "claim" and (not args.subject or not args.to):
        print("materials copy|move needs --subject NAME and --to USERNAME (homebase-admin list shows usernames).",
              file=sys.stderr)
        return 2
    cfg = Config.from_env()  # the same paths the hub resolves: data dir, database, lock, Materials folder
    problem = hub_paths_problem(cfg)
    # --apply makes account libraries: only with the hub's own paths, checked. A dry run only reads, but
    # never from other paths than the hub's.
    if problem and (args.apply or read_paths_file(cfg.instance) is not None):
        print(problem, file=sys.stderr)
        return 1
    held = db = None
    try:
        if args.apply:
            # The lock first, so nothing (not even a migration) touches the database while the hub runs.
            held = hub_lock(cfg.hub_lock_path, wait=False)
            if held is None:
                print("homebase is running. Stop it first (e.g. systemctl --user stop homebase), run this again, "
                      "then start it; or use Copy or move on the Materials page.", file=sys.stderr)
                return 1
            db = Database(cfg.db_path)
        else:
            try:
                db = Database(cfg.db_path, readonly=True)  # a dry run never writes or migrates
                with db.connect() as conn:
                    if conn.execute("SELECT 1 FROM material_home").fetchone() is None:
                        raise sqlite3.Error("the hub hasn't recorded its owner's library yet")
            except (OSError, sqlite3.Error):
                print(f"No up-to-date homebase database at {cfg.db_path}: start homebase once with this version, "
                      "then run this again.", file=sys.stderr)
                return 1
        materials = Materials(db, NotesStore(cfg.notes_root, cfg.notes_cache_dir), cfg.materials_quota_mb,
                              user_data_allowed=lambda: cfg.verified_paths() is not None)
        try:
            if args.apply:
                materials.adopt()
            home = materials.home()
            if home is None:
                raise NoteError("This hub has no single owner yet.")
            if args.target == "claim":
                paths = materials.claim() if args.apply else materials.unclaimed()
                print("\n".join(paths) if paths else "Every file has an owner.")
                if paths:
                    print(f"{len(paths)} file(s) " + ("are now the hub owner's." if args.apply else
                          "belong to nobody and are hidden. Run again with --apply to make them the hub owner's."))
                return 0
            result = materials.transfer(Auth(db, cfg).get_user(home[0]), subject=args.subject, username=args.to,
                                        filename=args.file, move=args.target == "move", apply=args.apply)
        except NoteError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        verb = "move" if result["move"] else "copy"
        count = f"{len(result['items'])} file(s), {_mb(result['bytes'])}, to {result['to']}"
        print(f"{'Moved' if result['move'] else 'Copied'} {count}:" if result["applied"]
              else f"Dry run, nothing changed. Would {verb} {count}:")
        for item in result["items"]:
            print(f"  {item['from']}  ({_mb(item['size'])})")
        if result["move"] and result["applied"]:
            print("The originals are in the Materials trash; highlights on them were dropped.")
        if not result["applied"]:
            print("Run again with --apply to do it (with the hub stopped).")
        return 0
    finally:
        if db is not None:
            db.close()
        if held is not None:
            os.close(held)


def cmd_make_admin(args: argparse.Namespace) -> int:
    auth, _, db = _auth()
    try:
        user = auth.set_admin(args.username, is_admin=not args.revoke)
        flag = "admin" if user.is_admin else "not admin"
        print(f"{user.username} is now {flag}.")
        return 0
    except AuthError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    finally:
        db.close()


def cmd_mcp_revoke(args: argparse.Namespace) -> int:
    _, _, db = _auth()
    try:
        clients, tokens = revoke_oauth(db)
        api = revoke_all_api(db) if args.all else 0
    finally:
        db.close()
    print(f"Removed {clients} OAuth clients and {tokens} tokens. Claude must reconnect the notes connector.")
    if args.all:
        print(f"Removed {api} agent API tokens and their profiles ({OAUTH_PROFILE} stays). "
              "Create new ones with: homebase-admin mcp-token create <name>")
    else:
        print("Agent API tokens were kept (see: homebase-admin mcp-token list; --all removes them too).")
    return 0


DEFAULT_SECRETS_DIR = Path.home() / ".config" / "secrets"
MCP_TOKEN_HELP = f"""\
Each MCP agent has a token and a profile; the claude.ai connector (OAuth) uses the profile
named {OAUTH_PROFILE}, managed with the same commands (it has no token to create or revoke).

scopes   each tool needs one: {", ".join(SCOPES)}.
         An agent sees and can call only the tools its scopes allow.
binding  the doors it may connect through -- tailnet (tailscale serve, :8444), loopback
         (a direct connection on homebox), funnel (the public Funnel URL), socket (homebox's
         local socket, as the agent's own Unix user) -- and optionally the only client IPs
         it may use (IPs do not apply to loopback or socket).
uid      the Unix user that is this agent on the socket door; the kernel names the caller,
         so the agent needs no token there (mcp-token uid NAME UID).
honor    on: the binding is not enforced; uses outside it are allowed but logged (service
         log and audit file). off: uses outside the binding are refused (403).

account  the hub account a token belongs to (create --user NAME; default the admin). A
         non-admin account's token gets only the scopes the admin gave that account on the
         Access page, whatever its profile holds, and its notes tools see only that account's
         Materials. revoke-user NAME removes every token and connector an account has.

New tokens get notes:read and the tailnet door from any address.
Examples:
  homebase-admin mcp-token grant claude-mac all
  homebase-admin mcp-token bind claude-mac tailnet --ip 100.64.0.20
  homebase-admin mcp-token honor {OAUTH_PROFILE} on
  homebase-admin mcp-token uid claude-homebox 1101
"""


def token_file(args: argparse.Namespace) -> Path:
    if args.out:
        return Path(args.out).expanduser()
    return DEFAULT_SECRETS_DIR / f"homebase_mcp_{check_name(args.name)}.token"


def profile_row(agent: Agent, uid: int | None = None, owners: dict[int, str] | None = None) -> dict[str, str]:
    scopes = " ".join(s for s in SCOPES if s in agent.scopes)
    opt_in = opt_in_scopes()
    return {
        "name": agent.name,
        "account": "admin" if agent.user_id is None else (owners or {}).get(agent.user_id, f"#{agent.user_id}"),
        "kind": "oauth" if agent.name == OAUTH_PROFILE else "token" if uid is None else f"uid {uid}",
        # "all" = every scope but the opt-in ones (such as handoffs), which are listed after it when held
        "scopes": (" ".join(["all", *sorted(agent.scopes & opt_in)])
                   if agent.scopes >= set(SCOPES) - opt_in else scopes or "none"),
        "doors": " ".join(d for d in DOORS if d in agent.doors) or "none",
        "IPs": " ".join(agent.ips) or "any",
        "honor": "on" if agent.honor else "off",
        "last used": agent.last_used_at or "never",
        "last IP": agent.last_ip or "-",
    }


def print_profiles(agents: list[Agent], uids: dict[str, int] | None = None,
                   owners: dict[int, str] | None = None) -> None:
    rows = [profile_row(a, (uids or {}).get(a.name), owners) for a in agents]
    widths = {k: max(len(k), *(len(r[k]) for r in rows)) for k in rows[0]}
    print("  ".join(k.ljust(widths[k]) for k in widths).rstrip())
    for row in rows:
        print("  ".join(row[k].ljust(widths[k]) for k in widths).rstrip())


def _owners(auth: Auth) -> dict[int, str]:
    return {u.id: u.username for u in auth.list_users()}


def hub_paths_problem(cfg: Config) -> str | None:
    """Why this command may not write user-scoped data (account libraries or account tokens) with
    CFG's paths, or None: they must be the ones the hub's last good start recorded."""
    hub = read_paths_file(cfg.instance)
    if hub is None:
        return (f"homebase hasn't recorded where its data is (~/.local/state/homebase/{cfg.instance}/paths.json, "
                "for HOMEBASE_INSTANCE; it does once it has started). Start this version of homebase once, then "
                "run this again (the deployed homebase-admin uses the deployed hub's settings).")
    mine = cfg.resolved_paths()
    differ = [k for k in mine if hub.get(k) != mine[k]]
    if differ:
        return ("homebase-admin and the hub use different paths ("
                + "; ".join(f"{k}: hub {hub.get(k)}, here {mine[k]}" for k in differ)
                + "). Run it with the hub's settings (the deployed homebase-admin does).")
    return None


def cmd_mcp_token_create(args: argparse.Namespace) -> int:
    from homebase.db import hub_lock

    cfg = Config.from_env()
    # Shared, beside the running hub; refused while a rollback check or a Materials copy/move holds it,
    # so a new account token can't appear between the rollback's token check and its switch.
    held = hub_lock(cfg.hub_lock_path, wait=False, shared=True)
    if held is None:
        print("A rollback check or a Materials copy/move is running (it holds the hub lock); try again once "
              "it has finished.", file=sys.stderr)
        return 1

    def for_account() -> None:
        problem = hub_paths_problem(cfg)
        if problem:
            raise TokenError(problem)

    try:
        return _create_token(args, for_account)
    finally:
        os.close(held)


def _create_token(args: argparse.Namespace, for_account) -> int:
    auth, _, db = _auth()
    try:
        user_id = None
        if args.user:
            user = auth.get_user_by_name(args.user)
            if user is None:
                raise TokenError(f"No account named {args.user!r} (see: homebase-admin list).")
            user_id = user.id
        path = token_file(args)
        if path.exists() and not args.rotate:
            raise TokenError(f"{path} already exists; pass --rotate to replace it.")
        token = create_token(db, args.name, replace=args.rotate, scopes=args.scope or (), user_id=user_id,
                             for_account=for_account)
        try:
            write_secret_file(path, token, overwrite=args.rotate)
        except Exception:
            revoke_token(db, args.name)
            raise
        agent, owners = load_agent(db, args.name), _owners(auth)
    except TokenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()
    # The token itself is never printed; agents read it from the file.
    print(f"{'Rotated' if args.rotate else 'Created'} MCP token {args.name!r}; saved to {path} (mode 600).")
    print_profiles([agent], owners=owners)
    if not args.rotate:
        print(f"Change where it may connect from with: homebase-admin mcp-token bind {args.name} DOOR [--ip IP]")
    return 0


def cmd_mcp_token_list(_: argparse.Namespace) -> int:
    auth, _, db = _auth()
    try:
        agents, uids, owners = list_agents(db), agent_uids(db), _owners(auth)
    finally:
        db.close()
    print_profiles(agents, uids, owners)  # never empty: the claude-ai profile always exists
    return 0


def cmd_mcp_token_revoke_user(args: argparse.Namespace) -> int:
    auth, _, db = _auth()
    try:
        user = auth.get_user_by_name(args.username)
        if user is None:
            print(f"No account named {args.username!r}.", file=sys.stderr)
            return 1
        if user.is_admin:
            print("That is an admin account; use mcp-revoke and mcp-token revoke for the admin's own.", file=sys.stderr)
            return 1
        oauth, api = mcp_access.revoke_account(db, user.id)
    finally:
        db.close()
    print(f"Removed {user.username}'s {oauth} connector tokens and {api} agent tokens. Its switches on the Access page are unchanged.")
    return 0


def _change_profile(change) -> int:
    auth, _, db = _auth()
    try:
        agent, owners = change(db), _owners(auth)
    except TokenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()
    print_profiles([agent], owners=owners)
    return 0


def cmd_mcp_token_scope(args: argparse.Namespace) -> int:
    return _change_profile(lambda db: set_scopes(db, args.name, args.scopes, granted=args.token_cmd == "grant"))


def cmd_mcp_token_bind(args: argparse.Namespace) -> int:
    return _change_profile(lambda db: set_binding(db, args.name, args.doors, args.ip or ()))


def cmd_mcp_token_honor(args: argparse.Namespace) -> int:
    return _change_profile(lambda db: set_honor(db, args.name, args.state == "on"))


def cmd_mcp_token_revoke(args: argparse.Namespace) -> int:
    _, _, db = _auth()
    try:
        removed = revoke_token(db, args.name)
    except TokenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()
    if not removed:
        print(f"No token named {args.name!r}.", file=sys.stderr)
        return 1
    print(f"Revoked MCP token {args.name!r}. Its token file (if any) is now useless; delete it at leisure.")
    return 0


def cmd_mcp_token_uid(args: argparse.Namespace) -> int:
    uid = None if args.uid == "none" else int(args.uid) if args.uid.isdigit() else -1
    if uid == -1:
        print("Give a numeric uid (id -u agent-claude), or none to remove it.", file=sys.stderr)
        return 1
    return _change_profile(lambda db: set_uid(db, args.name, uid))


def cmd_approvals(args: argparse.Namespace) -> int:
    _, _, db = _auth()
    store = ApprovalStore(db)
    try:
        if args.approvals_cmd == "list":
            items = store.list("pending" if args.pending else None, args.limit)
            if not items:
                print("No approval requests.")
            for a in items:
                decided = f"{a.status} by {a.decided_by} at {a.decided_at}" if a.decided_at else a.status
                print(f"#{a.id}  {a.kind}  {a.subject}  asked by {a.requester} ({a.asks}x, last {a.last_asked_at})  "
                      f"{decided}{'  ' + a.note if a.note else ''}")
        elif args.approvals_cmd in ("approve", "deny"):
            a = store.decide(args.id, args.approvals_cmd, duration=getattr(args, "duration", "day"),
                             everyone=getattr(args, "everyone", False), note=getattr(args, "note", None))
            print(f"#{a.id} {a.status}{': ' + a.note if a.note else ''}.")
        elif args.approvals_cmd == "rules":
            rules = store.rules()
            if not rules:
                print("No approved sites (beyond the proxy's built-in allowlist).")
            for r in rules:
                print(f"{r['host']}  {'every agent' if r['agent'] == '*' else r['agent']}  until {r['until'] or 'always'}"
                      f"  ({'approval #%d' % r['approval_id'] if r['approval_id'] else 'opened by Install on the Bots page'})")
        elif args.approvals_cmd == "unrule":
            if not store.revoke_rule(args.host, args.agent):
                print(f"No rule for {args.host} and {args.agent}.", file=sys.stderr)
                return 1
            print(f"Removed {args.host} for {args.agent}.")
    except ApprovalError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()
    return 0


def cmd_claude_wake(args: argparse.Namespace) -> int:
    from homebase import claude_wake

    if args.wake_cmd == "remove":
        print("Removed the saved address and token." if claude_wake.remove_login() else "Nothing was saved.")
        print("The token still works on claude.ai until you delete it there.")
        return 0
    if not sys.stdin.isatty():
        raise SystemExit("Run this in a terminal: it asks for the address and the token without showing them.")
    address = getpass.getpass("The task's API address (hidden): ").strip()
    token = getpass.getpass("Its token (hidden): ").strip()
    try:
        claude_wake.save_login(address, token)
    except ValueError as err:
        raise SystemExit(str(err)) from None
    print("Saved. Turn it on under Admin > Access > Wake Claude.")
    return 0


def cmd_board_export(args: argparse.Namespace) -> int:
    _, _, db = _auth()
    try:
        data = BoardStore(db).export()
    finally:
        db.close()
    out = Path(args.path).expanduser()
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.chmod(out, 0o600)
    print(f"Wrote {len(data['posts'])} posts and {len(data['deleted'])} deleted posts to {out} (mode 600).")
    return 0


def cmd_bot_handoff(args: argparse.Namespace) -> int:
    from homebase.bot_handoffs import BotHandoffStore, HandoffConfig, HandoffWorkError

    cfg = Config.from_env()
    db = Database(cfg.data_dir / "hub.db")
    try:
        store = BotHandoffStore(db, config=HandoffConfig.load_safe(cfg.handoff_config_file))
        sub = args.bh_cmd
        if sub == "status":
            print(json.dumps({
                "enabled": store.is_enabled(),
                "holds": store.list_holds(),
                "pools": store.list_pools(),
            }, ensure_ascii=False, indent=2))
        elif sub in ("on", "off"):
            val = store.set_enabled(sub == "on")
            print(f"Automatic bot handoffs: {'ON' if val else 'OFF'}")
        elif sub in ("hold", "unhold"):
            res = store.set_held(args.handle, sub == "hold", reason=getattr(args, "reason", ""))
            print(f"@{res['bot_handle']} held={res['held']}")
        elif sub == "list":
            for h in store.list_handoffs():
                print(f"#{h['id']}\t{h['status']}\t@{h['from_bot']}->@{h['to_bot'] or '-'}\t{h['repo']} {h['branch']}\t{h['reason']}")
        elif sub == "drill":
            from_bot = args.from_bot or ""
            to_bot = args.to_bot or ""
            if not from_bot or not to_bot:
                picked_from, picked_to = store.pick_drill_bots()
                from_bot = from_bot or picked_from
                to_bot = to_bot or picked_to
            out = store.run_drill(from_bot=from_bot, to_bot=to_bot)
            h = out["handoff"]
            print(f"Drill OK: handoff #{h['id']} @{h['from_bot']} -> @{h['to_bot']} status={h['status']} events={len(out['events'])}")
    except HandoffWorkError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        db.close()
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    from homebase.handoffs import HandoffError, HandoffStore

    _, _, db = _auth()
    store = HandoffStore(db)
    try:
        if args.handoff_cmd == "list":
            for h in store.list("all"):
                print(f"{h.name}\t{h.state}\trev {h.revision}\t{h.updated_by} {h.updated_at}\t"
                      f"archive {h.archive_bytes:,} B\t{h.title}")
        elif args.handoff_cmd == "show":
            handoff, _ = store.get(args.name)
            print(json.dumps({**handoff.as_dict(), "backups": store.backups(args.name)}, ensure_ascii=False, indent=1))
        elif args.handoff_cmd == "delete":
            store.delete(args.name)
            print(f"Deleted {args.name}, its archive and its backups.")
        elif args.handoff_cmd == "restore":
            done = store.restore(args.backup_id)
            print(f"Restored entries {done['restored']} to {done['name']}; backup {args.backup_id} removed.")
        elif args.handoff_cmd == "delete-backup":
            store.delete_backup(args.backup_id)
            print(f"Deleted backup {args.backup_id}.")
    except HandoffError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        db.close()
    return 0


def main(argv: list[str] | None = None) -> None:
    import homebase
    from homebase import envfile

    envfile.load()  # the same settings as the hub (.env from ./setup)
    homebase._accept_legacy_env()
    plugins.load(activate=True)  # plugin scopes and doors become valid CLI choices
    grantable = [a.id for a in tabs.all_areas() if a.grantable]  # plugin tabs included
    parser = argparse.ArgumentParser(prog="homebase-admin")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list accounts").set_defaults(func=cmd_list)

    p = sub.add_parser("create-owner", help="create the admin account (once; prompts for the password)")
    p.add_argument("username")
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin (for scripts)")
    p.set_defaults(func=cmd_create_owner)

    p = sub.add_parser("reset-password", help="set a user's password and end their sessions")
    p.add_argument("username")
    p.add_argument("--password-stdin", action="store_true", help="read the password from stdin (for scripts)")
    p.set_defaults(func=cmd_reset_password)

    p = sub.add_parser("invite", help="print a single-use sign-up link (valid 7 days)")
    p.add_argument("--access", action="append", choices=grantable, help="area the new user gets (repeatable)")
    p.add_argument("--base-url", help="the hub's address as people open it (default: the bind address)")
    p.set_defaults(func=cmd_invite)

    p = sub.add_parser("access", help="turn areas on (or --revoke off) for a user: " + ", ".join(grantable))
    p.add_argument("username")
    p.add_argument("areas", nargs="+", choices=grantable)
    p.add_argument("--revoke", action="store_true")
    p.set_defaults(func=cmd_access)

    p = sub.add_parser("delete", help="delete a user and their per-tool data")
    p.add_argument("username")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser(
        "materials",
        help="USERNAME: let a user use Materials (or --revoke); copy|move: give a user your subject or file; claim",
        description="homebase-admin materials USERNAME [--revoke]: turn Materials on (off) for a user.\n"
                    "homebase-admin materials copy|move --subject NAME [--file NAME] --to USERNAME "
                    "[--apply]: copy (or move) every file of a subject of the hub owner's, or one file, into the "
                    "user's own library as their own editable copy.\n"
                    "homebase-admin materials claim [--apply]: list files copied into the Materials folder by hand, "
                    "which nobody owns or sees, and make them the hub owner's.\n"
                    "Both are a dry run unless --apply, which needs the hub stopped. "
                    "'homebase-admin list' shows usernames.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("target", metavar="USERNAME|copy|move|claim")
    p.add_argument("--revoke", action="store_true")
    p.add_argument("--subject", help="copy/move: the subject (folder) to copy from")
    p.add_argument("--file", help="copy/move: only this file of the subject (its path inside the subject)")
    p.add_argument("--to", help="copy/move: the account that gets the copy")
    p.add_argument("--apply", action="store_true", help="copy/move/claim: do it (default: only list what would happen)")
    p.set_defaults(func=cmd_materials)

    p = sub.add_parser("make-admin", help="grant (or revoke) admin")
    p.add_argument("username")
    p.add_argument("--revoke", action="store_true", help="remove admin instead")
    p.set_defaults(func=cmd_make_admin)

    p = sub.add_parser("mcp-revoke", help="sign out every notes-connector client (OAuth clients and tokens)")
    p.add_argument("--all", action="store_true", help="also revoke every agent API token")
    p.set_defaults(func=cmd_mcp_revoke)

    p = sub.add_parser(
        "mcp-token",
        help="per-agent tokens and profiles (scopes, binding, honor) for the notes MCP endpoint",
        description=MCP_TOKEN_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    tok = p.add_subparsers(dest="token_cmd", required=True)
    t = tok.add_parser("create", help="create a token and write it to a 0600 file (never printed)")
    t.add_argument("name", help="agent and machine, e.g. claude-mac")
    t.add_argument("--out", help="token file (default ~/.config/secrets/homebase_mcp_<name>.token)")
    t.add_argument("--rotate", action="store_true", help="replace an existing token and file (keeps its profile)")
    t.add_argument("--scope", action="append", choices=[*SCOPES, "all"],
                   help="scope for a new agent (repeatable; default notes:read)")
    t.add_argument("--user", help="the hub account the token belongs to (default: the admin); a non-admin "
                   "account's token gets only the scopes given to that account on the Access page")
    t.set_defaults(func=cmd_mcp_token_create)
    for verb, what in (("grant", "add"), ("ungrant", "remove")):
        t = tok.add_parser(verb, help=f"{what} scopes on an agent (or the {OAUTH_PROFILE} profile)")
        t.add_argument("name")
        t.add_argument("scopes", nargs="+", metavar="SCOPE", choices=[*SCOPES, "all"],
                       help=f"{', '.join(SCOPES)}, or all")
        t.set_defaults(func=cmd_mcp_token_scope)
    t = tok.add_parser("bind", help="set where an agent may connect from: its doors and, optionally, IPs")
    t.add_argument("name")
    t.add_argument("doors", nargs="+", metavar="DOOR", choices=list(DOORS), help=", ".join(DOORS))
    t.add_argument("--ip", action="append", help="allowed client IP (repeatable); none given = any address")
    t.set_defaults(func=cmd_mcp_token_bind)
    t = tok.add_parser("honor", help="on: allow and log uses outside the binding; off: refuse them")
    t.add_argument("name")
    t.add_argument("state", choices=("on", "off"))
    t.set_defaults(func=cmd_mcp_token_honor)
    tok.add_parser("list", help="every agent's scopes, doors, IPs, honor, last use and last IP").set_defaults(
        func=cmd_mcp_token_list
    )
    t = tok.add_parser("revoke", help="delete one token and its profile")
    t.add_argument("name")
    t.set_defaults(func=cmd_mcp_token_revoke)
    t = tok.add_parser("revoke-user", help="remove every connector and agent token a non-admin account has")
    t.add_argument("username")
    t.set_defaults(func=cmd_mcp_token_revoke_user)
    t = tok.add_parser("uid", help="make a Unix user this agent on the socket door (none removes it)")
    t.add_argument("name")
    t.add_argument("uid", help="numeric uid (id -u agent-claude), or none")
    t.set_defaults(func=cmd_mcp_token_uid)

    p = sub.add_parser("approvals", help="the owner's approvals inbox: connector sign-ins, agents' download sites and permission requests")
    ap = p.add_subparsers(dest="approvals_cmd", required=True)
    t = ap.add_parser("list", help="requests, pending first")
    t.add_argument("--pending", action="store_true", help="only pending requests")
    t.add_argument("--limit", type=int, default=50)
    t.set_defaults(func=cmd_approvals)
    t = ap.add_parser("approve", help="approve a request (a site: for an hour, a day or always)")
    t.add_argument("id", type=int)
    t.add_argument("--for", dest="duration", choices=list(DURATIONS), default="day", help="sites only (default day)")
    t.add_argument("--everyone", action="store_true", help="sites only: every agent, not just the one that asked")
    t.add_argument("--note", help="agent requests only: a reply the agent reads with check_approval")
    t.set_defaults(func=cmd_approvals)
    t = ap.add_parser("deny", help="deny a request (a site stays denied for a day)")
    t.add_argument("id", type=int)
    t.add_argument("--note", help="agent requests only: a reply the agent reads with check_approval")
    t.set_defaults(func=cmd_approvals)
    ap.add_parser("rules", help="sites approved beyond the proxy's allowlist").set_defaults(func=cmd_approvals)
    t = ap.add_parser("unrule", help="remove an approved site")
    t.add_argument("host")
    t.add_argument("agent", help="agent name, or * for every agent")
    t.set_defaults(func=cmd_approvals)

    bhp = sub.add_parser("bot-handoff", help="automatic bot handoffs: status, on/off switch, hold/unhold, list, and fake-95% drill")
    bhs = bhp.add_subparsers(dest="bh_cmd", required=True)
    for verb, what in (("status", "show enabled state, holds, and pools"),
                       ("on", "enable automatic bot handoffs (no deploy)"),
                       ("off", "disable automatic bot handoffs (no deploy)"),
                       ("list", "list recent bot handoffs")):
        bhs.add_parser(verb, help=what).set_defaults(func=cmd_bot_handoff)
    for verb, what in (("hold", "put a bot on hold (receives no prompts at all)"),
                       ("unhold", "take a bot off hold")):
        t = bhs.add_parser(verb, help=what)
        t.add_argument("handle")
        t.add_argument("--reason", default="")
        t.set_defaults(func=cmd_bot_handoff)
    dt = bhs.add_parser("drill", help="run an end-to-end fake-95% handoff drill without using any real LLM limit")
    dt.add_argument("--from-bot", default="")
    dt.add_argument("--to-bot", default="")
    dt.set_defaults(func=cmd_bot_handoff)

    for sub_name, sub_help in (
        ("memory", "shared agent memory: list, show, delete, and restore or delete archive backups"),
        ("handoff", "legacy alias for memory"),
    ):
        p = sub.add_parser(sub_name, help=sub_help)
        hp = p.add_subparsers(dest="handoff_cmd", required=True)
        hp.add_parser("list", help="every memory entry, open and closed").set_defaults(func=cmd_handoff)
        for verb, what in (("show", "one memory entry with its summary and backups, as JSON"),
                           ("delete", "a memory entry with its archive and backups")):
            t = hp.add_parser(verb, help=what)
            t.add_argument("name")
            t.set_defaults(func=cmd_handoff)
        for verb, what in (("restore", "put a backup's entries back under their own seq numbers"),
                           ("delete-backup", "delete a backup")):
            t = hp.add_parser(verb, help=what)
            t.add_argument("backup_id", type=int)
            t.set_defaults(func=cmd_handoff)

    p = sub.add_parser("claude-wake", help="the login that lets the hub wake claude-ai when a message waits for it")
    wp = p.add_subparsers(dest="wake_cmd", required=True)
    wp.add_parser("save", help="ask for the scheduled task's API address and token, without showing them").set_defaults(func=cmd_claude_wake)
    wp.add_parser("remove", help="remove both").set_defaults(func=cmd_claude_wake)

    p = sub.add_parser("board-export", help="write every board post, deleted ones included, to a JSON file (mode 600)")
    p.add_argument("path")
    p.set_defaults(func=cmd_board_export)

    args = parser.parse_args(argv)
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
