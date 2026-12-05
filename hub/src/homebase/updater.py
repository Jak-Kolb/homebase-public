"""homebase update and homebase autoupdate: keep a git-clone install current.

    homebase update              update to the newest release (asks first)
    homebase update --yes        update without asking
    homebase update --check      only say whether an update is available (records it for the notice)
    homebase update --rollback   go back to the version before the last update, and its database
    homebase autoupdate off|notify|on|status

Releases are version tags (v1.2.3) on the clone's origin. Tags are what the maintainer marks as
ready, so a half-finished commit on main never reaches anyone's machine. HOMEBASE_UPDATE_CHANNEL=main
follows every commit on main instead.

An update: stops the homebase user service if it runs, backs up the database into
<data>/backups, fast-forwards the clone (never a merge; local commits or edits to tracked files
stop it), runs `uv sync`, applies schema migrations, starts the service and checks /health. If any
step fails, the code, the dependencies and the database go back to how they were, and the service
is started again. The data folder and .env are never touched except for that backup and restore.

Auto-update is off unless the owner turns it on: `notify` checks once a day and shows "new version
available" in `homebase doctor` and on the owner's home page; `on` also installs it. Both are a
systemd user timer that `homebase autoupdate off` removes.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

CHANNELS = ("tags", "main")
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
STATUS_FILE = "update-status.json"
KEEP_BACKUPS = 5
TIMER_NAME = "homebase-update"


class UpdateError(Exception):
    pass


# ---------------------------------------------------------------------------- git


def git(root: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=300)
    if done.returncode != 0:
        raise UpdateError(f"git {' '.join(args)}: {(done.stderr or done.stdout).strip()}")
    return done.stdout.strip()


def is_ancestor(root: Path, older: str, newer: str) -> bool:
    return subprocess.run(["git", "-C", str(root), "merge-base", "--is-ancestor", older, newer],
                          capture_output=True, timeout=60).returncode == 0


def find_clone(repo_root: Path) -> Path:
    """The clone's top folder (repo_root is its hub/). Refuses installs that are not a git clone."""
    if os.environ.get("HOMEBASE_CONTAINER") == "1":
        raise UpdateError("This runs inside Docker. On the host, from the clone: "
                          "git pull && docker compose -f deploy/docker-compose.yml up -d --build")
    root = repo_root.parent
    if not (root / ".git").exists():
        raise UpdateError(f"{root} is not a git clone (installed from an archive or by a deploy tool). "
                          "Update it the way it was installed.")
    return root


def newest(root: Path, channel: str) -> tuple[str, str] | None:
    """Fetch, then return (commit, label) of the newest release on the channel, or None."""
    if channel not in CHANNELS:
        raise UpdateError(f"unknown update channel {channel!r}; use one of: {', '.join(CHANNELS)}")
    if channel == "main":
        git(root, "fetch", "--quiet", "--tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
        sha = git(root, "rev-parse", "refs/remotes/origin/main")
        return sha, f"main ({sha[:7]})"
    git(root, "fetch", "--quiet", "--tags", "--force", "origin")
    tags = [t for t in git(root, "tag", "--list", "v*").split() if TAG_RE.match(t)]
    if not tags:
        return None
    best = max(tags, key=lambda t: tuple(int(n) for n in TAG_RE.match(t).groups()))
    return git(root, "rev-parse", f"{best}^{{commit}}"), best


def current_label(root: Path) -> str:
    try:
        return git(root, "describe", "--tags", "--always", "--dirty")
    except UpdateError:
        return git(root, "rev-parse", "--short", "HEAD")


# ---------------------------------------------------------------------------- status file (the notice)


def status_path(data_dir: Path) -> Path:
    return data_dir / STATUS_FILE


def read_status(data_dir: Path) -> dict:
    try:
        return json.loads(status_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_status(data_dir: Path, **changes) -> dict:
    status = {**read_status(data_dir), **changes}
    data_dir.mkdir(parents=True, exist_ok=True)
    tmp = status_path(data_dir).with_suffix(".tmp")
    tmp.write_text(json.dumps(status, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(status_path(data_dir))
    return status


def notice(data_dir: Path) -> str:
    """One plain sentence for the owner, or '' when there is nothing to say."""
    status = read_status(data_dir)
    if status.get("last_error"):
        return f"The last update failed and was rolled back: {status['last_error']}"
    if status.get("available"):
        return f"homebase {status.get('latest_label', 'update')} is available. Run: homebase update"
    return ""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------- database backup


def backup_db(db_path: Path, data_dir: Path, tag: str) -> Path | None:
    if not db_path.exists():
        return None
    folder = data_dir / "backups"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = folder / f"hub-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{tag}.db"
    src, dst = sqlite3.connect(db_path), sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    dest.chmod(0o600)
    for old in sorted(folder.glob("hub-*.db"))[:-KEEP_BACKUPS]:
        old.unlink(missing_ok=True)
    return dest


def restore_db(backup: Path, db_path: Path) -> None:
    src, dst = sqlite3.connect(backup), sqlite3.connect(db_path)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


# ---------------------------------------------------------------------------- the machine


def uv_path() -> str:
    found = os.environ.get("HOMEBASE_UV") or shutil.which("uv")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "uv"
    if fallback.exists():
        return str(fallback)
    raise UpdateError("uv not found; install it (https://docs.astral.sh/uv/) or set HOMEBASE_UV")


def _run(argv: list[str], cwd: Path, env: dict | None = None, timeout: int = 900) -> None:
    done = subprocess.run(argv, cwd=cwd, env={**os.environ, **(env or {})}, capture_output=True, text=True,
                          timeout=timeout)
    if done.returncode != 0:
        tail = "\n".join((done.stderr or done.stdout).strip().splitlines()[-5:])
        raise UpdateError(f"{' '.join(argv[:3])} failed: {tail}")


def _systemctl(*args: str) -> int:
    if not shutil.which("systemctl"):
        return 1
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, timeout=120).returncode


@dataclass
class Machine:
    """The side effects of an update, swappable in tests."""

    root: Path
    unit: str = "homebase.service"
    health_url: str = "http://127.0.0.1:8080/health"
    sync: Callable[[], None] = None  # type: ignore[assignment]
    migrate: Callable[[], None] = None  # type: ignore[assignment]
    unit_active: Callable[[], bool] = None  # type: ignore[assignment]
    stop: Callable[[], None] = None  # type: ignore[assignment]
    start: Callable[[], None] = None  # type: ignore[assignment]
    healthy: Callable[[], bool] = None  # type: ignore[assignment]
    say: Callable[[str], None] = print
    log: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        hub = self.root / "hub"
        env = {"HOMEBASE_ENV_FILE": str(self.root / ".env")} if (self.root / ".env").exists() else {}
        self.sync = self.sync or (lambda: _run([uv_path(), "sync", "--frozen", "--quiet"], hub))
        self.migrate = self.migrate or (lambda: _run(
            [str(hub / ".venv" / "bin" / "python"), "-m", "homebase.updater", "migrate"], hub, env))
        self.unit_active = self.unit_active or (lambda: _systemctl("is-active", "--quiet", self.unit) == 0)
        self.stop = self.stop or (lambda: self._check(_systemctl("stop", self.unit), "stop"))
        self.start = self.start or (lambda: self._check(_systemctl("start", self.unit), "start"))
        self.healthy = self.healthy or self._probe

    def _check(self, code: int, what: str) -> None:
        if code != 0:
            raise UpdateError(f"systemctl --user {what} {self.unit} failed")

    def _probe(self, wait: float = 45) -> bool:
        end = time.monotonic() + wait
        while time.monotonic() < end:
            try:
                with urllib.request.urlopen(self.health_url, timeout=3) as resp:
                    if resp.status == 200:
                        return True
            except OSError:
                pass
            time.sleep(1.5)
        return False


def machine_for(cfg, root: Path, **overrides) -> Machine:
    host = cfg.bind_host if cfg.bind_host not in ("0.0.0.0", "::", "") else "127.0.0.1"
    host = f"[{host}]" if ":" in host else host
    return Machine(root=root, unit=os.environ.get("HOMEBASE_UNIT", "homebase.service"),
                   health_url=f"http://{host}:{cfg.bind_port}/health", **overrides)


@contextmanager
def update_lock(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    with open(data_dir / ".update.lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError("another update is already running") from None
        yield


# ---------------------------------------------------------------------------- check, update, rollback


def check(root: Path, data_dir: Path, channel: str) -> dict:
    found = newest(root, channel)
    head = git(root, "rev-parse", "HEAD")
    status = {"checked_at": now_iso(), "channel": channel, "current": head, "current_label": current_label(root),
              "available": False, "latest": None, "latest_label": None, "note": ""}
    if found is None:
        status["note"] = "no releases yet (no v* tags on origin)"
    else:
        target, label = found
        status.update(latest=target, latest_label=label)
        if target == head or is_ancestor(root, target, head):
            status["note"] = "up to date"
        elif is_ancestor(root, head, target):
            status["available"] = True
        else:
            status["note"] = "this clone has its own commits, so it can't fast-forward to the release"
    return write_status(data_dir, **status)


def _move_to(root: Path, commit: str, branch: str) -> None:
    if branch:
        git(root, "merge", "--ff-only", "--quiet", commit)
    else:
        git(root, "checkout", "--quiet", "--detach", commit)


def _move_back(root: Path, commit: str, branch: str) -> None:
    if branch:
        git(root, "reset", "--quiet", "--keep", commit)
    else:
        git(root, "checkout", "--quiet", "--detach", commit)


def _clean_or_refuse(root: Path) -> None:
    changed = git(root, "status", "--porcelain", "--untracked-files=no")
    if changed:
        raise UpdateError("tracked files have local changes, so updating could overwrite them:\n" + changed +
                          "\nCommit or stash them (git stash), then run homebase update again.")


def _restore(m: Machine, prev: str, branch: str, backup: Path | None, db_path: Path, was_running: bool) -> list[str]:
    """Put code, dependencies and database back; returns what could not be restored."""
    problems = []
    try:
        if m.unit_active():
            m.stop()
    except UpdateError as exc:
        problems.append(str(exc))
    for step, action in (("code", lambda: _move_back(m.root, prev, branch)), ("dependencies", m.sync),
                         ("database", lambda: backup and restore_db(backup, db_path))):
        try:
            action()
        except (UpdateError, OSError, sqlite3.Error) as exc:
            problems.append(f"{step}: {exc}")
    if was_running:
        try:
            m.start()
            if not m.healthy():
                problems.append("the previous version did not answer /health after restoring")
        except UpdateError as exc:
            problems.append(str(exc))
    return problems


def update(m: Machine, data_dir: Path, db_path: Path, channel: str, *, ask: Callable[[str], bool] | None = None) -> int:
    root = m.root
    with update_lock(data_dir):
        _clean_or_refuse(root)
        status = check(root, data_dir, channel)
        if not status["available"]:
            m.say(f"homebase {status['current_label']}: {status['note']}.")
            return 0
        prev, target, label = status["current"], status["latest"], status["latest_label"]
        branch = subprocess.run(["git", "-C", str(root), "symbolic-ref", "-q", "--short", "HEAD"],
                                capture_output=True, text=True).stdout.strip()
        m.say(f"Update homebase {status['current_label']} -> {label} ({channel} channel).")
        if ask and not ask(f"Update to {label}? The database is backed up first. [y/N] "):
            m.say("Not updated.")
            return 1
        was_running = m.unit_active()
        backup = None
        try:
            if was_running:
                m.say(f"stopping {m.unit}")
                m.stop()
            backup = backup_db(db_path, data_dir, prev[:7])
            if backup:
                m.say(f"database backed up to {backup}")
            m.say(f"moving the clone to {label}")
            _move_to(root, target, branch)
            m.say("updating dependencies (uv sync)")
            m.sync()
            m.say("applying database migrations")
            m.migrate()
            if was_running:
                m.say(f"starting {m.unit}")
                m.start()
                if not m.healthy():
                    raise UpdateError(f"{m.unit} did not answer {m.health_url} after the update")
        except (UpdateError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            m.say(f"update failed: {exc}\nrolling back to {status['current_label']}")
            problems = _restore(m, prev, branch, backup, db_path, was_running)
            write_status(data_dir, last_error=f"{label}: {exc}", failed_at=now_iso())
            if problems:
                m.say("ROLLBACK INCOMPLETE: " + "; ".join(problems) +
                      (f"\nThe database backup is {backup}." if backup else ""))
                return 2
            m.say(f"rolled back; homebase is at {status['current_label']} again.")
            return 1
        write_status(data_dir, available=False, last_error="", current=target, current_label=current_label(root),
                     updated_at=now_iso(), previous={"commit": prev, "branch": branch,
                                                    "backup": str(backup) if backup else ""})
        if was_running:
            m.say(f"homebase is now {label} and healthy.")
        else:
            m.say(f"homebase is now {label}. Restart it to use the new version (it was not running as {m.unit}).")
        return 0


def rollback(m: Machine, data_dir: Path, db_path: Path) -> int:
    with update_lock(data_dir):
        prev = read_status(data_dir).get("previous") or {}
        if not prev.get("commit"):
            raise UpdateError("no previous version recorded; nothing to roll back to")
        _clean_or_refuse(m.root)
        was_running = m.unit_active()
        backup = Path(prev["backup"]) if prev.get("backup") else None
        if backup and not backup.exists():
            raise UpdateError(f"the database backup {backup} is gone; not rolling back")
        m.say(f"rolling back to {prev['commit'][:7]}" + (f" and the database from {backup}" if backup else ""))
        problems = _restore(m, prev["commit"], prev.get("branch", ""), backup, db_path, was_running)
        if problems:
            m.say("ROLLBACK INCOMPLETE: " + "; ".join(problems))
            return 2
        write_status(data_dir, previous={}, current=prev["commit"], current_label=current_label(m.root),
                     last_error="")
        m.say(f"homebase is at {current_label(m.root)} again.")
        return 0


# ---------------------------------------------------------------------------- autoupdate timer


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "systemd" / "user"


def timer_units(root: Path, mode: str, uv: str) -> dict[str, str]:
    args = "update --auto" if mode == "on" else "update --check --quiet"
    what = "install the newest homebase release" if mode == "on" else "check for a new homebase release"
    service = f"""# Written by `homebase autoupdate {mode}`; `homebase autoupdate off` removes it.
[Unit]
Description=homebase: {what}
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory={root}/hub
Environment=HOMEBASE_ENV_FILE={root}/.env
Environment=HOMEBASE_UV={uv}
ExecStart={root}/hub/.venv/bin/python -m homebase {args}
"""
    timer = f"""# Written by `homebase autoupdate {mode}`; `homebase autoupdate off` removes it.
[Unit]
Description=homebase: daily {'update' if mode == 'on' else 'update check'}

[Timer]
OnCalendar=daily
RandomizedDelaySec=2h
Persistent=true

[Install]
WantedBy=timers.target
"""
    return {f"{TIMER_NAME}.service": service, f"{TIMER_NAME}.timer": timer}


def autoupdate_mode(folder: Path | None = None) -> str:
    service = (folder or unit_dir()) / f"{TIMER_NAME}.service"
    try:
        text = service.read_text(encoding="utf-8")
    except OSError:
        return "off"
    return "on" if "update --auto" in text else "notify"


def autoupdate(root: Path, mode: str, *, systemctl: Callable[..., int] = _systemctl, folder: Path | None = None,
               say: Callable[[str], None] = print) -> int:
    folder = folder or unit_dir()
    if mode == "status":
        say(f"auto-update: {autoupdate_mode(folder)}")
        return 0
    if mode == "off":
        systemctl("disable", "--now", f"{TIMER_NAME}.timer")
        for name in timer_units(root, "notify", "uv"):
            (folder / name).unlink(missing_ok=True)
        systemctl("daemon-reload")
        say("auto-update: off")
        return 0
    if systemctl("show-environment") != 0:  # no systemd user manager here: write nothing
        raise UpdateError("auto-update needs systemd user services; without them, run `homebase update` "
                          "yourself or from cron")
    folder.mkdir(parents=True, exist_ok=True)
    units = timer_units(root, mode, uv_path())
    for name, text in units.items():
        (folder / name).write_text(text, encoding="utf-8")
    if systemctl("daemon-reload") != 0 or systemctl("enable", "--now", f"{TIMER_NAME}.timer") != 0:
        for name in units:
            (folder / name).unlink(missing_ok=True)
        systemctl("daemon-reload")
        raise UpdateError(f"could not enable {TIMER_NAME}.timer (systemctl --user enable --now {TIMER_NAME}.timer)")
    say(f"auto-update: {mode} (daily). "
        + ("New releases install themselves, with the same backup and rollback as homebase update."
           if mode == "on" else "You'll see new releases in homebase doctor and on your home page."))
    say("To keep it running while you're logged out: loginctl enable-linger $USER")
    return 0


# ---------------------------------------------------------------------------- command line


def _load():
    import homebase
    from homebase import envfile
    from homebase.config import Config

    envfile.load()
    homebase._accept_legacy_env()
    return Config.from_env()


def migrate_main() -> int:
    """Run by the new code after an update: open the database and the board store the way the hub
    does at startup, so their migrations (including the board's, which use the mention roster) run
    while the pre-update backup can still undo them."""
    from homebase import board as board_mod
    from homebase.db import Database

    cfg = _load()
    if cfg.db_path.exists():
        board_mod.set_owner(cfg.owner_handle)
        db = Database(cfg.db_path)
        try:
            board_mod.BoardStore(db)
        finally:
            db.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["autoupdate"]:
        parser = argparse.ArgumentParser(prog="homebase autoupdate", description="Opt-in automatic updates.")
        parser.add_argument("mode", nargs="?", default="status", choices=["off", "notify", "on", "status"])
        args = parser.parse_args(argv[1:])
        cfg = _load()
        try:
            return autoupdate(find_clone(cfg.repo_root), args.mode)
        except UpdateError as exc:
            print(f"homebase autoupdate: {exc}", file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(prog="homebase update", description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="only report whether an update is available")
    parser.add_argument("--yes", "-y", action="store_true", help="don't ask before updating")
    parser.add_argument("--rollback", action="store_true", help="go back to the version before the last update")
    parser.add_argument("--channel", choices=CHANNELS, default=None,
                        help="tags (releases, the default) or main (every commit); HOMEBASE_UPDATE_CHANNEL")
    parser.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)  # the timer: --yes, quiet when current
    parser.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv[1:] if argv[:1] == ["update"] else argv)
    cfg = _load()
    channel = args.channel or os.environ.get("HOMEBASE_UPDATE_CHANNEL", "tags")
    try:
        root = find_clone(cfg.repo_root)
        if args.check:
            status = check(root, cfg.data_dir, channel)
            if status["available"]:
                print(f"homebase {status['latest_label']} is available (you have {status['current_label']}). "
                      "Run: homebase update")
            elif not args.quiet:
                print(f"homebase {status['current_label']}: {status['note']}.")
            return 0
        m = machine_for(cfg, root)
        if args.rollback:
            return rollback(m, cfg.data_dir, cfg.db_path)
        interactive = not (args.yes or args.auto) and sys.stdin.isatty()
        if not (args.yes or args.auto) and not interactive:
            raise UpdateError("not a terminal; pass --yes to update without asking")
        ask = (lambda q: input(q).strip().lower() in ("y", "yes")) if interactive else None
        return update(m, cfg.data_dir, cfg.db_path, channel, ask=ask)
    except UpdateError as exc:
        print(f"homebase update: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["migrate"]:
        raise SystemExit(migrate_main())
    raise SystemExit(main())
