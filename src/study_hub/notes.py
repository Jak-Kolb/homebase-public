"""Notes library: markdown, text, and PDF notes in one folder per subject.

The hub's /notes page writes here and the notes MCP endpoint reads from here.
Layout: <root>/<Subject>/<file>.md|.txt|.pdf (subfolders inside a subject are
read too). Names starting with "." are ignored; ".trash" holds removed or
replaced files.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from study_hub.retrieval import BM25, tokenize
from study_hub.stemming import stem_all

log = logging.getLogger("study_hub.notes")

NOTE_KINDS = {".md": "md", ".markdown": "md", ".txt": "txt", ".pdf": "pdf"}
SUBJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.&()+-]{0,63}$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.,&()+-]{0,127}$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
TRASH_DIR = ".trash"
SECTION_CHARS = 1800
STEM_WEIGHT = 0.5  # stem matches add to the score at half weight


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

    def public(self) -> dict:
        return {
            "path": self.path,
            "subject": self.subject,
            "title": self.title,
            "kind": self.kind,
            "size": self.size,
            "modified": datetime.fromtimestamp(self.mtime, timezone.utc).isoformat(timespec="seconds"),
        }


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
    name = re.sub(r"[^A-Za-z0-9 _.,&()+-]", "-", name).lstrip(".-_ ")
    if not FILENAME_RE.fullmatch(name):
        raise NoteError("File names need letters or digits, up to 128 characters.")
    if Path(name).suffix.lower() not in NOTE_KINDS:
        raise NoteError("Notes must be .md, .txt, or .pdf files.")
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


class NotesStore:
    def __init__(self, root: Path, cache_dir: Path) -> None:
        self.root = root
        self.cache_dir = cache_dir
        self._lock = threading.Lock()
        self._index: tuple[tuple, list[Section], BM25, BM25] | None = None

    # ------------------------------------------------------------------ reading

    def resolve(self, rel: str) -> Path:
        parts = (rel or "").strip().replace("\\", "/").strip("/").split("/")
        if len(parts) < 2 or any(not p or p.startswith(".") for p in parts):
            raise NoteError("Note paths look like 'Subject/file.md'.")
        root = self.root.resolve()
        path = (root / Path(*parts)).resolve()
        if not path.is_relative_to(root) or path == root:
            raise NoteError("Note paths look like 'Subject/file.md'.")
        if path.suffix.lower() not in NOTE_KINDS:
            raise NoteError("Notes must be .md, .txt, or .pdf files.")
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
                if any(part.startswith(".") for part in rel) or path.suffix.lower() not in NOTE_KINDS:
                    continue
                if not path.is_file():
                    continue
                st = path.stat()
                kind = NOTE_KINDS[path.suffix.lower()]
                out.append(
                    NoteInfo(
                        path="/".join(rel),
                        subject=name,
                        title=self._title(path, kind),
                        kind=kind,
                        size=st.st_size,
                        mtime=st.st_mtime,
                    )
                )
        return out

    def info(self, rel: str) -> NoteInfo:
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError("No note at that path.")
        st = path.stat()
        kind = NOTE_KINDS[path.suffix.lower()]
        rel_parts = path.relative_to(self.root.resolve()).parts
        return NoteInfo("/".join(rel_parts), rel_parts[0], self._title(path, kind), kind, st.st_size, st.st_mtime)

    def text(self, rel: str) -> str:
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError("No note at that path.")
        if NOTE_KINDS[path.suffix.lower()] == "pdf":
            pages = self.pdf_pages(path)
            return "\n\n".join(f"--- page {i} ---\n{t}" for i, t in enumerate(pages, 1))
        return path.read_text(encoding="utf-8", errors="replace")

    def pdf_pages(self, path: Path) -> list[str]:
        """Extracted text per page, cached on disk by path, mtime, and size."""
        st = path.stat()
        key = hashlib.sha256(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:32]
        cache = self.cache_dir / f"{key}.json"
        try:
            return json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        from pypdf import PdfReader

        try:
            pages = [(page.extract_text() or "").strip() for page in PdfReader(str(path)).pages]
        except Exception as exc:  # pypdf raises many types on damaged files
            log.warning("could not read PDF %s: %s", path.name, exc)
            pages = []
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps(pages), encoding="utf-8")
        tmp.replace(cache)
        return pages

    def _title(self, path: Path, kind: str) -> str:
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
        path = self.root / info.path
        if info.kind == "pdf":
            blocks = [(f"page {i}", t) for i, t in enumerate(self.pdf_pages(path), 1) if t]
        else:
            blocks = split_markdown(path.read_text(encoding="utf-8", errors="replace"))
        return [
            Section(info.path, info.subject, info.title, where, piece)
            for where, body in blocks
            for piece in windows(body)
        ]

    def _current_index(self) -> tuple[list[Section], BM25, BM25]:
        infos = self.notes()
        signature = tuple((i.path, i.mtime, i.size) for i in infos)
        with self._lock:
            if self._index and self._index[0] == signature:
                return self._index[1], self._index[2], self._index[3]
        sections: list[Section] = []
        for info in infos:
            try:
                sections.extend(self._sections(info))
            except OSError as exc:
                log.warning("skipping note %s: %s", info.path, exc)
        docs = [tokenize(f"{s.title} {s.where} {s.text}") for s in sections]
        bm25 = BM25(docs)
        bm25_stem = BM25([stem_all(d) for d in docs])
        with self._lock:
            self._index = (signature, sections, bm25, bm25_stem)
        return sections, bm25, bm25_stem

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
        if NOTE_KINDS[path.suffix.lower()] == "pdf":
            raise NoteError("PDFs can't be edited here; upload a new file instead.")
        if not path.exists():
            parts = path.relative_to(self.root.resolve()).parts
            if len(parts) != 2:
                raise NoteError("New notes go directly in a subject folder: 'Subject/file.md'.")
            check_subject(parts[0])
            clean = clean_filename(parts[1])
            if clean != parts[1]:
                raise NoteError(f"Use a simpler file name, for example '{clean}'.")
        self._write(path, text.encode("utf-8"))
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
        return self.info(f"{subject}/{name}")

    def trash(self, rel: str) -> str:
        """Move a note into .trash/<UTC timestamp>/ instead of deleting it."""
        path = self.resolve(rel)
        if not path.is_file():
            raise NoteError("No note at that path.")
        rel_path = path.relative_to(self.root.resolve())
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dest = self.root / TRASH_DIR / stamp / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        path.replace(dest)
        return str(dest.relative_to(self.root))

    def _write(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
