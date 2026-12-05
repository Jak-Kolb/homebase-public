"""Admin tasks: list users, reset a password, delete a user, grant admin, manage MCP connector and agent tokens,
decide approval requests, export the agent board, and manage session handoffs."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import sys
from pathlib import Path

from homebase import plugins
from homebase.api_tokens import (
    CORE_OPT_IN,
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
    revoke_all_api,
    revoke_token,
    set_binding,
    set_honor,
    set_scopes,
    set_uid,
    write_secret_file,
)
from homebase.approvals import DURATIONS, ApprovalError, ApprovalStore
from homebase.auth import AREAS, MIN_PASSWORD_LEN, Auth, AuthError
from homebase.board import BoardStore
from homebase.config import Config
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
        access = "everything" if user.is_admin else (" ".join(a for a in AREAS if a in user.access) or "nothing")
        print(f"{user.id:<6} {user.username:<32} {'yes' if user.is_admin else 'no':<6} {access:<36} {user.created_at}")
    return 0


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
        print(f"{user.username}: " + (" ".join(a for a in AREAS if a in user.access) or "nothing"))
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
    db.close()
    user_dir = cfg.data_dir / "users" / str(user.id)
    if user_dir.is_dir():
        shutil.rmtree(user_dir)
    print(f"Deleted user {user.username} (id {user.id}) and their data dir.")
    return 0


def cmd_materials(args: argparse.Namespace) -> int:
    auth, _, db = _auth()
    try:
        user = auth.set_materials(args.username, allowed=not args.revoke)
        state = "can now read" if "materials" in user.access else "can no longer read"
        print(f"{user.username} {state} Materials (with their own highlights, notes and tutor chat).")
        return 0
    except AuthError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    finally:
        db.close()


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


def profile_row(agent: Agent, uid: int | None = None) -> dict[str, str]:
    scopes = " ".join(s for s in SCOPES if s in agent.scopes)
    return {
        "name": agent.name,
        "kind": "oauth" if agent.name == OAUTH_PROFILE else "token" if uid is None else f"uid {uid}",
        # "all" = every scope but the opt-in core ones (handoffs), which are listed after it when held
        "scopes": (" ".join(["all", *sorted(agent.scopes & CORE_OPT_IN)])
                   if agent.scopes >= set(SCOPES) - CORE_OPT_IN else scopes or "none"),
        "doors": " ".join(d for d in DOORS if d in agent.doors) or "none",
        "IPs": " ".join(agent.ips) or "any",
        "honor": "on" if agent.honor else "off",
        "last used": agent.last_used_at or "never",
        "last IP": agent.last_ip or "-",
    }


def print_profiles(agents: list[Agent], uids: dict[str, int] | None = None) -> None:
    rows = [profile_row(a, (uids or {}).get(a.name)) for a in agents]
    widths = {k: max(len(k), *(len(r[k]) for r in rows)) for k in rows[0]}
    print("  ".join(k.ljust(widths[k]) for k in widths).rstrip())
    for row in rows:
        print("  ".join(row[k].ljust(widths[k]) for k in widths).rstrip())


def cmd_mcp_token_create(args: argparse.Namespace) -> int:
    _, _, db = _auth()
    try:
        path = token_file(args)
        if path.exists() and not args.rotate:
            raise TokenError(f"{path} already exists; pass --rotate to replace it.")
        token = create_token(db, args.name, replace=args.rotate, scopes=args.scope or ())
        try:
            write_secret_file(path, token, overwrite=args.rotate)
        except Exception:
            revoke_token(db, args.name)
            raise
        agent = load_agent(db, args.name)
    except TokenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()
    # The token itself is never printed; agents read it from the file.
    print(f"{'Rotated' if args.rotate else 'Created'} MCP token {args.name!r}; saved to {path} (mode 600).")
    print_profiles([agent])
    if not args.rotate:
        print(f"Change where it may connect from with: homebase-admin mcp-token bind {args.name} DOOR [--ip IP]")
    return 0


def cmd_mcp_token_list(_: argparse.Namespace) -> int:
    _, _, db = _auth()
    try:
        agents, uids = list_agents(db), agent_uids(db)
    finally:
        db.close()
    print_profiles(agents, uids)  # never empty: the claude-ai profile always exists
    return 0


def _change_profile(change) -> int:
    _, _, db = _auth()
    try:
        agent = change(db)
    except TokenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()
    print_profiles([agent])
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
                             everyone=getattr(args, "everyone", False))
            print(f"#{a.id} {a.status}{': ' + a.note if a.note else ''}.")
        elif args.approvals_cmd == "rules":
            rules = store.rules()
            if not rules:
                print("No approved sites (beyond the proxy's built-in allowlist).")
            for r in rules:
                print(f"{r['host']}  {'every agent' if r['agent'] == '*' else r['agent']}  until {r['until'] or 'always'}"
                      f"  (approval #{r['approval_id']})")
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
    p.add_argument("--access", action="append", choices=list(AREAS), help="area the new user gets (repeatable)")
    p.add_argument("--base-url", help="the hub's address as people open it (default: the bind address)")
    p.set_defaults(func=cmd_invite)

    p = sub.add_parser("access", help="turn areas on (or --revoke off) for a user: " + ", ".join(AREAS))
    p.add_argument("username")
    p.add_argument("areas", nargs="+", choices=list(AREAS))
    p.add_argument("--revoke", action="store_true")
    p.set_defaults(func=cmd_access)

    p = sub.add_parser("delete", help="delete a user and their per-tool data")
    p.add_argument("username")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("materials", help="let a user read Materials with their own highlights and tutor (or --revoke)")
    p.add_argument("username")
    p.add_argument("--revoke", action="store_true")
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
    t = tok.add_parser("uid", help="make a Unix user this agent on the socket door (none removes it)")
    t.add_argument("name")
    t.add_argument("uid", help="numeric uid (id -u agent-claude), or none")
    t.set_defaults(func=cmd_mcp_token_uid)

    p = sub.add_parser("approvals", help="the owner's approvals inbox: connector sign-ins and agents' new download sites")
    ap = p.add_subparsers(dest="approvals_cmd", required=True)
    t = ap.add_parser("list", help="requests, pending first")
    t.add_argument("--pending", action="store_true", help="only pending requests")
    t.add_argument("--limit", type=int, default=50)
    t.set_defaults(func=cmd_approvals)
    t = ap.add_parser("approve", help="approve a request (a site: for an hour, a day or always)")
    t.add_argument("id", type=int)
    t.add_argument("--for", dest="duration", choices=list(DURATIONS), default="day", help="sites only (default day)")
    t.add_argument("--everyone", action="store_true", help="sites only: every agent, not just the one that asked")
    t.set_defaults(func=cmd_approvals)
    t = ap.add_parser("deny", help="deny a request (a site stays denied for a day)")
    t.add_argument("id", type=int)
    t.set_defaults(func=cmd_approvals)
    ap.add_parser("rules", help="sites approved beyond the proxy's allowlist").set_defaults(func=cmd_approvals)
    t = ap.add_parser("unrule", help="remove an approved site")
    t.add_argument("host")
    t.add_argument("agent", help="agent name, or * for every agent")
    t.set_defaults(func=cmd_approvals)

    p = sub.add_parser("handoff", help="session handoffs: list, show, delete, and restore or delete archive backups")
    hp = p.add_subparsers(dest="handoff_cmd", required=True)
    hp.add_parser("list", help="every handoff, open and closed").set_defaults(func=cmd_handoff)
    for verb, what in (("show", "one handoff with its summary and backups, as JSON"),
                       ("delete", "a handoff with its archive and backups")):
        t = hp.add_parser(verb, help=what)
        t.add_argument("name")
        t.set_defaults(func=cmd_handoff)
    for verb, what in (("restore", "put a backup's entries back under their own seq numbers"),
                       ("delete-backup", "delete a backup")):
        t = hp.add_parser(verb, help=what)
        t.add_argument("backup_id", type=int)
        t.set_defaults(func=cmd_handoff)

    p = sub.add_parser("board-export", help="write every board post, deleted ones included, to a JSON file (mode 600)")
    p.add_argument("path")
    p.set_defaults(func=cmd_board_export)

    args = parser.parse_args(argv)
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
