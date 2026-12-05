"""Keep homebase running in the background: a systemd user unit, no root.

`homebase service on|off|status` and the owner's Settings switch call the same functions here.
`on` writes ~/.config/systemd/user/homebase.service with this clone's real paths, enables it (so it
starts at login and restarts on failure) and starts it. A hub still running in a terminal keeps the
port until it exits; the unit retries every few seconds and takes over as soon as the port is free.
`off` disables and removes the unit. Only a unit this module wrote is ever changed: an install
managed some other way (a release deploy, a hand-written unit) is reported and left alone.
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
                 user: str | None = None, linger_dir: Path = Path("/var/lib/systemd/linger")) -> None:
        self.root = root
        self.path = unit_path(folder)
        self.unit = self.path.name
        self.systemctl = systemctl or _systemctl
        self.run = run or _run
        self.user = user or getpass.getuser()
        self.linger_dir = linger_dir

    # ------------------------------------------------------------------ state

    def unsupported(self) -> str:
        """Why background running can't work here, or "" when it can."""
        if os.environ.get("HOMEBASE_CONTAINER") == "1":
            return "homebase runs in a container here; the container's restart policy keeps it running."
        if not (self.root / ".git").exists():
            return ("homebase wasn't installed from a git clone here (a release deploy, an archive or a "
                    "package); keep it running the way it was installed.")
        if self.systemctl("show-environment").returncode != 0:
            return ("Background running needs systemd user services, which aren't available here. "
                    f"Start homebase by hand instead: cd {self.root}/hub && uv run homebase")
        return ""

    def managed(self) -> str:
        """'ours' (written here), 'other' (a unit of the same name written some other way), or ''."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            loaded = self.systemctl("show", "-p", "LoadState", "--value", self.unit)
            return "other" if loaded.returncode == 0 and loaded.stdout.strip() == "loaded" else ""
        except OSError:
            return "other"
        return "ours" if text.startswith(MARK) else "other"

    def linger(self) -> bool | None:
        try:
            return (self.linger_dir / self.user).exists()
        except OSError:
            return None

    def linger_command(self) -> str:
        return f"sudo loginctl enable-linger {self.user}"

    def status(self) -> dict:
        reason = self.unsupported()
        managed = "" if reason else self.managed()
        enabled = active = False
        if managed:
            enabled = self.systemctl("is-enabled", "--quiet", self.unit).returncode == 0
            active = self.systemctl("is-active", "--quiet", self.unit).returncode == 0
        if managed == "other":
            reason = (f"{self.unit} is managed outside homebase ({self.path}); "
                      "change it the way it was set up.")
        return {
            "supported": not reason,
            "reason": reason,
            "managed": managed,
            "on": managed == "ours" and enabled,
            "enabled": enabled,
            "active": active,
            "linger": self.linger(),
            "linger_command": self.linger_command(),
            "unit": self.unit,
            "path": str(self.path),
            "start_by_hand": f"cd {self.root}/hub && uv run homebase",
        }

    # ------------------------------------------------------------------ changes

    def _ok(self, *args: str) -> None:
        done = self.systemctl(*args)
        if done.returncode != 0:
            tail = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or [""]
            raise ServiceError(f"systemctl --user {' '.join(args)} failed {tail[0]}".rstrip())

    def _refuse_unless_ours_or_absent(self) -> None:
        reason = self.unsupported()
        if reason:
            raise ServiceError(reason)
        if self.managed() == "other":
            raise ServiceError(f"{self.unit} is managed outside homebase ({self.path}); leaving it alone.")

    def on(self) -> dict:
        self._refuse_unless_ours_or_absent()
        if not (self.root / "hub" / ".venv" / "bin" / "python").exists():
            raise ServiceError(f"no virtual environment in {self.root}/hub; run ./setup (or uv sync in hub) first")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(unit_text(self.root), encoding="utf-8")
        self._ok("daemon-reload")
        self._ok("enable", self.unit)
        self._ok("start", self.unit)
        return self.status()

    def off(self, *, stop: bool = True) -> dict:
        """Disable and remove the unit. With stop=False the caller stops it later (the web hub
        answers the request first, then stops itself)."""
        self._refuse_unless_ours_or_absent()
        if self.path.exists():
            self.systemctl("disable", self.unit)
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

    def runs_this_process(self) -> bool:
        """True when the current process is the unit's main process."""
        if not os.environ.get("INVOCATION_ID"):
            return False
        done = self.systemctl("show", "-p", "MainPID", "--value", self.unit)
        return done.returncode == 0 and done.stdout.strip() == str(os.getpid())


def for_config(cfg, **kwargs) -> Service:
    return Service(cfg.repo_root.parent, **kwargs)


def describe(status: dict) -> str:
    if not status["supported"]:
        return status["reason"]
    if not status["on"]:
        return "off: homebase stops when you close the terminal it runs in"
    state = "running" if status["active"] else "enabled, not running"
    linger = "" if status["linger"] else " (only while you're logged in)"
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
