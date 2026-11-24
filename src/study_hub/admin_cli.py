"""Admin tasks: list users, reset a PIN, delete a user, grant admin, revoke MCP connector tokens."""

from __future__ import annotations

import argparse
import getpass
import shutil
import sys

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


def cmd_mcp_revoke(_: argparse.Namespace) -> int:
    _, _, db = _auth()
    try:
        clients, tokens = revoke_all(db)
    finally:
        db.close()
    print(f"Removed {clients} OAuth clients and {tokens} tokens. Claude must reconnect the notes connector.")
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

    sub.add_parser("mcp-revoke", help="sign out every notes-connector client (OAuth clients and tokens)").set_defaults(
        func=cmd_mcp_revoke
    )

    args = parser.parse_args(argv)
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
