"""Admin tasks: list users, reset a PIN, delete a user, grant admin, manage MCP connector and agent tokens."""

from __future__ import annotations

import argparse
import getpass
import shutil
import sys
from pathlib import Path

from study_hub.api_tokens import (
    EXTRA_SCOPES,
    TokenError,
    check_name,
    create_token,
    list_tokens,
    revoke_all_api,
    revoke_token,
    set_scope,
    write_secret_file,
)
from study_hub.auth import Auth, AuthError
from study_hub.config import Config
from study_hub.db import Database
from study_hub.oauth import revoke_all


def _auth() -> tuple[Auth, Config, Database]:
    cfg = Config.from_env()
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
    print(f"{'id':<6} {'username':<32} {'admin':<6} created")
    for user in users:
        print(f"{user.id:<6} {user.username:<32} {'yes' if user.is_admin else 'no':<6} {user.created_at}")
    return 0


def _pin_from_args(args: argparse.Namespace) -> str:
    if args.pin:
        return args.pin
    pin = getpass.getpass("New 4-digit PIN: ")
    confirm = getpass.getpass("Again: ")
    if pin != confirm:
        raise SystemExit("PINs did not match.")
    return pin


def cmd_reset_pin(args: argparse.Namespace) -> int:
    auth, _, db = _auth()
    try:
        auth.set_pin(args.username, _pin_from_args(args))
        print(f"Reset PIN for {args.username} and ended their sessions.")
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
        clients, tokens = revoke_all(db)
        api = revoke_all_api(db) if args.all else 0
    finally:
        db.close()
    print(f"Removed {clients} OAuth clients and {tokens} tokens. Claude must reconnect the notes connector.")
    if args.all:
        print(f"Removed {api} agent API tokens. Create new ones with: study-hub-admin mcp-token create <name>")
    else:
        print("Agent API tokens were kept (see: study-hub-admin mcp-token list; --all removes them too).")
    return 0


DEFAULT_SECRETS_DIR = Path.home() / ".config" / "secrets"


def token_file(args: argparse.Namespace) -> Path:
    if args.out:
        return Path(args.out).expanduser()
    return DEFAULT_SECRETS_DIR / f"studyhub_mcp_{check_name(args.name)}.token"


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
    except TokenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()
    # The token itself is never printed; agents read it from the file.
    print(f"{'Rotated' if args.rotate else 'Created'} MCP token {args.name!r}; saved to {path} (mode 600).")
    return 0


def cmd_mcp_token_list(_: argparse.Namespace) -> int:
    _, _, db = _auth()
    try:
        tokens = list_tokens(db)
    finally:
        db.close()
    if not tokens:
        print("No agent API tokens.")
        return 0
    print(f"{'name':<24} {'scope':<24} {'created':<27} last used")
    for t in tokens:
        print(f"{t.name:<24} {t.scope:<24} {t.created_at:<27} {t.last_used_at or 'never'}")
    return 0


def cmd_mcp_token_scope(args: argparse.Namespace) -> int:
    _, _, db = _auth()
    try:
        text = set_scope(db, args.name, args.scope, granted=args.token_cmd == "grant")
    except TokenError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        db.close()
    print(f"MCP token {args.name!r} now has scope: {text}")
    return 0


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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="study-hub-admin")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="list accounts").set_defaults(func=cmd_list)

    p = sub.add_parser("reset-pin", help="set a user's PIN and end their sessions")
    p.add_argument("username")
    p.add_argument("--pin", help="new PIN (otherwise prompted)")
    p.set_defaults(func=cmd_reset_pin)

    p = sub.add_parser("delete", help="delete a user and their per-tool data")
    p.add_argument("username")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("make-admin", help="grant (or revoke) admin")
    p.add_argument("username")
    p.add_argument("--revoke", action="store_true", help="remove admin instead")
    p.set_defaults(func=cmd_make_admin)

    p = sub.add_parser("mcp-revoke", help="sign out every notes-connector client (OAuth clients and tokens)")
    p.add_argument("--all", action="store_true", help="also revoke every agent API token")
    p.set_defaults(func=cmd_mcp_revoke)

    p = sub.add_parser("mcp-token", help="per-agent API tokens for the notes MCP endpoint")
    tok = p.add_subparsers(dest="token_cmd", required=True)
    t = tok.add_parser("create", help="create a token and write it to a 0600 file (never printed)")
    t.add_argument("name", help="agent and machine, e.g. claude-mac")
    t.add_argument("--out", help="token file (default ~/.config/secrets/studyhub_mcp_<name>.token)")
    t.add_argument("--rotate", action="store_true", help="replace an existing token and file")
    t.add_argument("--scope", action="append", choices=EXTRA_SCOPES, help="extra scope (repeatable), e.g. board:write")
    t.set_defaults(func=cmd_mcp_token_create)
    for verb, what in (("grant", "add"), ("ungrant", "remove")):
        t = tok.add_parser(verb, help=f"{what} an extra scope (e.g. board:write) on an existing token")
        t.add_argument("name")
        t.add_argument("scope", choices=EXTRA_SCOPES)
        t.set_defaults(func=cmd_mcp_token_scope)
    tok.add_parser("list", help="names, scope, created, last used").set_defaults(func=cmd_mcp_token_list)
    t = tok.add_parser("revoke", help="delete one token")
    t.add_argument("name")
    t.set_defaults(func=cmd_mcp_token_revoke)

    args = parser.parse_args(argv)
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
