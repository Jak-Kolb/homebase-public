"""approverd's Unix socket and its two commands: `propose` (agents) and `approve` (the owner).

The socket is restricted (0660) to root and the dedicated approverd group (the owner and
authorized proposal clients). Who is calling still comes from the kernel (SO_PEERCRED), and
core.Service decides what that uid may do. One JSON line in, one out.

  approverd serve /etc/approverd.toml        the service (root)
  approverd enroll /etc/approverd.toml       show the authenticator secret and backup codes once (root)
  propose root -- systemctl daemon-reload    an agent proposes; see `propose -h`
  approve list | show N | yes N | no N | off [SCOPE] | on [SCOPE] | switches
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import grp
import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

from approverd.core import Config, Refused, Service

DEFAULT_SOCKET = os.environ.get("APPROVERD_SOCKET", "/run/approverd/approverd.sock")
LINE_LIMIT = 1024 * 1024


# ----------------------------------------------------------------- service side


def handle(svc: Service, uid: int, req: dict) -> dict:
    op = req.get("op")
    if op in {"bot_create", "bot_remove", "bot_network", "bot_policy_status", "bot_start", "bot_stop", "bot_restart", "bot_compact", "bot_update_config"}:
        from approverd.bot_accounts import operation

        return operation(svc, uid, req)
    if op == "bot_expire":
        if uid != 0:
            raise Refused("Only the guard timer may reconcile bot policies.")
        from approverd.bot_accounts import reconcile

        errors = reconcile(svc)
        if errors:
            raise Refused("Policy reconciliation failed for: " + ", ".join(name for name, _ in errors))
        return {}
    if op in {"guard_bots", "bot_guard"}:
        from approverd.bot_accounts import guard_network, managed_agents

        if uid != 0:
            raise Refused("Only root (sudo agent-guard) may do this.")
        if op == "guard_bots":
            return {"bots": [{"uid": n, "name": a["name"], "user": a["user"]} for n, a in managed_agents(svc.db).items()]}
        guard_network(svc, uid, req.get("uid"), req.get("mode"), req.get("until"))
        return {}
    if op == "submit":
        p = svc.submit(uid, str(req.get("kind") or ""), req.get("spec") or {}, str(req.get("reason") or ""))
        return {"proposal": p.public()}
    if op == "mine":
        return {"proposals": [p.public() for p in svc.mine(uid, req.get("id"))]}
    if op == "list":
        return {"proposals": [p.public(full=False) for p in svc.list(uid, req.get("status"))]}
    if op == "show":
        p = svc.get(int(req.get("id")))
        if not svc.is_jak(uid):
            p = svc.mine(uid, p.id)[0]
        return {"proposal": p.public()}
    if op == "approve":
        return {"proposal": svc.approve(uid, int(req.get("id")), str(req.get("fingerprint") or ""),
                                        str(req.get("code") or "")).public()}
    if op == "withdraw":
        return {"proposal": svc.withdraw(uid, int(req.get("id"))).public()}
    if op == "deny":
        return {"proposal": svc.deny(uid, int(req.get("id")), str(req.get("note") or "")).public()}
    if op == "switch":
        return svc.set_switch(uid, str(req.get("scope") or "all"), req.get("on") is True, str(req.get("code") or ""),
                              str(req.get("why") or ""))
    if op == "switches":
        if not svc.is_jak(uid):
            raise Refused("Only the owner can see the switches.")
        return {"switches": svc.switches(), "enrolled": svc.codes.enrolled()}
    if op == "verify_code":
        return {"verified": svc.verify_code(uid, str(req.get("code") or ""))}
    if op == "auto":
        seconds = req.get("seconds")
        return svc.set_auto(uid, str(req.get("agent") or "*"), None if seconds is None else int(seconds))
    raise Refused(f"Unknown op {op!r}.")


def sd_notify(message: str) -> bool:
    """Send a systemd readiness notification via NOTIFY_SOCKET (stdlib only)."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), addr)
        return True
    except OSError:
        return False


def apply_socket_permissions(path: str, socket_group: str = "", mode: int = 0o660,
                             *, getgrnam=grp.getgrnam, chown=os.chown, chmod=os.chmod) -> None:
    """Restrict the Unix socket to root:<socket_group> 0660 (and parent dir 0750 when grouped)."""
    if socket_group:
        gid = getgrnam(socket_group).gr_gid
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            chown(parent, -1, gid)
            chmod(parent, 0o750)
        chown(path, -1, gid)
    chmod(path, mode)


def peer_uid(sock) -> int:
    _pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
    return uid


async def serve(svc: Service, path: str) -> asyncio.base_events.Server:
    lock = threading.Lock()  # one request at a time: no double approvals, no sqlite contention

    def locked(uid, req):
        with lock:
            return handle(svc, uid, req)

    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            uid = peer_uid(writer.get_extra_info("socket"))
            line = await asyncio.wait_for(reader.readline(), timeout=30)
            try:
                req = json.loads(line)
                if not isinstance(req, dict):
                    raise ValueError
                reply = {"ok": True, **await asyncio.to_thread(locked, uid, req)}
            except Refused as exc:
                reply = {"ok": False, "error": str(exc)}
            except (ValueError, TypeError):
                reply = {"ok": False, "error": "Send one JSON object per line."}
            writer.write((json.dumps(reply) + "\n").encode())
            await writer.drain()
        except (asyncio.TimeoutError, OSError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            writer.close()

    if os.path.lexists(path) and stat.S_ISSOCK(os.lstat(path).st_mode):
        os.unlink(path)
    server = await asyncio.start_unix_server(on_client, path=path, limit=LINE_LIMIT)
    apply_socket_permissions(path, svc.cfg.socket_group, 0o660)
    return server


# ----------------------------------------------------------------- client side


def call(req: dict, path: str = DEFAULT_SOCKET) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3700)  # approving runs the command; root commands may take up to an hour
        try:
            sock.connect(path)
        except OSError as exc:
            raise SystemExit(f"approverd isn't reachable at {path}: {exc}") from None
        sock.sendall((json.dumps(req) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data or b'{"ok": false, "error": "no reply"}')
    if not reply.get("ok"):
        raise SystemExit(f"refused: {reply.get('error')}")
    return reply


def when(ts: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def show(p: dict, full: bool = True) -> None:
    print(f"#{p['id']}  {p['kind']}  from {p['agent']}  {p['status']}  (proposed {when(p['created_at'])}"
          f"{', expires ' + when(p['expires_at']) if p['status'] == 'pending' else ''})")
    for flag in p.get("flags", []):
        print(f"  ! {flag}")
    if full:
        print("\nWhat will run:\n" + "\n".join("  " + line for line in p["review"].splitlines()))
        if p.get("reason"):
            print("\nThe agent's explanation (its claim, not checked):\n" +
                  "\n".join("  " + line for line in p["reason"].splitlines()))
        print(f"\nfingerprint {p['fingerprint']}")
    if p.get("note"):
        print(f"  note: {p['note']}")
    if p.get("result"):
        print(f"\nResult: exit {p['result'].get('exit')}\n{p['result'].get('output', '')}")


def propose_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="propose", description="Ask the owner to approve something you can't do yourself.")
    parser.add_argument("--why", default="", help="your explanation (shown to the owner as your claim)")
    sub = parser.add_subparsers(dest="kind", required=True)

    def command(name, help_text, agent=False):
        p = sub.add_parser(name, help=help_text)
        if agent:
            p.add_argument("agent")
        p.add_argument("--cwd", default="/")
        p.add_argument("--timeout", type=int, default=600)
        p.add_argument("argv", nargs=argparse.REMAINDER, help="-- program and arguments")
        return p

    command("root", "run a command as root")
    command("as", "run a command as another agent's Unix user", agent=True)
    p = sub.add_parser("service", help="start, stop or restart a listed service")
    p.add_argument("action", choices=("start", "stop", "restart"))
    p.add_argument("unit")
    p.add_argument("--user", action="store_true", help="one of the owner's user units")
    p = sub.add_parser("deploy-hub", help="deploy homebase at a commit")
    p.add_argument("commit")
    p = sub.add_parser("profile", help="change a homebase agent profile (grant, ungrant, honor, bind)")
    p.add_argument("agent")
    p.add_argument("change", nargs="+", help="e.g. grant llm:ask   or   honor off")
    p = sub.add_parser("data", help="write a file into protected research data")
    p.add_argument("dest")
    p.add_argument("--from", dest="source", required=True, help="your file with the new content")
    p = sub.add_parser("git-file", help="replace .git/config, .git/info/exclude or a hook in a shared repo")
    p.add_argument("repo")
    p.add_argument("path", help="config, info/exclude or hooks/<name>")
    p.add_argument("--from", dest="source", required=True)
    p = sub.add_parser("push", help="push a branch or commit to GitHub")
    p.add_argument("repo")
    p.add_argument("ref", help="branch or commit id in the shared repo")
    p.add_argument("--branch", required=True, help="branch to push to on the remote")
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("withdraw", help="take back one of your own pending proposals")
    p.add_argument("id", type=int)
    p = sub.add_parser("status", help="your proposals, or one in full")
    p.add_argument("id", nargs="?", type=int)
    args = parser.parse_args(argv)

    if args.kind == "withdraw":
        p = call({"op": "withdraw", "id": args.id})["proposal"]
        print(f"#{p['id']} withdrawn.")
        return
    if args.kind == "status":
        for p in call({"op": "mine", "id": args.id})["proposals"]:
            show(p, full=args.id is not None)
            print()
        return
    names = {"as": "as-agent", "data": "data-write"}
    spec: dict = {}
    if args.kind in ("root", "as"):
        rest = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
        spec = {"argv": rest, "cwd": args.cwd, "timeout": args.timeout}
        if args.kind == "as":
            spec["agent"] = args.agent
    elif args.kind == "service":
        spec = {"action": args.action, "unit": args.unit, "scope": "user" if args.user else "system"}
    elif args.kind == "deploy-hub":
        spec = {"commit": args.commit}
    elif args.kind == "profile":
        spec = {"agent": args.agent, "changes": [args.change]}
    elif args.kind == "data":
        spec = {"dest": args.dest, "source": os.path.abspath(args.source)}
    elif args.kind == "git-file":
        spec = {"repo": args.repo, "path": args.path, "source": os.path.abspath(args.source)}
    elif args.kind == "push":
        spec = {"repo": args.repo, "ref": args.ref, "branch": args.branch, "force": args.force}
    p = call({"op": "submit", "kind": names.get(args.kind, args.kind), "spec": spec, "reason": args.why})["proposal"]
    show(p)
    print(f"\nWaiting for the owner. Check with: propose status {p['id']}")


def approve_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="approve", description="Review and decide agents' proposals.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list")
    p.add_argument("--pending", action="store_true")
    for name in ("show", "yes"):
        sub.add_parser(name).add_argument("id", type=int)
    p = sub.add_parser("no")
    p.add_argument("id", type=int)
    p.add_argument("note", nargs="*")
    for name in ("off", "on"):
        p = sub.add_parser(name, help="switch proposals " + name + ": all, agent:<name> or kind:<kind>")
        p.add_argument("scope", nargs="?", default="all")
    sub.add_parser("switches")
    args = parser.parse_args(argv)

    if args.cmd == "list":
        items = call({"op": "list", "status": "pending" if args.pending else None})["proposals"]
        print("No proposals." if not items else "")
        for p in items:
            show(p, full=False)
    elif args.cmd == "show":
        show(call({"op": "show", "id": args.id})["proposal"])
    elif args.cmd == "yes":
        p = call({"op": "show", "id": args.id})["proposal"]
        show(p)
        if p["status"] != "pending":
            raise SystemExit(f"\n#{p['id']} is {p['status']}.")
        code = getpass.getpass("\nCode from your authenticator app (Enter to cancel): ").strip()
        if not code:
            raise SystemExit("Cancelled.")
        done = call({"op": "approve", "id": p["id"], "fingerprint": p["fingerprint"], "code": code})["proposal"]
        print(f"\n#{done['id']} {done['status']}: exit {done['result'].get('exit')}\n{done['result'].get('output', '')}")
    elif args.cmd == "no":
        p = call({"op": "deny", "id": args.id, "note": " ".join(args.note)})["proposal"]
        print(f"#{p['id']} denied.")
    elif args.cmd == "off":
        r = call({"op": "switch", "scope": args.scope, "on": False})
        print(f"Proposals off for {r['scope']}; {r['cancelled']} pending cancelled.")
    elif args.cmd == "on":
        code = getpass.getpass("Code from your authenticator app: ").strip()
        r = call({"op": "switch", "scope": args.scope, "on": True, "code": code})
        print(f"Proposals on for {r['scope']}.")
    elif args.cmd == "switches":
        r = call({"op": "switches"})
        print("Authenticator enrolled." if r["enrolled"] else "Not enrolled yet: sudo approverd enroll CONFIG")
        for s in r["switches"] or [{"scope": "all", "enabled": 1, "why": "default"}]:
            print(f"  {s['scope']}: {'on' if s['enabled'] else 'OFF'}  {s.get('why') or ''}")


def daemon_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="approverd")
    parser.add_argument("cmd", choices=("serve", "enroll"))
    parser.add_argument("config")
    parser.add_argument("--force", action="store_true", help="enroll: replace the existing secret")
    args = parser.parse_args(argv)
    from approverd.kinds import KINDS, Runner

    cfg = Config.load(args.config)
    svc = Service(cfg, KINDS, Runner())
    if args.cmd == "enroll":
        try:
            secret, backups = svc.codes.enroll(force=args.force)
        except Refused as exc:
            raise SystemExit(str(exc)) from None
        uri = svc.codes.uri(secret)
        print("Add this to your authenticator app (scan the QR code, or type the secret):\n")
        if shutil.which("qrencode"):
            subprocess.run(["qrencode", "-t", "ansiutf8", uri], check=False)
        print(f"  secret: {secret}\n  {uri}\n")
        print("Backup codes (each works once; keep them offline, e.g. on paper):")
        print("\n".join("  " + c for c in backups))
        return

    async def run():
        parent_mode = 0o750 if cfg.socket_group else 0o755
        cfg.socket.parent.mkdir(mode=parent_mode, parents=True, exist_ok=True)
        await serve(svc, str(cfg.socket))
        sd_notify("READY=1")
        print(f"approverd listening on {cfg.socket}", flush=True)
        await asyncio.Event().wait()

    asyncio.run(run())


if __name__ == "__main__":
    {"propose": propose_main, "approve": approve_main}.get(os.path.basename(sys.argv[0]), daemon_main)()
