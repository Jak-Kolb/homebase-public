"""Owner-only lifecycle of kit-created local bots. The root journal owns every identifier."""
from __future__ import annotations

import contextlib
import fcntl
import grp
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import tomllib
from pathlib import Path

from approverd.core import Refused

BASE = Path("/etc/homebase-bots")
STATE_DIR = Path("/var/lib/homebase-bots")
HOMES = Path("/var/lib/homebase-bots/homes")
RUNNER = "/usr/local/libexec/homebase-bot.py"
ADAPTERS = {"claude": "CLAUDE.md", "codex": "AGENTS.md", "antigravity": "GEMINI.md", "grok": "AGENT.md"}
ALLOW_MARK = "0x48420001"  # Only root/nft can set packet marks (SO_MARK requires CAP_NET_ADMIN).
PRIVATE4 = "{ 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/3 }"
PRIVATE6 = "{ ::, ::1, ::ffff:0:0/96, fc00::/7, fe80::/10, ff00::/8 }"
LOCAL_FIB = "{ local, broadcast, anycast, multicast }"


def validate(req):
    required = {"op", "generation", "profile", "adapter", "context", "mode"}
    allowed = required | {"exclude_uids"}
    if not required <= set(req) or set(req) - allowed:
        raise Refused("Unexpected provisioning fields.")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", req["profile"]):
        raise Refused("Invalid profile.")
    if req["adapter"] not in ADAPTERS or req["mode"] not in {"on-demand", "always-on"}:
        raise Refused("Invalid local adapter or mode.")
    if not isinstance(req["context"], str) or not 1 <= len(req["context"]) <= 16000:
        raise Refused("Invalid context.")
    if "exclude_uids" in req:
        excluded = req["exclude_uids"]
        if not isinstance(excluded, list) or len(excluded) > 8000 or not all(type(u) is int and u > 0 for u in excluded):
            raise Refused("Invalid excluded UIDs.")


class LinuxHost:
    """All privileged paths are below root-owned directories. User home writes run as the bot."""

    def __init__(self, svc):
        self.svc = svc
        try:
            self.policy = tomllib.loads((BASE / "base.toml").read_text())
        except FileNotFoundError:
            raise Refused("Install the sandbox base first.") from None
        if self.policy["schema"] != 1:
            raise Refused("Unknown sandbox base version.")

    def run(self, *argv, user=None):
        result = self.svc.runner.run(list(argv), user=user, timeout=60)
        if result["exit"]:
            raise Refused(f"Host step failed: {Path(argv[0]).name}. Check the host service log.")

    def run_optional(self, *argv):
        return self.svc.runner.run(list(argv), timeout=60)

    def available(self, uid, name):
        try:
            pwd.getpwuid(uid)
            return False
        except KeyError:
            pass
        try:
            grp.getgrgid(uid)
            return False
        except KeyError:
            pass
        # System-wide name and home collisions are also checked before account creation.
        return not (HOMES / name).exists()

    def port_free(self, port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                return False
        return True

    @staticmethod
    def identity(row):
        name = row["name"]
        try:
            account = pwd.getpwnam(name)
        except KeyError:
            return None
        if (account.pw_uid, account.pw_dir, account.pw_gecos) != (
            row["uid"], str(HOMES / name), "homebase-" + row["generation"]
        ):
            raise Refused("Unix identity differs from the ownership journal. Owner review required.")
        return account

    def create(self, row, req):
        name, unit = row["name"], row["instance"]
        folder = BASE / "instances" / unit
        folder.mkdir(mode=0o755, exist_ok=True)
        # approverd has umask 077. The proxy and target account must be able to traverse this directory.
        folder.chmod(0o755)
        self.write_policy(row, "protected")
        proxy = ("allow = " + json.dumps(self.policy["allow"]) + "\ndeny = " + json.dumps(self.policy["deny"]) +
                 "\nhub_socket = " + json.dumps(self.policy["hub_socket"]) +
                 '\nlog = "/var/log/homebase-egress/connections.jsonl"' +
                 f"\n[agents]\n{json.dumps(req['profile'])} = {row['port']}\n")
        (folder / "proxy.toml").write_text(proxy)
        (folder / "proxy.toml").chmod(0o644)
        proxy_url = f"http://127.0.0.1:{row['port']}"
        home = HOMES / name
        (folder / "environment").write_text(
            f"HOME={home}\nPATH={home}/.local/bin:/usr/local/bin:/usr/bin:/bin\n" +
            "".join(f"{k}={proxy_url}\n" for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")) +
            "NO_PROXY=127.0.0.1,localhost\nno_proxy=127.0.0.1,localhost\n")
        if self.identity(row) is None:
            if not self.available(row["uid"], name) or home.is_symlink():
                raise Refused("Account or home collision.")
            try:
                grp.getgrnam(name)
            except KeyError:
                pass
            else:
                raise Refused("Private group name already exists.")
            self.run("useradd", "--uid", str(row["uid"]), "--user-group", "--groups", self.policy["group"],
                     "--home-dir", str(home), "--create-home", "--shell", "/usr/sbin/nologin",
                     "--comment", "homebase-" + row["generation"], name)
        account = self.identity(row)
        if account is None:
            raise Refused("Account creation could not be verified.")
        # The new account is locked and has no login shell. Install enforcement before its first process.
        for service in ("policy", "proxy"):
            self.run("systemctl", "enable", "--now", f"homebase-bot-{service}@{unit}.service")
            self.run("systemctl", "is-active", "--quiet", f"homebase-bot-{service}@{unit}.service")
        # Temporary payload in root-owned storage; readable only by the new account's private group.
        payload = folder / "enrollment.json"
        payload.write_text(json.dumps({"uid": row["uid"], "profile": req["profile"], "handle": req["profile"],
                                      "mode": req["mode"], "adapter": req["adapter"], "text": req["context"]}))
        os.chown(payload, 0, account.pw_gid)
        payload.chmod(0o640)
        try:
            self.run("/usr/bin/python3", "-I", RUNNER, "--install", str(payload), user=name)
        finally:
            payload.unlink(missing_ok=True)

    def runner(self, row, start):
        if self.identity(row) is None:
            raise Refused("Sandbox account is missing.")
        instance = row["instance"]
        unit = f"homebase-bot@{instance}.service"
        if not start:
            self.run_optional("systemctl", "stop", f"homebase-bot-session-{instance}.service")
        if row["mode"] == "always-on":
            self.run("systemctl", "enable" if start else "disable", "--now", unit)
        else:
            self.run("systemctl", "start" if start else "stop", unit)

    def halt(self, row):
        """Fail closed when firewall enforcement or re-lock cannot be verified: stop all bot execution."""
        unit = row["instance"]
        self.run_optional("systemctl", "stop", f"homebase-bot-session-{unit}.service")
        self.run_optional("systemctl", "stop", f"homebase-bot@{unit}.service")
        self.run_optional("systemctl", "stop", f"homebase-bot-proxy@{unit}.service")

    def write_policy(self, row, mode, filename="policy.nft"):
        uid, port, unit = row["uid"], row["port"], row["instance"]
        if mode not in {"protected", "internet", "open"}:
            raise Refused("Invalid network policy mode.")
        # Mark explicitly permitted packets so the base table (priority 0) drops unmarked UID traffic
        # automatically if this per-bot table disappears.
        tail = []
        if mode == "protected":
            tail.append(f"meta skuid {uid} counter drop")
        elif mode == "internet":
            for dns in self.policy.get("dns", []):
                family = "ip6" if ":" in dns else "ip"
                tail.append(f"meta skuid {uid} {family} daddr {dns} udp dport 53 meta mark set {ALLOW_MARK} accept")
                tail.append(f"meta skuid {uid} {family} daddr {dns} tcp dport 53 meta mark set {ALLOW_MARK} accept")
            # Drop all host-local routes (including any globally routable IPv4/IPv6 assigned to this host).
            tail.append(f'meta skuid {uid} oifname "lo" counter drop')
            tail.append(f"meta skuid {uid} fib daddr type {LOCAL_FIB} counter drop")
            tail.append(f"meta skuid {uid} ip daddr != {PRIVATE4} meta mark set {ALLOW_MARK} accept")
            tail.append(f"meta skuid {uid} ip6 daddr != {PRIVATE6} meta mark set {ALLOW_MARK} accept")
            tail.append(f"meta skuid {uid} counter drop")
        elif mode == "open":
            tail.append(f"meta skuid {uid} meta mark set {ALLOW_MARK} accept")
        tail_block = "".join(f"  {line}\n" for line in tail)
        rules = f"""table inet {unit}
delete table inet {unit}
table inet {unit} {{
 chain outbound {{
  type filter hook output priority -5; policy accept;
  ip saddr 127.0.0.1 tcp sport {port} meta skuid != {self.policy["proxy_uid"]} reject
  meta skuid {uid} ip daddr 127.0.0.1 tcp dport {port} meta mark set {ALLOW_MARK} counter accept
  ip daddr 127.0.0.1 tcp dport {port} reject
{tail_block} }}
}}
"""
        file = BASE / "instances" / unit / filename
        temp = file.with_suffix(".new")
        temp.write_text(rules)
        temp.replace(file)

    def network(self, row, mode):
        # The boot unit always loads the protected baseline. Exceptions are reconciled
        # from the root journal after a fresh expiry check, including after reboot.
        self.write_policy(row, mode, "effective.nft")
        self.run("nft", "-f", str(BASE / "instances" / row["instance"] / "effective.nft"))

    def remove(self, row):
        name, unit = row["name"], row["instance"]
        account = self.identity(row)
        self.run_optional("systemctl", "stop", f"homebase-bot-session-{unit}.service")
        self.run("systemctl", "disable", "--now", f"homebase-bot@{unit}.service")
        if account:
            # userdel refuses a busy UID. Check the journal again before removing its home.
            try:
                info = (HOMES / name).lstat()
            except FileNotFoundError:
                raise Refused("Account home is missing. Owner review required.") from None
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != row["uid"]:
                raise Refused("Home directory ownership changed.")
            self.run("userdel", "--remove", name)
        if (HOMES / name).exists() or (HOMES / name).is_symlink():
            raise Refused("Account home still present. Owner review required.")
        for service in ("proxy", "policy"):
            self.run("systemctl", "disable", "--now", f"homebase-bot-{service}@{unit}.service")
        folder = BASE / "instances" / unit
        if folder.is_symlink():
            raise Refused("Instance configuration path is a symlink.")
        if folder.exists():
            if folder.lstat().st_uid != 0:
                raise Refused("Instance configuration ownership changed.")
            shutil.rmtree(folder)  # root-owned configuration only, below the base's private administration tree


def schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS managed_bots (
        generation TEXT PRIMARY KEY, profile TEXT UNIQUE, digest TEXT NOT NULL, instance TEXT UNIQUE NOT NULL,
        name TEXT UNIQUE NOT NULL, uid INTEGER UNIQUE NOT NULL, port INTEGER UNIQUE NOT NULL, state TEXT NOT NULL, mode TEXT NOT NULL,
        adapter TEXT NOT NULL DEFAULT '',
        network TEXT NOT NULL DEFAULT 'protected', expires REAL, revision INTEGER NOT NULL DEFAULT 0,
        verified_network TEXT NOT NULL DEFAULT 'unknown', verified_at REAL, enforcement_error TEXT)""")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(managed_bots)")}
    if "adapter" not in cols:
        conn.execute("ALTER TABLE managed_bots ADD COLUMN adapter TEXT NOT NULL DEFAULT ''")
    if "verified_network" not in cols:
        conn.execute("ALTER TABLE managed_bots ADD COLUMN verified_network TEXT NOT NULL DEFAULT 'unknown'")
    if "verified_at" not in cols:
        conn.execute("ALTER TABLE managed_bots ADD COLUMN verified_at REAL")
    if "enforcement_error" not in cols:
        conn.execute("ALTER TABLE managed_bots ADD COLUMN enforcement_error TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS managed_bot_meta (
        key TEXT PRIMARY KEY, value INTEGER NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS bot_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, caller INTEGER NOT NULL, op TEXT NOT NULL,
        generation TEXT, profile TEXT, detail TEXT NOT NULL, outcome TEXT NOT NULL)""")


def record_audit(svc, caller, op, generation, profile, detail, outcome):
    """Append a root-owned audit entry for bot lifecycle and firewall changes (never codes or context)."""
    safe = {k: v for k, v in detail.items() if k not in {"code", "context"}}
    svc.db.execute(
        "INSERT INTO bot_audit(at, caller, op, generation, profile, detail, outcome) VALUES(?,?,?,?,?,?,?)",
        (svc.clock(), caller, op, generation, profile, json.dumps(safe, sort_keys=True), outcome),
    )


def audit_entries(conn, limit=50):
    schema(conn)
    return [dict(r) for r in conn.execute("SELECT * FROM bot_audit ORDER BY id DESC LIMIT ?", (int(limit),))]


@contextlib.contextmanager
def _base_lock():
    """Synchronize bot account mutations with bot_base.py's directory lock on STATE_DIR."""
    if not STATE_DIR.is_dir() or STATE_DIR.is_symlink():
        yield
        return
    fd = os.open(STATE_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("Sandbox base installation or removal is in progress; retry shortly.") from None
        yield
    finally:
        os.close(fd)


def operation(svc, caller, req, host=None):
    if not svc.is_jak(caller):
        raise Refused("Only the local setup owner may manage bot accounts.")
    generation = req.get("generation")
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise Refused("Invalid enrollment generation.")
    with _base_lock():
        return _operation_locked(svc, caller, req, generation, host)


def _operation_locked(svc, caller, req, generation, host=None):
    conn = svc.db
    schema(conn)
    row = conn.execute("SELECT * FROM managed_bots WHERE generation=?", (generation,)).fetchone()
    if req["op"] == "bot_policy_status":
        if not row:
            raise Refused("Unknown managed bot.")
        return {
            "network": row["network"],
            "desired": row["network"],
            "verified_network": row["verified_network"],
            "verified_at": row["verified_at"],
            "enforcement_error": row["enforcement_error"],
            "verified": row["verified_network"] == row["network"] and row["enforcement_error"] is None,
            "expires": row["expires"],
            "revision": row["revision"],
        }
    host = host or LinuxHost(svc)
    if req["op"] == "bot_remove":
        if set(req) != {"op", "generation"}:
            raise Refused("Unexpected removal fields.")
        if row:
            conn.execute(
                "UPDATE managed_bots SET state='removing',network='protected',expires=NULL,revision=revision+1 WHERE generation=?",
                (generation,),
            )
            row = conn.execute("SELECT * FROM managed_bots WHERE generation=?", (generation,)).fetchone()
            try:
                try:
                    host.network(row, "protected")
                    conn.execute(
                        "UPDATE managed_bots SET verified_network='protected',verified_at=?,enforcement_error=NULL WHERE generation=?",
                        (svc.clock(), generation),
                    )
                except FileNotFoundError:
                    pass
                except Exception as net_exc:
                    conn.execute(
                        "UPDATE managed_bots SET verified_network='error',enforcement_error=? WHERE generation=?",
                        (str(net_exc), generation),
                    )
                    if hasattr(host, "halt"):
                        host.halt(row)
                    raise
                host.remove(row)
            except Exception as exc:
                record_audit(svc, caller, "bot_remove", generation, row["profile"], {"uid": row["uid"]}, f"error: {type(exc).__name__}")
                raise
            conn.execute("DELETE FROM managed_bots WHERE generation=?", (generation,))
            record_audit(svc, caller, "bot_remove", generation, row["profile"], {"uid": row["uid"]}, "ok")
        return {"removed": True}
    if req["op"] in {"bot_start", "bot_stop"}:
        if not row or row["state"] != "ready" or set(req) != {"op", "generation"}:
            raise Refused("Unknown or inactive enrollment.")
        try:
            host.runner(row, req["op"] == "bot_start")
        except Exception as exc:
            record_audit(svc, caller, req["op"], generation, row["profile"], {"mode": row["mode"]}, f"error: {type(exc).__name__}")
            raise
        record_audit(svc, caller, req["op"], generation, row["profile"], {"mode": row["mode"]}, "ok")
        return {"ok": True}
    if req["op"] == "bot_network":
        if not row or row["state"] != "ready":
            raise Refused("Unknown managed bot.")
        return change_network(svc, caller, row, req, host)
    validate(req)
    digest_req = {k: v for k, v in req.items() if k != "exclude_uids"}
    digest = hashlib.sha256(json.dumps(digest_req, sort_keys=True).encode()).hexdigest()
    if row and (row["digest"] != digest or row["state"] == "removing"):
        raise Refused("Changed or withdrawing enrollment.")
    if row and row["state"] == "ready":
        return {"uid": row["uid"]}
    if row is None:
        unit = "hb" + secrets.token_hex(9)
        name = "agent-" + unit
        occupied = {r[0] for r in conn.execute("SELECT uid FROM managed_bots")} | set(req.get("exclude_uids") or ())
        cursor_row = conn.execute("SELECT value FROM managed_bot_meta WHERE key='next_idx'").fetchone()
        start_idx = int(cursor_row[0]) % 8000 if cursor_row else 0
        # Reserve a UID and a loopback listener together from a monotonic cursor so deleted IDs aren't immediately recycled.
        for offset in range(8000):
            idx = (start_idx + offset) % 8000
            uid, port = 41000 + idx, 11000 + idx
            if uid not in occupied and uid not in svc.cfg.agents and host.available(uid, name) and host.port_free(port):
                break
        else:
            raise Refused("No free managed bot identity.")
        try:
            conn.execute("""INSERT INTO managed_bots(generation,profile,digest,instance,name,uid,port,state,mode,adapter)
                            VALUES(?,?,?,?,?,?,?,'creating',?,?)""",
                         (generation, req["profile"], digest, unit, name, uid, port, req["mode"], req["adapter"]))
        except sqlite3.IntegrityError:
            raise Refused("An enrollment already owns this profile.") from None
        conn.execute(
            "INSERT INTO managed_bot_meta(key, value) VALUES('next_idx', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ((idx + 1) % 8000,),
        )
        row = conn.execute("SELECT * FROM managed_bots WHERE generation=?", (generation,)).fetchone()
    else:
        if row["uid"] in set(req.get("exclude_uids") or ()):
            raise Refused("Reserved UID conflicts with an existing MCP profile.")
        if not row["adapter"]:
            conn.execute("UPDATE managed_bots SET adapter=? WHERE generation=?", (req["adapter"], generation))
            row = conn.execute("SELECT * FROM managed_bots WHERE generation=?", (generation,)).fetchone()
    try:
        host.create(row, req)
    except Exception as exc:
        record_audit(svc, caller, "bot_create", generation, row["profile"],
                     {"adapter": req["adapter"], "mode": req["mode"], "uid": row["uid"]}, f"error: {type(exc).__name__}")
        raise
    conn.execute(
        "UPDATE managed_bots SET state='ready',verified_network='protected',verified_at=?,enforcement_error=NULL WHERE generation=?",
        (svc.clock(), generation),
    )
    record_audit(svc, caller, "bot_create", generation, row["profile"],
                 {"adapter": req["adapter"], "mode": req["mode"], "uid": row["uid"]}, "ok")
    return {"uid": row["uid"]}


def change_network(svc, caller, row, req, host):
    if set(req) - {"op", "generation", "revision", "choice", "minutes", "scope", "code"}:
        raise Refused("Unexpected network policy fields.")
    choice = req.get("choice")
    if choice not in {"restore", "timed", "permanent"} or type(req.get("revision")) is not int or req["revision"] != row["revision"]:
        raise Refused("Invalid choice or stale policy revision.")
    expires = None
    if choice == "timed":
        minutes = req.get("minutes", 15)
        if type(minutes) is not int or not 1 <= minutes <= 1440:
            raise Refused("Timed exceptions must last 1–1440 minutes.")
        expires = svc.clock() + minutes * 60
    elif "minutes" in req:
        raise Refused("Only timed exceptions take a duration.")
    if choice == "restore":
        if "scope" in req or "code" in req:
            raise Refused("Restore does not take a network scope or code.")
        mode = "protected"
    else:
        scope = req.get("scope", "internet")
        if scope not in {"internet", "open"}:
            raise Refused("Network scope must be internet or open.")
        mode = scope
    detail = {"before": row["network"], "after": mode, "choice": choice, "revision": row["revision"] + 1, "expires": expires}
    if mode != "protected":
        from approverd.core import DIGITS
        code = req.get("code", "")
        if not isinstance(code, str) or not re.fullmatch(rf"[0-9]{{{DIGITS}}}", code):
            record_audit(svc, caller, "bot_network", row["generation"], row["profile"], detail, "refused: invalid code format")
            raise Refused("Enter a fresh authenticator code.")
        try:
            svc.check_guard_code(code)
        except Refused as exc:
            record_audit(svc, caller, "bot_network", row["generation"], row["profile"], detail, f"refused: {exc}")
            raise
    # Persist the intended policy/expiry before changing the firewall, keeping verified_network separate.
    svc.db.execute("UPDATE managed_bots SET network=?,expires=?,revision=revision+1 WHERE generation=?",
                   (mode, expires, row["generation"]))
    try:
        host.network(row, mode)
    except Exception as exc:
        svc.db.execute(
            "UPDATE managed_bots SET network='protected',expires=NULL,enforcement_error=? WHERE generation=?",
            (str(exc), row["generation"]),
        )
        try:
            host.network(row, "protected")
        except Exception as relock_exc:
            svc.db.execute(
                "UPDATE managed_bots SET verified_network='error',enforcement_error=? WHERE generation=?",
                (str(relock_exc), row["generation"]),
            )
            if hasattr(host, "halt"):
                host.halt(row)
            record_audit(svc, caller, "bot_network", row["generation"], row["profile"], detail,
                         f"error: relock failed ({type(relock_exc).__name__}); bot halted")
            raise
        svc.db.execute(
            "UPDATE managed_bots SET verified_network='protected',verified_at=?,enforcement_error=NULL WHERE generation=?",
            (svc.clock(), row["generation"]),
        )
        record_audit(svc, caller, "bot_network", row["generation"], row["profile"], detail, f"error: {type(exc).__name__}")
        raise
    svc.db.execute(
        "UPDATE managed_bots SET verified_network=?,verified_at=?,enforcement_error=NULL WHERE generation=?",
        (mode, svc.clock(), row["generation"]),
    )
    record_audit(svc, caller, "bot_network", row["generation"], row["profile"], detail, "ok")
    return {"revision": row["revision"] + 1, "choice": choice, "mode": mode, "verified_network": mode, "expires": expires}


def reconcile(svc, host=None):
    schema(svc.db)
    rows = svc.db.execute("SELECT * FROM managed_bots WHERE state IN ('ready', 'removing')").fetchall()
    if not rows:
        return []
    host = host or LinuxHost(svc)
    errors = []
    for row in rows:
        desired = "protected" if row["state"] != "ready" else row["network"]
        changed_reason = None
        if row["state"] != "ready" and (row["network"] != "protected" or row["expires"] is not None):
            svc.db.execute(
                "UPDATE managed_bots SET network='protected',expires=NULL,revision=revision+1 WHERE generation=?",
                (row["generation"],),
            )
            changed_reason = "removing"
        elif desired != "protected" and row["expires"] is not None and row["expires"] <= svc.clock():
            svc.db.execute(
                "UPDATE managed_bots SET network='protected',expires=NULL,revision=revision+1 WHERE generation=?",
                (row["generation"],),
            )
            desired = "protected"
            changed_reason = "expired"
        try:
            host.network(row, desired)
        except Exception as exc:
            svc.db.execute(
                "UPDATE managed_bots SET verified_network='error',enforcement_error=? WHERE generation=?",
                (str(exc), row["generation"]),
            )
            if hasattr(host, "halt"):
                host.halt(row)
            record_audit(svc, 0, "bot_expire", row["generation"], row["profile"],
                         {"before": row["network"], "after": desired}, f"error: {type(exc).__name__}; bot halted")
            errors.append((row["profile"], str(exc)))
        else:
            svc.db.execute(
                "UPDATE managed_bots SET verified_network=?,verified_at=?,enforcement_error=NULL WHERE generation=?",
                (desired, svc.clock(), row["generation"]),
            )
            if changed_reason:
                record_audit(svc, 0, "bot_expire", row["generation"], row["profile"],
                             {"before": row["network"], "after": desired, "reason": changed_reason}, "ok")
    return errors
