"""Keep homebase running in the background: a systemd user unit, no root.

`homebase service on|off|status` and the owner's Settings switch call the same functions here.
`on` writes ~/.config/systemd/user/homebase.service with this clone's real paths, enables it (so it
starts at login and restarts on failure) and starts it. A hub still running in a terminal keeps the
port until it exits; the unit retries every few seconds and takes over as soon as the port is free.
`off` disables and removes the unit. Only a unit this module wrote is ever written or deleted.

A unit set up some other way (a release deploy, a hand-written unit) is reported as it is. The
Settings switch can enable it, or disable and stop it, only from the hub that unit is running; its
files stay as they are, and the command line leaves it alone.
"""
from __future__ import annotations

import argparse
import getpass
import os
import shutil
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path

MARK = "# Written by `homebase service on`"


def unit_name() -> str:
    return os.environ.get("HOMEBASE_UNIT", "homebase.service")


def unit_path(folder: Path | None = None) -> Path:
    from homebase.updater import unit_dir

    return (folder or unit_dir()) / unit_name()


def unit_text(root: Path) -> str:
    return f"""{MARK}; `homebase service off` removes it.
[Unit]
Description=homebase
After=network-online.target
# Keep retrying while a hub started in a terminal still holds the port.
StartLimitIntervalSec=0

[Service]
WorkingDirectory={root}/hub
Environment=HOMEBASE_ENV_FILE={root}/.env
Environment=PYTHONUNBUFFERED=1
ExecStart={root}/hub/.venv/bin/python -m homebase
Restart=on-failure
RestartSec=3
UMask=0077

[Install]
WantedBy=default.target
"""


def own_cgroup(proc: Path = Path("/proc/self/cgroup")) -> str:
    """This process's cgroup path in systemd's hierarchy, or ""."""
    try:
        lines = proc.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    paths = {parts[1]: parts[2] for parts in (line.split(":", 2) for line in lines) if len(parts) == 3}
    return paths.get("name=systemd") or paths.get("") or ""


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    if not shutil.which("systemctl"):
        return subprocess.CompletedProcess(["systemctl", *args], 1, "", "systemctl not found")
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=60,
                          check=False)


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(argv, 1, "", str(exc))


class ServiceError(Exception):
    pass


class Service:
    """The background unit for one clone. The callables are swapped in tests."""

    def __init__(self, root: Path, *, folder: Path | None = None,
                 systemctl: Callable[..., subprocess.CompletedProcess] | None = None,
                 run: Callable[[list[str]], subprocess.CompletedProcess] | None = None,
                 user: str | None = None, linger_dir: Path = Path("/var/lib/systemd/linger"),
                 cgroup: Callable[[], str] = own_cgroup) -> None:
        self.root = root
        self.path = unit_path(folder)
        self.unit = self.path.name
        self.systemctl = systemctl or _systemctl
        self.run = run or _run
        self.user = user or getpass.getuser()
        self.linger_dir = linger_dir
        self.cgroup = cgroup

    # ------------------------------------------------------------------ state

    def _no_systemd(self) -> str:
        """Why there is no user service to look at here, or ""."""
        if os.environ.get("HOMEBASE_CONTAINER") == "1":
            return "homebase runs in a container here; the container's restart policy keeps it running."
        if self.systemctl("show-environment").returncode != 0:
            return ("Background running needs systemd user services, which aren't available here. "
                    f"Start homebase by hand instead: cd {self.root}/hub && uv run homebase")
        return ""

    def _no_clone(self) -> str:
        """Why no unit can be written for this install, or ""."""
        if (self.root / ".git").exists():
            return ""
        return ("homebase wasn't installed from a git clone here (a release deploy, an archive or a "
                "package); keep it running the way it was installed.")

    def _other_install(self) -> str:
        """The folder of another install, still there, that the unit was written for, or ""."""
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return ""
        for line in lines:
            if line.startswith("WorkingDirectory="):
                hub = Path(line.partition("=")[2])
                if hub.is_dir() and hub.resolve() != (self.root / "hub").resolve():
                    return str(hub.parent)
        return ""

    def managed(self) -> str:
        """'ours' (written here), 'elsewhere' (written by `service on` for another install), 'other'
        (a unit of the same name written some other way), or ''."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            loaded = self.systemctl("show", "-p", "LoadState", "--value", self.unit)
            return "other" if loaded.returncode == 0 and loaded.stdout.strip() == "loaded" else ""
        except OSError:
            return "other"
        if not text.startswith(MARK):
            return "other"
        return "elsewhere" if self._other_install() else "ours"

    def _show(self, prop: str) -> str:
        done = self.systemctl("show", "-p", prop, "--value", self.unit)
        return done.stdout.strip() if done.returncode == 0 else ""

    def runs_this_process(self) -> bool:
        """True when this process is the unit's main process, or lives in the unit's own cgroup."""
        if self._show("MainPID") == str(os.getpid()):
            return True
        group = self._show("ControlGroup")
        return bool(group) and group == self.cgroup()

    def linger(self) -> bool | None:
        try:
            return (self.linger_dir / self.user).exists()
        except OSError:
            return None

    def linger_command(self) -> str:
        return f"sudo loginctl enable-linger {self.user}"

    def _cant_manage(self, managed: str) -> str:
        """Why a hub the unit isn't running can't change it from Settings, or ""."""
        if managed == "other":
            return (f"{self.unit} on this computer is set up outside homebase and isn't running this "
                    "homebase, so it can't be changed from here.")
        if managed == "elsewhere":
            return self._leave_alone(managed)
        return self._no_clone()

    def status(self) -> dict:
        """Only reads: opening Settings calls this."""
        reason = self._no_systemd()
        managed, serving, enabled, active = "", False, False, False
        if not reason:
            managed, serving = self.managed(), self.runs_this_process()
            if managed or serving:
                enabled = self.systemctl("is-enabled", "--quiet", self.unit).returncode == 0
                active = self.systemctl("is-active", "--quiet", self.unit).returncode == 0
            if not serving or managed == "elsewhere":
                reason = self._cant_manage(managed)
        return {
            "supported": not reason,
            "reason": reason,
            "managed": managed,
            "run_by_unit": serving,
            "on": not reason and enabled,
            "enabled": enabled,
            "active": active,
            "linger": self.linger(),
            "linger_command": self.linger_command(),
            "unit": self.unit,
            "path": str(self.path),
            "start_command": f"systemctl --user enable --now {self.unit}",
            "start_by_hand": f"cd {self.root}/hub && uv run homebase",
        }

    # ------------------------------------------------------------------ changes

    def _ok(self, *args: str) -> None:
        done = self.systemctl(*args)
        if done.returncode != 0:
            tail = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or [""]
            raise ServiceError(f"systemctl --user {' '.join(args)} failed {tail[0]}".rstrip())

    def _leave_alone(self, managed: str) -> str:
        if managed == "elsewhere":
            return (f"{self.unit} belongs to another homebase install on this computer "
                    f"({self._other_install()}); change it from there.")
        return f"{self.unit} is managed outside homebase ({self.path}); leaving it alone."

    def refuse_foreign(self) -> None:
        """The command line changes only a unit this install wrote."""
        managed = "" if self._no_systemd() else self.managed()
        if managed in ("other", "elsewhere"):
            raise ServiceError(self._leave_alone(managed))

    def _check_before_change(self, command: str) -> bool:
        """Read the state again, right before a change. True: the unit is homebase's to write (or there
        is none). False: someone else wrote the unit that runs this hub, so only enable or disable it."""
        reason = self._no_systemd()
        if reason:
            raise ServiceError(reason)
        managed, serving = self.managed(), self.runs_this_process()
        if managed == "elsewhere":
            raise ServiceError(self._leave_alone(managed))
        if not serving and managed == "other":
            raise ServiceError(self._leave_alone(managed))
        if not (serving and managed) and self._no_clone():
            raise ServiceError(self._no_clone())
        # disable removes a unit file that is a link, and a write would go through it.
        loaded = self._show("FragmentPath")
        if self.path.is_symlink() or (loaded and Path(loaded).is_symlink()):
            raise ServiceError(f"{self.unit} is a link to a file kept elsewhere, so homebase won't change "
                               f"it. If you want to, run: {command}")
        return managed != "other"

    def on(self) -> dict:
        if not self._check_before_change(f"systemctl --user enable {self.unit}"):
            self._ok("enable", self.unit)
            return self.status()
        if not (self.root / "hub" / ".venv" / "bin" / "python").exists():
            raise ServiceError(f"no virtual environment in {self.root}/hub; run ./setup (or uv sync in hub) first")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(unit_text(self.root), encoding="utf-8")
        self._ok("daemon-reload")
        self._ok("enable", self.unit)
        self._ok("start", self.unit)
        return self.status()

    def off(self, *, stop: bool = True) -> dict:
        """Disable the unit, and remove it if homebase wrote it. With stop=False the caller stops it
        later (the web hub answers the request first, then stops itself)."""
        if not self._check_before_change(f"systemctl --user disable --now {self.unit}"):
            self._ok("disable", self.unit)
        elif self.path.exists():
            self._ok("disable", self.unit)
            self.path.unlink()
            self._ok("daemon-reload")
        if stop:
            self.stop_soon()
        return self.status()

    def stop_soon(self) -> None:
        # --no-block: queue the stop and return, even when this process is the unit being stopped.
        self.systemctl("stop", "--no-block", self.unit)

    def enable_linger(self) -> tuple[bool, str]:
        """Try without a password prompt (allowed for your own user on many distros)."""
        if self.linger():
            return True, ""
        done = self.run(["loginctl", "--no-ask-password", "enable-linger", self.user])
        if done.returncode == 0:
            return True, ""
        return False, self.linger_command()


def for_config(cfg, **kwargs) -> Service:
    return Service(cfg.repo_root.parent, **kwargs)


def describe(status: dict) -> str:
    linger = "" if status["linger"] else " (only while you're logged in)"
    if status["managed"] == "other":
        state = "running" if status["active"] else "not running"
        login = f"starts at login{linger}" if status["enabled"] else "doesn't start at login"
        verb, change = ("off", "disable") if status["enabled"] else ("on", "enable")
        return (f"{status['unit']} is set up outside homebase: {state}, {login}. "
                f"To turn it {verb}: systemctl --user {change} --now {status['unit']}")
    if not status["supported"]:
        return status["reason"]
    if not status["on"]:
        if status["active"]:
            return "off: running now, but won't start by itself"
        return "off: homebase stops when you close the terminal it runs in"
    state = "running" if status["active"] else "enabled, not running"
    return f"on: {state}, starts at login{linger}"


# ---------------------------------------------------------------------------- command line


def _hub_answers(cfg) -> bool:
    host = cfg.bind_host if cfg.bind_host not in ("0.0.0.0", "::", "") else "127.0.0.1"
    host = f"[{host}]" if ":" in host else host
    try:
        with urllib.request.urlopen(f"http://{host}:{cfg.bind_port}/health", timeout=2) as resp:
            return resp.status == 200
    except OSError:
        return False


def main(argv: list[str] | None = None, *, service: Service | None = None, cfg=None,
         ask: Callable[[str], bool] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="homebase service",
                                     description="Keep homebase running in the background (systemd user unit, no root).")
    parser.add_argument("action", nargs="?", default="status", choices=["on", "off", "status"])
    parser.add_argument("--linger", choices=["ask", "yes", "no"], default="ask",
                        help="with on: keep it running while you're logged out (loginctl enable-linger); "
                             "ask (the default, in a terminal), yes or no")
    args = parser.parse_args(argv)
    if cfg is None:
        from homebase.updater import _load

        cfg = _load()
    svc = service or for_config(cfg)
    try:
        if args.action == "status":
            print(f"background service: {describe(svc.status())}")
            return 0
        svc.refuse_foreign()
        if args.action == "off":
            svc.off()
            print(f"background service: off. Start homebase by hand with: {svc.status()['start_by_hand']}")
            return 0
        was_active = svc.status()["active"]
        foreground = not was_active and _hub_answers(cfg)
        status = svc.on()
        print(f"background service: {describe(status)}")
        if foreground:
            print("homebase is still running in a terminal. Stop it there (Ctrl+C); the service takes over "
                  "the port within a few seconds.")
        if not status["linger"]:
            interactive = args.linger == "ask" and (ask is not None or sys.stdin.isatty())
            want = args.linger == "yes" or (interactive and (ask or _ask)(
                "Keep homebase running while you're logged out? [y/N] "))
            if want:
                ok, command = svc.enable_linger()
                print("It keeps running while you're logged out." if ok else
                      f"That needs an administrator here. Run: {command}")
            else:
                print(f"It runs while you're logged in. To keep it running after logout: {svc.linger_command()}")
        return 0
    except ServiceError as exc:
        print(f"homebase service: {exc}", file=sys.stderr)
        return 1


def _ask(question: str) -> bool:
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False
