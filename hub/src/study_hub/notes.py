"""Notes library: originals in one folder per subject, plus derived Markdown for search.

The hub's /notes page writes here and the notes MCP endpoint reads from here.
Layout: <root>/<Subject>/<file> (subfolders inside a subject are read too).
Names starting with "." are ignored; ".trash" holds removed or replaced files.
Derived Markdown for agents lives in the notes cache directory, outside the library
and outside git, and is rebuilt when the original changes.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from study_hub.convert import (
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
from study_hub.pdf_view import drop_viewing, ensure_viewing_pdf, read_viewing_pdf
from study_hub.retrieval import BM25, tokenize
from study_hub.stemming import stem_all

log = logging.getLogger("study_hub.notes")

# Back-compat alias used by a few older tests and comments.
NOTE_KINDS = KIND_BY_EXT
SUBJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.&()+-]{0,63}$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.,&()+_-]{0,127}$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
TRASH_DIR = ".trash"
SECTION_CHARS = 1800
STEM_WEIGHT = 0.5  # stem matches add to the score at half weight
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
        self._index: tuple[tuple, list[Section], BM25, BM25] | None = None
        self._statuses: dict[str, IndexResult] = {}
        self._queue: queue.SimpleQueue[tuple[str, str] | None] = queue.SimpleQueue()
        self._worker: threading.Thread | None = None
        if start_worker:
            self.start_worker()

    # ------------------------------------------------------------------ reading

    def resolve(self, rel: str) -> Path:
        parts = (rel or "").strip().replace("\\", "/").strip("/").split("/")
        if len(parts) < 2 or any(not p or p.startswith(".") for p in parts):
            raise NoteError("Note paths look like 'Subject/file.md'.")
        root = self.root.resolve()
        path = (root / Path(*parts)).resolve()
        if not path.is_relative_to(root) or path == root:
            raise NoteError("Note paths look like 'Subject/file.md'.")
        if kind_of(path.suffix) is None:
            reason = reject_message(path.suffix.lower()) or "This file type isn't supported."
            raise NoteError(reason)
        return path

    def subjects(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(
            (p.name for p in self.root.iterdir() if p.is_dir() and not p.name.startswith(".")),
            key=str.lower,
        )

    def notes(self, subject: str | None = None) -> list[NoteInfo]:
        out: list[NoteInfo] = []
        for name in self.subjects():
            if subject and name.lower() != subject.strip().lower():
                continue
            for path in sorted(self.root.joinpath(name).rglob("*"), key=lambda p: str(p).lower()):
                rel = path.relative_to(self.root).parts
                if any(part.startswith(".") for part in rel) or kind_of(path.suffix) is None:
                    continue
                if not path.is_file():
                    continue
                out.append(self._info_from_path(path, "/".join(rel)))
        return out

    def info(self, rel: str) -> NoteInfo:
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError("No note at that path.")
        rel_parts = path.relative_to(self.root.resolve()).parts
        return self._info_from_path(path, "/".join(rel_parts))

    def _info_from_path(self, path: Path, rel: str) -> NoteInfo:
        st = path.stat()
        kind = kind_of(path.suffix) or path.suffix.lstrip(".")
        derived = self._status_for(rel, path)
        title = derived.title or self._title(path, kind, derived.markdown)
        return NoteInfo(
            path=rel,
            subject=rel.split("/", 1)[0],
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
            raise NoteError("No note at that path.")
        result = self.index_now(rel)
        if result.status == "ready":
            return result.markdown
        raise NoteError(result.error or "This file could not be indexed.")

    def index_now(self, rel: str) -> IndexResult:
        """Convert (or reuse cache) and remember the status."""
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError("No note at that path.")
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
                    path = self.root / rel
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

    def _current_index(self) -> tuple[list[Section], BM25, BM25]:
        infos = self.notes()
        signature = tuple((i.path, i.mtime, i.size, i.index_status) for i in infos)
        with self._lock:
            if self._index and self._index[0] == signature:
                return self._index[1], self._index[2], self._index[3]
        sections: list[Section] = []
        for info in infos:
            try:
                sections.extend(self._sections(info))
            except OSError as exc:
                log.warning("skipping note %s: %s", info.path, exc)
        # The file name is searchable too when it differs from the title ("CHAPTER 14.pdf").
        docs = [tokenize(f"{s.title} {_stem_if_new(s)} {s.where} {s.text}") for s in sections]
        bm25 = BM25(docs)
        bm25_stem = BM25([stem_all(d) for d in docs])
        with self._lock:
            self._index = (signature, sections, bm25, bm25_stem)
        return sections, bm25, bm25_stem

    def sections(self, subject: str | None = None) -> list[Section]:
        """Every indexed section (heading/paragraph chunk), optionally in one subject."""
        sections, _, _ = self._current_index()
        if not subject:
            return list(sections)
        want = subject.strip().lower()
        return [s for s in sections if s.subject.lower() == want]

    def search(self, query: str, subject: str | None = None, limit: int = 8) -> list[Hit]:
        """BM25 over exact words plus a half-weight BM25 over Porter stems, so "neurons"
        finds "neuron". Sections with any exact-word match rank above stem-only matches."""
        tokens = tokenize(query)
        if not tokens:
            return []
        stems = stem_all(tokens)
        sections, bm25, bm25_stem = self._current_index()
        want = subject.strip().lower() if subject else None
        scored: list[tuple[bool, float, int]] = []
        for i, section in enumerate(sections):
            if want and section.subject.lower() != want:
                continue
            exact = bm25.score(tokens, i)
            stemmed = bm25_stem.score(stems, i)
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
            if len(parts) != 2:
                raise NoteError("New notes go directly in a subject folder: 'Subject/file.md'.")
            check_subject(parts[0])
            clean = clean_filename(parts[1])
            if clean != parts[1]:
                raise NoteError(f"Use a simpler file name, for example '{clean}'.")
        self._write(path, text.encode("utf-8"))
        self._invalidate(rel)
        return self.info(rel)

    def create_subject(self, raw: str) -> str:
        """Create an empty subject folder. The name must pass check_subject."""
        subject = check_subject(raw)
        existing = {name.lower(): name for name in self.subjects()}
        if subject.lower() in existing:
            raise NoteError(f'A subject named "{existing[subject.lower()]}" already exists.')
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / subject).mkdir()
        return subject

    def save_upload(self, subject: str, filename: str, data: bytes) -> NoteInfo:
        subject = check_subject(subject)
        name = clean_filename(filename)
        path = self.resolve(f"{subject}/{name}")
        if path.exists():
            self.trash(f"{subject}/{name}")
        self._write(path, data)
        rel = f"{subject}/{name}"
        self._invalidate(rel)
        self.enqueue_index(rel)
        return self.info(rel)

    def trash(self, rel: str) -> str:
        """Move a note into .trash/<UTC timestamp>/ instead of deleting it."""
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError("No note at that path.")
        drop_derived(path, self.cache_dir)
        drop_viewing(path, self.view_dir)
        rel_path = path.relative_to(self.root.resolve())
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dest = self.root / TRASH_DIR / stamp / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        path.replace(dest)
        self._invalidate(rel)
        return str(dest.relative_to(self.root))

    def _invalidate(self, rel: str | None = None) -> None:
        with self._lock:
            self._index = None
            if rel:
                self._statuses.pop(rel, None)

    def _write(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_bytes(data)
        tmp.replace(path)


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
