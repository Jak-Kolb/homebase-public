"""Session handoffs: a named session's compacted context, shared between agents (docs/plans/session-handoff.md).

A handoff is one short summary (current state, decisions, open items) plus an archive of numbered
entries (the full detail, read only on request). Agents read the summary when they pick a session up
and save a new one when they compact or reach a milestone. Entry numbers (seq) are never reused.
Shrinking the archive (rewrite) keeps the replaced entries in a backup that only the owner can restore.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from homebase.auth import iso, now
from homebase.db import Database
from homebase.retrieval import BM25, tokenize
from homebase.secret_scan import find_secret

NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")  # <area>-<topic>, lowercase
MAX_NAME = 64
MAX_TITLE = 200
MAX_SUMMARY = 16 * 1024            # bytes
ARCHIVE_CAP = 1_200_000            # bytes, about 300k tokens
SHRINK_TARGET = 1_000_000          # bytes, about 250k tokens (guidance; only the cap is enforced)
MAX_CALL = 512 * 1024              # bytes of text in one append or rewrite
MAX_OPEN = 500
BACKUP_CAP = 2 * ARCHIVE_CAP       # bytes of backups per handoff; past it a rewrite is refused (backups kept)
SEARCH_SCAN_CAP = 8 * 1024 * 1024  # bytes of archive text one search reads, newest entries first
MAX_WAITING = 20                   # items in waiting_on_jak
MAX_WAITING_ITEM = 300             # characters per item
BYTES_PER_TOKEN = 4                # the estimate behind the token figures
READ_DEFAULT = 64 * 1024           # get_archive's max_bytes default
READ_CAP = 512 * 1024              # and its hard cap
PAGE_DEFAULT, PAGE_MAX = 20, 100   # entries per get_archive page
TAIL_MAX = 20
STATES = ("open", "closed")
KINDS = ("archive", "summary", "condensed")


class HandoffError(ValueError):
    """A refusal; the message is safe to show the caller."""


class StaleRevision(HandoffError):
    pass


def size(text: str) -> int:
    return len(text.encode("utf-8"))


def tokens(nbytes: int) -> str:
    return f"~{round(nbytes / BYTES_PER_TOKEN / 1000)}k tokens"


def check_text(*texts: str) -> None:
    """Refuse credentials and anything a plugin's text check refuses (Registry.add_text_check)."""
    from homebase import plugins

    for text in texts:
        if not text:
            continue
        kind = find_secret(text)
        if kind:
            raise HandoffError(f"Refused: the text looks like it contains a {kind}. Nothing was saved.")
        for check in plugins.active().text_checks:
            problem = check(text)
            if problem:
                raise HandoffError(f"Refused: {problem} Nothing was saved.")


def check_name(name) -> str:
    if not isinstance(name, str) or len(name) > MAX_NAME or not NAME_RE.match(name):
        raise HandoffError("name must be <area>-<topic>: lowercase letters and digits joined by '-', "
                           f"at most {MAX_NAME} characters (e.g. b2t-decoder-study).")
    return name


@dataclass
class Entry:
    seq: int
    kind: str
    author: str
    body: str
    created_at: str

    def as_dict(self) -> dict:
        return {"seq": self.seq, "kind": self.kind, "author": self.author, "body": self.body,
                "created_at": self.created_at, "bytes": size(self.body)}


@dataclass
class Handoff:
    id: int
    name: str
    title: str
    summary: str
    revision: int
    state: str
    created_by: str
    updated_by: str
    created_at: str
    updated_at: str
    waiting_on_jak: list[str] = field(default_factory=list)
    archive_bytes: int = 0
    entries: int = 0
    newest_seq: int | None = None

    def as_dict(self, *, summary: bool = True) -> dict:
        out = {k: getattr(self, k) for k in ("name", "title", "revision", "state", "created_by", "updated_by",
                                             "created_at", "updated_at", "waiting_on_jak", "archive_bytes",
                                             "entries", "newest_seq")}
        out["summary_bytes"] = size(self.summary)
        out["archive_cap"] = ARCHIVE_CAP
        if summary:
            out["summary"] = self.summary
        return out


def _entry(row) -> Entry:
    return Entry(row["seq"], row["kind"], row["author"], row["body"], row["created_at"])


class HandoffStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ reading

    def _row(self, conn, name: str) -> Handoff | None:
        row = conn.execute("SELECT * FROM handoffs WHERE name = ?", (name,)).fetchone()
        if row is None:
            return None
        stats = conn.execute(
            "SELECT count(*) AS n, coalesce(sum(length(CAST(body AS BLOB))), 0) AS b, max(seq) AS top "
            "FROM handoff_entries WHERE handoff_id = ?", (row["id"],)).fetchone()
        return Handoff(row["id"], row["name"], row["title"], row["summary"], row["revision"], row["state"],
                       row["created_by"], row["updated_by"], row["created_at"], row["updated_at"],
                       json.loads(row["waiting_on_jak"] or "[]"), stats["b"], stats["n"], stats["top"])

    def _get(self, conn, name: str) -> Handoff:
        handoff = self._row(conn, check_name(name))
        if handoff is None:
            raise HandoffError(f"There is no handoff named {name}. list_handoffs or search_handoffs shows the "
                               "existing ones.")
        return handoff

    def get(self, name: str, tail: int = 0) -> tuple[Handoff, list[Entry]]:
        """The handoff, plus its newest TAIL entries (oldest first, within READ_DEFAULT bytes, at least one)."""
        if type(tail) is not int or not 0 <= tail <= TAIL_MAX:
            raise HandoffError(f"tail must be a whole number from 0 to {TAIL_MAX}.")
        with self.db.connect() as conn:
            handoff = self._get(conn, name)
            rows = conn.execute("SELECT * FROM handoff_entries WHERE handoff_id = ? ORDER BY seq DESC LIMIT ?",
                                (handoff.id, tail)).fetchall() if tail else []
        picked, total = [], 0
        for row in rows:
            total += size(row["body"])
            if picked and total > READ_DEFAULT:
                break
            picked.append(_entry(row))
        return handoff, picked[::-1]

    def archive(self, name: str, from_seq: int = 1, limit: int = PAGE_DEFAULT,
                max_bytes: int = READ_DEFAULT) -> tuple[list[Entry], int | None]:
        """Entries from FROM_SEQ in seq order: at most LIMIT entries and MAX_BYTES of text (always at least
        one entry), and the seq to continue from (None at the end)."""
        for value, low, high, label in ((from_seq, 1, 2**62, "from_seq"), (limit, 1, PAGE_MAX, "limit"),
                                        (max_bytes, 1, READ_CAP, "max_bytes")):
            if type(value) is not int or not low <= value <= high:
                raise HandoffError(f"{label} must be a whole number from {low} to {high}.")
        with self.db.connect() as conn:
            handoff = self._get(conn, name)
            rows = conn.execute("SELECT * FROM handoff_entries WHERE handoff_id = ? AND seq >= ? ORDER BY seq "
                                "LIMIT ?", (handoff.id, from_seq, limit + 1)).fetchall()
        picked, total = [], 0
        for row in rows[:limit]:
            total += size(row["body"])
            if picked and total > max_bytes:
                break
            picked.append(_entry(row))
        rest = rows[len(picked):]
        return picked, (rest[0]["seq"] if rest else None)

    def list(self, state: str = "open", query: str | None = None) -> list[Handoff]:
        if state not in (*STATES, "all"):
            raise HandoffError("state must be open, closed or all.")
        with self.db.connect() as conn:
            names = [r["name"] for r in conn.execute(
                "SELECT name FROM handoffs WHERE (? = 'all' OR state = ?) ORDER BY updated_at DESC, name",
                (state, state))]
            found = [self._row(conn, n) for n in names]
        if query:
            q = query.lower()
            found = [h for h in found if q in h.name or q in h.title.lower()]
        return found

    def search(self, query, include_archive: bool = False, limit: int = 10) -> tuple[list[dict], bool]:
        """BM25 hits over names, titles and summaries (and archive entries with INCLUDE_ARCHIVE), plus whether
        every entry was searched: the archive is read newest first, at most SEARCH_SCAN_CAP bytes."""
        terms = tokenize(query) if isinstance(query, str) else []
        if not terms:
            raise HandoffError("Give a few distinctive words to search for.")
        complete = True
        with self.db.connect() as conn:
            docs = [(r["name"], None, f"{r['name']} {r['title']}\n{r['summary']}")
                    for r in conn.execute("SELECT name, title, summary FROM handoffs")]
            if include_archive:
                scanned = 0
                for r in conn.execute("SELECT h.name, e.seq, e.body FROM handoff_entries e "
                                      "JOIN handoffs h ON h.id = e.handoff_id ORDER BY e.id DESC"):
                    scanned += size(r["body"])
                    if scanned > SEARCH_SCAN_CAP:
                        complete = False
                        break
                    docs.append((r["name"], r["seq"], r["body"]))
        if not docs:
            return [], complete
        bm25 = BM25([tokenize(text) for _, _, text in docs])
        hits = []
        for i, score in bm25.ranked(terms)[:limit]:
            if score <= 0:
                break
            name, seq, text = docs[i]
            hits.append({"name": name, "seq": seq, "excerpt": _excerpt(text, terms)})
        return hits, complete

    def backups(self, name: str) -> list[dict]:
        with self.db.connect() as conn:
            handoff = self._get(conn, name)
            rows = conn.execute("SELECT id, revision, author, entries, created_at FROM handoff_backups "
                                "WHERE handoff_id = ? ORDER BY id DESC", (handoff.id,)).fetchall()
        out = []
        for r in rows:
            entries = json.loads(r["entries"])
            out.append({"id": r["id"], "revision": r["revision"], "author": r["author"], "created_at": r["created_at"],
                        "seqs": [e["seq"] for e in entries], "bytes": sum(size(e["body"]) for e in entries)})
        return out

    # ------------------------------------------------------------------ writing

    def save(self, name: str, who: str, *, revision: int | None = None, summary: str | None = None,
             append: str | None = None, title: str | None = None, state: str | None = None,
             waiting_on_jak: list[str] | None = None) -> dict:
        """Create (revision 0) or change a handoff. Changing the summary, title, state or waiting_on_jak needs
        the current revision; an append alone doesn't. The old summary goes into the archive."""
        with self.db.transaction() as conn:
            return self.save_in_tx(conn, name, who, revision=revision, summary=summary, append=append,
                                   title=title, state=state, waiting_on_jak=waiting_on_jak)

    def save_in_tx(self, conn, name: str, who: str, *, revision: int | None = None, summary: str | None = None,
                   append: str | None = None, title: str | None = None, state: str | None = None,
                   waiting_on_jak: list[str] | None = None) -> dict:
        """Same as save(), running on the caller's existing write transaction."""
        check_name(name)
        if revision is not None and (type(revision) is not int or revision < 0):
            raise HandoffError("revision must be the whole number get_handoff returned (0 to create).")
        summary = _text(summary, "summary", MAX_SUMMARY)
        append = _text(append, "append", MAX_CALL) or None
        if title is not None:
            title = _one_line(title, "title", MAX_TITLE)
        if state is not None and state not in STATES:
            raise HandoffError("state must be open or closed.")
        if waiting_on_jak is not None:
            waiting_on_jak = _waiting(waiting_on_jak)
        check_text(name, summary or "", append or "", title or "", *(waiting_on_jak or []))
        changes = summary is not None or title is not None or state is not None or waiting_on_jak is not None
        if not changes and append is None:
            raise HandoffError("Nothing to save: give a summary, an append, a title, a state or waiting_on_jak.")
        stamp = iso(now())
        handoff = self._row(conn, name)
        if handoff is None:
            if revision != 0:
                raise HandoffError(f"There is no handoff named {name}. To create it, pass revision 0 and a "
                                   "summary.")
            if not summary:
                raise HandoffError("A new handoff needs a summary.")
            if (state or "open") == "open":
                _room_to_open(conn)
            # A name used before continues its revision and seq numbers, so a revision or seq read from the
            # deleted handoff can never match this one (an old rewrite can't cut the new entries).
            old = conn.execute("SELECT revision, last_seq FROM handoff_retired WHERE name = ?", (name,)).fetchone()
            rev, last = (old["revision"] + 1, old["last_seq"]) if old else (1, 0)
            hid = conn.execute(
                "INSERT INTO handoffs (name, title, summary, revision, created_by, updated_by, state, "
                "waiting_on_jak, last_seq, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, title or name, summary, rev, who, who, state or "open", json.dumps(waiting_on_jak or []),
                 last, stamp, stamp)).lastrowid
            conn.execute("DELETE FROM handoff_retired WHERE name = ?", (name,))
            seq = self._append(conn, hid, last, who, "archive", append, stamp) if append else None
            return {"name": name, "revision": rev, "created": True, "appended_seq": seq,
                    "archive_bytes": size(append or "")}
        if revision == 0:
            raise HandoffError(f"A handoff named {name} already exists (revision {handoff.revision}).")
        if (changes or revision is not None) and revision != handoff.revision:
            raise StaleRevision(f"{name} is at revision {handoff.revision}, not {revision}: someone saved in "
                                "between. Read it again with get_handoff, merge, and save with the new revision.")
        if state == "open" and handoff.state != "open":
            _room_to_open(conn)
        adding = []
        if summary is not None and summary != handoff.summary:
            adding.append(("summary", handoff.summary))
        if append:
            adding.append(("archive", append))
        new_bytes = handoff.archive_bytes + sum(size(body) for _, body in adding)
        if new_bytes > ARCHIVE_CAP:
            raise HandoffError(
                f"The archive of {name} would be {new_bytes:,} bytes, over its {ARCHIVE_CAP:,}-byte cap "
                f"({tokens(ARCHIVE_CAP)}). Shrink it to about {SHRINK_TARGET:,} bytes ({tokens(SHRINK_TARGET)}) "
                "with rewrite_archive, then save again. Nothing was saved.")
        last = conn.execute("SELECT last_seq FROM handoffs WHERE id = ?", (handoff.id,)).fetchone()[0]
        seq = None
        for kind, body in adding:
            last = seq = self._append(conn, handoff.id, last, who, kind, body, stamp)
        conn.execute(
            "UPDATE handoffs SET summary = ?, title = ?, state = ?, waiting_on_jak = ?, revision = revision + 1, "
            "updated_by = ?, updated_at = ? WHERE id = ?",
            (summary if summary is not None else handoff.summary, title if title is not None else handoff.title,
             state or handoff.state,
             json.dumps(waiting_on_jak if waiting_on_jak is not None else handoff.waiting_on_jak),
             who, stamp, handoff.id))
        return {"name": name, "revision": handoff.revision + 1, "created": False,
                "appended_seq": seq if append else None, "archive_bytes": new_bytes}

    def _append(self, conn, hid: int, last: int, who: str, kind: str, body: str, stamp: str) -> int:
        seq = last + 1
        conn.execute("INSERT INTO handoff_entries (handoff_id, seq, kind, author, body, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (hid, seq, kind, who, body, stamp))
        conn.execute("UPDATE handoffs SET last_seq = ? WHERE id = ?", (seq, hid))
        return seq

    def rewrite(self, name: str, who: str, *, revision: int, from_seq: int, to_seq: int,
                text: str | None = None) -> dict:
        """Replace entries FROM_SEQ..TO_SEQ with one condensed entry (or cut them when TEXT is empty). The
        replaced entries are stored whole in handoff_backups first."""
        if type(revision) is not int:
            raise HandoffError("revision must be the whole number get_handoff returned.")
        for value, label in ((from_seq, "from_seq"), (to_seq, "to_seq")):
            if type(value) is not int or value < 1:
                raise HandoffError(f"{label} must be an entry number (seq).")
        if to_seq < from_seq:
            raise HandoffError("to_seq must not be below from_seq.")
        text = _text(text, "text", MAX_CALL) or None  # absent or "" cuts; anything else must be text
        check_text(text or "")
        stamp = iso(now())
        with self.db.transaction() as conn:
            handoff = self._get(conn, name)
            if revision != handoff.revision:
                raise StaleRevision(f"{name} is at revision {handoff.revision}, not {revision}: someone saved in "
                                    "between. Read it again with get_handoff and retry with the new revision.")
            rows = conn.execute("SELECT * FROM handoff_entries WHERE handoff_id = ? AND seq BETWEEN ? AND ? "
                                "ORDER BY seq", (handoff.id, from_seq, to_seq)).fetchall()
            if not rows:
                raise HandoffError(f"{name} has no entries from {from_seq} to {to_seq}.")
            removed = sum(size(r["body"]) for r in rows)
            new_bytes = handoff.archive_bytes - removed + size(text or "")
            if text and new_bytes > ARCHIVE_CAP:
                raise HandoffError(f"The condensed text would leave the archive at {new_bytes:,} bytes, over its "
                                   f"{ARCHIVE_CAP:,}-byte cap. Cut more or condense further.")
            backup = json.dumps([_entry(r).as_dict() for r in rows])
            kept = conn.execute("SELECT coalesce(sum(length(CAST(entries AS BLOB))), 0) FROM handoff_backups "
                                "WHERE handoff_id = ?", (handoff.id,)).fetchone()[0]
            if kept + size(backup) > BACKUP_CAP:
                raise HandoffError(
                    f"The backups of {name} would be {kept + size(backup):,} bytes, over their {BACKUP_CAP:,}-byte "
                    "budget. Ask Jak to restore or delete old backups (homebase-admin handoff restore|delete-backup). "
                    "Nothing was changed.")
            conn.execute("INSERT INTO handoff_backups (handoff_id, revision, author, entries, created_at) "
                         "VALUES (?, ?, ?, ?, ?)",
                         (handoff.id, handoff.revision, who, backup, stamp))
            conn.execute("DELETE FROM handoff_entries WHERE handoff_id = ? AND seq BETWEEN ? AND ?",
                         (handoff.id, from_seq, to_seq))
            seq = None
            if text:
                last = conn.execute("SELECT last_seq FROM handoffs WHERE id = ?", (handoff.id,)).fetchone()[0]
                seq = self._append(conn, handoff.id, last, who, "condensed", text, stamp)
            conn.execute("UPDATE handoffs SET revision = revision + 1, updated_by = ?, updated_at = ? WHERE id = ?",
                         (who, stamp, handoff.id))
            return {"name": name, "revision": handoff.revision + 1, "replaced": [r["seq"] for r in rows],
                    "condensed_seq": seq, "archive_bytes": new_bytes}

    # ------------------------------------------------------------------ owner only (admin CLI)

    def delete(self, name: str) -> None:
        with self.db.transaction() as conn:
            handoff = self._get(conn, name)
            last = conn.execute("SELECT last_seq FROM handoffs WHERE id = ?", (handoff.id,)).fetchone()[0]
            conn.execute("INSERT INTO handoff_retired (name, revision, last_seq) VALUES (?, ?, ?) ON CONFLICT(name) "
                         "DO UPDATE SET revision = excluded.revision, last_seq = excluded.last_seq",
                         (handoff.name, handoff.revision, last))
            conn.execute("DELETE FROM handoffs WHERE id = ?", (handoff.id,))

    def restore(self, backup_id: int) -> dict:
        """Put a backup's entries back under their own seq numbers and drop the backup. May pass the cap."""
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM handoff_backups WHERE id = ?", (backup_id,)).fetchone()
            if row is None:
                raise HandoffError(f"There is no backup {backup_id}.")
            entries = json.loads(row["entries"])
            for e in entries:
                conn.execute("INSERT INTO handoff_entries (handoff_id, seq, kind, author, body, created_at) "
                             "VALUES (?, ?, ?, ?, ?, ?)",
                             (row["handoff_id"], e["seq"], e["kind"], e["author"], e["body"], e["created_at"]))
            conn.execute("DELETE FROM handoff_backups WHERE id = ?", (backup_id,))
            conn.execute("UPDATE handoffs SET revision = revision + 1, updated_by = 'owner', updated_at = ? "
                         "WHERE id = ?", (iso(now()), row["handoff_id"]))
            name = conn.execute("SELECT name FROM handoffs WHERE id = ?", (row["handoff_id"],)).fetchone()[0]
            return {"name": name, "restored": [e["seq"] for e in entries]}

    def delete_backup(self, backup_id: int) -> None:
        with self.db.transaction() as conn:
            if not conn.execute("DELETE FROM handoff_backups WHERE id = ?", (backup_id,)).rowcount:
                raise HandoffError(f"There is no backup {backup_id}.")


def _room_to_open(conn) -> None:
    if conn.execute("SELECT count(*) FROM handoffs WHERE state = 'open'").fetchone()[0] >= MAX_OPEN:
        raise HandoffError(f"There are already {MAX_OPEN} open handoffs; close some first.")


def _text(value, label: str, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise HandoffError(f"{label} must be text.")
    if size(value) > limit:
        raise HandoffError(f"{label} is {size(value):,} bytes; the limit is {limit:,}. Nothing was saved.")
    return value


def _one_line(value, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or "\n" in value or len(value) > limit:
        raise HandoffError(f"{label} must be one line of 1 to {limit} characters.")
    return value.strip()


def _waiting(items) -> list[str]:
    if not isinstance(items, list) or len(items) > MAX_WAITING:
        raise HandoffError(f"waiting_on_jak must be a list of at most {MAX_WAITING} short items.")
    return [_one_line(item, "each waiting_on_jak item", MAX_WAITING_ITEM) for item in items]


def _excerpt(text: str, terms: list[str], width: int = 240) -> str:
    low = text.lower()
    at = min((i for i in (low.find(t) for t in terms) if i >= 0), default=0)
    start = max(0, at - width // 3)
    piece = " ".join(text[start:start + width].split())
    return ("…" if start else "") + piece + ("…" if start + width < len(text) else "")
