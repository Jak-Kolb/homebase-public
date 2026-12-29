"""Notes library: originals in one folder per subject, plus derived Markdown for search.

The hub's /notes page writes here and the notes MCP endpoint reads from here.
Layout: <root>/<Subject>/<file> (subfolders inside a subject are read too) is the admin's
library. Each other account's library is <root>/@<username>/<Subject>/<file>; who may see or
change a file is decided by materials.py (ownership in the database), and
NotesView is the filtered window an account gets.
Names starting with "." are ignored; ".trash" holds removed or replaced files, ".deleted" what deleted
accounts left.
Derived Markdown for agents lives in the notes cache directory, outside the library
and outside git, and is rebuilt when the original changes.
"""

from __future__ import annotations

import logging
import os
import queue
import re
import shutil
import stat
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from homebase.convert import (
    CONTENT_TYPES,
    EDITABLE_KINDS,
    KIND_BY_EXT,
    IndexResult,
    content_disposition,
    content_type,
    convert_path,
    drop_derived,
    kind_of,
    preview_mode,
    read_derived,
    reject_message,
)
from homebase.pdf_view import drop_viewing, ensure_viewing_pdf, read_viewing_pdf
from homebase.retrieval import BM25, tokenize
from homebase.stemming import stem_all

log = logging.getLogger("homebase.notes")

# Back-compat alias used by a few older tests and comments.
NOTE_KINDS = KIND_BY_EXT
# A user library folder: "@" + a username (auth.USERNAME_RE). Subject names can't start with "@".
LIBRARY_RE = re.compile(r"^@[a-z0-9_-]{3,32}$")
SUBJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.&()+-]{0,63}$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.,&()+_-]{0,127}$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
TRASH_DIR = ".trash"
DELETED_DIR = ".deleted"
MISSING = "No note at that path."
# A user library is a folder '@<username>' holding this marker, which only the hub writes when it
# first saves into that library. Any other folder, '@'-named or not, is part of the library in the root (the hub owner's),
# exactly as before per-user libraries (so an older '@inbox' folder keeps its grouping).
LIBRARY_MARK = ".library"
LIBRARY_TAKEN = ("The Materials folder already has a folder named {name} that isn't your library. "
                 "Ask the hub admin to rename it; until then you can't add materials.")
BAD_PATH = "Note paths look like 'Subject/file.md'."
SECTION_CHARS = 1800
STEM_WEIGHT = 0.5  # stem matches add to the score at half weight
RANKS_KEPT = 16  # readers whose word statistics stay in memory
MAX_UPLOAD_BYTES = 100 * 1024 * 1024


class NoteError(ValueError):
    """A bad note path, name, or type. The message is safe to show the user."""


@dataclass(frozen=True)
class NoteInfo:
    path: str
    subject: str
    title: str
    kind: str
    size: int
    mtime: float
    index_status: str = "ready"
    index_error: str = ""
    preview: str = "text"
    library: str = ""  # "" = the notes root (the hub owner's), else "@<username>"

    def public(self) -> dict:
        data = {
            "path": self.path,
            "subject": self.subject,
            "title": self.title,
            "kind": self.kind,
            "size": self.size,
            "modified": datetime.fromtimestamp(self.mtime, timezone.utc).isoformat(timespec="seconds"),
            "index_status": self.index_status,
            "preview": self.preview,
        }
        if self.index_error:
            data["index_error"] = self.index_error
        if self.library:
            data["library"] = self.library
        return data


@dataclass(frozen=True)
class Section:
    path: str
    subject: str
    title: str
    where: str
    text: str


@dataclass(frozen=True)
class Hit:
    section: Section
    score: float


def clean_filename(raw: str) -> str:
    """Browser upload name -> safe file name, keeping the extension."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = re.sub(r"[^A-Za-z0-9 _.,&()+_-]", "-", name).lstrip(".-_ ")
    if not FILENAME_RE.fullmatch(name):
        raise NoteError("File names need letters or digits, up to 128 characters.")
    suffix = Path(name).suffix.lower()
    reason = reject_message(suffix)
    if reason:
        raise NoteError(reason)
    return name


def check_subject(raw: str) -> str:
    subject = (raw or "").strip()
    if not SUBJECT_RE.fullmatch(subject):
        raise NoteError("Subject names use letters, digits, spaces and . _ - & ( ) +, up to 64 characters.")
    return subject


def split_markdown(text: str) -> list[tuple[str, str]]:
    """Split markdown into (heading, body) blocks at #-headings."""
    blocks: list[tuple[str, str]] = []
    heading, lines = "", []
    for line in text.splitlines():
        match = HEADING_RE.match(line)
        if match:
            blocks.append((heading, "\n".join(lines)))
            heading, lines = match.group(2), [line]
        else:
            lines.append(line)
    blocks.append((heading, "\n".join(lines)))
    return [(h, b.strip()) for h, b in blocks if b.strip()]


def windows(text: str, size: int = SECTION_CHARS) -> list[str]:
    """Pack paragraphs into pieces of at most ~size characters."""
    pieces: list[str] = []
    current = ""
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        while len(para) > size:
            if current:
                pieces.append(current)
                current = ""
            pieces.append(para[:size])
            para = para[size:]
        if not para:
            continue
        if current and len(current) + len(para) + 2 > size:
            pieces.append(current)
            current = para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current:
        pieces.append(current)
    return pieces


def library_for(username: str | None) -> str:
    """The library folder of an account: "" for the one in the notes root, else "@<username>"."""
    return f"@{username}" if username else ""


def split_path(rel: str) -> tuple[str, str]:
    """By the path's spelling alone: 'Subject/x.md' -> ("", "Subject"); '@ann/Subject/x.md' ->
    ("@ann", "Subject"). NotesStore.split also checks the folder is a marked library."""
    parts = rel.split("/")
    if len(parts) >= 3 and LIBRARY_RE.fullmatch(parts[0]):
        return parts[0], parts[1]
    return "", parts[0]


def _regular(path: Path) -> bool:
    """A plain file, not a symlink, device, socket or folder."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _stem_if_new(section: Section) -> str:
    stem = Path(section.path).stem
    return "" if stem.lower() == section.title.lower() else stem


class NotesStore:
    def __init__(self, root: Path, cache_dir: Path, start_worker: bool = False) -> None:
        self.root = root
        self.cache_dir = cache_dir
        self.view_dir = cache_dir.parent / "notes_view"
        self._lock = threading.Lock()
        self._view_lock = threading.Lock()
        self._index: tuple[tuple, list[Section], list[list[str]]] | None = None  # signature, sections, their words
        self._ranks: OrderedDict[tuple, tuple[list[int], BM25, BM25]] = OrderedDict()  # one per set of paths
        self._statuses: dict[str, IndexResult] = {}
        self._queue: queue.SimpleQueue[tuple[str, str] | None] = queue.SimpleQueue()
        self._worker: threading.Thread | None = None
        if start_worker:
            self.start_worker()

    # ------------------------------------------------------------------ reading

    def resolve(self, rel: str) -> Path:
        """The file a note path names. Every route goes through here: nothing below the notes
        root may be a symlink or a special file, so the file is exactly the one the path
        spells, in the library the path spells. Such entries answer like a missing note."""
        parts = (rel or "").strip().replace("\\", "/").strip("/").split("/")
        if len(parts) < 2 or any(not p or p.startswith(".") for p in parts):
            raise NoteError(BAD_PATH)
        root = self.root.resolve()
        path = root.joinpath(*parts)
        current = root
        for i, part in enumerate(parts):
            current = current / part
            try:
                mode = os.lstat(current).st_mode
            except FileNotFoundError:
                break
            except OSError:
                raise NoteError(MISSING) from None
            last = i == len(parts) - 1
            if not (stat.S_ISREG(mode) if last else stat.S_ISDIR(mode)):
                raise NoteError(MISSING)
        if path.resolve() != path or not path.is_relative_to(root):
            raise NoteError(MISSING)
        if kind_of(path.suffix) is None:
            reason = reject_message(path.suffix.lower()) or "This file type isn't supported."
            raise NoteError(reason)
        return path

    def is_library(self, name: str) -> bool:
        """NAME is a user library folder: '@<username>', a real folder, with the hub's marker."""
        return bool(LIBRARY_RE.fullmatch(name)) and _real_dir(self.root / name) and _regular(
            self.root / name / LIBRARY_MARK)

    def mark_library(self, library: str, made: Callable[[Path], None] | None = None) -> None:
        """Make LIBRARY's folder and mark it as a user library (idempotent). MADE(path) is called
        for the folder and the marker just before each is created, so a caller can undo them."""
        if not LIBRARY_RE.fullmatch(library):
            raise NoteError("No such library.")
        folder = self.root / library
        if os.path.lexists(folder) and not _real_dir(folder):
            raise NoteError(BAD_PATH)
        mark = folder / LIBRARY_MARK
        if folder.is_dir() and not os.path.lexists(mark) and any(folder.iterdir()):
            # An older admin folder that happens to share the name: never claim it.
            raise NoteError(LIBRARY_TAKEN.format(name=library))
        if made is not None and not os.path.lexists(folder):
            made(folder)
        folder.mkdir(parents=True, exist_ok=True)
        if not os.path.lexists(mark):
            if made is not None:
                made(mark)
            mark.write_text("homebase user library\n", encoding="utf-8")
        elif not _regular(mark):
            raise NoteError(BAD_PATH)

    def split(self, rel: str) -> tuple[str, str]:
        """(library, subject) of a note path: '@ann/Subject/x.md' -> ("@ann", "Subject") when @ann
        is a marked library, else the library in the root with the first folder as subject."""
        parts = rel.split("/")
        if len(parts) >= 3 and self.is_library(parts[0]):
            return parts[0], parts[1]
        return "", parts[0]

    def libraries(self) -> list[str]:
        """"" (the one in the root) plus every user library folder that exists."""
        if not self.root.is_dir():
            return [""]
        return [""] + sorted(p.name for p in self.root.iterdir() if self.is_library(p.name))

    def _library_dir(self, library: str) -> Path:
        if library and not LIBRARY_RE.fullmatch(library):
            raise NoteError("No such library.")
        return self.root / library if library else self.root

    def library_subjects(self, library: str) -> list[str]:
        """Subject folders in one library. In the root that includes older folders
        whose names start with "@" but aren't library names."""
        base = self._library_dir(library)
        if not _real_dir(base):
            return []

        def wanted(name: str) -> bool:
            if name.startswith("."):
                return False
            if library:
                return not name.startswith("@")
            return not self.is_library(name)

        return sorted((p.name for p in base.iterdir() if wanted(p.name) and _real_dir(p)), key=str.lower)

    def _files_under(self, folder: Path) -> list[Path]:
        """Supported plain files below FOLDER, never following symlinks; dot entries skipped."""
        found: list[Path] = []
        for here, dirs, files in os.walk(folder, followlinks=False):
            dirs[:] = [d for d in dirs if not d.startswith(".") and _real_dir(Path(here) / d)]
            for name in files:
                path = Path(here) / name
                if not name.startswith(".") and kind_of(path.suffix) is not None and _regular(path):
                    found.append(path)
        return sorted(found, key=lambda p: str(p).lower())

    def subjects(self) -> list[str]:
        """Subject names across every library (one entry per name)."""
        names: dict[str, str] = {}
        for library in self.libraries():
            for name in self.library_subjects(library):
                names.setdefault(name.lower(), name)
        return sorted(names.values(), key=str.lower)

    def notes(self, subject: str | None = None, library: str | None = None) -> list[NoteInfo]:
        out: list[NoteInfo] = []
        want = subject.strip().lower() if subject else None
        for lib in self.libraries() if library is None else [library]:
            base = self._library_dir(lib)
            for name in self.library_subjects(lib):
                if want and name.lower() != want:
                    continue
                for path in self._files_under(base / name):
                    out.append(self._info_from_path(path, path.relative_to(self.root).as_posix()))
        return out

    def rel_of(self, path: Path) -> str:
        return path.relative_to(self.root.resolve()).as_posix()

    def info(self, rel: str) -> NoteInfo:
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError(MISSING)
        rel_parts = path.relative_to(self.root.resolve()).parts
        return self._info_from_path(path, "/".join(rel_parts))

    def _info_from_path(self, path: Path, rel: str) -> NoteInfo:
        st = path.stat()
        kind = kind_of(path.suffix) or path.suffix.lstrip(".")
        derived = self._status_for(rel, path)
        title = derived.title or self._title(path, kind, derived.markdown)
        library, subject = self.split(rel)
        return NoteInfo(
            path=rel,
            subject=subject,
            library=library,
            title=title,
            kind=kind,
            size=st.st_size,
            mtime=st.st_mtime,
            index_status=derived.status,
            index_error=derived.error,
            preview=preview_mode(kind),
        )

    def text(self, rel: str) -> str:
        """Agent-ready Markdown for this note, converting synchronously if needed."""
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError(MISSING)
        result = self.index_now(rel)
        if result.status == "ready":
            return result.markdown
        raise NoteError(result.error or "This file could not be indexed.")

    def index_now(self, rel: str) -> IndexResult:
        """Convert (or reuse cache) and remember the status."""
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError(MISSING)
        kind = kind_of(path.suffix) or "file"
        if kind in EDITABLE_KINDS:
            text = path.read_text(encoding="utf-8", errors="replace")
            heading = self._title(path, kind, text)
            result = IndexResult(status="ready", markdown=text, engine="original", title=heading)
            with self._lock:
                self._statuses[rel] = result
            return result
        with self._lock:
            current = self._statuses.get(rel)
            if current is not None and current.status == "indexing":
                # Already running in the worker; still do it here if the caller wants to wait.
                pass
            else:
                self._statuses[rel] = IndexResult(status="indexing", title=path.stem)
        result = convert_path(path, rel, self.cache_dir)
        with self._lock:
            self._statuses[rel] = result
            self._index = None
        return result

    def enqueue_index(self, rel: str) -> None:
        if self._worker is None:
            return
        path = self.root / rel
        kind = kind_of(path.suffix) or "file"
        if kind in EDITABLE_KINDS:
            return
        with self._lock:
            self._statuses[rel] = IndexResult(status="indexing", title=path.stem)
        self._queue.put(("index", rel))

    def enqueue_view(self, rel: str) -> None:
        """Queue a viewing-copy build without changing index status."""
        if self._worker is None:
            return
        path = self.root / rel
        if kind_of(path.suffix) != "pdf":
            return
        self._queue.put(("view", rel))

    def viewing_copy(self, rel: str, build: bool = False) -> Path | None:
        """Path of a useful viewing PDF, or None to serve the original."""
        try:
            path = self.resolve(rel)
        except NoteError:
            return None
        if kind_of(path.suffix) != "pdf" or not path.is_file():
            return None
        if build:
            with self._view_lock:
                return ensure_viewing_pdf(path, self.view_dir)
        return read_viewing_pdf(path, self.view_dir)

    def start_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self._worker_loop, name="notes-index", daemon=True)
        self._worker.start()
        try:
            for note in self.notes():
                if note.kind == "pdf":
                    self.enqueue_view(note.path)
        except Exception:
            log.exception("failed to enqueue PDF viewing-copy backfill")

    def close(self) -> None:
        if self._worker is None:
            return
        self._queue.put(None)
        self._worker.join(timeout=5)
        self._worker = None

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            action, rel = item
            try:
                if action == "index":
                    self.index_now(rel)
                if action in {"index", "view"}:
                    path = self.resolve(rel)
                    if path.is_file() and kind_of(path.suffix) == "pdf":
                        with self._view_lock:
                            ensure_viewing_pdf(path, self.view_dir)
            except Exception:
                log.exception("background %s failed for %s", action, rel)

    def _status_for(self, rel: str, path: Path) -> IndexResult:
        kind = kind_of(path.suffix) or "file"
        if kind in EDITABLE_KINDS:
            text = ""
            try:
                # Only enough for a title; full text is read when opened.
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                pass
            return IndexResult(status="ready", markdown=text, engine="original", title=self._title(path, kind, text))
        with self._lock:
            remembered = self._statuses.get(rel)
        if remembered is not None:
            return remembered
        cached = read_derived(path, self.cache_dir)
        if cached is not None:
            with self._lock:
                self._statuses[rel] = cached
            return cached
        if self._worker is not None:
            self.enqueue_index(rel)
        return IndexResult(status="indexing", title=path.stem)

    def _title(self, path: Path, kind: str, markdown: str = "") -> str:
        if markdown:
            for line in markdown.splitlines()[:40]:
                match = HEADING_RE.match(line)
                if match and len(match.group(1)) == 1:
                    return match.group(2)
        if kind == "md":
            try:
                with path.open(encoding="utf-8", errors="replace") as fh:
                    for _, line in zip(range(40), fh):
                        match = HEADING_RE.match(line.rstrip("\n"))
                        if match and len(match.group(1)) == 1:
                            return match.group(2)
            except OSError:
                pass
        return path.stem

    # ------------------------------------------------------------------ search

    def _sections(self, info: NoteInfo) -> list[Section]:
        try:
            text = self.text(info.path)
        except (NoteError, OSError) as exc:
            log.warning("skipping note %s: %s", info.path, exc)
            return []
        blocks = split_markdown(text)
        return [
            Section(info.path, info.subject, info.title, where, piece)
            for where, body in blocks
            for piece in windows(body)
        ]

    def _current_index(self) -> tuple[list[Section], list[list[str]]]:
        infos = self.notes()
        signature = tuple((i.path, i.mtime, i.size, i.index_status) for i in infos)
        with self._lock:
            if self._index and self._index[0] == signature:
                return self._index[1], self._index[2]
        sections: list[Section] = []
        for info in infos:
            try:
                sections.extend(self._sections(info))
            except OSError as exc:
                log.warning("skipping note %s: %s", info.path, exc)
        # The file name is searchable too when it differs from the title ("CHAPTER 14.pdf").
        docs = [tokenize(f"{s.title} {_stem_if_new(s)} {s.where} {s.text}") for s in sections]
        with self._lock:
            self._index = (signature, sections, docs)
            self._ranks.clear()
        return sections, docs

    def _rank(self, sections: list[Section], docs: list[list[str]], allow) -> tuple[list[int], BM25, BM25]:
        """The sections ALLOW accepts, and word statistics from those alone: a reader's scores say nothing
        about materials it can't read."""
        paths = {s.path for s in sections}
        mine = frozenset(paths if allow is None else filter(allow, paths))
        key = (id(sections), mine)
        with self._lock:
            if key in self._ranks:
                self._ranks.move_to_end(key)
                return self._ranks[key]
        which = [i for i, s in enumerate(sections) if s.path in mine]
        rank = (which, BM25([docs[i] for i in which]), BM25([stem_all(docs[i]) for i in which]))
        with self._lock:
            if self._index and self._index[1] is sections:  # still the current index
                self._ranks[key] = rank
                while len(self._ranks) > RANKS_KEPT:
                    self._ranks.popitem(last=False)
        return rank

    def sections(self, subject: str | None = None, allow=None) -> list[Section]:
        """Every indexed section (heading/paragraph chunk), optionally in one subject.
        allow(path) -> bool keeps only the sections of materials it accepts."""
        sections, _ = self._current_index()
        want = subject.strip().lower() if subject else None
        return [
            s for s in sections
            if (not want or s.subject.lower() == want) and (allow is None or allow(s.path))
        ]

    def search(self, query: str, subject: str | None = None, limit: int = 8, allow=None) -> list[Hit]:
        """BM25 over exact words plus a half-weight BM25 over Porter stems, so "neurons"
        finds "neuron". Sections with any exact-word match rank above stem-only matches.
        allow(path) -> bool says what the reader may see: only that is searched, and only that is counted in
        the scores. SUBJECT just narrows the list."""
        tokens = tokenize(query)
        if not tokens:
            return []
        stems = stem_all(tokens)
        sections, docs = self._current_index()
        which, bm25, bm25_stem = self._rank(sections, docs, allow)
        want = subject.strip().lower() if subject else None
        scored: list[tuple[bool, float, int]] = []
        for n, i in enumerate(which):
            if want and sections[i].subject.lower() != want:
                continue
            exact = bm25.score(tokens, n)
            stemmed = bm25_stem.score(stems, n)
            if exact <= 0 and stemmed <= 0:
                continue
            scored.append((exact > 0, exact + STEM_WEIGHT * stemmed, i))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [Hit(sections[i], score) for _, score, i in scored[:limit]]

    # ------------------------------------------------------------------ writing

    def save_text(self, rel: str, text: str) -> NoteInfo:
        path = self.resolve(rel)
        kind = kind_of(path.suffix)
        if kind not in EDITABLE_KINDS:
            raise NoteError("This file can't be edited here; download the original or upload a new file.")
        if not path.exists():
            parts = path.relative_to(self.root.resolve()).parts
            if self.split("/".join(parts))[0]:
                parts = parts[1:]
            if len(parts) != 2:
                raise NoteError("New notes go directly in a subject folder: 'Subject/file.md'.")
            check_subject(parts[0])
            clean = clean_filename(parts[1])
            if clean != parts[1]:
                raise NoteError(f"Use a simpler file name, for example '{clean}'.")
        self._write(path, text.encode("utf-8"))
        self._invalidate(rel)
        return self.info(rel)

    def existing_subject(self, raw: str, library: str = "") -> str | None:
        """The folder name of subject RAW in LIBRARY (any casing), if there is one."""
        subject = check_subject(raw)
        return {name.lower(): name for name in self.library_subjects(library)}.get(subject.lower())

    def create_subject(self, raw: str, library: str = "") -> str:
        """Create an empty subject folder in a library. The name must pass check_subject."""
        subject = check_subject(raw)
        existing = self.existing_subject(subject, library)
        if existing:
            raise NoteError(f'A subject named "{existing}" already exists.')
        base = self._library_dir(library)
        if library:
            self.mark_library(library)
        (base / subject).mkdir()
        return subject

    def upload_path(self, subject: str, filename: str, library: str = "") -> str:
        """Where an upload of FILENAME into SUBJECT of LIBRARY goes (checked, not written)."""
        subject = check_subject(subject)
        name = clean_filename(filename)
        self._library_dir(library)
        rel = f"{library}/{subject}/{name}" if library else f"{subject}/{name}"
        self.resolve(rel)
        return rel

    def save_upload(self, subject: str, filename: str, data: bytes, library: str = "") -> NoteInfo:
        """Replace without ever leaving the path empty: write the new file beside the old one,
        keep a copy of the old one in the trash (a hard link where possible) while it stays in
        place, then install the new one with one rename. If anything fails, the original is
        untouched and the trash copy and temp file are removed."""
        rel = self.upload_path(subject, filename, library)
        if library:
            self.mark_library(library)
        path = self.resolve(rel)
        tmp = self._stage(path, data)
        kept: Path | None = None
        try:
            if path.exists():
                kept = self._keep_in_trash(path)
            self._install(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            if kept is not None:
                kept.unlink(missing_ok=True)
            raise
        self._invalidate(rel)
        self.enqueue_index(rel)
        return self.info(rel)

    def copy_file(self, src_rel: str, dest_rel: str, published: Callable[[str], None] | None = None) -> NoteInfo:
        """Copy SRC_REL to DEST_REL as a new, independent file. Never replaces anything: if
        DEST_REL exists (or appears meanwhile) it raises NoteError and writes nothing.
        PUBLISHED(DEST_REL) is called the moment the copy is visible, before anything else can
        fail, so a caller can always undo it."""
        src = self.resolve(src_rel)
        if not src.is_file():
            raise NoteError(MISSING)
        dest = self.resolve(dest_rel)
        tmp = self._stage(dest, src.read_bytes())
        try:
            try:
                os.link(tmp, dest)  # fails if DEST exists, even one that appeared meanwhile
            except FileExistsError:
                raise NoteError(f"{dest_rel} already exists.") from None
            except OSError:  # no hard links here: check, then rename
                if os.path.lexists(dest):
                    raise NoteError(f"{dest_rel} already exists.") from None
                tmp.replace(dest)
            if published is not None:
                published(dest_rel)
        finally:
            tmp.unlink(missing_ok=True)
        self._invalidate(dest_rel)
        self.enqueue_index(dest_rel)
        return self.info(dest_rel)

    def discard(self, rel: str) -> None:
        """Delete a file this process just created (undoing a copy that couldn't finish)."""
        path = self.resolve(rel)
        drop_derived(path, self.cache_dir)
        drop_viewing(path, self.view_dir)
        path.unlink(missing_ok=True)
        self._invalidate(rel)

    def untrash(self, in_trash: str, rel: str) -> None:
        """Put back a file trash() just moved from REL to IN_TRASH (undoing a move that failed)."""
        dest = self.root / rel
        if os.path.lexists(dest):
            raise FileExistsError(rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        (self.root / in_trash).replace(dest)
        self._invalidate(rel)

    def _trash_dest(self, path: Path) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dest = self.root / TRASH_DIR / stamp / path.relative_to(self.root.resolve())
        dest.parent.mkdir(parents=True, exist_ok=True)
        return dest

    def _keep_in_trash(self, path: Path) -> Path:
        """Put a copy of PATH in the trash and leave PATH where it is (it's about to be replaced)."""
        drop_derived(path, self.cache_dir)
        drop_viewing(path, self.view_dir)
        dest = self._trash_dest(path)
        try:
            os.link(path, dest)
        except OSError:
            try:
                shutil.copy2(path, dest)
            except BaseException:
                dest.unlink(missing_ok=True)  # never leave a partial copy in the trash
                raise
        return dest

    def _install(self, tmp: Path, path: Path) -> None:
        tmp.replace(path)

    def trash(self, rel: str, moved: Callable[[str], None] | None = None) -> str:
        """Move a note into .trash/<UTC timestamp>/ instead of deleting it. MOVED(where in the
        trash) is called the moment it has moved, so a caller can always put it back."""
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError(MISSING)
        drop_derived(path, self.cache_dir)
        drop_viewing(path, self.view_dir)
        dest = self._trash_dest(path)
        path.replace(dest)
        if moved is not None:
            moved(str(dest.relative_to(self.root)))
        self._invalidate(rel)
        return str(dest.relative_to(self.root))

    def set_aside(self, library: str) -> str:
        """Move an account's whole LIBRARY folder into .deleted/<UTC timestamp>/, which nothing lists,
        indexes or serves, and drop what was derived from its files. Returns where it went."""
        folder = self._library_dir(library)
        for path in self._files_under(folder):
            drop_derived(path, self.cache_dir)
            drop_viewing(path, self.view_dir)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dest = self.root / DELETED_DIR / stamp / library
        dest.parent.mkdir(parents=True)
        folder.replace(dest)
        self._invalidate()
        return dest.relative_to(self.root).as_posix()

    def _invalidate(self, rel: str | None = None) -> None:
        with self._lock:
            self._index = None
            if rel:
                self._statuses.pop(rel, None)

    def _write(self, path: Path, data: bytes) -> None:
        self._stage(path, data).replace(path)

    def _stage(self, path: Path, data: bytes) -> Path:
        """Write DATA, synced to disk, to a hidden temp file beside PATH; returns the temp path."""
        path.parent.mkdir(parents=True, exist_ok=True)
        # The folders were checked by resolve(); check again now they exist, so a symlink
        # swapped in meanwhile can't redirect the write.
        if path.parent.resolve() != path.parent:
            raise NoteError(MISSING)
        tmp = path.with_name(f".{path.name}.tmp")
        if os.path.lexists(tmp):
            tmp.unlink()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return tmp


class NotesView:
    """One account's window on the library: the same reads as NotesStore, limited to the
    materials allow(path) accepts (its own). Anything else looks exactly like a missing file.
    Subjects are named as in the account's own library."""

    def __init__(self, store: NotesStore, allow, library: str = "") -> None:
        self.store = store
        self.root = store.root
        self.allow = allow
        self.library = library  # the account's own library

    def _check(self, rel: str) -> str:
        path = self.store.resolve(rel)
        norm = self.store.rel_of(path)
        if not self.allow(norm):
            raise NoteError(MISSING)
        return norm

    def subject_key(self, path: str) -> str:
        return self.store.split(path)[1]

    def _in_subject(self, subject: str | None):
        want = subject.strip().lower() if subject else None
        return lambda path: self.allow(path) and (want is None or self.subject_key(path).lower() == want)

    def resolve(self, rel: str) -> Path:
        self._check(rel)
        return self.store.resolve(rel)

    def rel_of(self, path: Path) -> str:
        return self.store.rel_of(path)

    def notes(self, subject: str | None = None) -> list[NoteInfo]:
        keep = self._in_subject(subject)
        return [n for n in self.store.notes() if keep(n.path)]

    def own_subjects(self) -> list[str]:
        """Subject folders of the account's own library that it made or holds a material in.
        Folders left by a deleted account with the same name stay hidden."""
        out = []
        for name in self.store.library_subjects(self.library):
            folder = f"{self.library}/{name}" if self.library else name
            if self.allow(folder) or any(self.allow(n.path) for n in self.store.notes(name, self.library)):
                out.append(name)
        return out

    def subjects(self) -> list[str]:
        names: dict[str, str] = {}
        for name in self.own_subjects() + [self.subject_key(n.path) for n in self.notes()]:
            names.setdefault(name.lower(), name)
        return sorted(names.values(), key=str.lower)

    def info(self, rel: str) -> NoteInfo:
        self._check(rel)
        return self.store.info(rel)

    def text(self, rel: str) -> str:
        self._check(rel)
        return self.store.text(rel)

    def sections(self, subject: str | None = None) -> list[Section]:
        return self.store.sections(None, allow=self._in_subject(subject))

    def search(self, query: str, subject: str | None = None, limit: int = 8) -> list[Hit]:
        return self.store.search(query, subject, limit, allow=self.allow)

    def viewing_copy(self, rel: str, build: bool = False) -> Path | None:
        try:
            self._check(rel)
        except NoteError:
            return None
        return self.store.viewing_copy(rel, build)

    def enqueue_view(self, rel: str) -> None:
        try:
            self._check(rel)
        except NoteError:
            return
        self.store.enqueue_view(rel)


# Re-export conversion helpers the server uses, so callers can import from notes if needed.
__all__ = [
    "CONTENT_TYPES",
    "EDITABLE_KINDS",
    "FILENAME_RE",
    "MAX_UPLOAD_BYTES",
    "NOTE_KINDS",
    "NoteError",
    "NoteInfo",
    "NotesStore",
    "NotesView",
    "library_for",
    "split_path",
    "LIBRARY_MARK",
    "content_disposition",
    "content_type",
    "kind_of",
    "preview_mode",
    "reject_message",
    "check_subject",
    "clean_filename",
    "split_markdown",
    "windows",
]
