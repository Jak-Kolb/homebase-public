"""Set up a connected bot from the Bots page: install its CLI, sign in, and watch its first run.

The hub's own user may already open a bot's sandbox with the installed homebase-bot-session helper. Each step
here is that same command in a private terminal of the hub's own, so it runs as the bot's own user inside the
bot's sandbox, and nothing new runs as root. The page can start a fixed step, press a few fixed keys and, while
a sign-in is waiting, hand it one pasted code. There is no shell and no free text. What a terminal shows is
only read live: it is never stored or logged, and no MCP tool reaches this module.
"""
from __future__ import annotations

import base64
import json
import os
import logging
import pwd
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zlib
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from homebase import bot_access, bot_lifecycle, bot_runner
from homebase.approverd_client import ApproverdError
from homebase.auth import iso, now

log = logging.getLogger(__name__)
HELPER = ("sudo", "-n", "/usr/local/sbin/homebase-bot-session")
STEPS = ("connect", "install", "signin", "start", "ready")
KEYS = {"enter": "Enter", "esc": "Escape", "up": "Up", "down": "Down", "left": "Left", "right": "Right",
        **{str(n): str(n) for n in range(1, 10)}}
LIMIT_SECONDS = {"install": 20 * 60, "signin": 20 * 60, "verify": 2 * 60, "screen": 60 * 60}
OPEN_SECONDS = 45  # from the click until the step has begun in the sandbox, or its screen shows something
QUIET_SECONDS = 5 * 60  # an install that shows nothing new for this long is stuck
UNWATCHED_SECONDS = 60  # a finished step or an open screen closes when no page has asked for it this long
POLL_SECONDS = 0.5
TOO_LONG, TOO_QUIET, NOT_OPENED = -2, -3, -4
_PROMPT = re.compile(r"(?:^|\n)bash-[0-9.]+\$$")  # what the sandbox's own shell shows when it waits for a line
RUN_INSIDE = "exec /usr/bin/python3 -I -c 'import base64,zlib;"
_OWN_LINE = re.compile(re.escape(RUN_INSIDE) + r"[^\n]*")
_CODE = re.compile(r"[\x21-\x7e]{1,2048}")
_LINK = re.compile(r"https://[^\s\"'<>`]+")
_DEVICE_CODE = re.compile(r"(?<![\w-])[A-Z0-9]{4}-[A-Z0-9]{4,5}(?![\w-])")

# Each CLI comes from its vendor's own documented installer over HTTPS, run by the bot's user into the bot's home.
# install_hosts: where that installer downloads from; open without a size limit only while it runs.
# run_hosts: the vendor's service the CLI talks to all day; opened for this bot when the owner clicks Install.
CLIS = {
    "grok": {
        "program": "grok", "url": "https://x.ai/cli/unified/install.sh", "shell": "/bin/bash", "env": {},
        "install_hosts": (), "run_hosts": (),
        "login": ("grok", "login", "--device-auth"), "check_file": ".grok/auth.json",
        "links": ("x.ai", "grok.com", "cursor.com"), "shows_code": True, "wants_code": False,
    },
    "claude": {
        "program": "claude", "url": "https://claude.ai/install.sh", "shell": "/bin/bash", "env": {},
        "install_hosts": ("downloads.claude.ai",), "run_hosts": (),
        "login": ("claude", "auth", "login", "--claudeai"), "check": ("claude", "auth", "status"),
        "links": ("claude.ai", "claude.com", "anthropic.com"), "shows_code": False, "wants_code": True,
    },
    "codex": {
        "program": "codex", "url": "https://chatgpt.com/codex/install.sh", "shell": "/bin/sh",
        "env": {"CODEX_NON_INTERACTIVE": "1"},
        "install_hosts": ("releases.openai.com", "release-assets.githubusercontent.com"),
        "run_hosts": ("chatgpt.com", "api.openai.com"),
        "login": ("codex", "login", "--device-auth"), "check": ("codex", "login", "status"),
        "links": ("openai.com", "chatgpt.com"), "shows_code": True, "wants_code": False,
    },
    "antigravity": {
        "program": "agy", "url": "https://antigravity.google/cli/install.sh", "shell": "/bin/bash", "env": {},
        "install_hosts": ("storage.googleapis.com", "antigravity-cli-auto-updater-974169037036.us-central1.run.app"),
        "run_hosts": (),
        # No sign-in command: agy asks on its first screen, and an empty prompt means it is signed in.
        "login": ("agy",), "until_idle": True,
        "links": ("google.com", "antigravity.google"), "shows_code": False, "wants_code": True,
    },
}


def link_and_code(adapter, text):
    """The vendor's own sign-in link on the screen, and the short code to type there, if this CLI shows one."""
    info, links = CLIS[adapter], []
    for url in _LINK.findall(text):
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
        except ValueError:
            continue
        if parts.netloc.lower() == host and any(host == d or host.endswith("." + d) for d in info["links"]):
            links.append(url)
    link = next((u for u in links if re.search(r"auth|login|device", u)), links[0] if links else "")
    code = _DEVICE_CODE.search(_LINK.sub(" ", text)) if info["shows_code"] else None
    return link, code.group() if code else ""


def _unit(uid):
    """This bot's own service. It is named after its Unix account, not after its generation."""
    name = pwd.getpwuid(uid).pw_name
    return f"homebase-bot@{name.removeprefix('agent-')}.service" if name.startswith("agent-") else ""


def bot_run_notes(uid):
    """(why this run of the bot could not be woken, the CLI's own error if its last turn failed), from what the runner
    wrote to journald: never message text, and empty strings when there is nothing to say."""
    if "PYTEST_CURRENT_TEST" in os.environ:
        return "", ""

    def ask(*argv):
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2)

    try:
        run = ask("systemctl", "show", "-p", "InvocationID", "--value", _unit(uid)).stdout.strip()
        if not run:
            return "", ""
        res = ask("journalctl", f"_SYSTEMD_INVOCATION_ID={run}", "-n", "50", "--no-pager", "-o", "cat")
    except (KeyError, TypeError, OSError, subprocess.SubprocessError):
        return "", ""
    wake = turn = ""
    for line in res.stdout.splitlines() if res.returncode == 0 else ():
        said, _, reason = line.strip().partition(":")
        if said in ("wake sent", "wake cleared", "wake deferred"):
            wake = reason.strip()[:160]
        elif said in ("turn ok", "turn failed"):
            turn = reason.strip()[:200]
    return wake, turn


def bot_is_active(uid):
    """Is this bot's own service running?"""
    try:
        unit = _unit(uid)
        return bool(unit) and subprocess.run(["systemctl", "is-active", "--quiet", unit],
                                             capture_output=True, timeout=10).returncode == 0
    except (KeyError, TypeError, OSError, subprocess.SubprocessError):
        return False


class Terminals:
    """A tmux server only the hub's user can reach, with one session per bot. It ends with the hub."""

    def __init__(self):
        self.folder = None
        self.lock = threading.Lock()

    def _tmux(self, *args, text=None):
        with self.lock:
            if self.folder is None:
                self.folder = tempfile.mkdtemp(prefix="homebase-setup-")
                Path(self.folder, "tmux.conf").write_text(
                    "set -g remain-on-exit on\nset -gq remain-on-exit-format ''\nset -g history-limit 0\n"
                    "set -g status off\nset -g escape-time 0\nset -g default-terminal xterm-256color\n")
            argv = ["tmux", "-S", f"{self.folder}/tmux.sock", "-f", f"{self.folder}/tmux.conf", *args]
        env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
               "HOME": str(Path.home()), "TERM": "xterm-256color"}
        try:
            return subprocess.run(argv, input=text, capture_output=True, text=True, timeout=10, env=env)
        except (OSError, subprocess.SubprocessError):
            return subprocess.CompletedProcess(argv[:1], 1, "", "tmux is not available")

    def open(self, name, argv, width, height):
        self.close(name)
        if self._tmux("new-session", "-d", "-s", name, "-x", str(width), "-y", str(height), *argv).returncode:
            raise ValueError("The hub could not open a terminal for this step.")

    def screen(self, name):
        done = self._tmux("capture-pane", "-p", "-J", "-t", f"={name}:")
        return "\n".join(line.rstrip() for line in done.stdout.rstrip().splitlines()) if done.returncode == 0 else ""

    def exit_code(self, name):
        """None while it runs; its exit code; -1 when it was killed or is gone."""
        for _ in range(40):
            done = self._tmux("display-message", "-p", "-t", f"={name}:",
                              "#{pane_dead},#{pane_dead_status},#{pane_dead_signal}")
            dead, code, killed = (done.stdout.strip().split(",") + ["", ""])[:3]
            if done.returncode or not dead or killed:
                return -1
            if dead == "0":
                return None
            if code.isdigit():
                return int(code)
            # The terminal closed, but tmux doesn't know yet how the program ended. It can even miss that for good,
            # until another program of its own ends: this one.
            self._tmux("run-shell", "true")
            time.sleep(0.05)
        return -1

    def key(self, name, key):
        self._tmux("send-keys", "-t", f"={name}:", key)

    def paste(self, name, text):
        """Through stdin: a command line would show TEXT to every user on this machine."""
        self._tmux("load-buffer", "-b", "step", "-", text=text)
        self._tmux("paste-buffer", "-d", "-b", "step", "-t", f"={name}:")

    def close(self, name):
        if self.folder is not None:
            self._tmux("kill-session", "-t", f"={name}")

    def close_all(self):
        if self.folder is not None:
            self._tmux("kill-server")
            shutil.rmtree(self.folder, ignore_errors=True)
            self.folder = None


class Job:
    """One open terminal: an install, a sign-in, or a look at the bot's screen."""

    def __init__(self, step, adapter, *, line=None, finish=None, cleanup=None, stop=None):
        self.step, self.adapter, self.line = step, adapter, line
        self.finish, self.cleanup, self.stop = finish, cleanup, stop
        self.started = self.seen = time.monotonic()
        self.typed = line is None
        self.begun = False  # the step itself runs in the sandbox now, or the screen it opened shows something
        self.error = ""  # on an open screen: the CLI's own error line when its last turn failed
        self.then = None  # what follows by itself once this step went well
        self.last, self.changed = "", self.started  # what the terminal showed last, and since when
        self.running, self.ok, self.message, self.ready = True, False, "", False


class Setup:
    def __init__(self, db, call, *, hidden=(), helper=HELPER, is_active=bot_is_active, access=lambda: None,
                 ask=bot_access.ask, check=bot_access.check, run_notes=bot_run_notes):
        """access(): the machine's shared access list, or None where bots stay strict and HIDDEN must be sealed."""
        self.db, self.call, self.hidden = db, call, tuple(hidden)
        self.access, self.ask, self.check = access, ask, check
        self.checked = {}  # profile -> how it differs from the other bots, as last checked
        self.helper, self.is_active, self.run_notes = tuple(helper), is_active, run_notes
        self.terminals = Terminals()
        self.jobs = {}
        self.lock = threading.Lock()

    # ------------------------------------------------------------- what the page shows

    def _bot(self, generation):
        with self.db.transaction() as conn:
            bot_lifecycle.install(conn)
            row = conn.execute("SELECT * FROM bot_enrollments WHERE generation=? AND state='ready'",
                               (str(generation),)).fetchone()
            if row is None:
                raise ValueError("Unknown managed bot.")
            conn.execute("INSERT OR IGNORE INTO bot_setup(generation) VALUES(?)", (row["generation"],))
            saved = conn.execute("SELECT * FROM bot_setup WHERE generation=?", (row["generation"],)).fetchone()
        spec = json.loads(row["spec"])
        return {**dict(saved), "profile": row["profile"], "uid": row["uid"], "generation": row["generation"],
                "adapter": spec["adapter"], "model": spec.get("model") or ""}

    def _save(self, generation, **values):
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE bot_setup SET {', '.join(k + '=?' for k in values)} WHERE generation=?",
                         (*values.values(), generation))

    def progress(self, row):
        """The five steps for one bot of bot_lifecycle.list_managed, and what its sandbox hides or how it differs."""
        done, isolation, check_error, wake_note = dict.fromkeys(STEPS, False), {}, "", ""
        verified, turn_error, sites = False, "", []
        with self.lock:
            job = self.jobs.get(row["generation"])
        if row["state"] == "ready":
            bot = self._bot(row["generation"])
            active = self.is_active(bot["uid"])
            check_error = bot.get("check_error") or ""
            verified = bool(bot.get("verified"))
            if active:
                wake_note, turn_error = self.run_notes(bot["uid"])
                turn_error = (job.error if job else "") or turn_error
            sites = self._waiting_sites(bot["profile"])
            done.update(connect=True, install=bool(bot["installed"]), signin=bool(bot["signed_in"]), start=active,
                        ready=bool(active and bot["signed_in"] and bot["ready"] and not check_error and not turn_error))
            isolation = json.loads(bot["isolation"] or "{}")
        waiting = next((s for s in STEPS if not done[s]), None)
        return {"steps": {s: "done" if done[s] else "next" if s == waiting else "todo" for s in STEPS},
                "isolation": isolation, "open": job.step if job and job.running else "",
                "access": self.checked.get(row["handle"]), "verified": verified,
                "check_error": check_error, "wake_note": wake_note, "turn_error": turn_error, "waiting_sites": sites}

    def _waiting_sites(self, profile):
        """Sites whose size limit this bot hit and that wait on the Approvals page. Until then its traffic there is cut."""
        with self.db.connect() as conn:
            return [r["subject"] for r in conn.execute(
                "SELECT subject FROM approvals WHERE kind='egress' AND status='pending' AND requester=? ORDER BY subject", (profile,))]

    def view(self, key):
        """The step or screen that is open for this bot right now, or None. Only the owner's page asks."""
        with self.lock:
            job = self.jobs.get(key)
        if job is None:
            return None
        job.seen = time.monotonic()
        running, ok, message = job.running, job.ok, job.message  # read once: the step can end while this runs
        if job.step == "screen":
            # Always show the captured screen, even when the step ended or delivery is deferred.
            screen = self.terminals.screen(key) or job.last or ""
        else:
            screen = "" if ok else self.terminals.screen(key) or job.last
        if not job.begun and job.line:
            screen = _OWN_LINE.sub("", screen).strip()  # our own long line is no news to anyone
        waiting = running and job.step == "signin"
        link, code = link_and_code(job.adapter, screen) if waiting else ("", "")
        if running and not job.begun:
            message = "Opening this bot's sandbox…"
        reason = ""
        if job.step == "screen":
            try:
                bot = self._bot(key)
            except ValueError:
                bot = None
            if bot is not None:
                wake_note, _turn = self.run_notes(bot["uid"])
                reason = wake_note or ""
        return {"step": job.step, "running": running, "ok": ok, "message": message, "screen": screen,
                "reason": reason,
                "ready": job.ready, "link": link, "code": code, "wants_code": waiting and CLIS[job.adapter]["wants_code"]}

    # ------------------------------------------------------------- the owner's clicks

    def install(self, generation):
        bot = self._bot(generation)
        if access := self.access():
            reply = self.ask([*self.helper, "probe", bot["profile"]])
            if not isinstance(reply, dict):
                raise ValueError(f"Not installed: this bot's access could not be checked: {reply}")
            if opened := bot_access.open_paths(access, reply):
                raise ValueError(f"Not installed: this bot can open {', '.join(opened)}, which should be closed to it.")
        self._step(bot, "install")

    def check_access(self, only=None):
        """Compare the bots on this machine (or one of them) with the shared list and each other. Changes nothing."""
        access = self.access()
        if access is None:
            raise ValueError("Bots stay strict on this machine; there is no shared access to compare.")
        found = self.check(access, only=only)
        profiles = {name: access["existing"].get(name, {}).get("profile", name) for name in found}
        sites = bot_lifecycle.own_sites(self.db, profiles.values())
        for name, profile in profiles.items():
            if profile in sites:
                found[name] = [*found[name], f"sites approved for it only: {', '.join(sites[profile])} (Approvals page)"]
        self.checked.update(found)
        return found

    def signin(self, generation):
        bot = self._bot(generation)
        if not bot["installed"]:
            raise ValueError("Install its CLI first.")
        self._step(bot, "signin")

    def verify(self, generation):
        bot = self._bot(generation)
        if not bot["installed"]:
            raise ValueError("Install its CLI first.")
        if not bot["signed_in"]:
            raise ValueError("Sign in first.")
        self._step(bot, "verify")

    def _step(self, bot, step, was_running=None):
        """One fixed step. The bot is stopped for it, and a bot that was running starts again once its checks passed."""
        info, generation = CLIS[bot["adapter"]], bot["generation"]
        self._free(generation)
        follows = was_running is not None  # right behind a step that already stopped the bot
        if not follows:
            was_running = self.is_active(bot["uid"])
        hidden = () if self.access() else self.hidden
        cfg = {"step": step, "adapter": bot["adapter"], "model": bot.get("model") or "",
               "hidden": hidden, "again": bool(bot["signed_in"]),
               **{k: info.get(k) for k in ("program", "url", "shell", "env", "login", "check", "check_file")}}
        script = zlib.compress(Path(__file__).with_name("bot_setup_inside.py").read_bytes(), 9)
        line = (RUN_INSIDE + "exec(zlib.decompress(base64.b64decode(\""
                + base64.b64encode(script).decode() + "\")))' " + base64.b64encode(json.dumps(cfg).encode()).decode())

        def stop():
            self.call({"op": "bot_stop", "generation": generation})

        def cleanup():
            if step == "install":
                self._close_sites(bot["profile"])

        if not follows:
            stop()  # one bot, one session; this also ends a terminal someone left open for it
        if step == "install":
            self._open_sites(bot["profile"], info)
        job = Job(step, bot["adapter"], line=line, cleanup=cleanup, stop=stop,
                  finish=lambda code: self._finished(bot, step, code, hidden, was_running))
        if step == "signin" and info.get("until_idle"):  # this sign-in is over before its own checks could run
            job.then = lambda: self._step(self._bot(generation), "verify", was_running)
        self._run(generation, job, [*self.helper, "sh", bot["profile"]], 1000, 50)

    def login(self, key, adapter, argv):
        """Sign in a bot that this page didn't create, with a fixed command from its controller."""
        self._free(key)
        self._run(key, Job("signin", adapter), argv, 1000, 50)

    def watch(self, key, step, adapter, argv):
        """Show an older bot's screen, or run its CLI check, with a fixed command from its controller."""
        if step not in {"screen", "verify"}:
            raise ValueError("Unknown step.")
        self._free(key)
        job = Job(step, adapter)
        if step == "verify":
            job.finish = lambda code, job=job: self._older_verify_done(job, code)
        self._run(key, job, argv, 120 if step == "screen" else 1000, 40 if step == "screen" else 50)

    def _older_verify_done(self, job, code):
        screen = job.last or ""
        if CLIS.get(job.adapter, {}).get("until_idle"):
            ok = bot_runner.screen_is_idle_composer(screen, job.adapter, allow_plain_placeholder=True)
            return ok, "Signed in. MCP connection and model check passed." if ok else "This step did not finish. Its last lines are below. You can click Retry."
        if code == 0:
            return True, "MCP connection and model check passed."
        return False, "This step did not finish. Its last lines are below. You can click Retry."

    def screen(self, generation):
        bot = self._bot(generation)
        if not self.is_active(bot["uid"]):
            raise ValueError("This bot is not running. Click Start first.")
        self._free(generation)
        self._run(bot["generation"], Job("screen", bot["adapter"]), [*self.helper, "attach", bot["profile"]], 120, 40)

    def key(self, key, name):
        if not isinstance(name, str) or name not in KEYS:
            raise ValueError("Only Enter, Esc, the arrows and 1-9 can be pressed here.")
        self._open_job(key, "signin", "screen")
        self.terminals.key(key, KEYS[name])

    def code(self, key, text):
        job = self._open_job(key, "signin", missing="No sign-in is waiting for a code.")
        text = text.strip() if isinstance(text, str) else ""
        if not CLIS[job.adapter]["wants_code"] or not _CODE.fullmatch(text):
            raise ValueError("Paste the code exactly as the sign-in page shows it.")
        self.terminals.paste(key, text)
        time.sleep(0.3)  # Enter right behind a paste can be taken as part of it
        self.terminals.key(key, "Enter")

    def close(self, key):
        """Close a step or screen. Cancelling a running step also ends its session in the sandbox."""
        job = self._drop(key)
        if job is not None and job.running and job.stop:
            job.stop()

    def started(self, generation):
        """The bot was started, restarted or stopped: whether it is ready has to be seen again."""
        self._drop(generation)
        self._save(generation, ready=0)

    def config_changed(self, generation):
        """Model or effort changed: require re-verification and restart before Ready."""
        self._drop(generation)
        self._save(generation, ready=0, verified=0, check_error="")
        bot = self._bot(generation)
        if bot["installed"] and bot["signed_in"]:
            # One tiny model prompt after a model or effort change, so a refusal shows on the card.
            self._step(bot, "verify")

    def close_all(self):
        for key in list(self.jobs):
            self._drop(key)
        self.terminals.close_all()

    # ------------------------------------------------------------- running a step

    def _open_job(self, key, *steps, missing="Nothing is open for this bot."):
        with self.lock:
            job = self.jobs.get(key) if isinstance(key, str) else None
        if job is None or not job.running or not job.typed or job.step not in steps:
            raise ValueError(missing)
        return job

    def _is_open(self, key, job):
        with self.lock:
            return self.jobs.get(key) is job

    def _drop(self, key, only=None):
        with self.lock:
            job = self.jobs.get(key) if isinstance(key, str) else None
            if job is None or (only is not None and job is not only):
                return None
            del self.jobs[key]
        self.terminals.close(key)
        if job.running and job.cleanup:
            job.cleanup()
        return job

    def _free(self, key):
        with self.lock:
            job = self.jobs.get(key)
            if job is not None and job.running and job.step != "screen":
                raise ValueError("A step is already running for this bot.")
        self._drop(key)

    def _run(self, key, job, argv, width, height):
        with self.lock:
            if key in self.jobs:
                raise ValueError("A step is already running for this bot.")
            self.jobs[key] = job
        try:
            self.terminals.open(key, argv, width, height)
        except ValueError:
            self._drop(key, job)
            raise
        threading.Thread(target=self._watch, args=(key, job), name="bot-setup", daemon=True).start()

    def _watch(self, key, job):
        try:
            while self._is_open(key, job) and (code := self._check(key, job)) is None:
                time.sleep(POLL_SECONDS)
            if not self._is_open(key, job):
                return  # cancelled; _drop cleaned up
            job.last = self.terminals.screen(key) or job.last
            if job.finish:
                job.ok, job.message = job.finish(code)
            else:
                job.ok, job.message = code == 0, self._message(job.step, code)
            if job.cleanup:
                job.cleanup()
            job.running = False
            if job.ok and job.then:
                job.then()  # it takes this step's place, so the page keeps showing one
                return
            if job.ok:
                self.terminals.close(key)
            # The result, or the screen of a step that failed, stays while a page is looking at it.
            while self._is_open(key, job) and time.monotonic() - job.seen < UNWATCHED_SECONDS:
                time.sleep(POLL_SECONDS)
        except Exception as exc:  # noqa: BLE001 - never leave a terminal open behind a failed watcher
            log.error("bot setup step %s stopped: %s", job.step, type(exc).__name__)
        self._drop(key, job)

    def _check(self, key, job):
        """This terminal's exit code once it is finished, else None."""
        code = self.terminals.exit_code(key)
        if code is not None:
            return code
        clock = time.monotonic()
        if clock - job.started > LIMIT_SECONDS[job.step]:
            return self._end(key, job, TOO_LONG)
        screen = self.terminals.screen(key)
        if screen != job.last:
            job.last, job.changed = screen, clock
        if not job.begun:
            waiting = _PROMPT.search(screen)
            if waiting and not job.typed:
                self.terminals.paste(key, job.line + "\n")  # this line replaces the shell
                job.typed = True
            elif job.typed and not waiting and (RUN_INSIDE not in screen if job.line else screen):
                job.begun = True  # the step clears the screen first
            elif clock - job.started > OPEN_SECONDS:
                return self._end(key, job, NOT_OPENED)
            return None
        if job.step == "install" and clock - job.changed > QUIET_SECONDS:
            return self._end(key, job, TOO_QUIET)
        if job.step == "screen":
            if clock - job.seen > UNWATCHED_SECONDS:
                self._drop(key, job)
                return None
            busy = bot_runner.screen_is_busy(screen, job.adapter)
            job.error = "" if busy else bot_runner.turn_error(screen, job.adapter)
            job.message = f"The last turn failed: {job.error}" if job.error else ""
            if job.error:
                job.ready = False
            elif not job.ready and bot_runner.screen_is_idle_composer(screen, job.adapter, allow_plain_placeholder=True):
                try:
                    bot_row = self._bot(key)
                except ValueError:
                    job.ready = True  # an older bot has no setup row to mark Ready
                else:
                    if not bot_row.get("check_error"):
                        job.ready = True
                        self._save(key, ready=1)
        elif job.step == "signin" and CLIS[job.adapter].get("until_idle"):
            if bot_runner.screen_is_idle_composer(screen, job.adapter, allow_plain_placeholder=True):
                return self._end(key, job, 0)
        return None

    def _end(self, key, job, code):
        """End a step that is still running, in its sandbox too: a session left open there would block Start.
        What it showed last stays for the page."""
        self.terminals.close(key)
        if job.stop:
            job.stop()
        return code

    @staticmethod
    def _extract_check_error(screen, fallback):
        for raw in reversed((screen or "").splitlines()):
            line = raw.strip()
            if line.startswith(("MCP check failed:", "Model check failed:")):
                return line[:280]
        return fallback

    def _finished(self, bot, step, code, hidden=(), was_running=False):
        mask = code - 32 if 32 < code < 32 + (1 << len(hidden)) else 0
        seen = [path for bit, path in enumerate(hidden) if mask >> bit & 1]
        with self.lock:
            job = self.jobs.get(bot["generation"])
            screen = job.last if job else ""
        values = {}
        if seen or code in (0, 10, 20, 21, 22, 30, 31):
            values["isolation"] = json.dumps({p: "visible" if p in seen else "hidden" for p in hidden})
        if step == "install" and code in (0, 10, 21, 22):
            values.update(installed=1, ready=0)
            if code == 10:
                values.update(signed_in=1, verified=1, check_error="")
            elif code in (21, 22):
                err = self._extract_check_error(screen, self._message(step, code))
                values.update(signed_in=1, verified=0, check_error=err)
        elif step == "signin" and code in (0, 21, 22, 30):
            if code == 0:
                checked = not CLIS[bot["adapter"]].get("until_idle")
                values.update(signed_in=1, verified=int(checked), ready=0, check_error="")
            elif code in (21, 22):
                err = self._extract_check_error(screen, self._message(step, code))
                values.update(signed_in=1, verified=0, ready=0, check_error=err)
            else:
                values.update(signed_in=0, verified=0, ready=0)
        elif step == "verify" and code in (0, 21, 22, 30):
            if code == 0:
                values.update(verified=1, check_error="")
            elif code in (21, 22):
                err = self._extract_check_error(screen, self._message(step, code))
                values.update(verified=0, ready=0, check_error=err)
            else:
                values.update(signed_in=0, verified=0, ready=0)
        if values:
            self._save(bot["generation"], **values)
        if seen:
            return False, f"Stopped: this bot can see {', '.join(seen)}, which should be hidden from it."
        if code in (21, 22):
            message = values.get("check_error") or self._message(step, code)
            return False, message + (" The bot was running and is stopped now." if was_running else "")
        message = self._message(step, code)
        if was_running and values.get("verified"):
            message += self._start_again(bot["generation"])
        if step == "install" and code in (0, 10) and self.access():
            if self.check_access(only=bot["profile"]).get(bot["profile"]):
                message += " Its access differs from the other bots; see below."
        return code in (0, 10), message

    def _start_again(self, generation):
        self._save(generation, ready=0)
        try:
            self.call({"op": "bot_start", "generation": generation})
        except (ApproverdError, ValueError, OSError) as exc:
            log.warning("bot not started again after its check: %s", type(exc).__name__)
            return " The bot is stopped. Click Start."
        return " The bot was started again."

    @staticmethod
    def _message(step, code):
        if code == NOT_OPENED:
            return f"Stopped: the bot's sandbox did not open within {OPEN_SECONDS} seconds. Nothing was changed. Click Retry."
        if code == TOO_QUIET:
            return f"Stopped: nothing new for {QUIET_SECONDS // 60:.0f} minutes. Click Retry. Its last lines are below."
        if code == TOO_LONG:
            return f"Stopped after {LIMIT_SECONDS[step] // 60} minutes. Click Retry."
        if step == "screen":
            return "The bot's session ended."
        if code == 0:
            if step == "install":
                return "Installed. Next: Sign in."
            if step == "verify":
                return "MCP connection and model check passed."
            return "Signed in. MCP connection and model check passed."
        if code == 21:
            return "MCP connection failed from inside the CLI. See details below."
        if code == 22:
            return "The chosen model was refused by the CLI or plan. Pick another model and retry."
        if code == 10:
            return "Installed, and already signed in."
        if code == 31:
            return "The new sign-in did not finish. The earlier one is still in place."
        return "This step did not finish. Its last lines are below. You can click Retry."

    # ------------------------------------------------------------- download sites

    def _open_sites(self, profile, info):
        """Site rules for this bot only, in the same list the Approvals page shows and can revoke. Where bots share
        their access the vendors' services are on the one list for all, so only the installer's own hosts open."""
        run_hosts = () if self.access() else info["run_hosts"]
        stamp, soon = iso(now()), iso(now() + timedelta(seconds=LIMIT_SECONDS["install"]))
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM egress_rules WHERE agent=? AND until <= ?", (profile, stamp))
            for host, until in [(h, None) for h in run_hosts] + [(h, soon) for h in info["install_hosts"]]:
                conn.execute("INSERT OR IGNORE INTO egress_rules (host, agent, until, approval_id, created_at)"
                             " VALUES (?, ?, ?, NULL, ?)", (host, profile, until, stamp))

    def _close_sites(self, profile):
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM egress_rules WHERE agent=? AND approval_id IS NULL AND until IS NOT NULL", (profile,))
