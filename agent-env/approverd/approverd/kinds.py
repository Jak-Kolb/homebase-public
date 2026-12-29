"""Proposal kinds: how each is frozen, shown to the owner, and run.

freeze(spec, agent, svc) validates what the agent asked for, copies anything it depends on
into approverd's storage (file contents, commits), and returns (frozen spec, review text,
flags). The review is built from the frozen spec, never from the agent's own words.
execute(frozen, svc) runs it and returns {"exit": int, "output": str}.

Commands go through svc.runner (Runner below: as root, or as a named user via runuser,
with a clean environment). Tests substitute a runner that doesn't need root.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import secrets
import shlex
import shutil
import subprocess
from pathlib import Path

from approverd.core import Refused

CLEAN_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
UNIT_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,128}\.(service|timer|target|socket)$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
ARG_RE = re.compile(r"^[A-Za-z0-9:._/@-]{1,128}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REF_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
TEXT_DIFF_MAX = 1024 * 1024
ATTRIBUTION = re.compile(r"^\s*(co-authored-by:|generated with\b|🤖 generated)", re.I | re.M)
SECRETS = (  # same shapes as homebase's secret_scan.py
    ("homebase token", re.compile(r"\bshm_[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}")),
    ("xAI API key", re.compile(r"\bxai-[A-Za-z0-9]{40,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Hugging Face token", re.compile(r"\bhf_[A-Za-z0-9]{30,}")),
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
)


class Runner:
    """Runs commands as root (approverd's own user) or, with user=, as that Unix user."""

    def run(self, argv, *, user=None, cwd="/", timeout=600, env=None, stdout_path=None) -> dict:
        argv = list(argv)
        if user:
            argv = ["runuser", "-u", user, "--", *argv]
        try:
            if stdout_path:
                with open(stdout_path, "wb") as out:
                    proc = subprocess.run(argv, cwd=cwd, env=env or CLEAN_ENV, stdin=subprocess.DEVNULL,
                                          stdout=out, stderr=subprocess.PIPE, timeout=timeout)
                return {"exit": proc.returncode, "output": proc.stderr.decode("utf-8", "replace")}
            proc = subprocess.run(argv, cwd=cwd, env=env or CLEAN_ENV, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"exit": 124, "output": f"timed out after {timeout} s"}
        except OSError as exc:
            return {"exit": 127, "output": str(exc)}
        return {"exit": proc.returncode, "output": proc.stdout.decode("utf-8", "replace")}


# ----------------------------------------------------------------- shared checks


def _argv(spec: dict) -> list[str]:
    argv = spec.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and "\0" not in a for a in argv):
        raise Refused("argv must be a non-empty list of strings.")
    if sum(len(a) for a in argv) > 65536:
        raise Refused("argv is too long.")
    return argv


def _cwd(spec: dict) -> str:
    cwd = str(spec.get("cwd") or "/")
    if not cwd.startswith("/") or "\0" in cwd:
        raise Refused("cwd must be an absolute path.")
    return cwd


def _timeout(spec: dict) -> int:
    try:
        value = int(spec.get("timeout") or 600)
    except (TypeError, ValueError):
        raise Refused("timeout must be a number of seconds.") from None
    if not 1 <= value <= 3600:
        raise Refused("timeout must be 1-3600 seconds.")
    return value


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_from_agent(svc, agent: dict, source: str) -> dict:
    """Copy SOURCE into approverd's storage, reading it as the agent's own Unix user (so it can
    only hand over files it can read). Returns {payload, sha256, size}."""
    if not isinstance(source, str) or not source.startswith("/") or "\0" in source:
        raise Refused("source must be an absolute path to a file the agent can read.")
    token = secrets.token_hex(8)
    dest = svc.payload_dir(token) / "content"
    done = svc.runner.run(["cat", "--", source], user=agent["user"], stdout_path=dest, timeout=1800)
    if done["exit"] != 0:
        dest.unlink(missing_ok=True)
        raise Refused(f"Couldn't read {source} as {agent['user']}: {done['output'].strip()[:300]}")
    size = dest.stat().st_size
    if size > svc.cfg.max_payload_bytes:
        dest.unlink()
        raise Refused(f"{source} is {size} bytes; the limit is {svc.cfg.max_payload_bytes}.")
    return {"payload": f"{token}/content", "sha256": _sha256(dest), "size": size}


def _payload(svc, frozen: dict) -> Path:
    path = svc.cfg.state_dir / "payloads" / frozen["payload"]
    if _sha256(path) != frozen["sha256"]:
        raise Refused("The stored content no longer matches what was reviewed.")
    return path


def _describe_change(old: Path | None, new: Path, size: int, sha: str) -> tuple[str, str | None]:
    lines = [f"new: {size} bytes, sha256 {sha}"]
    old_sha = None
    if old is not None and old.exists():
        old_sha = _sha256(old)
        lines.insert(0, f"old: {old.stat().st_size} bytes, sha256 {old_sha}")
        if old.stat().st_size <= TEXT_DIFF_MAX and size <= TEXT_DIFF_MAX:
            try:
                a = old.read_text(encoding="utf-8").splitlines(keepends=True)
                b = new.read_text(encoding="utf-8").splitlines(keepends=True)
                diff = list(difflib.unified_diff(a, b, "current", "proposed"))
                lines.append("".join(diff[:400]) + ("\n[diff truncated]" if len(diff) > 400 else "") or "(no change)")
            except UnicodeDecodeError:
                lines.append("(binary file: compare the hashes)")
    else:
        lines.insert(0, "old: (does not exist; this adds the file)")
    return "\n".join(lines), old_sha


def _install(svc, target: Path, payload: Path, old_sha: str | None, backup_key: str, mode: int | None = None) -> str:
    """Replace TARGET with PAYLOAD if TARGET is still what the owner reviewed; keep the old one."""
    current = _sha256(target) if target.exists() else None
    if current != old_sha:
        raise Refused(f"{target} changed since the proposal was reviewed; propose again.")
    if target.exists():
        backup = svc.cfg.state_dir / "backups" / backup_key
        backup.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(target, backup / target.name)
        st = target.stat()
    else:
        st = target.parent.stat()
    tmp = target.with_name(f".{target.name}.approverd-{secrets.token_hex(4)}")
    shutil.copyfile(payload, tmp)
    os.chown(tmp, st.st_uid, st.st_gid) if os.geteuid() == 0 else None
    os.chmod(tmp, mode if mode is not None else (st.st_mode & 0o7777 if target.exists() else 0o644))
    os.replace(tmp, target)
    return f"wrote {target}" + (f" (old copy kept in {svc.cfg.state_dir / 'backups' / backup_key})" if current else "")


# ----------------------------------------------------------------- kinds


class RootCommand:
    def freeze(self, spec, agent, svc):
        argv, cwd, timeout = _argv(spec), _cwd(spec), _timeout(spec)
        review = f"Run as root in {cwd} (timeout {timeout} s):\n  {shlex.join(argv)}"
        return {"argv": argv, "cwd": cwd, "timeout": timeout}, review, ["root command: full control of this machine"]

    def execute(self, spec, svc):
        return svc.runner.run(spec["argv"], cwd=spec["cwd"], timeout=spec["timeout"])


class AsAgent:
    def freeze(self, spec, agent, svc):
        target = svc.agent_named(str(spec.get("agent") or ""))
        if target is None:
            raise Refused("agent must be one of: " + ", ".join(a["name"] for a in svc.agents().values()))
        argv, cwd, timeout = _argv(spec), _cwd(spec), _timeout(spec)
        frozen = {"agent": target["name"], "user": target["user"], "proposer": agent["name"],
                  "argv": argv, "cwd": cwd, "timeout": timeout, **({"home": target["home"]} if "home" in target else {})}
        review = (f"Run as {target['name']} (Unix user {target['user']}), proposed by {agent['name']}, "
                  f"in {cwd} (timeout {timeout} s):\n  {shlex.join(argv)}")
        flags = [f"acts as another agent ({target['name']}); the record names {agent['name']} as proposer"] \
            if target["name"] != agent["name"] else []
        return frozen, review, flags

    def execute(self, spec, svc):
        env = {**CLEAN_ENV, "HOME": spec.get("home", f"/home/{spec['user']}"), "APPROVERD_PROPOSED_BY": spec["proposer"],
               "APPROVERD_APPROVED_BY": "owner"}
        return svc.runner.run(spec["argv"], user=spec["user"], cwd=spec["cwd"], timeout=spec["timeout"], env=env)


class ServiceAction:
    def freeze(self, spec, agent, svc):
        scope, unit, action = spec.get("scope", "system"), str(spec.get("unit") or ""), spec.get("action")
        allowed = svc.cfg.services_system if scope == "system" else svc.cfg.services_user if scope == "user" else None
        if allowed is None:
            raise Refused("scope must be system or user.")
        if action not in ("start", "stop", "restart") or not UNIT_RE.fullmatch(unit):
            raise Refused("action must be start, stop or restart, with a unit name like foo.service.")
        if unit not in allowed:
            raise Refused(f"{unit} is not on approverd's {scope} service list; propose a root command instead.")
        whose = "system unit" if scope == "system" else f"{svc.cfg.jak_user}'s user unit"
        return {"scope": scope, "unit": unit, "action": action}, f"{action} {unit} ({whose})", []

    def execute(self, spec, svc):
        if spec["scope"] == "system":
            return svc.runner.run(["systemctl", spec["action"], spec["unit"]], timeout=120)
        return svc.runner.run(["systemctl", "--user", "-M", f"{svc.cfg.jak_user}@", spec["action"], spec["unit"]],
                              timeout=120)


class DeployHub:
    def freeze(self, spec, agent, svc):
        commit = str(spec.get("commit") or "").lower()
        if not SHA_RE.fullmatch(commit):
            raise Refused("commit must be a full 40-character commit id (git rev-parse HEAD).")
        repo = str(Path(svc.cfg.repos_root) / svc.cfg.hub_repo)
        log = svc.runner.run(["git", "-C", repo, "log", "-n", "10", "--format=%h %ad %an %s", "--date=short", commit],
                             user=svc.cfg.jak_user, timeout=60)
        if log["exit"] != 0:
            raise Refused(f"{commit} is not a commit in {repo}.")
        review = (f"Deploy homebase at commit {commit} with {svc.cfg.hub_deploy} (homebase exactly as in that "
                  f"commit; ml_practice and study_app from their working trees when it runs).\n"
                  f"Recent history:\n{log['output']}")
        return {"commit": commit}, review, ["restarts homebase"]

    def execute(self, spec, svc):
        return svc.runner.run([svc.cfg.hub_deploy, "--commit", spec["commit"], "--yes"], user=svc.cfg.jak_user,
                              timeout=1800)


class Profile:
    VERBS = {"grant", "ungrant", "honor", "bind"}

    def freeze(self, spec, agent, svc):
        target = str(spec.get("agent") or "")
        changes = spec.get("changes")
        if not NAME_RE.fullmatch(target) or not isinstance(changes, list) or not changes:
            raise Refused('Give agent (a profile name) and changes, e.g. [["grant", "llm:ask"], ["honor", "off"]].')
        commands = []
        for change in changes:
            if not isinstance(change, list) or not change or change[0] not in self.VERBS:
                raise Refused(f"Each change starts with one of: {', '.join(sorted(self.VERBS))}.")
            args = [str(a) for a in change[1:]]
            if not args or not all(ARG_RE.fullmatch(a) or a == "--ip" for a in args):
                raise Refused(f"Bad arguments in {change!r}.")
            commands.append(["mcp-token", change[0], target, *args])
        review = "\n".join("homebase-admin " + shlex.join(c) for c in commands)
        flags = []
        if target == agent["name"]:
            flags.append("changes the proposing agent's own access")
        if any(c[1] == "honor" and c[3:] == ["on"] for c in commands):
            flags.append("honor on: the agent's binding stops being enforced")
        return {"agent": target, "commands": commands}, review, flags

    def execute(self, spec, svc):
        out = []
        for command in spec["commands"]:
            done = svc.runner.run([svc.cfg.hub_admin, *command], user=svc.cfg.jak_user, timeout=60)
            out.append(f"$ homebase-admin {shlex.join(command)}\n{done['output']}")
            if done["exit"] != 0:
                return {"exit": done["exit"], "output": "\n".join(out)}
        return {"exit": 0, "output": "\n".join(out)}


class DataWrite:
    def freeze(self, spec, agent, svc):
        dest = Path(str(spec.get("dest") or ""))
        if not dest.is_absolute() or dest.is_symlink() or ".." in dest.parts:
            raise Refused("dest must be an absolute path (not a symlink).")
        parent = os.path.realpath(dest.parent)
        roots = [os.path.realpath(r) for r in svc.cfg.data_roots]
        if not any(parent == r or parent.startswith(r + os.sep) for r in roots):
            raise Refused(f"dest must be inside a protected data folder: {', '.join(svc.cfg.data_roots) or 'none set'}.")
        dest = Path(parent) / dest.name
        if dest.exists() and not dest.is_file():
            raise Refused(f"{dest} is not a regular file.")
        copied = _copy_from_agent(svc, agent, spec.get("source"))
        change, old_sha = _describe_change(dest, svc.cfg.state_dir / "payloads" / copied["payload"],
                                           copied["size"], copied["sha256"])
        frozen = {"dest": str(dest), "old_sha256": old_sha, **copied}
        flags = ["overwrites research data (the old version is kept)"] if old_sha else ["adds a file to research data"]
        return frozen, f"Write {dest}\n{change}", flags

    def execute(self, spec, svc):
        payload = _payload(svc, spec)
        note = _install(svc, Path(spec["dest"]), payload, spec["old_sha256"], spec["payload"].split("/")[0])
        return {"exit": 0, "output": note}


class GitFile:
    def freeze(self, spec, agent, svc):
        repo, path = str(spec.get("repo") or ""), str(spec.get("path") or "")
        if not NAME_RE.fullmatch(repo):
            raise Refused("repo must be a folder name under the shared code area.")
        hook = re.fullmatch(r"hooks/([a-z][a-z-]{1,40})", path)
        if path not in ("config", "info/exclude") and not hook:
            raise Refused("path must be config, info/exclude or hooks/<name>.")
        target = Path(svc.cfg.repos_root) / repo / ".git" / path
        if not target.parent.is_dir() or target.is_symlink():
            raise Refused(f"{target.parent} is not a git folder.")
        copied = _copy_from_agent(svc, agent, spec.get("source"))
        change, old_sha = _describe_change(target, svc.cfg.state_dir / "payloads" / copied["payload"],
                                           copied["size"], copied["sha256"])
        flags = ["git hook: runs as everyone who uses this repo, you included"] if hook else []
        return {"target": str(target), "hook": bool(hook), "old_sha256": old_sha, **copied}, \
            f"Replace {target}\n{change}", flags

    def execute(self, spec, svc):
        target, payload = Path(spec["target"]), _payload(svc, spec)
        svc.runner.run(["chattr", "-i", str(target)], timeout=30) if target.exists() else None
        try:
            note = _install(svc, target, payload, spec["old_sha256"], spec["payload"].split("/")[0],
                            mode=0o755 if spec["hook"] else 0o644)
        finally:
            if target.exists():
                svc.runner.run(["chattr", "+i", str(target)], timeout=30)
        return {"exit": 0, "output": note + " (immutable again)"}


class Push:
    def freeze(self, spec, agent, svc):
        repo, ref, branch = str(spec.get("repo") or ""), str(spec.get("ref") or ""), str(spec.get("branch") or "")
        force = spec.get("force") is True
        if not NAME_RE.fullmatch(repo) or not REF_RE.fullmatch(ref) or not REF_RE.fullmatch(branch) or ".." in ref + branch:
            raise Refused("Give repo (folder name), ref (branch or commit id) and branch (where to push).")
        user, source = svc.cfg.jak_user, str(Path(svc.cfg.repos_root) / repo)
        git = lambda *args, cwd=None: svc.runner.run(["git", *args], user=user, timeout=300, cwd=cwd or "/")  # noqa: E731
        url = git("-C", source, "config", "--get", "remote.origin.url")
        if url["exit"] != 0 or not url["output"].strip():
            raise Refused(f"{repo} has no origin remote.")
        url = url["output"].strip()
        mirror = str((svc.cfg.mirrors_dir or svc.cfg.state_dir / "mirrors") / f"{repo}.git")
        if not Path(mirror).exists():
            git("init", "-q", "--bare", mirror)
        # Copy the commits out of the shared repo; from here on only the mirror is used.
        fetched = git("-C", mirror, "-c", "core.hooksPath=/dev/null", "fetch", "-q", "--no-tags", source,
                      "+refs/heads/*:refs/approverd/source/*")
        if fetched["exit"] != 0:
            raise Refused(f"Couldn't read {repo}: {fetched['output'][:300]}")
        resolved = git("-C", mirror, "rev-parse", "--verify", "--quiet",
                       f"{ref}^{{commit}}" if SHA_RE.fullmatch(ref) else f"refs/approverd/source/{ref}^{{commit}}")
        sha = resolved["output"].strip()
        if resolved["exit"] != 0 or not SHA_RE.fullmatch(sha):
            raise Refused(f"{ref} is not a branch or commit of {repo}.")
        remote = git("ls-remote", url, f"refs/heads/{branch}")
        if remote["exit"] != 0:
            raise Refused(f"Couldn't reach {url}: {remote['output'][:300]}")
        remote_sha = remote["output"].split()[0] if remote["output"].strip() else None
        known = remote_sha and git("-C", mirror, "cat-file", "-e", f"{remote_sha}^{{commit}}")["exit"] == 0
        span = f"{remote_sha}..{sha}" if known else sha
        log = git("-C", mirror, "log", "--format=%H%x1f%an <%ae>%x1f%B%x1e", *(["-n", "50"] if not known else []), span)
        commits = [c.strip("\n").split("\x1f") for c in log["output"].split("\x1e") if c.strip()]
        if any(ATTRIBUTION.search(c[2]) for c in commits if len(c) == 3):
            raise Refused("A commit message has an AI attribution line (Co-Authored-By / Generated with); remove it.")
        # Every commit being pushed, patch and message, is scanned (up to 50 when the remote's history is unknown).
        limit = [] if known else ["-n", "50"]
        patch = git("-C", mirror, "log", "-p", "--format=%B", *limit, span)["output"]
        found = sorted({kind for kind, pattern in SECRETS if pattern.search(patch)})
        if found:
            raise Refused(f"The changes contain what looks like a {', '.join(found)}; remove it before proposing.")
        stat = (git("-C", mirror, "diff", "--stat", span)["output"] if known
                else git("-C", mirror, "log", "--shortstat", "--format=%h", *limit, span)["output"])
        lines = [f"Push {sha} to {url} as branch {branch}" + (" (FORCE, with lease)" if force else "")]
        lines.append(f"remote {branch} is at {remote_sha or '(new branch)'}" + ("" if known or not remote_sha
                                                                                  else " (not in this history)"))
        lines.append(f"{len(commits)} commit(s):")
        lines += [f"  {c[0][:12]} {c[1]}  {c[2].splitlines()[0] if c[2] else ''}" for c in commits if len(c) == 3]
        lines += ["", stat.strip(), "", "Secret scan: clean. Attribution check: clean."]
        flags = []
        if repo in svc.cfg.public_repos:
            flags.append("PUBLIC repo: this publishes the changes")
        if force:
            flags.append("force push: rewrites the remote branch")
        if remote_sha and not known:
            flags.append("the remote branch has commits this push doesn't include")
        frozen = {"repo": repo, "url": url, "sha": sha, "branch": branch, "force": force, "remote_sha": remote_sha,
                  "mirror": mirror}
        return frozen, "\n".join(lines), flags

    def contains(self, old: dict, new: dict, svc) -> bool:
        """Whether the new frozen push makes the old one unnecessary: same remote and branch, neither
        forced, and the old commit is the new one or one of its ancestors."""
        if old.get("url") != new.get("url") or old.get("branch") != new.get("branch") or old.get("force") or new.get("force"):
            return False
        if old.get("sha") == new.get("sha"):
            return True
        done = svc.runner.run(["git", "-C", new["mirror"], "merge-base", "--is-ancestor", old["sha"], new["sha"]],
                              user=svc.cfg.jak_user, timeout=60)
        return done["exit"] == 0

    def execute(self, spec, svc):
        lease = [f"--force-with-lease=refs/heads/{spec['branch']}:{spec['remote_sha'] or ''}"] if spec["force"] else []
        return svc.runner.run(["git", "-C", spec["mirror"], "push", "--no-verify", *lease, spec["url"],
                               f"{spec['sha']}:refs/heads/{spec['branch']}"], user=svc.cfg.jak_user, timeout=600)


KINDS = {
    "root": RootCommand(),
    "as-agent": AsAgent(),
    "service": ServiceAction(),
    "deploy-hub": DeployHub(),
    "profile": Profile(),
    "data-write": DataWrite(),
    "git-file": GitFile(),
    "push": Push(),
}
