"""agent-guard: the owner turns agents' safeguards off for a while, and back on.

  sudo agent-guard off [--for 1h] [--only network,data,git] [--network internet|open] [AGENT]
  sudo agent-guard on [AGENT]          back on now (no code)
  sudo agent-guard status

Turning safeguards off needs root (sudo: the owner's password; agents have no sudo) and a code from the owner's
authenticator app, which approverd checks so codes stay single-use. Turning them on needs neither.
Every "off" has a time limit (24 h at most); agent-guard-expire.timer runs `agent-guard expire` every
minute, so safeguards come back by themselves, also after a reboot. Every change is logged.

Parts (default: network, data, git; auto only when named):
  network  internet: the agent may reach the internet without the proxy (still not this machine's services,
           the tailnet or the LAN); open: no network limits at all
  data     research data and existing checkpoints become writable for the agent
  git      .git/config, hooks, info and commondir in shared repos become writable for the agent; when the
           last agent's git unlock ends, agent-guard shows and logs what changed in them
  auto     the agent's proposals run without a code (approverd)
Never switched: separate users (keys stay unreadable), the records (recordings, audit, ledger),
Windows interop (needs a WSL restart).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from approverd.core import Refused

PARTS = ("network", "data", "git", "auto")
DEFAULT_PARTS = ("network", "data", "git")
MAX_SEC = 24 * 3600
PRIVATE4 = ["{", "0.0.0.0/8,", "10.0.0.0/8,", "100.64.0.0/10,", "127.0.0.0/8,", "169.254.0.0/16,", "172.16.0.0/12,",
            "192.168.0.0/16,", "224.0.0.0/3", "}"]
PRIVATE6 = ["{", "::1,", "::ffff:0:0/96,", "fc00::/7,", "fe80::/10,", "ff00::/8", "}"]
GIT_PATHS = ("config", "hooks", "info", "commondir")


@dataclass
class GuardConfig:
    state_dir: Path = Path("/var/lib/agent-guard")
    log: Path = Path("/var/log/agent-guard.log")
    repos_root: Path = Path("/srv/shared/code")
    jak_user: str = ""  # The owner's Unix user (config: jak_user)
    data: list[str] = field(default_factory=list)          # unlocked recursively by "data"
    skip_repos: list[str] = field(default_factory=list)    # The owner-only repos: never unlocked

    @classmethod
    def load(cls, path: str) -> GuardConfig:
        import tomllib

        raw = tomllib.loads(Path(path).read_text())
        for key in ("state_dir", "log", "repos_root"):
            if key in raw:
                raw[key] = Path(raw[key])
        return cls(**raw)


def parse_duration(text: str) -> int:
    m = re.fullmatch(r"(\d+)\s*([smhd]?)", str(text).strip().lower())
    if not m:
        raise Refused("Durations look like 30m, 2h or 1d.")
    seconds = int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "": 60}[m.group(2)]
    if not 60 <= seconds <= MAX_SEC:
        raise Refused("The time limit must be between 1 minute and 24 hours.")
    return seconds


class Guard:
    def __init__(self, cfg: GuardConfig, agents: dict[str, dict], runner, verify, auto, clock=time.time,
                 by: str = "owner", bot_network=None) -> None:
        """agents: short name (claude) -> {"uid", "user", "name"}; verify(code) raises Refused if wrong;
        auto(profile name, seconds or None) sets approverd's auto-approve. A bot made on the Bots page has
        "managed": its network rules are its own, so bot_network(info, mode, until or None) asks approverd."""
        self.bot_network = bot_network
        self.cfg, self.agents, self.runner, self.verify, self.auto, self.clock, self.by = \
            cfg, agents, runner, verify, auto, clock, by
        cfg.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.state_path = cfg.state_dir / "state.json"

    # ------------------------------------------------------------- state

    def load(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text())
        return {"off": {}, "applied": {}}

    def save(self, st: dict) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=1))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.state_path)

    def log(self, event: str, **data) -> None:
        line = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())), "by": self.by,
                "event": event, **data}
        with open(self.cfg.log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
        os.chmod(self.cfg.log, 0o640)

    def _who(self, who: str | None) -> str:
        who = who or "all"
        if who != "all" and who not in self.agents:
            raise Refused(f"Unknown agent {who!r}; agents: {', '.join(self.agents)} (or leave it out for all).")
        return who

    def _covered(self, key: str) -> list[str]:
        return list(self.agents) if key == "all" else [key] if key in self.agents else []  # a removed bot

    # ------------------------------------------------------------- commands

    def off(self, who: str | None, seconds: int, parts, network: str, code: str) -> dict:
        who = self._who(who)
        parts = list(dict.fromkeys(parts or DEFAULT_PARTS))
        if not parts or any(p not in PARTS for p in parts):
            raise Refused(f"Parts: {', '.join(PARTS)}.")
        if network not in ("internet", "open"):
            raise Refused("--network is internet or open.")
        if not 60 <= seconds <= MAX_SEC:
            raise Refused("The time limit must be between 1 minute and 24 hours.")
        self.verify(code)  # raises Refused; nothing changes without a valid code
        st = self.load()
        until = self.clock() + seconds
        st["off"][who] = {"until": until, "parts": parts, "network": network, "by": self.by}
        self.save(st)
        self.log("off", who=who, parts=parts, network=network, until=until)
        return self.apply()

    def on(self, who: str | None) -> dict:
        st = self.load()
        keys = list(st["off"]) if who is None else [self._who(who)]
        for key in keys:
            st["off"].pop(key, None)
        self.save(st)
        self.log("on", who=who or "everything")
        return self.apply()

    def expire(self) -> dict:
        st = self.load()
        gone = [k for k, v in st["off"].items() if v["until"] <= self.clock()]
        for key in gone:
            st["off"].pop(key)
        if gone:
            self.save(st)
            self.log("expired", who=gone)
        return self.apply()

    def status(self) -> list[str]:
        st, now, lines = self.load(), self.clock(), []
        for key, v in st["off"].items():
            left = max(0, int(v["until"] - now))
            net = f" (network: {v['network']})" if "network" in v["parts"] else ""
            lines.append(f"OFF for {key}: {', '.join(v['parts'])}{net}, {left // 3600}h{left % 3600 // 60:02d}m left")
        return lines or ["All safeguards on."]

    # ------------------------------------------------------------- applying

    def desired(self, st: dict) -> dict[str, dict]:
        now, want = self.clock(), {a: {"parts": set(), "network": "internet", "until": 0} for a in self.agents}
        for key, v in st["off"].items():
            if v["until"] <= now:
                continue
            for a in self._covered(key):
                want[a]["parts"] |= set(v["parts"])
                want[a]["until"] = max(want[a]["until"], v["until"])
                if v["network"] == "open" and "network" in v["parts"]:
                    want[a]["network"] = "open"
        return want

    def apply(self) -> dict:
        """Make the system match the state: unlock what should be off, relock the rest."""
        st = self.load()
        want = self.desired(st)
        applied = st.setdefault("applied", {})
        git_before_any = any("git" in applied.get(a, []) for a in self.agents)
        git_open = git_before_any
        for a, info in self.agents.items():
            have, need = set(applied.get(a, [])), want[a]["parts"]
            for part in ("data", "git"):
                if part in need and part not in have:
                    getattr(self, f"_unlock_{part}")(info, first=not git_open)
                    git_open = git_open or part == "git"
                elif part in have and part not in need:
                    getattr(self, f"_relock_{part}")(info)
            if "auto" in need:
                self.auto(info["name"], int(want[a]["until"] - self.clock()))
            elif "auto" in have:
                self.auto(info["name"], None)
            if info.get("managed") and "network" in need:
                self.bot_network(info, want[a]["network"], want[a]["until"])
            elif info.get("managed") and "network" in have:
                self.bot_network(info, "protected", None)
            applied[a] = sorted(need)
        git_after_any = any("git" in applied.get(a, []) for a in self.agents)
        if git_before_any and not git_after_any:
            self._git_immutable(True)
            self.log("git-changes", diff=self._git_diff())
        self._network(want)
        self.save(st)
        return want

    def _run(self, *argv) -> dict:
        return self.runner.run(list(argv), timeout=3600)

    def _network(self, want: dict) -> None:
        # Rebuilt every minute by the expire timer, so a firewall reload can't leave stale rules either way.
        self._run("nft", "flush", "chain", "inet", "homebase_agents", "guard")
        for a, info in self.agents.items():
            if "network" not in want[a]["parts"] or info.get("managed"):
                continue
            uid = str(info["uid"])
            if want[a]["network"] == "open":
                self._run("nft", "add", "rule", "inet", "homebase_agents", "guard", "meta", "skuid", uid, "accept")
            else:
                self._run("nft", "add", "rule", "inet", "homebase_agents", "guard", "meta", "skuid", uid, "ip", "daddr", "!=",
                          *PRIVATE4, "accept")
                self._run("nft", "add", "rule", "inet", "homebase_agents", "guard", "meta", "skuid", uid, "ip6", "daddr", "!=",
                          *PRIVATE6, "accept")

    def _data_paths(self) -> list[str]:
        return [d for d in self.cfg.data if Path(d).exists()]

    def _unlock_data(self, info: dict, first: bool = False) -> None:
        for d in self._data_paths():
            self._run("setfacl", "-R", "-m", f"u:{info['user']}:rwX", d)
            self._run("find", d, "-type", "d", "-exec", "setfacl", "-m", f"d:u:{info['user']}:rwX", "{}", "+")

    def _relock_data(self, info: dict) -> None:
        for d in self._data_paths():
            self._run("setfacl", "-R", "-x", f"u:{info['user']}", d)
            self._run("find", d, "-type", "d", "-exec", "setfacl", "-x", f"d:u:{info['user']}", "{}", "+")
            # Files the agent created while data was open become the owner's and read-only like the rest.
            self._run("find", d, "-uid", str(info["uid"]), "-exec", "chown", f"{self.cfg.jak_user}:agents", "{}", "+")
            self._run("find", d, "-perm", "/g+w,o+w", "-exec", "chmod", "g-w,o-w", "{}", "+")

    def _git_paths(self) -> list[Path]:
        out = []
        for repo in sorted(self.cfg.repos_root.iterdir()) if self.cfg.repos_root.exists() else []:
            if repo.name in self.cfg.skip_repos or not (repo / ".git").is_dir():
                continue
            out += [repo / ".git" / p for p in GIT_PATHS if (repo / ".git" / p).exists()]
        return out

    def _unlock_git(self, info: dict, first: bool = False) -> None:
        if first:  # keep a copy so the owner sees what changed when git is locked again
            before = self.cfg.state_dir / "git-before"
            shutil.rmtree(before, ignore_errors=True)
            for p in self._git_paths():
                dest = before / p.parent.parent.name / p.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                if p.is_dir():
                    shutil.copytree(p, dest, symlinks=True)
                else:
                    shutil.copy2(p, dest)
            self._git_immutable(False)
        for p in self._git_paths():
            self._run("setfacl", "-R", "-m", f"u:{info['user']}:rwX", str(p))

    def _relock_git(self, info: dict) -> None:
        for p in self._git_paths():
            self._run("setfacl", "-R", "-x", f"u:{info['user']}", str(p))
            self._run("chown", "-hR", f"{self.cfg.jak_user}:{self.cfg.jak_user}", str(p))
            self._run("chmod", "-R", "go-w", str(p))

    def _git_immutable(self, on: bool) -> None:
        for p in self._git_paths():
            self._run("chattr", "-R", "+i" if on else "-i", str(p))

    def _git_diff(self) -> str:
        before = self.cfg.state_dir / "git-before"
        if not before.exists():
            return ""
        out = []
        for p in self._git_paths():
            old = before / p.parent.parent.name / p.name
            done = self.runner.run(["diff", "-ruN", str(old), str(p)], timeout=60)
            if done["output"].strip():
                out.append(done["output"])
        return "\n".join(out)[:200000]


# ----------------------------------------------------------------- command line


def main(argv: list[str] | None = None) -> None:
    from approverd.core import Config
    from approverd.kinds import Runner
    from approverd.server import call

    parser = argparse.ArgumentParser(prog="agent-guard", description="Turn agents' safeguards off for a while.")
    parser.add_argument("--config", default="/etc/agent-guard.toml")
    parser.add_argument("--approverd-config", default="/etc/approverd.toml")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("off", help="turn safeguards off (needs your code)")
    p.add_argument("agent", nargs="?", help="claude, grok, codex, antigravity or a bot from the Bots page (default: all)")
    p.add_argument("--for", dest="duration", default="1h", help="time limit, e.g. 30m, 2h (max 24h; default 1h)")
    p.add_argument("--only", default=",".join(DEFAULT_PARTS), help=f"parts: {', '.join(PARTS)} (default network,data,git)")
    p.add_argument("--network", choices=("internet", "open"), default="internet")
    p = sub.add_parser("on", help="turn safeguards back on now (no code)")
    p.add_argument("agent", nargs="?")
    sub.add_parser("status")
    sub.add_parser("expire", help="(timer) turn expired ones back on")
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        raise SystemExit("Run it with sudo: sudo agent-guard ...")

    acfg = Config.load(args.approverd_config)
    agents = {a["user"].removeprefix("agent-"): {"uid": uid, **a} for uid, a in acfg.agents.items()}
    sock = str(acfg.socket)
    bots = []
    if Path("/etc/homebase-bots/base.toml").is_file():
        try:
            bots = call({"op": "guard_bots"}, sock)["bots"]
        except SystemExit:  # approverd is down: the others are still locked again on time
            pass
    for bot in bots:
        name = bot["name"] if bot["name"] not in agents else bot["user"].removeprefix("agent-")
        agents[name] = {**bot, "managed": True}

    def verify(code: str) -> None:
        try:
            call({"op": "verify_code", "code": code}, sock)
        except SystemExit as exc:
            raise Refused(str(exc).removeprefix("refused: ")) from None

    def auto(name: str, seconds: int | None) -> None:
        call({"op": "auto", "agent": name, "seconds": seconds}, sock)

    def bot_network(info: dict, mode: str, until: float | None) -> None:
        call({"op": "bot_guard", "uid": info["uid"], "mode": mode, "until": until}, sock)

    guard = Guard(GuardConfig.load(args.config), agents, Runner(), verify, auto,
                  by=os.environ.get("SUDO_USER") or "root", bot_network=bot_network)
    try:
        if args.cmd == "off":
            seconds = parse_duration(args.duration)
            parts = [x.strip() for x in args.only.split(",") if x.strip()]
            print(f"Turning off for {args.agent or 'all agents'}: {', '.join(parts)} for {args.duration}.")
            code = getpass.getpass("Code from your authenticator app: ").strip()
            guard.off(args.agent, seconds, parts, args.network, code)
        elif args.cmd == "on":
            guard.on(args.agent)
        elif args.cmd == "expire":
            guard.expire()
            if Path("/etc/homebase-bots/base.toml").is_file():
                call({"op": "bot_expire"}, sock)
        print("\n".join(guard.status()))
    except Refused as exc:
        raise SystemExit(f"agent-guard: {exc}") from None


if __name__ == "__main__":
    sys.exit(main())
