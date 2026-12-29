"""Who owns each material (per-user Materials), and copying or moving one's own to another account.

Rights come from ownership alone. Being an admin gives none: an admin sees, changes and copies only
its own materials, like everyone else. Ownership lives in hub.db:

- material_owners(path, user_id): the account that owns a material, and the subject folders it made.
- material_home: the one account whose library is the notes root itself (the hub's setup owner).
  Every other account, other admins included, has its own folder, <root>/@<username>/
  (notes.library_for).

What was in the root before per-user libraries is recorded as that account's once, when the hub first
starts with this version (adopt). After that a file without a row belongs to nobody and no one can
read it through the hub: one copied in by hand, or one a deleted account left. The hub's owner can take
the ones in the root with `homebase-admin materials claim`.

NotesView applies this to every read (list, search, viewer, download, highlights, tutor grounding, the
notes MCP tools). An agent reads as the account it is bound to (mcp_access.reader).

Ask and tutor chats from before per-user libraries may quote the shared one. For every account but the
owner, they are set aside at start from the first such answer on (set_aside_old_chats). An answer that
used a file its reader owned then stays in that reader's chat after the file is moved or trashed.

To give an account a material, an admin copies (or moves) one of its own into that account's library
(transfer): an independent file the account owns and may edit or trash, counted against its quota.
Changes to either copy never reach the other. Highlights are never copied. Nothing the admin gets back
says what else is in that library.

Rows follow the files: every change to ownership, and every write or trash that goes with one,
runs under one lock and one BEGIN IMMEDIATE transaction. Trash moves the file first and drops
its rows; a save clears rows left by a file that vanished outside the hub, writes, then records
the owner. Rows for files that no longer exist are pruned at startup, unless the folder looks
unmounted or the prune would drop a large share of rows.

Known limits, accepted because only the hub and the hub's owner write the Materials folder:
a file replaced outside the hub at an existing path keeps that path's owner; writes made
outside the hub can race the hub's checks; a subject folder left by a deleted account keeps its spelling when the new account
with that name takes it over; whoever runs the hub's computer can read its files there.
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from homebase.auth import User, _row_user
from homebase.config import paths_recorded
from homebase.db import Database, owner_account
from homebase.notes import MISSING, TRASH_DIR, NoteError, NoteInfo, NotesStore, NotesView, check_subject, library_for

log = logging.getLogger("homebase.materials")

NOTES_CHAT_ID = "notes"  # the tool id of the Ask panel on the Materials pages

# Startup prune refuses to drop more than this many rows, or this share of all rows, at once:
# that looks like a missing or wrongly mounted Materials folder, not files someone removed.
PRUNE_MAX_ROWS = 25
PRUNE_MAX_FRACTION = 0.2

FOREIGN = "You can only add or change materials in your own library."
TAKEN = "That name is already used in your library; choose another."
VIEW_ONLY = "You have view-only access to this material."
SHARE_ACCESS = ("view", "edit")
NO_PATHS = ("Account libraries are off until homebase records where its data is, which it does once it has "
            "started (see its log).")


class AccessError(PermissionError):
    """A write the account may not make (HTTP 403)."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normal(rel: str) -> str:
    return "/".join((rel or "").strip().replace("\\", "/").strip("/").split("/"))


class Materials:
    def __init__(self, db: Database, store: NotesStore, quota_mb: int = 1024, *,
                 user_data_allowed: Callable[[], bool] = paths_recorded) -> None:
        """USER_DATA_ALLOWED: whether a new account library may be made now. In the hub, once it
        has recorded its paths (config.paths_recorded); in an admin command, once it has checked
        them against the hub's (Config.verified_paths)."""
        self.db = db
        self.store = store
        self.quota_bytes = max(0, quota_mb) * 1024 * 1024
        self.lock = threading.RLock()
        self.user_data_allowed = user_data_allowed
        self._home: tuple[int, str] | None = None  # material_home once it is recorded; it never changes

    def _mark_library(self, library: str, made: Callable[[Path], None] | None = None) -> None:
        """store.mark_library, but a library that isn't there yet is only made once the hub's paths
        are recorded: the deploy script's rollback check relies on "no paths file, no libraries"."""
        if not self.store.is_library(library) and not self.user_data_allowed():
            raise NoteError(NO_PATHS)
        self.store.mark_library(library, made=made)

    # ------------------------------------------------------------------ who

    def home(self) -> tuple[int, str] | None:
        """(user id, account uid) of the account whose library is the notes root: the recorded one, or
        until then the hub's owner. Never decided by who is an admin once it is recorded."""
        if self._home is None:
            with self.db.connect() as conn:
                row = conn.execute("SELECT user_id, account_uid FROM material_home").fetchone()
                if row is None:
                    return owner_account(conn)
                self._home = (row["user_id"], row["account_uid"])
        return self._home

    def _is_home(self, user: User) -> bool:
        return self.home() == (user.id, user.account_uid)

    def adopt(self, *, writing: bool = False) -> int:
        """Once per hub: record the notes root as its owner's library, and everything already in it as
        that account's. Returns how many files. Waits while the folder is missing or empty (it may not be
        mounted) unless the hub is about to write there, and while the hub has no single owner."""
        with self.lock:
            self.home()
            if self._home is not None:
                return 0
            root = self.store.root
            if not writing and (not root.is_dir() or not any(not p.name.startswith(".") for p in root.iterdir())):
                return 0
            with self.db.transaction() as conn:
                owner = owner_account(conn)
                if owner is None:
                    log.warning("materials: the hub has no single owner yet, so nobody can read the files in %s", root)
                    return 0
                folders, files = self._root_paths()
                conn.executemany(
                    "INSERT OR IGNORE INTO material_owners (path, user_id, created_at) VALUES (?, ?, ?)",
                    [(path, owner[0], _now()) for path in folders + files])
                conn.execute("INSERT INTO material_home (singleton, user_id, account_uid, adopted_at) VALUES (1, ?, ?, ?)",
                             (*owner, _now()))
            self._home = owner
            log.info("materials: recorded %d existing file(s) as the hub owner's", len(files))
            return len(files)

    def set_aside_old_chats(self) -> int:
        """Move old chat turns that may quote the shared library out of every account's chats but the
        owner's (everyone's, while the hub has no single owner). Returns how many messages.

        In each chat that is everything from the first old answer that used the library on, because later
        answers had it in their prompt. On the Materials page it is every old turn: the page's own text was
        in those prompts. Runs at every start, before the hub serves, so turns an older release wrote after
        a rollback go too."""
        home = self.home()
        with self.db.transaction() as conn:
            firsts = conn.execute(
                "SELECT m.user_id, m.tool_id, MIN(m.id) AS first FROM chat_messages m "
                "LEFT JOIN chat_sources s ON s.message_id = m.id "
                "WHERE m.own = 0 AND m.user_id IS NOT ? AND (m.tool_id = ? OR s.message_id IS NOT NULL) "
                "GROUP BY m.user_id, m.tool_id", (home[0] if home else None, NOTES_CHAT_ID)).fetchall()
            moved = 0
            for row in firsts:
                chat = (row["user_id"], row["tool_id"])
                asked = conn.execute("SELECT MAX(id) FROM chat_messages WHERE user_id = ? AND tool_id = ? AND id < ? "
                                     "AND role = 'user'", (*chat, row["first"])).fetchone()[0]
                which = (*chat, asked or row["first"])  # with the question it answered
                conn.execute(
                    "INSERT INTO chat_set_aside (user_id, tool_id, role, content, created_at, sources, set_aside_at) "
                    "SELECT m.user_id, m.tool_id, m.role, m.content, m.created_at, s.sources, ? FROM chat_messages m "
                    "LEFT JOIN chat_sources s ON s.message_id = m.id "
                    "WHERE m.user_id = ? AND m.tool_id = ? AND m.id >= ? ORDER BY m.id", (_now(), *which))
                conn.execute("DELETE FROM chat_sources WHERE message_id IN (SELECT id FROM chat_messages "
                             "WHERE user_id = ? AND tool_id = ? AND id >= ?)", which)
                moved += conn.execute("DELETE FROM chat_messages WHERE user_id = ? AND tool_id = ? AND id >= ?",
                                      which).rowcount
        if moved:
            log.info("materials: set aside %d old chat message(s) that may quote the shared library", moved)
        return moved

    def _root_paths(self) -> tuple[list[str], list[str]]:
        """The subject folders and the files of the library in the notes root."""
        folders = self.store.library_subjects("")
        files = [p.relative_to(self.store.root).as_posix() for name in folders
                 for p in self.store._files_under(self.store.root / name)]
        return folders, files

    def unclaimed(self) -> list[str]:
        """Files in the notes root that nobody owns (copied in by hand since adopt)."""
        with self.db.connect() as conn:
            owned = {r["path"] for r in conn.execute("SELECT path FROM material_owners")}
        return [path for path in self._root_paths()[1] if path not in owned]

    def claim(self) -> list[str]:
        """Record the unclaimed files as the library's owner's. Returns them."""
        with self.lock:
            home, paths = self.home(), self.unclaimed()
            if home is None:
                raise NoteError("This hub has no single owner yet, so nobody can claim them.")
            rows = {path for path in paths} | {path.split("/")[0] for path in paths}
            with self.db.transaction() as conn:
                conn.executemany("INSERT OR IGNORE INTO material_owners (path, user_id, created_at) VALUES (?, ?, ?)",
                                 [(path, home[0], _now()) for path in sorted(rows)])
            return paths

    def library_of(self, user: User) -> str:
        """The library an account adds to: the notes root ("") for the hub's owner, else its own folder."""
        return "" if self._is_home(user) else library_for(user.username)

    def _in_own_library(self, user: User, rel: str) -> bool:
        """REL lies in USER's own library, by spelling ('@alex/Subject/file', or 'Subject/file' for the
        hub's owner); the folder need not exist yet."""
        parts = rel.split("/")
        library = self.library_of(user)
        if library:
            return len(parts) >= 3 and parts[0] == library
        # In the root, but never in a library's folder or one an account's library would get. Older
        # folders whose names start with "@" are ordinary subjects of the owner's.
        first = parts[0]
        return len(parts) >= 2 and not self.store.is_library(first) and (
            not first.startswith("@") or (self.store.root / first).is_dir())

    def owner_id(self, rel: str) -> int | None:
        """The owning account, or None if nobody owns it."""
        with self.db.connect() as conn:
            row = conn.execute("SELECT user_id FROM material_owners WHERE path = ?", (rel,)).fetchone()
        return int(row["user_id"]) if row else None

    @staticmethod
    def _current(conn, user: User) -> bool:
        """USER (a snapshot taken when a request was authenticated) is still that account: same id,
        permanent uid and name. An id reused by a later account is never treated as the old one's."""
        row = conn.execute("SELECT username, account_uid FROM users WHERE id = ?", (user.id,)).fetchone()
        return row is not None and row["account_uid"] == user.account_uid and row["username"] == user.username

    def _require_current(self, user: User) -> None:
        with self.db.connect() as conn:
            if not self._current(conn, user):
                raise NoteError(MISSING)

    def _mine(self, user: User, rel: str) -> bool:
        with self.db.connect() as conn:
            row = conn.execute("SELECT user_id FROM material_owners WHERE path = ?", (rel,)).fetchone()
            return row is not None and row["user_id"] == user.id and self._current(conn, user)

    def _folder_of(self, rel: str) -> str:
        parts = _normal(rel).split("/")
        if len(parts) >= 2 and parts[0].startswith("@") and self.store.is_library(parts[0]):
            return f"{parts[0]}/{parts[1]}"
        return parts[0] if parts and parts[0] else ""

    def _is_folder_path(self, rel: str) -> bool:
        parts = _normal(rel).split("/")
        if not parts or not parts[0] or ".." in parts:
            return False
        if len(parts) == 1:
            return not self.store.is_library(parts[0])
        return len(parts) == 2 and parts[0].startswith("@") and self.store.is_library(parts[0])

    def own_paths(self, user: User) -> set[str]:
        """The paths USER owns, bound to its account uid as well as its id."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT o.path FROM material_owners o JOIN users u ON u.id = o.user_id "
                "WHERE o.user_id = ? AND u.account_uid = ? AND u.username = ?",
                (user.id, user.account_uid, user.username)).fetchall()
        return {r["path"] for r in rows}

    def shared_entries(self, user: User) -> list[dict]:
        """Active shares granted to USER, verified against current accounts and ownership."""
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT s.path, s.owner_id, o.username AS owner, s.access "
                "FROM material_shares s "
                "JOIN users r ON r.id = s.recipient_id "
                "JOIN users o ON o.id = s.owner_id "
                "JOIN material_owners mo ON mo.path = s.path AND mo.user_id = s.owner_id "
                "WHERE s.recipient_id = ? AND r.account_uid = ? AND r.username = ? "
                "ORDER BY s.path",
                (user.id, user.account_uid, user.username),
            ).fetchall()
        out = []
        for r in rows:
            rel = r["path"]
            if not self._exists(rel):
                continue
            kind = "folder" if self._is_folder_path(rel) else "file"
            out.append({
                "path": rel,
                "kind": kind,
                "owner_id": int(r["owner_id"]),
                "owner": r["owner"],
                "access": r["access"],
            })
        return out

    def access_for(self, user: User | None, rel: str) -> tuple[str | None, str | None]:
        """Return (access, owner_username) for USER on REL: 'owner', 'edit', 'view', or None."""
        if user is None or not user.can_read_materials:
            return None, None
        norm = _normal(rel)
        if not norm or ".." in norm.split("/"):
            return None, None
        folder = self._folder_of(norm)
        with self.db.connect() as conn:
            if not self._current(conn, user):
                return None, None
            owner_row = conn.execute(
                "SELECT o.user_id, u.username FROM material_owners o JOIN users u ON u.id = o.user_id WHERE o.path = ?",
                (norm,),
            ).fetchone()
            if owner_row is not None and int(owner_row["user_id"]) == user.id:
                return "owner", user.username
            candidates = (norm,) if norm == folder else (norm, folder)
            placeholders = ",".join("?" for _ in candidates)
            rows = conn.execute(
                f"SELECT s.path, s.owner_id, o.username AS owner, s.access "
                f"FROM material_shares s "
                f"JOIN users o ON o.id = s.owner_id "
                f"JOIN material_owners mo ON mo.path = s.path AND mo.user_id = s.owner_id "
                f"WHERE s.recipient_id = ? AND s.path IN ({placeholders})",
                (user.id, *candidates),
            ).fetchall()
            best: tuple[str | None, str | None] = (None, None)
            for r in rows:
                if norm != folder and owner_row is not None and int(owner_row["user_id"]) != int(r["owner_id"]):
                    continue
                if r["access"] == "edit":
                    return "edit", r["owner"]
                if best[0] is None:
                    best = ("view", r["owner"])
            return best

    def allowed_paths(self, user: User) -> set[str]:
        """The paths USER may read: what it owns plus active shares granted to it."""
        paths = self.own_paths(user)
        entries = self.shared_entries(user)
        if not entries:
            return paths
        with self.db.connect() as conn:
            for e in entries:
                paths.add(e["path"])
                if e["kind"] == "folder":
                    prefix = e["path"] + "/"
                    rows = conn.execute(
                        "SELECT path FROM material_owners WHERE user_id = ? AND substr(path, 1, ?) = ?",
                        (e["owner_id"], len(prefix), prefix),
                    ).fetchall()
                    for r in rows:
                        paths.add(r["path"])
        return paths

    def own_view(self, user: User | None) -> NotesView:
        """Strictly what USER owns (excluding items shared with USER)."""
        if self._home is None:
            self.adopt()
        if user is None or not user.can_read_materials:
            return NotesView(self.store, lambda path: False)
        return NotesView(self.store, self.own_paths(user).__contains__, self.library_of(user))

    def view(self, user: User | None) -> NotesView:
        """What USER may read: what it owns plus what has been shared with it. None (an agent bound to
        no account) or an account without Materials: nothing."""
        if self._home is None:  # without the lock once recorded: a long copy never holds up reading
            self.adopt()
        if user is None or not user.can_read_materials:
            return NotesView(self.store, lambda path: False)
        return NotesView(self.store, self.allowed_paths(user).__contains__, self.library_of(user))

    def share_counts(self, user: User) -> dict[str, int]:
        """Number of active shares per owned path for USER."""
        with self.db.connect() as conn:
            if not self._current(conn, user):
                return {}
            rows = conn.execute(
                "SELECT path, COUNT(*) AS n FROM material_shares WHERE owner_id = ? GROUP BY path",
                (user.id,),
            ).fetchall()
        return {r["path"]: int(r["n"]) for r in rows}

    def write_access(self, user: User, rel: str, *, deleting: bool = False) -> str:
        """The normalized path if USER may write REL (create, replace or, with DELETING, trash it).

        Deleting is owner-only. Editing/creating is allowed for the owner and for recipients with
        Collaborative ('edit') access. View-only recipients get AccessError(VIEW_ONLY)."""
        try:
            path = self.store.resolve(rel)
            norm = self.store.rel_of(path)
            exists = path.is_file()
        except NoteError as exc:
            if str(exc) != MISSING:
                raise
            norm, exists = _normal(rel), None  # there, but not a plain file: never visible
        if exists and self._mine(user, norm):
            return norm
        if deleting:
            if not self._in_own_library(user, norm):
                raise AccessError(FOREIGN)
            raise NoteError(MISSING)
        if not self._in_own_library(user, norm):
            access, _ = self.access_for(user, norm)
            if access == "edit":
                if exists is True:
                    return norm
                if exists is False:
                    folder_access, _ = self.access_for(user, self._folder_of(norm))
                    if folder_access == "edit":
                        return norm
            if access == "view":
                raise AccessError(VIEW_ONLY)
            raise AccessError(FOREIGN)
        if exists is not False:
            raise AccessError(TAKEN)  # in its own folder, but not its material (left by a deleted account)
        return norm

    # ------------------------------------------------------------------ storage quota

    def usage(self, user: User) -> int:
        """Bytes of the materials USER owns, plus what of its library sits in the trash (the
        trash is only emptied by the hub's owner, so it counts: otherwise replace-and-trash
        could fill the disk)."""
        with self.db.connect() as conn:
            paths = [r["path"] for r in conn.execute(
                "SELECT o.path FROM material_owners o JOIN users u ON u.id = o.user_id "
                "WHERE o.user_id = ? AND u.account_uid = ?", (user.id, user.account_uid))]
        total = 0
        for rel in paths:
            try:
                total += self.store.resolve(rel).stat().st_size
            except (NoteError, OSError):
                pass
        trash = self.store.root / TRASH_DIR
        library = self.library_of(user)
        if library and trash.is_dir():
            for stamp in trash.iterdir():
                folder = stamp / library
                if folder.is_dir() and not folder.is_symlink():
                    for here, dirs, files in os.walk(folder, followlinks=False):
                        for name in files:
                            try:
                                st = os.lstat(os.path.join(here, name))
                            except OSError:
                                continue
                            total += st.st_size
        return total

    def check_quota(self, user: User, rel: str, size: int, keeps_old: bool = False) -> None:
        """Would SIZE more bytes at REL fit? An in-place edit is charged the difference; a
        replacement that KEEPS_OLD (an upload, whose old copy goes to the trash) the full size."""
        if self._is_home(user) or not self.quota_bytes:
            return
        replaced = 0
        if not keeps_old and self._mine(user, rel):
            try:
                replaced = self.store.resolve(rel).stat().st_size
            except (NoteError, OSError):
                pass
        if self.usage(user) - replaced + size > self.quota_bytes:
            limit = self.quota_bytes // (1024 * 1024)
            raise NoteError(f"That would go over your storage limit ({limit} MB, trash included). "
                            "Ask the hub admin to make room.")

    # ------------------------------------------------------------------ changes

    def _owner_user(self, conn, rel: str) -> User | None:
        folder = self._folder_of(rel)
        row = conn.execute(
            "SELECT u.* FROM material_owners o JOIN users u ON u.id = o.user_id WHERE o.path = ?",
            (rel,),
        ).fetchone()
        if row is None and folder and folder != rel:
            row = conn.execute(
                "SELECT u.* FROM material_owners o JOIN users u ON u.id = o.user_id WHERE o.path = ?",
                (folder,),
            ).fetchone()
        return _row_user(row) if row is not None else None

    def upload_target(self, user: User, subject: str, folder_path: str | None = None) -> tuple[str, str]:
        """Return (library, folder_name) for an upload: own library by default, or a Collaborative shared folder."""
        if folder_path:
            fp = _normal(folder_path)
            if not self._is_folder_path(fp):
                raise AccessError(FOREIGN)
            access, _ = self.access_for(user, fp)
            if access == "view":
                raise AccessError(VIEW_ONLY)
            if access not in ("owner", "edit"):
                raise AccessError(FOREIGN)
            parts = fp.split("/")
            return (parts[0], parts[1]) if len(parts) == 2 else ("", parts[0])
        return self.library_of(user), subject

    def save(self, user: User, rel: str, size: int, write: Callable[[], NoteInfo], keeps_old: bool = False) -> NoteInfo:
        """Check, write and record one material as one step: under the lock and in one
        transaction, clear rows a vanished file left at this path, run WRITE (the file write),
        then record the owner. Collaborative edits preserve the original owner."""
        with self.lock:
            self._require_current(user)
            self.adopt(writing=True)
            norm = self.write_access(user, rel)
            in_own = self._in_own_library(user, norm)
            if in_own:
                owner = user
                library = self.library_of(user)
                if library:  # its own library folder; refuses (clearly) if an older folder has the name
                    self._mark_library(library)
            else:
                with self.db.connect() as conn:
                    owner = self._owner_user(conn, norm)
                if owner is None:
                    raise AccessError(FOREIGN)
            self.check_quota(owner, norm, size, keeps_old)
            new = not self.store.resolve(norm).exists()
            with self.db.transaction() as conn:
                if not self._current(conn, user) or not self._current(conn, owner):
                    raise NoteError(MISSING)
                if new:
                    conn.execute("DELETE FROM material_owners WHERE path = ?", (norm,))
                info = write()
                self._owner_rows(conn, info.path, owner)
            return info

    def _owner_rows(self, conn, rel: str, user: User) -> None:
        if not self._current(conn, user):
            raise NoteError(MISSING)  # an account replaced since the request was authenticated
        conn.execute(
            "INSERT INTO material_owners (path, user_id, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET user_id = excluded.user_id",
            (rel, user.id, _now()),
        )
        # The subject folder it is in. Never library_of here: it may read the database, which CONN holds.
        library, subject = self.store.split(rel)
        conn.execute(
            "INSERT OR IGNORE INTO material_owners (path, user_id, created_at) VALUES (?, ?, ?)",
            (f"{library}/{subject}" if library else subject, user.id, _now()),
        )

    def create_subject(self, user: User, raw: str) -> str:
        """Make a subject folder in the account's own library. A folder of that name left by
        a deleted account is taken over (its files stay hidden), not reported as taken."""
        with self.lock:
            self._require_current(user)
            self.adopt(writing=True)
            library = self.library_of(user)
            if library:
                self._mark_library(library)  # before looking inside: never an older folder
            existing = self.store.existing_subject(raw, library)
            if existing:
                folder = f"{library}/{existing}" if library else existing
                if self._mine(user, folder) or any(
                    self._mine(user, n.path) for n in self.store.notes(existing, library)
                ):
                    raise NoteError(f'A subject named "{existing}" already exists.')
                self._record_folder(folder, user)
                return existing
            name = self.store.create_subject(raw, library)  # marks a user library
            self._record_folder(f"{library}/{name}" if library else name, user)
            return name

    def _record_folder(self, folder: str, user: User) -> None:
        with self.db.connect() as conn:
            if not self._current(conn, user):
                raise NoteError(MISSING)
            conn.execute(
                "INSERT INTO material_owners (path, user_id, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(path) DO UPDATE SET user_id = excluded.user_id",
                (folder, user.id, _now()),
            )

    def trash(self, user: User, rel: str) -> str:
        """Move a material to the trash, then drop its rows, in one transaction: if the move
        fails nothing changes; if the rows can't be dropped they go at the next prune."""
        with self.lock:
            norm = self.write_access(user, rel, deleting=True)
            with self.db.transaction() as conn:
                moved = self.store.trash(norm)
                conn.execute("DELETE FROM material_owners WHERE path = ?", (norm,))
                conn.execute("DELETE FROM material_shares WHERE path = ?", (norm,))
            return moved

    def set_aside(self, username: str) -> str | None:
        """Take a deleted account's library out of the hub (NotesStore.set_aside); its rows went with the
        account. Returns where it went, or None if there is none or somebody owns something in it."""
        library = library_for(username)
        with self.lock:
            if not self.store.is_library(library):
                return None
            with self.db.transaction() as conn:
                prefix = library + "/"
                if conn.execute("SELECT 1 FROM material_owners WHERE substr(path, 1, ?) = ?",
                                (len(prefix), prefix)).fetchone():
                    return None
                return self.store.set_aside(library)

    def prune(self) -> int:
        """Drop rows whose file (or subject folder) no longer exists. Returns how many rows.

        Never when the Materials folder is missing or empty, or when it would drop more than
        PRUNE_MAX_ROWS rows or PRUNE_MAX_FRACTION of them: that looks like a folder that isn't
        mounted, and pruning would strip every account's ownership. It logs a warning instead."""
        with self.lock:
            with self.db.connect() as conn:
                rows = [r["path"] for r in conn.execute("SELECT path FROM material_owners")]
            if not rows:
                return 0
            paths = set(rows)
            root = self.store.root
            if not root.is_dir() or not any(not p.name.startswith(".") for p in root.iterdir()):
                log.warning("materials: not pruning owner rows: %s is missing or empty", root)
                return 0
            gone = {p for p in paths if not self._exists(p)}
            gone_rows = sum(1 for p in rows if p in gone)  # the limits count rows, not paths
            if gone_rows > PRUNE_MAX_ROWS or gone_rows > PRUNE_MAX_FRACTION * len(rows):
                log.warning("materials: not pruning %d of %d owner rows (too many at once; "
                            "is the Materials folder mounted?)", gone_rows, len(rows))
                return 0
            if gone:
                with self.db.transaction() as conn:
                    for p in gone:
                        conn.execute("DELETE FROM material_owners WHERE path = ?", (p,))
                        conn.execute("DELETE FROM material_shares WHERE path = ?", (p,))
            return gone_rows

    def _exists(self, rel: str) -> bool:
        parts = rel.split("/")
        if len(parts) == 1 or (len(parts) == 2 and parts[0].startswith("@")):  # a subject folder row
            folder = self.store.root.resolve().joinpath(*parts)
            if folder.is_dir() and not folder.is_symlink() and os.path.realpath(folder) == str(folder):
                return True
        try:
            return self.store.resolve(rel).is_file()
        except NoteError:
            return False

    # ------------------------------------------------------------------ copy and move to an account

    def accounts(self, caller: User) -> list[dict]:
        """Accounts CALLER (an admin) can copy or move its materials to."""
        home = self.home()
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY username").fetchall()
        return [{"username": u.username, "materials": u.can_read_materials} for u in map(_row_user, rows)
                if u.id != caller.id and (home is None or u.id != home[0])]

    def _recipient(self, username: str) -> User:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", ((username or "").strip().lower(),)).fetchone()
        if row is None:
            raise NoteError(f'No account named "{username}" (homebase-admin list shows them).')
        return _row_user(row)

    def _still_recipient(self, conn, user: User) -> None:
        """Inside the transaction: the account picked at the start is still that account, by its
        permanent uid (not deleted, renamed or replaced meanwhile)."""
        if not self._current(conn, user):
            raise NoteError(f"{user.username}'s account changed meanwhile; nothing was copied.")

    @staticmethod
    def _pick(raw: str, names: list[str], what: str) -> str | None:
        """NAMES' entry for RAW: an exact match, else the one match ignoring case. Several
        matches ignoring case and no exact one: refuse, listing them."""
        if raw in names:
            return raw
        matches = [n for n in names if n.lower() == raw.lower()]
        if len(matches) > 1:
            raise NoteError(f'More than one {what} matches "{raw}" ignoring case: '
                            + ", ".join(f'"{m}"' for m in sorted(matches)) + ". Give the exact name.")
        return matches[0] if matches else None

    def _sources(self, caller: User, subject: str, filename: str | None) -> tuple[str, list[NoteInfo]]:
        """The real folder name of CALLER's own SUBJECT and its files that CALLER owns: all, or the one
        at FILENAME (its path inside the subject; exact, else the one match ignoring case)."""
        view, library = self.own_view(caller), self.library_of(caller)
        name = self._pick(check_subject(subject), view.own_subjects(), "subject")
        if name is None:
            raise NoteError(f'You have no subject named "{subject}".')
        prefix = f"{library}/{name}/" if library else f"{name}/"
        notes = [n for n in view.notes(name) if n.path.startswith(prefix)]  # this folder only
        if filename is not None:
            by_rel = {n.path[len(prefix):]: n for n in notes}
            rel = self._pick(filename.strip().strip("/"), list(by_rel), "file")
            if rel is None:
                raise NoteError(f'No file "{filename}" in your subject "{name}" (give its path inside the subject).')
            notes = [by_rel[rel]]
        if not notes:
            raise NoteError(f'Your subject "{name}" has no files.')
        return name, notes

    def _free_name(self, wanted: str, taken: set[str]) -> str:
        """WANTED, or "name (2).ext" and so on if something in the library (or this batch) has it."""
        path = Path(wanted)
        folder = self.store.root / path.parent
        used = {c.name.lower() for c in folder.iterdir()} if folder.is_dir() else set()
        name, n = path.name, 1
        while name.lower() in used or path.with_name(name).as_posix().lower() in taken:
            n += 1
            name = f"{path.stem} ({n}){path.suffix}"
        return path.with_name(name).as_posix()

    def transfer(self, caller: User, *, username: str, subject: str | None = None, filename: str | None = None,
                 path: str | None = None, move: bool = False, apply: bool = False) -> dict:
        """Copy (or MOVE) materials CALLER owns into USERNAME's library: the file at PATH exactly, or a
        whole SUBJECT of CALLER's library, or the one FILENAME in it. Who may call it is the caller's
        check (admins); what it may touch is decided here, by ownership.

        Without APPLY nothing changes: the result lists each file and its size. With APPLY, under the
        lock: every copy is written (never over an existing file: a taken name gets " (2)"), owned by
        the account in one transaction; a move also puts each original in the trash and drops its owner
        row and the highlights on it. Any failure, the commit's included, undoes it all: copies removed,
        originals put back. The result never says what the account already has: not its names, nor its
        space, only that the copy would go over its quota."""
        with self.lock:
            recipient = self._recipient(username)
            if recipient.id == caller.id:
                raise NoteError("That is already in your own library.")
            target = self.library_of(recipient)
            if not target:
                raise NoteError(f"{recipient.username} owns this hub; materials can't be copied into that library.")
            if path is not None:
                note = self.own_view(caller).info(path)
                library, name = self.store.split(note.path)
                notes = [note]
            else:
                library = self.library_of(caller)
                name, notes = self._sources(caller, subject or "", filename)
            prefix = f"{library}/{name}/" if library else f"{name}/"
            folder = name
            if self.store.is_library(target):
                folder = next((s for s in self.store.library_subjects(target) if s.lower() == name.lower()), name)
            items, taken = [], set()
            for note in notes:
                dest = self._free_name(f"{target}/{folder}/{note.path[len(prefix):]}", taken)
                taken.add(dest.lower())
                items.append({"from": note.path, "to": dest, "size": self.store.resolve(note.path).stat().st_size})
            total = sum(i["size"] for i in items)
            if self.quota_bytes and total > self.quota_bytes - self.usage(recipient):
                raise NoteError(f"That would go over {recipient.username}'s storage limit. Nothing was copied.")
            if apply:
                self._apply(items, recipient, target=target, move=move, whole=path is None and filename is None,
                            source=prefix.rstrip("/"))
                log.info("materials: %s %d file(s) (%s) from %s to %s", "moved" if move else "copied", len(items),
                         _mb(total), prefix.rstrip("/"), recipient.username)
            return {"to": recipient.username, "subject": name, "move": move, "applied": apply, "bytes": total,
                    "items": [{"from": i["from"], "size": i["size"]} for i in items]}

    def _apply(self, items: list[dict], recipient: User, *, target: str, move: bool, whole: bool,
               source: str) -> None:
        """Every file-system change is recorded the moment it becomes visible (a library marker,
        a published copy, a moved original), so any failure, the commit's included, undoes it."""
        root = self.store.root
        new_dirs = sorted({str(d) for i in items for d in (root / i["to"]).parents
                           if d != root and root in d.parents and not d.exists()}, key=len, reverse=True)
        made: list[Path] = []  # the library folder and its marker, if this made them
        created: list[str] = []
        trashed: list[tuple[str, str]] = []  # (original, where it went in the trash)
        emptied: list[Path] = []  # source folders removed once empty
        try:
            # Refuses (clearly) if an older folder has the name.
            self._mark_library(target, made=made.append)
            with self.db.transaction() as conn:
                self._still_recipient(conn, recipient)
                for item in items:
                    self.store.copy_file(item["from"], item["to"], published=created.append)
                    self._owner_rows(conn, item["to"], recipient)
                if move:
                    for item in items:
                        original = item["from"]
                        self.store.trash(original, moved=lambda where, o=original: trashed.append((o, where)))
                        conn.execute("DELETE FROM material_owners WHERE path = ?", (item["from"],))
                        conn.execute("DELETE FROM material_shares WHERE path = ?", (item["from"],))
                        conn.execute("DELETE FROM material_annotations WHERE path = ?", (item["from"],))
                    if whole:  # the subject's folders, deepest first, if nothing else is left in them
                        # (rmdir: no visible or hidden entry). Never a dot-folder or anything in one:
                        # those aren't materials, so they and the folders holding them stay.
                        top = root / source
                        visible = (d for d in top.rglob("*") if d.is_dir() and not d.is_symlink()
                                   and not any(part.startswith(".") for part in d.relative_to(top).parts))
                        for folder in sorted(visible, key=lambda d: len(d.parts), reverse=True) + [top]:
                            try:
                                folder.rmdir()
                            except OSError:
                                continue
                            emptied.append(folder)
                        if top in emptied:
                            conn.execute("DELETE FROM material_owners WHERE path = ?", (source,))
                            conn.execute("DELETE FROM material_shares WHERE path = ?", (source,))
        except BaseException:
            for folder in reversed(emptied):
                folder.mkdir(parents=True, exist_ok=True)
            for original, in_trash in reversed(trashed):
                try:
                    self.store.untrash(in_trash, original)
                except OSError:
                    log.exception("materials: couldn't put %s back from %s", original, in_trash)
            for rel in created:
                try:
                    self.store.discard(rel)
                except (NoteError, OSError):
                    log.exception("materials: couldn't remove the partial copy %s", rel)
            for made_path in reversed(made):  # the marker, then the library folder
                try:
                    made_path.rmdir() if made_path.is_dir() else made_path.unlink(missing_ok=True)
                except OSError:
                    pass
            for folder in new_dirs:
                try:
                    os.rmdir(folder)
                except OSError:
                    pass
            raise


    # ------------------------------------------------------------------ sharing, copy & folder delete

    def share_targets(self, caller: User) -> list[dict]:
        """Other accounts CALLER may share materials with."""
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY username").fetchall()
        return [
            {"username": u.username, "materials": u.can_read_materials}
            for u in map(_row_user, rows)
            if u.id != caller.id
        ]

    def _resolve_owned_target(self, user: User, raw_path: str) -> tuple[str, str]:
        """Verify USER owns RAW_PATH (folder or file) and return (normalized_path, kind)."""
        self._require_current(user)
        norm = _normal(raw_path)
        if not norm or ".." in norm.split("/"):
            raise AccessError(FOREIGN)
        if self._is_folder_path(norm):
            library = self.library_of(user)
            parts = norm.split("/")
            if library:
                if len(parts) != 2 or parts[0] != library:
                    raise AccessError(FOREIGN)
                folder_name = parts[1]
            else:
                if len(parts) != 1:
                    raise AccessError(FOREIGN)
                folder_name = parts[0]
            if not self._exists(norm):
                raise AccessError(FOREIGN)
            if not (self._mine(user, norm) or any(
                self._mine(user, n.path) for n in self.store.notes(folder_name, library)
            )):
                raise AccessError(FOREIGN)
            return norm, "folder"
        try:
            resolved = self.store.resolve(raw_path)
            rel = self.store.rel_of(resolved)
        except NoteError:
            raise AccessError(FOREIGN) from None
        if not resolved.is_file() or not self._mine(user, rel):
            raise AccessError(FOREIGN)
        return rel, "file"

    def list_shares(self, user: User, path: str) -> tuple[str, list[dict]]:
        """List active shares on an item USER owns."""
        norm, _ = self._resolve_owned_target(user, path)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT u.username, s.access, s.created_at "
                "FROM material_shares s JOIN users u ON u.id = s.recipient_id "
                "WHERE s.path = ? AND s.owner_id = ? ORDER BY u.username",
                (norm, user.id),
            ).fetchall()
        return norm, [{"username": r["username"], "access": r["access"], "created_at": r["created_at"]} for r in rows]

    def set_share(self, user: User, path: str, username: str, access: str) -> dict:
        """Create or update a share on an item USER owns (access: 'view' or 'edit')."""
        if access not in SHARE_ACCESS:
            raise NoteError("Access must be 'view' or 'edit'.")
        with self.lock:
            norm, kind = self._resolve_owned_target(user, path)
            recipient = self._recipient(username)
            if recipient.id == user.id:
                raise NoteError("You already own this.")
            with self.db.transaction() as conn:
                if not self._current(conn, user) or not self._current(conn, recipient):
                    raise NoteError(MISSING)
                if kind == "folder":
                    conn.execute(
                        "INSERT OR IGNORE INTO material_owners (path, user_id, created_at) VALUES (?, ?, ?)",
                        (norm, user.id, _now()),
                    )
                conn.execute(
                    "INSERT INTO material_shares (path, owner_id, recipient_id, access, created_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(path, recipient_id) DO UPDATE SET access = excluded.access, owner_id = excluded.owner_id",
                    (norm, user.id, recipient.id, access, _now()),
                )
            return {"path": norm, "kind": kind, "username": recipient.username, "access": access}

    def revoke_share(self, user: User, path: str, username: str) -> bool:
        """Revoke a share on an item USER owns."""
        with self.lock:
            norm, _ = self._resolve_owned_target(user, path)
            recipient = self._recipient(username)
            with self.db.transaction() as conn:
                if not self._current(conn, user):
                    raise NoteError(MISSING)
                cur = conn.execute(
                    "DELETE FROM material_shares WHERE path = ? AND owner_id = ? AND recipient_id = ?",
                    (norm, user.id, recipient.id),
                )
            return cur.rowcount > 0

    def _free_folder_name(self, wanted: str, library: str) -> str:
        existing = {s.lower() for s in self.store.library_subjects(library)}
        name, n = wanted, 1
        while name.lower() in existing:
            n += 1
            suffix = f" ({n})"
            base = wanted[: 64 - len(suffix)].rstrip()
            name = f"{base}{suffix}"
        return check_subject(name)

    def copy_shared(self, user: User, path: str) -> dict:
        """Make an independent copy of a shared file or folder into USER's own library."""
        with self.lock:
            self._require_current(user)
            self.adopt(writing=True)
            norm = _normal(path)
            if not norm or ".." in norm.split("/"):
                raise AccessError("You don't have access to that material.")
            access, _ = self.access_for(user, norm)
            if access is None:
                raise AccessError("You don't have access to that material.")
            if access == "owner":
                raise NoteError("That is already in your own library.")
            target = self.library_of(user)
            view = self.view(user)

            if self._is_folder_path(norm):
                src_folder = norm.split("/")[-1]
                prefix = norm + "/"
                notes = [n for n in view.notes() if n.path.startswith(prefix)]
                dest_folder = self._free_folder_name(src_folder, target)
                if not notes:
                    created_name = self.create_subject(user, dest_folder)
                    return {"ok": True, "kind": "folder", "folder": created_name, "paths": []}
                items, taken = [], set()
                for note in notes:
                    rel_inside = note.path[len(prefix):]
                    dest_base = f"{target}/{dest_folder}/{rel_inside}" if target else f"{dest_folder}/{rel_inside}"
                    dest = self._free_name(dest_base, taken)
                    taken.add(dest.lower())
                    items.append({"from": note.path, "to": dest, "size": self.store.resolve(note.path).stat().st_size})
                kind = "folder"
            else:
                note = view.info(norm)
                src_lib, src_folder = self.store.split(note.path)
                prefix = f"{src_lib}/{src_folder}/" if src_lib else f"{src_folder}/"
                dest_folder = next(
                    (s for s in self.store.library_subjects(target) if s.lower() == src_folder.lower()),
                    src_folder,
                )
                rel_inside = note.path[len(prefix):]
                dest_base = f"{target}/{dest_folder}/{rel_inside}" if target else f"{dest_folder}/{rel_inside}"
                dest = self._free_name(dest_base, set())
                items = [{"from": note.path, "to": dest, "size": self.store.resolve(note.path).stat().st_size}]
                kind = "file"

            total = sum(i["size"] for i in items)
            if not self._is_home(user) and self.quota_bytes and total > self.quota_bytes - self.usage(user):
                raise NoteError("That would go over your storage limit. Nothing was copied.")

            root = self.store.root
            new_dirs = sorted(
                {str(d) for i in items for d in (root / i["to"]).parents
                 if d != root and root in d.parents and not d.exists()},
                key=len, reverse=True,
            )
            made: list[Path] = []
            created: list[str] = []
            try:
                if target:
                    self._mark_library(target, made=made.append)
                with self.db.transaction() as conn:
                    if not self._current(conn, user):
                        raise NoteError(MISSING)
                    for item in items:
                        self.store.copy_file(item["from"], item["to"], published=created.append)
                        self._owner_rows(conn, item["to"], user)
            except BaseException:
                for rel in created:
                    try:
                        self.store.discard(rel)
                    except (NoteError, OSError):
                        pass
                for made_path in reversed(made):
                    try:
                        made_path.rmdir() if made_path.is_dir() else made_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                for folder in new_dirs:
                    try:
                        os.rmdir(folder)
                    except OSError:
                        pass
                raise
            return {"ok": True, "kind": kind, "folder": dest_folder, "paths": [i["to"] for i in items]}

    def delete_folder(self, user: User, raw_name: str) -> dict:
        """Delete a folder USER owns (empty or non-empty): moves owned files inside to trash,
        cleans up ownership/share/annotation rows, and removes empty visible directories."""
        with self.lock:
            self._require_current(user)
            self.adopt(writing=True)
            if "/" in (raw_name or "") or "\\" in (raw_name or ""):
                raise AccessError(FOREIGN)
            wanted = check_subject(raw_name)
            library = self.library_of(user)
            own = self.own_view(user)
            name = self._pick(wanted, own.own_subjects(), "folder")
            if name is None:
                raise NoteError(f'No folder named "{raw_name}".')
            folder_path = f"{library}/{name}" if library else name
            prefix = folder_path + "/"
            files = [n for n in own.notes(name) if n.path.startswith(prefix)]
            trashed: list[tuple[str, str]] = []
            emptied: list[Path] = []
            top = self.store.root / folder_path
            try:
                with self.db.transaction() as conn:
                    if not self._current(conn, user):
                        raise NoteError(MISSING)
                    for note in files:
                        original = note.path
                        self.store.trash(original, moved=lambda where, o=original: trashed.append((o, where)))
                        conn.execute("DELETE FROM material_owners WHERE path = ?", (original,))
                        conn.execute("DELETE FROM material_shares WHERE path = ?", (original,))
                        conn.execute("DELETE FROM material_annotations WHERE path = ?", (original,))
                    conn.execute("DELETE FROM material_owners WHERE path = ?", (folder_path,))
                    conn.execute(
                        "DELETE FROM material_shares WHERE path = ? OR substr(path, 1, ?) = ?",
                        (folder_path, len(prefix), prefix),
                    )
                    if top.is_dir() and not top.is_symlink():
                        visible = (
                            d for d in top.rglob("*")
                            if d.is_dir() and not d.is_symlink()
                            and not any(part.startswith(".") for part in d.relative_to(top).parts)
                        )
                        for folder in sorted(visible, key=lambda d: len(d.parts), reverse=True) + [top]:
                            try:
                                folder.rmdir()
                            except OSError:
                                continue
                            emptied.append(folder)
            except BaseException:
                for folder in reversed(emptied):
                    folder.mkdir(parents=True, exist_ok=True)
                for original, in_trash in reversed(trashed):
                    try:
                        self.store.untrash(in_trash, original)
                    except OSError:
                        log.exception("materials: couldn't put %s back from %s", original, in_trash)
                raise
            return {"ok": True, "folder": name, "trashed": len(files)}

def _mb(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"
