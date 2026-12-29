"""Who is working on what: one entry per bot, repo and branch, so bots don't edit the same code unaware.

Only overlapping edits require a lead exception. An entry clears by itself when its branch is in main, when the
branch or worktree is gone, or after STALE_HOURS without a commit. The hub may run as the owner while bots can
write the repos, so this module reads git's ref and object files and never runs git: a repo's own settings can
make git start a program.
"""
from __future__ import annotations

import json
import os
import re
import stat
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from homebase.auth import iso, now, parse_iso
from homebase.db import Database
from homebase.secret_scan import find_secret

STALE_HOURS = 24
STALE_DAYS = 1  # kept for older imports; clearing uses STALE_HOURS
NEW = timedelta(hours=1)  # a claim or update may come before its branch and worktree
MAX_PER_BOT, MAX_PATHS = 20, 50
_SHA = re.compile(r"[0-9a-f]{40}")
_WALK_CAP = 50_000
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_BRANCH = re.compile(r"(?!.*\.\.)(?!.*//)[A-Za-z0-9][A-Za-z0-9._/-]{0,199}(?<!/)")
_BASE = re.compile(r"[0-9a-f]{7,40}")
FIELDS = ("repo", "branch", "goal", "paths", "worktree", "base", "thread")


class WorkError(ValueError):
    pass


@dataclass(frozen=True)
class Entry:
    id: int
    bot: str
    repo: str
    branch: str
    goal: str
    paths: list
    worktree: str
    base: str
    thread: str
    updated_at: str
    stale: str = ""  # why it no longer counts, or empty


def _check(values):
    def need(ok, message):
        if not ok:
            raise WorkError(message)

    def line(key, most, least=0):
        text = values.get(key, "")
        need(isinstance(text, str) and least <= len(text.strip()) <= most and text.isprintable(),
             f"{key} must be one line of {least or 'up'} to {most} characters.")
        need(not find_secret(text), f"{key} looks like it holds a credential.")
        return text.strip()

    paths = values.get("paths", [])
    need(isinstance(paths, list) and len(paths) <= MAX_PATHS and all(isinstance(p, str) for p in paths),
         f"paths must be a list of up to {MAX_PATHS} files or folders.")
    clean = []
    for path in paths:
        path = path.strip().removeprefix("./").rstrip("/")
        need(0 < len(path) <= 200 and path.isprintable() and not path.startswith("/") and ".." not in path.split("/"),
             "Give paths relative to the repo's top folder.")
        need("*" not in path, "Name folders, not patterns: src covers everything below it.")
        need(not find_secret(path), "A path looks like it holds a credential.")
        path = os.path.normpath(path)
        if path == ".":
            raise WorkError("Omit paths to claim the whole repository.")
        clean.append(path)
    out = {"repo": line("repo", 64, 1), "branch": line("branch", 200, 1), "goal": line("goal", 200, 1),
           "paths": list(dict.fromkeys(clean)), "worktree": line("worktree", 300), "base": line("base", 40),
           "thread": line("thread", 100)}
    need(_REPO.fullmatch(out["repo"]), "repo is the repo's folder name, such as homebase.")
    need(_BRANCH.fullmatch(out["branch"]), "That is not a branch name.")
    need(not out["worktree"] or out["worktree"].startswith("/"), "worktree must be a full path.")
    need(not out["base"] or _BASE.fullmatch(out["base"]), "base must be a commit id.")
    return out


def _shared(mine, theirs):
    """The files or folders two entries have in common, or None. No paths means the whole repo."""
    if not mine or not theirs:
        return []
    both = [max(a, b, key=len) for a in mine for b in theirs if a == b or a.startswith(b + "/") or b.startswith(a + "/")]
    return list(dict.fromkeys(both)) or None


def _warning(entry, other, name):
    shared = _shared(entry.paths, other.paths)
    if entry.repo != other.repo or shared is None:
        return ""
    text = f"@{name} is working on {other.repo} {other.branch} ({other.goal}), and "
    if not shared:
        return text + "one of you named no paths, which counts as the whole repo."
    text += f"you both touch {', '.join(shared[:5])}{' and more' if len(shared) > 5 else ''}."
    if pins := [p for p in shared if p.endswith("_PIN")]:
        text += f" Whoever merges second has to set {', '.join(pins)} again."
    return text


def _read_bytes(path, limit):
    """A regular file's bytes, or None. Bots can write here: no links, pipes or devices."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        return os.read(fd, limit) if stat.S_ISREG(os.fstat(fd).st_mode) else None
    finally:
        os.close(fd)


def _read(path):
    """A small plain file's text, or None. Bots can write here: no links, pipes or devices."""
    data = _read_bytes(path, 8 << 20)
    return None if data is None else data.decode(errors="replace")


def _ref_sha(git, name, inside):
    """The commit a ref names, from the loose file or packed-refs. None if it is missing or unreadable."""
    loose = git / name
    text = _read(loose) if inside(loose) else None
    if text:
        text = text.strip()
        if text.startswith("ref:"):
            target = text[4:].strip()
            return _ref_sha(git, target, inside) if target.startswith("refs/") and ".." not in target else None
        sha = text.split()[0] if text else ""
        return sha if _SHA.fullmatch(sha) else None
    packed = _read(git / "packed-refs") or ""
    for line in packed.splitlines():
        if not line or line[0] in "#^":
            continue
        sha, _, ref = line.partition(" ")
        if ref.strip() == name and _SHA.fullmatch(sha):
            return sha
    return None


def _parse_idx(data):
    """SHA -> pack offset from a version 1 or 2 pack index."""
    if data[:4] != b"\xfftOc":
        if len(data) < 1024:
            return {}
        count = struct.unpack(">I", data[1020:1024])[0]
        out, off = {}, 1024
        for _ in range(count):
            if off + 24 > len(data):
                return {}
            pos, sha = struct.unpack(">I20s", data[off:off + 24])
            out[sha.hex()] = pos
            off += 24
        return out
    if len(data) < 8 or struct.unpack(">I", data[4:8])[0] != 2:
        return {}
    count = struct.unpack(">I", data[8 + 1020:8 + 1024])[0]
    off = 8 + 1024
    if off + count * 28 + 40 > len(data):
        return {}
    shas = [data[off + i * 20:off + (i + 1) * 20].hex() for i in range(count)]
    off += count * 20 + count * 4
    offsets = list(struct.unpack(f">{count}I", data[off:off + count * 4]))
    off += count * 4
    large = []
    extra = len(data) - 40 - off
    if extra >= 8:
        large = list(struct.unpack(f">{extra // 8}Q", data[off:off + (extra // 8) * 8]))
    out = {}
    for sha, pos in zip(shas, offsets):
        if pos & 0x80000000:
            idx = pos & 0x7FFFFFFF
            if idx >= len(large):
                return {}
            pos = large[idx]
        out[sha] = pos
    return out


def _delta_varint(data, i):
    n = shift = 0
    while True:
        c = data[i]
        i += 1
        n |= (c & 0x7F) << shift
        if not c & 0x80:
            return n, i
        shift += 7


def _apply_delta(base, delta):
    i = 0
    _, i = _delta_varint(delta, i)
    _, i = _delta_varint(delta, i)
    out = bytearray()
    while i < len(delta):
        c = delta[i]
        i += 1
        if c & 0x80:
            cp_off = cp_size = 0
            if c & 0x01:
                cp_off |= delta[i]; i += 1
            if c & 0x02:
                cp_off |= delta[i] << 8; i += 1
            if c & 0x04:
                cp_off |= delta[i] << 16; i += 1
            if c & 0x08:
                cp_off |= delta[i] << 24; i += 1
            if c & 0x10:
                cp_size |= delta[i]; i += 1
            if c & 0x20:
                cp_size |= delta[i] << 8; i += 1
            if c & 0x40:
                cp_size |= delta[i] << 16; i += 1
            if cp_size == 0:
                cp_size = 0x10000
            out += base[cp_off:cp_off + cp_size]
        elif c:
            out += delta[i:i + c]
            i += c
        else:
            raise ValueError("delta")
    return bytes(out)


class _GitObjects:
    """Read commit parents from loose and packed objects. Never starts git."""

    def __init__(self, git, inside):
        self.git, self.inside, self.cache, self.packs = git, inside, {}, None

    def _packs(self):
        if self.packs is not None:
            return self.packs
        self.packs = []
        packdir = self.git / "objects" / "pack"
        if not (self.inside(packdir) and packdir.is_dir()):
            return self.packs
        try:
            names = list(packdir.iterdir())
        except OSError:
            return self.packs
        for idx in names:
            if idx.suffix != ".idx" or not self.inside(idx):
                continue
            data = _read_bytes(idx, 32 << 20)
            pack = _read_bytes(idx.with_suffix(".pack"), 256 << 20)
            if data and pack:
                parsed = _parse_idx(data)
                if parsed:
                    self.packs.append((parsed, pack))
        return self.packs

    def get(self, sha):
        if sha in self.cache:
            return self.cache[sha]
        loose = self.git / "objects" / sha[:2] / sha[2:]
        raw = _read_bytes(loose, 8 << 20) if self.inside(loose) else None
        if raw:
            try:
                body = zlib.decompress(raw)
            except zlib.error:
                return None
            header, _, content = body.partition(b"\x00")
            kind = header.split()[0].decode() if header else ""
            self.cache[sha] = (kind, content)
            return self.cache[sha]
        for idx, pack in self._packs():
            if sha in idx:
                try:
                    kind, content = self._packed(idx, pack, sha)
                except (ValueError, zlib.error, KeyError, IndexError, struct.error):
                    return None
                self.cache[sha] = (kind, content)
                return self.cache[sha]
        return None

    def _packed(self, idx, pack, sha, seen=None):
        seen = seen or set()
        if sha in seen or sha not in idx:
            raise ValueError("pack")
        seen.add(sha)
        offset = idx[sha]
        i = offset
        c = pack[i]
        i += 1
        typ = (c >> 4) & 7
        while c & 0x80:
            c = pack[i]
            i += 1
        kinds = {1: "commit", 2: "tree", 3: "blob", 4: "tag"}
        if typ == 6:
            c = pack[i]
            i += 1
            base_off = c & 0x7F
            while c & 0x80:
                c = pack[i]
                i += 1
                base_off = ((base_off + 1) << 7) | (c & 0x7F)
            base_sha = next(s for s, pos in idx.items() if pos == offset - base_off)
            base_kind, base = self._packed(idx, pack, base_sha, seen)
            return base_kind, _apply_delta(base, zlib.decompress(pack[i:]))
        if typ == 7:
            base_sha = pack[i:i + 20].hex()
            i += 20
            base = self.get(base_sha)
            if not base:
                raise ValueError("delta base")
            return base[0], _apply_delta(base[1], zlib.decompress(pack[i:]))
        if typ not in kinds:
            raise ValueError("type")
        return kinds[typ], zlib.decompress(pack[i:])

    def parents(self, sha):
        got = self.get(sha)
        if not got or got[0] != "commit":
            return None
        parents = []
        for line in got[1].decode(errors="replace").splitlines():
            if line.startswith("parent "):
                parent = line.split()[1]
                if not _SHA.fullmatch(parent):
                    return None
                parents.append(parent)
            elif not line.startswith("tree "):
                break
        return parents

    def ancestor(self, maybe, tip):
        """True if maybe is tip or an ancestor of tip. None if git objects cannot tell."""
        if not (_SHA.fullmatch(maybe or "") and _SHA.fullmatch(tip or "")):
            return None
        if self.get(maybe) is None or self.get(tip) is None:
            return None
        stack, seen = [tip], set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if cur == maybe:
                return True
            parents = self.parents(cur)
            if parents is None:
                return None
            stack.extend(parents)
            if len(seen) > _WALK_CAP:
                return None
        return False


class CommitBase:
    """Commits of one repo under ROOT that are already on its main or LIVE, for comparing new work with what was
    there. Reads files only, never starts git."""

    def __init__(self, root, repo, live=""):
        git = Path(root) / repo / ".git"
        inside = lambda path: Path(os.path.realpath(path)).is_relative_to(os.path.realpath(root))  # noqa: E731
        self.tips, self.objects = [], None
        if _REPO.fullmatch(repo) and inside(git) and git.is_dir():
            self.objects = _GitObjects(git, inside)
            self.tips = [tip for tip in (live, _ref_sha(git, "refs/heads/main", inside)) if tip]

    def get(self, sha):
        return self.objects.get(sha) if self.objects else None

    def trusted(self, sha):
        return bool(self.objects) and any(self.objects.ancestor(sha, tip) for tip in self.tips)


def _in_main(git, branch, inside):
    """True if the branch tip is in main, False if git can tell it is not, None if git cannot tell."""
    if branch == "main":
        return False
    tip = _ref_sha(git, f"refs/heads/{branch}", inside)
    main = _ref_sha(git, "refs/heads/main", inside)
    if not tip or not main:
        return None
    if tip == main:
        # Same tip as main: a new branch with no commits yet, or a fast-forward. Git cannot tell those apart.
        return False
    return _GitObjects(git, inside).ancestor(tip, main)


class WorkList:
    def __init__(self, db: Database, root: Path | None = None, names: dict | None = None):
        """ROOT: the folder with the repos this hub can see, if any. NAMES: profile -> the name shown on the board."""
        self.db, self.root, self.names = db, Path(root) if root else None, names or {}

    # ---------------------------------------------------------------- reading

    def _inside(self, path):
        """Not led out of the shared folder by a link: the hub may see more than the bots who can make one."""
        return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(self.root))

    def _checked(self, values):
        """Also refuse a worktree's folder as the repo: overlaps are found by the repo's one name."""
        values = _check(values)
        link = _read(self.root / values["repo"] / ".git") if self.root else None
        main, found, _ = (link or "").partition("/.git/worktrees/")
        if found:
            raise WorkError(f"{values['repo']} is a worktree of {Path(main).name}. Give that as the repo.")
        return values

    def _stale(self, entry):
        last = parse_iso(entry.updated_at)
        fresh = now() - last < NEW
        git = self.root / entry.repo / ".git" if self.root else None
        saw_git = False
        if git and self._inside(git) and git.is_dir() and not (git / "reftable").exists():
            saw_git = True
            name = f"refs/heads/{entry.branch}"
            packed = (_read(git / "packed-refs") or "").splitlines()
            loose = self._inside(git / name) and _read(git / name) is not None
            if not loose and not any(line.endswith(" " + name) for line in packed):
                return "" if fresh else "its branch is gone"
            log = git / "logs" / name
            try:
                if self._inside(log):
                    last = max(last, datetime.fromtimestamp(os.lstat(log).st_mtime, timezone.utc))
            except OSError:
                pass  # no log of this branch: its updates have to do
            merged = _in_main(git, entry.branch, self._inside)
            if merged:
                return "its branch is in main"
            tree = Path(entry.worktree or "/")
            if not fresh and self.root in tree.parents and not (self._inside(tree) and tree.is_dir()):
                return "its worktree is gone"
        idle = now() - last
        if idle >= timedelta(hours=STALE_HOURS):
            hours = int(idle.total_seconds() // 3600)
            return f"no commit for {hours} hours" if saw_git else f"no update or commit for {hours} hours"
        return ""

    def _merged(self, entry):
        """A leftover whose branch is already in main must not block, even before cleanup deletes it."""
        git = self.root / entry.repo / ".git" if self.root else None
        if not (git and self._inside(git) and git.is_dir() and not (git / "reftable").exists()):
            return False
        return bool(_in_main(git, entry.branch, self._inside))

    def entries(self, repo=None) -> list[Entry]:
        """Newest update first. Claims that have cleared are dropped here, including on the first run after deploy."""
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM active_work ORDER BY updated_at DESC, id DESC").fetchall()
        out, gone = [], []
        for row in rows:
            entry = Entry(**{**dict(row), "paths": json.loads(row["paths"])})
            reason = self._stale(entry)
            if reason:
                gone.append((entry.id, entry.updated_at))
            elif repo in (None, entry.repo):
                out.append(entry)
        if gone:
            with self.db.transaction() as conn:
                conn.executemany("DELETE FROM active_work WHERE id=? AND updated_at=?", gone)
        return out

    def warnings(self, entry) -> list[str]:
        return [w for other in self.entries(entry.repo)
                if other.id != entry.id and other.bot != entry.bot and not other.stale 
                and (w := _warning(entry, other, self.names.get(other.bot, other.bot)))]

    # ---------------------------------------------------------------- a bot's own entries

    def allow_overlap(self, bot, entry_id, requester, branch):
        """An exception is specific to one existing claim, recipient and branch."""
        from homebase import talk

        with self.db.transaction() as conn:
            row = conn.execute("""SELECT p.id FROM talk_work w JOIN talk_projects p ON w.project=p.id
                JOIN active_work a ON a.id=w.work
                WHERE w.work=? AND p.finished IS NULL AND (p.lead=? OR a.bot=? OR EXISTS (SELECT 1 FROM job_steps s
                    WHERE s.project_id=p.id AND s.bot=? AND s.status IN ('working','switching')))""",
                               (entry_id, bot, bot, bot)).fetchone()
            if not row:
                raise WorkError("Only the project's lead, the bot on its current step or the claim's own bot "
                                "can allow this overlap.")
            if not isinstance(branch, str) or not _BRANCH.fullmatch(branch):
                raise WorkError("Name the allowed branch.")
            try:
                other = talk.profile(conn, requester)
            except ValueError as exc:
                raise WorkError(str(exc)) from exc
            conn.execute("INSERT OR IGNORE INTO talk_overlap VALUES(?,?,?)", (entry_id,other,branch))

    def _guard(self, conn, bot, entry_id, project, chat):
        from homebase import talk

        old = conn.execute("SELECT project,chat FROM talk_work WHERE work=?", (entry_id,)).fetchone()
        if old and ((project is not None and project != old[0]) or (chat is not None and chat != old[1])):
            raise WorkError("Release the previous job before switching projects or chats.")
        project, chat = old if old else (1 if project is None else project, chat)
        if type(project) is not int or not 0 < project < 2**53:
            raise WorkError("Invalid project.")
        if project == 1:
            talk.standing(conn, bot)
        if not conn.execute("""SELECT 1 FROM talk_projects p JOIN talk_members m ON p.id=m.project
            WHERE p.id=? AND m.bot=? AND p.finished IS NULL""", (project,bot)).fetchone():
            raise WorkError("Open project membership required.")
        if chat is not None and (type(chat) is not int or not 0 < chat < 2**53 or not conn.execute(
                """SELECT 1 FROM talk_chats c JOIN talk_people t ON c.id=t.chat
                WHERE c.id=? AND c.project=? AND c.archived IS NULL AND t.bot=?""", (chat,project,bot)).fetchone()):
            raise WorkError("Choose an open chat in your project.")
        mine = self._own(conn, bot, entry_id)
        entry = Entry(**{**dict(mine), "paths":json.loads(mine["paths"])})
        for row in conn.execute("SELECT * FROM active_work WHERE repo=? AND bot<>?", (entry.repo,bot)):
            other = Entry(**{**dict(row), "paths":json.loads(row["paths"])})
            msg = _warning(entry,other,self.names.get(other.bot,other.bot))
            if not msg or self._stale(other) or self._merged(other):
                continue
            if not conn.execute("SELECT 1 FROM talk_overlap WHERE work=? AND bot=? AND branch=?",
                                (other.id,bot,entry.branch)).fetchone():
                raise WorkError(f"Edit claim refused. {msg} The project lead can allow overlap with #{other.id}.")
        conn.execute("INSERT OR IGNORE INTO talk_work VALUES(?,?,?)", (entry_id,project,chat))

    def claim(self, bot, project=None, chat=None, **values):
        """Add this bot's entry for a repo and branch, or replace the one it has. Returns it and what overlaps."""
        values, stamp = self._checked(values), iso(now())
        with self.db.transaction() as conn:
            row = conn.execute("SELECT id FROM active_work WHERE bot=? AND repo=? AND branch=?",
                               (bot, values["repo"], values["branch"])).fetchone()
            if row is None:
                if conn.execute("SELECT COUNT(*) FROM active_work WHERE bot=?", (bot,)).fetchone()[0] >= MAX_PER_BOT:
                    raise WorkError(f"You have {MAX_PER_BOT} entries. Release the ones you finished.")
                row = conn.execute("INSERT INTO active_work(bot,repo,branch,goal,paths,worktree,base,thread,updated_at)"
                                   " VALUES(?,?,?,'','[]','','','',?) RETURNING id",
                                   (bot, values["repo"], values["branch"], stamp)).fetchone()
            before = self._own(conn,bot,row["id"])
            if json.loads(before["paths"]) != values["paths"]:
                conn.execute("DELETE FROM talk_overlap WHERE work=?", (row["id"],))
            self._write(conn, row["id"], values, stamp)
            self._guard(conn,bot,row["id"],project,chat)
        return self._result(row["id"])

    def update(self, bot, entry_id, project=None, chat=None, **values):
        """Change some fields, or only the date."""
        with self.db.transaction() as conn:
            row = self._own(conn, bot, entry_id)
            merged = self._checked({**{k: row[k] for k in FIELDS}, "paths": json.loads(row["paths"]), **values})
            taken = conn.execute("SELECT id FROM active_work WHERE bot=? AND repo=? AND branch=? AND id<>?",
                                 (bot, merged["repo"], merged["branch"], entry_id)).fetchone()
            if taken:
                raise WorkError(f"You already have #{taken['id']} for that branch.")
            if merged["repo"] != row["repo"] or json.loads(row["paths"]) != merged["paths"]:
                conn.execute("DELETE FROM talk_overlap WHERE work=?", (entry_id,))
            self._write(conn, entry_id, merged, iso(now()))
            self._guard(conn,bot,entry_id,project,chat)
        return self._result(entry_id)

    def release(self, bot, entry_id):
        with self.db.transaction() as conn:
            self._own(conn, bot, entry_id)
            conn.execute("DELETE FROM active_work WHERE id=?", (entry_id,))

    def clear(self, entry_id):
        """The owner's: any entry."""
        with self.db.transaction() as conn:
            if conn.execute("DELETE FROM active_work WHERE id=?", (entry_id,)).rowcount == 0:
                raise WorkError(f"No active work #{entry_id}.")

    def _own(self, conn, bot, entry_id):
        row = conn.execute("SELECT * FROM active_work WHERE id=?", (entry_id,)).fetchone()
        if row is None:
            raise WorkError(f"No active work #{entry_id}.")
        if row["bot"] != bot:
            raise WorkError(f"#{entry_id} is @{self.names.get(row['bot'], row['bot'])}'s. Only that bot or the owner can change it.")
        return row

    @staticmethod
    def _write(conn, entry_id, values, stamp):
        conn.execute("UPDATE active_work SET repo=?, branch=?, goal=?, paths=?, worktree=?, base=?, thread=?, updated_at=?"
                     " WHERE id=?", (values["repo"], values["branch"], values["goal"], json.dumps(values["paths"]),
                                     values["worktree"], values["base"], values["thread"], stamp, entry_id))

    def _result(self, entry_id):
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM active_work WHERE id=?", (entry_id,)).fetchone()
        if row is None:
            raise WorkError(f"No active work #{entry_id}.")
        entry = Entry(**{**dict(row), "paths": json.loads(row["paths"]), "stale": ""})
        return entry, [] if self._merged(entry) else self.warnings(entry)
