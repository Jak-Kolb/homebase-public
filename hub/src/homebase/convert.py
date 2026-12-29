"""Turn uploaded originals into agent-ready Markdown, cached by path/mtime/size.

The original files stay byte-for-byte in the notes library. This module only
writes derived text under the notes cache directory.
"""

from __future__ import annotations

import sys

import os

import csv
import hashlib
import io
import json
import logging
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("homebase.convert")

MAX_TABLE_ROWS = 200
MAX_TABLE_COLS = 40
MAX_TEXT_CHARS = 400_000
# Limits against hostile or huge uploads (decompression bombs, endless documents).
MAX_PDF_PAGES = 2000
MAX_OCR_PAGES = 300
MAX_UNZIPPED_BYTES = 512 * 1024 * 1024  # .docx/.xlsx/.pptx are zip files
MAX_IMAGE_PIXELS = 80_000_000
OFFICE_ZIPS = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}
MIN_PAGE_CHARS = 40
PDF_OCR_SCALE = 2.0  # ~144 DPI; enough for OCR, cheap on CPU

# suffix -> kind (short label shown in the UI)
KIND_BY_EXT = {
    ".md": "md",
    ".markdown": "md",
    ".txt": "txt",
    ".text": "txt",
    ".pdf": "pdf",
    ".docx": "docx",
    ".doc": "doc",
    ".pptx": "pptx",
    ".ppt": "ppt",
    ".xlsx": "xlsx",
    ".xls": "xls",
    ".csv": "csv",
    ".tsv": "csv",
    ".html": "html",
    ".htm": "html",
    ".rtf": "rtf",
    ".odt": "odt",
    ".odp": "odp",
    ".ods": "ods",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
    ".heic": "image",
    ".heif": "image",
    ".gif": "image",
    ".tif": "image",
    ".tiff": "image",
    ".svg": "code",
    ".json": "json",
    ".jsonl": "json",
    ".ipynb": "ipynb",
    ".py": "code",
    ".pyi": "code",
    ".js": "code",
    ".jsx": "code",
    ".ts": "code",
    ".tsx": "code",
    ".mjs": "code",
    ".cjs": "code",
    ".css": "code",
    ".scss": "code",
    ".xml": "code",
    ".yml": "code",
    ".yaml": "code",
    ".toml": "code",
    ".ini": "code",
    ".cfg": "code",
    ".conf": "code",
    ".sh": "code",
    ".bash": "code",
    ".zsh": "code",
    ".sql": "code",
    ".r": "code",
    ".rmd": "md",
    ".tex": "code",
    ".bib": "code",
    ".c": "code",
    ".h": "code",
    ".cpp": "code",
    ".hpp": "code",
    ".cc": "code",
    ".java": "code",
    ".kt": "code",
    ".go": "code",
    ".rs": "code",
    ".rb": "code",
    ".php": "code",
    ".swift": "code",
    ".scala": "code",
    ".lua": "code",
    ".pl": "code",
    ".ps1": "code",
    ".mdx": "md",
    ".rst": "txt",
    ".org": "txt",
    ".log": "txt",
}

EXECUTABLE_EXTS = {
    ".exe", ".dll", ".so", ".dylib", ".bin", ".msi", ".bat", ".cmd", ".com",
    ".scr", ".apk", ".deb", ".rpm", ".dmg", ".app", ".pyc", ".whl",
}
ARCHIVE_EXTS = {
    ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".iso", ".zst",
}

EDITABLE_KINDS = {"md", "txt"}
IMAGE_KINDS = {"image"}
PREVIEW_PDF = "pdf"
PREVIEW_IMAGE = "image"
PREVIEW_MARKDOWN = "markdown"
PREVIEW_TEXT = "text"
PREVIEW_EXTRACTED = "extracted"

CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".gif": "image/gif",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".svg": "image/svg+xml",
    ".md": "text/plain; charset=utf-8",
    ".markdown": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".text": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".jsonl": "application/json; charset=utf-8",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ppt": "application/vnd.ms-powerpoint",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
}

_NEEDS_SOFFICE = {".doc", ".ppt", ".odt", ".odp", ".ods"}
_SOFFICE_TO = {".doc": "docx", ".ppt": "pptx", ".odt": "docx", ".odp": "pptx", ".ods": "xlsx"}

# Lazy singletons
_ocr = None
_heif_ready: bool | None = None


@dataclass(frozen=True)
class IndexResult:
    status: str  # ready, failed, needs_conversion
    markdown: str = ""
    error: str = ""
    engine: str = ""
    title: str = ""


class ConvertError(ValueError):
    """A file could not be converted. The message is safe to show the user."""


def kind_of(suffix: str) -> str | None:
    return KIND_BY_EXT.get(suffix.lower())


def reject_message(suffix: str) -> str | None:
    suffix = suffix.lower()
    if suffix in EXECUTABLE_EXTS:
        return "Executables can't be uploaded."
    if suffix in ARCHIVE_EXTS:
        return "Archives can't be uploaded. Unpack the files and upload them one at a time."
    if suffix not in KIND_BY_EXT:
        return "This file type isn't supported."
    return None


def preview_mode(kind: str) -> str:
    if kind == "pdf":
        return PREVIEW_PDF
    if kind in IMAGE_KINDS:
        return PREVIEW_IMAGE
    if kind == "md":
        return PREVIEW_MARKDOWN
    if kind in {"txt", "code", "json"}:
        return PREVIEW_TEXT
    return PREVIEW_EXTRACTED


def content_type(path: Path) -> str:
    return CONTENT_TYPES.get(path.suffix.lower()) or "application/octet-stream"


def content_disposition(name: str, download: bool) -> str:
    from urllib.parse import quote

    disp = "attachment" if download else "inline"
    ascii_name = re.sub(r"[^\w.\-]+", "_", name, flags=re.ASCII).strip("._") or "file"
    return f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"


def file_header(rel: str, kind: str, title: str) -> str:
    return f"# {title}\n\nFile: {rel} | Type: {kind} (original)\n"


def cache_key(path: Path) -> str:
    path = path.resolve()
    st = path.stat()
    return hashlib.sha256(f"{path}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:32]


def _paths(cache_dir: Path, key: str) -> tuple[Path, Path]:
    return cache_dir / f"{key}.md", cache_dir / f"{key}.meta.json"


def read_derived(path: Path, cache_dir: Path) -> IndexResult | None:
    """Return a cached result if it still matches this original."""
    try:
        key = cache_key(path)
    except OSError:
        return None
    md_path, meta_path = _paths(cache_dir, key)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        markdown = md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
    except (OSError, ValueError):
        return None
    if meta.get("key") != key:
        return None
    return IndexResult(
        status=str(meta.get("status") or "failed"),
        markdown=markdown,
        error=str(meta.get("error") or ""),
        engine=str(meta.get("engine") or ""),
        title=str(meta.get("title") or path.stem),
    )


def write_derived(path: Path, cache_dir: Path, result: IndexResult) -> None:
    key = cache_key(path)
    md_path, meta_path = _paths(cache_dir, key)
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp_md = md_path.with_suffix(".md.tmp")
    tmp_meta = meta_path.with_name(meta_path.name + ".tmp")
    tmp_md.write_text(result.markdown, encoding="utf-8")
    tmp_meta.write_text(
        json.dumps(
            {
                "key": key,
                "status": result.status,
                "error": result.error,
                "engine": result.engine,
                "title": result.title,
                "source": str(path),
            }
        ),
        encoding="utf-8",
    )
    tmp_md.replace(md_path)
    tmp_meta.replace(meta_path)


def drop_derived(path: Path, cache_dir: Path) -> None:
    try:
        key = cache_key(path)
    except OSError:
        return
    for p in _paths(cache_dir, key):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def convert_path(path: Path, rel: str, cache_dir: Path) -> IndexResult:
    """Convert an original into Markdown, using the cache when it is current."""
    cached = read_derived(path, cache_dir)
    if cached is not None:
        return cached
    suffix = path.suffix.lower()
    kind = kind_of(suffix) or "file"
    title = path.stem
    try:
        if kind not in {"md", "txt"} and isolated_conversion():
            result = convert_isolated(path, rel, kind, title)
        else:
            result = _convert_uncached(path, rel, kind, title)
    except ConvertError as exc:
        result = IndexResult(status="failed", error=str(exc), title=title)
    except Exception as exc:
        log.exception("conversion crashed for %s", path.name)
        result = IndexResult(
            status="failed",
            error=f"Could not convert this file ({type(exc).__name__}).",
            title=title,
        )
    write_derived(path, cache_dir, result)
    return result


def check_zip_size(path: Path) -> None:
    """Refuse an Office file whose contents would unpack beyond MAX_UNZIPPED_BYTES (a zip bomb)."""
    import zipfile

    try:
        with zipfile.ZipFile(path) as zf:
            total = sum(info.file_size for info in zf.infolist())
    except zipfile.BadZipFile as exc:
        raise ConvertError("This file is damaged (not a valid Office document).") from exc
    if total > MAX_UNZIPPED_BYTES:
        raise ConvertError(f"This file unpacks to {total // (1024 * 1024)} MB, more than the "
                           f"{MAX_UNZIPPED_BYTES // (1024 * 1024)} MB limit.")


def _convert_uncached(path: Path, rel: str, kind: str, title: str) -> IndexResult:
    suffix = path.suffix.lower()
    if suffix in OFFICE_ZIPS:
        check_zip_size(path)
    if kind in {"md", "txt"}:
        text = _read_text(path)
        heading = _first_heading(text) or title
        return IndexResult(status="ready", markdown=text, engine="original", title=heading)
    if suffix in _NEEDS_SOFFICE:
        return _via_soffice(path, rel, kind, title)
    if kind == "pdf":
        return _pdf(path, rel, title)
    if kind == "docx":
        return _docx(path, rel, title)
    if kind == "pptx":
        return _pptx(path, rel, title)
    if kind == "xlsx":
        return _xlsx(path, rel, title)
    if kind == "xls":
        return _xls(path, rel, title)
    if kind == "csv":
        return _csv(path, rel, title)
    if kind == "html":
        return _html(path, rel, title)
    if kind == "rtf":
        return _rtf(path, rel, title)
    if kind == "image":
        return _image(path, rel, title)
    if kind == "ipynb":
        return _ipynb(path, rel, title)
    if kind in {"json", "code"}:
        return _plain(path, rel, kind, title)
    raise ConvertError("This file type isn't supported.")


# --------------------------------------------------------------------------- isolation

CONVERT_TIMEOUT_SEC = 300
_NETNS: bool | None = None


def _cpu_count() -> int:
    """CPUs this process may run on (never less than 1)."""
    try:
        return max(1, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        return max(1, os.cpu_count() or 1)


def isolated_conversion() -> bool:
    """Parse uploads in a separate process (default). HOMEBASE_CONVERT_IN_PROCESS=1 turns it off."""
    return os.environ.get("HOMEBASE_CONVERT_IN_PROCESS", "").strip().lower() not in ("1", "true", "yes")


def _netns_available() -> bool:
    """Whether `unshare -rn` (an unprivileged user + network namespace) works here."""
    global _NETNS
    if _NETNS is None:
        try:
            _NETNS = shutil.which("unshare") is not None and subprocess.run(
                ["unshare", "-rn", "true"], capture_output=True, timeout=10).returncode == 0
        except (OSError, subprocess.SubprocessError):
            _NETNS = False
    return _NETNS


def _limits() -> None:  # runs in the child before exec
    import resource

    # No address-space limit: native parsers and OCR reserve large virtual ranges for threads and
    # fail under one. Instead the kernel's out-of-memory killer picks this process first, so a
    # memory blow-up takes the converter, never the hub.
    try:
        with open("/proc/self/oom_score_adj", "w") as fh:
            fh.write("1000")
    except OSError:
        pass
    # RLIMIT_CPU counts CPU seconds summed over every thread, and Linux checks it about once per
    # second of CPU time. OCR (ONNX Runtime) and other native code run many threads, so on a
    # many-core machine a limit of CONVERT_TIMEOUT_SEC CPU seconds runs out after a few seconds of
    # real time and kills the converter with SIGXCPU. Scale it by the CPU count so it only backs up
    # the wall-clock timeout in convert_isolated (which also kills anything the converter started).
    cpus = _cpu_count()
    resource.setrlimit(resource.RLIMIT_CPU, (CONVERT_TIMEOUT_SEC * cpus, (CONVERT_TIMEOUT_SEC + 5) * cpus))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024 * 1024, 1024 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.setsid()


def _kill_group(proc: subprocess.Popen) -> None:
    import signal

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        proc.kill()


def convert_isolated(path: Path, rel: str, kind: str, title: str) -> IndexResult:
    """Run the parsers in a child process: CPU and file-size limits, first in line for the OOM killer, a timeout, no network
    when `unshare -rn` works, and a minimal environment. A crash or blow-up fails only this file."""
    cmd = [sys.executable, "-m", "homebase.convert_worker", str(path), rel, kind, title]
    if _netns_available():
        cmd = ["unshare", "-rn", *cmd]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
           "LANG": "C.UTF-8", "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    for key in ("XDG_CACHE_HOME", "TMPDIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                            preexec_fn=_limits, cwd=str(path.parent))
    try:
        stdout, stderr = proc.communicate(timeout=CONVERT_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        # The converter leads its own session (os.setsid in _limits), so kill the whole group:
        # that also stops helpers it started, such as LibreOffice.
        _kill_group(proc)
        proc.communicate()
        raise ConvertError(f"This file took more than {CONVERT_TIMEOUT_SEC // 60} minutes to convert.") from None
    if proc.returncode != 0 or not stdout:
        log.warning("isolated conversion of %s ended with %s: %s", path.name, proc.returncode,
                    stderr[-300:].decode("utf-8", "replace"))
        raise ConvertError("Could not convert this file (the converter stopped: too large or damaged).")
    data = json.loads(stdout)
    return IndexResult(**{k: data.get(k, "") for k in ("status", "markdown", "error", "engine", "title")})


def _capped(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return (
        text[:MAX_TEXT_CHARS]
        + f"\n\n[Truncated at {MAX_TEXT_CHARS:,} of {len(text):,} characters.]\n"
    )


def _read_text(path: Path) -> str:
    return _capped(path.read_text(encoding="utf-8", errors="replace"))


def _first_heading(text: str) -> str:
    for line in text.splitlines()[:40]:
        m = re.match(r"^#\s+(.+?)\s*$", line)
        if m:
            return m.group(1).strip()
    return ""


def md_table(rows: list[list[str]], extra: int = 0) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    if width == 0:
        return ""
    norm = [(r + [""] * width)[:width] for r in rows]

    def cell(value: str) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ").strip()

    lines = [
        "| " + " | ".join(cell(c) for c in norm[0]) + " |",
        "| " + " | ".join("---" for _ in norm[0]) + " |",
    ]
    for row in norm[1:]:
        lines.append("| " + " | ".join(cell(c) for c in row) + " |")
    if extra > 0:
        lines.append(f"\n_{extra} more row{'s' if extra != 1 else ''} truncated._")
    return "\n".join(lines)


# ------------------------------------------------------------------ PDF / OCR


def _ensure_heif() -> bool:
    global _heif_ready
    if _heif_ready is not None:
        return _heif_ready
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener()
        _heif_ready = True
    except Exception:
        _heif_ready = False
    return _heif_ready


def ocr_engine():
    """Return a RapidOCR instance, or None if it can't be loaded."""
    global _ocr
    if _ocr is False:
        return None
    if _ocr is not None:
        return _ocr
    try:
        from rapidocr_onnxruntime import RapidOCR

        _ocr = RapidOCR()
        return _ocr
    except Exception as exc:
        log.warning("RapidOCR is unavailable: %s", exc)
        _ocr = False
        return None


def ocr_image(image) -> str:
    """OCR a PIL image. Returns empty string if OCR isn't available or finds nothing."""
    engine = ocr_engine()
    if engine is None:
        return ""
    try:
        import numpy as np

        result, _elapse = engine(np.array(image.convert("RGB")))
    except Exception as exc:
        log.warning("OCR failed: %s", exc)
        return ""
    if not result:
        return ""
    lines = []
    for item in result:
        # RapidOCR items are [box, text, confidence]
        if isinstance(item, (list, tuple)) and len(item) >= 2 and item[1]:
            lines.append(str(item[1]))
    return "\n".join(lines).strip()


PDF_PASSWORD_MESSAGE = (
    "This PDF is password-protected. Remove the password (for example, print or export it "
    "to a new PDF) and upload it again."
)


def _pdf(path: Path, rel: str, title: str) -> IndexResult:
    from pypdf import PasswordType, PdfReader
    from pypdf.errors import DependencyError, FileNotDecryptedError

    try:
        reader = PdfReader(str(path))
        # pypdf already tries the empty password when it opens an encrypted PDF, which
        # unlocks files that are only encrypted to restrict printing or editing (common
        # for portal and healthcare exports). Anything still locked needs a real password.
        if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
            raise ConvertError(PDF_PASSWORD_MESSAGE)
        page_count = len(reader.pages)
    except ConvertError:
        raise
    except FileNotDecryptedError as exc:
        raise ConvertError(PDF_PASSWORD_MESSAGE) from exc
    except DependencyError as exc:
        # AES-encrypted PDFs need the cryptography package (pypdf's AES backend).
        raise ConvertError(
            "Could not read this PDF: it is AES-encrypted and this server's PDF reader "
            "is missing the cryptography package needed to decrypt it."
        ) from exc
    except Exception as exc:
        raise ConvertError(f"Could not read this PDF: {exc}") from exc
    used_ocr = False
    ocr_pages = 0
    parts = [file_header(rel, "pdf", title)]
    if page_count > MAX_PDF_PAGES:
        parts.append(f"*(only the first {MAX_PDF_PAGES} of {page_count} pages are indexed)*")
    for i in range(min(page_count, MAX_PDF_PAGES)):
        try:
            text = (reader.pages[i].extract_text() or "").strip()
        except Exception:
            text = ""
        if len(text) < MIN_PAGE_CHARS and ocr_pages < MAX_OCR_PAGES:
            ocr_pages += 1
            ocr = _ocr_pdf_page(path, i)
            if ocr:
                text = ocr
                used_ocr = True
        parts.append(f"## page {i + 1}\n\n{text or '*(no text extracted)*'}")
    engine = "pypdf+rapidocr" if used_ocr else "pypdf"
    return IndexResult(status="ready", markdown=_capped("\n\n".join(parts)), engine=engine, title=title)


def _ocr_pdf_page(path: Path, index: int) -> str:
    if ocr_engine() is None:
        return ""
    try:
        import pypdfium2
    except Exception:
        return ""
    try:
        doc = pypdfium2.PdfDocument(str(path))
        try:
            page = doc[index]
            bitmap = page.render(scale=PDF_OCR_SCALE)
            image = bitmap.to_pil()
        finally:
            doc.close()
        return ocr_image(image)
    except Exception as exc:
        log.warning("PDF OCR of %s page %s failed: %s", path.name, index + 1, exc)
        return ""


# ------------------------------------------------------------------ Office


def _docx(path: Path, rel: str, title: str) -> IndexResult:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    try:
        document = Document(str(path))
    except Exception as exc:
        raise ConvertError(f"Could not read this Word file: {exc}") from exc
    parts: list[str] = []
    for child in document.element.body.iterchildren():
        if child.tag == qn("w:p"):
            line = _docx_paragraph(Paragraph(child, document))
            if line:
                parts.append(line)
        elif child.tag == qn("w:tbl"):
            table = Table(child, document)
            rendered = md_table(_table_rows([[cell.text for cell in row.cells] for row in table.rows]))
            if rendered:
                parts.append(rendered)
    heading = _first_heading("\n".join(parts)) or title
    body = "\n\n".join(parts).strip() or "*(no text extracted)*"
    markdown = file_header(rel, "docx", heading) + "\n" + body + "\n"
    return IndexResult(status="ready", markdown=_capped(markdown), engine="python-docx", title=heading)


def _docx_paragraph(paragraph) -> str:
    text = paragraph.text.strip()
    if not text:
        return ""
    style = ""
    try:
        style = paragraph.style.name if paragraph.style is not None else ""
    except Exception:
        style = ""
    match = re.match(r"Heading\s+(\d+)", style or "", re.I)
    if match:
        level = min(max(int(match.group(1)), 1), 6)
        return "#" * level + " " + text
    lowered = (style or "").lower()
    if "list bullet" in lowered or lowered.endswith("bullet"):
        return "- " + text
    if "list number" in lowered or "list number" in lowered or "number" in lowered and "list" in lowered:
        return "1. " + text
    try:
        ppr = paragraph._p.pPr
        if ppr is not None and ppr.numPr is not None:
            return "- " + text
    except Exception:
        pass
    return text


def _pptx(path: Path, rel: str, title: str) -> IndexResult:
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    try:
        prs = Presentation(str(path))
    except Exception as exc:
        raise ConvertError(f"Could not read this PowerPoint file: {exc}") from exc
    parts = [file_header(rel, "pptx", title)]
    for i, slide in enumerate(prs.slides, 1):
        slide_title = ""
        title_shape = None
        try:
            title_shape = slide.shapes.title
            if title_shape is not None:
                slide_title = (title_shape.text or "").strip()
        except Exception:
            title_shape = None
        heading = slide_title or f"Slide {i}"
        parts.append(f"## Slide {i}: {heading}")
        body: list[str] = []
        for shape in slide.shapes:
            if title_shape is not None and shape is title_shape:
                continue
            body.extend(_pptx_shape(shape, MSO_SHAPE_TYPE))
        if body:
            parts.append("\n\n".join(body))
        notes = _pptx_notes(slide)
        if notes:
            parts.append(f"Notes: {notes}")
    markdown = "\n\n".join(parts) + "\n"
    return IndexResult(status="ready", markdown=_capped(markdown), engine="python-pptx", title=title)


def _pptx_shape(shape, shape_types) -> list[str]:
    out: list[str] = []
    try:
        if shape.shape_type == shape_types.GROUP:
            for inner in shape.shapes:
                out.extend(_pptx_shape(inner, shape_types))
            return out
    except Exception:
        pass
    try:
        if shape.has_table:
            rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
            rendered = md_table(_table_rows(rows))
            if rendered:
                out.append(rendered)
            return out
    except Exception:
        pass
    try:
        if shape.has_text_frame:
            text = (shape.text_frame.text or "").strip()
            if text:
                out.append(text)
    except Exception:
        pass
    return out


def _pptx_notes(slide) -> str:
    try:
        if not slide.has_notes_slide:
            return ""
        return (slide.notes_slide.notes_text_frame.text or "").strip()
    except Exception:
        return ""


def _xlsx(path: Path, rel: str, title: str) -> IndexResult:
    import openpyxl

    try:
        wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
    except Exception as exc:
        raise ConvertError(f"Could not read this spreadsheet: {exc}") from exc
    try:
        parts = [file_header(rel, "xlsx", title)]
        for sheet in wb.worksheets:
            parts.append(f"## Sheet: {sheet.title}")
            parts.append(_sheet_table(sheet.iter_rows(values_only=True)))
    finally:
        wb.close()
    return IndexResult(status="ready", markdown=_capped("\n\n".join(parts) + "\n"), engine="openpyxl", title=title)


def _xls(path: Path, rel: str, title: str) -> IndexResult:
    try:
        import xlrd
    except Exception as exc:
        raise ConvertError(f"Could not read this .xls file: {exc}") from exc
    try:
        book = xlrd.open_workbook(str(path))
    except Exception as exc:
        raise ConvertError(f"Could not read this .xls file: {exc}") from exc
    parts = [file_header(rel, "xls", title)]
    for sheet in book.sheets():
        parts.append(f"## Sheet: {sheet.name}")
        rows = ([sheet.cell_value(r, c) for c in range(sheet.ncols)] for r in range(sheet.nrows))
        parts.append(_sheet_table(rows))
    return IndexResult(status="ready", markdown=_capped("\n\n".join(parts) + "\n"), engine="xlrd", title=title)


def _sheet_table(rows_iter) -> str:
    rows: list[list[str]] = []
    extra = 0
    for i, row in enumerate(rows_iter):
        values = [("" if c is None else str(c)) for c in (row or [])][:MAX_TABLE_COLS]
        if i < MAX_TABLE_ROWS:
            rows.append(values)
        else:
            extra += 1
    return md_table(rows, extra=extra) or "*(empty sheet)*"


def _table_rows(rows: list[list[str]]) -> list[list[str]]:
    if len(rows) <= MAX_TABLE_ROWS:
        return [r[:MAX_TABLE_COLS] for r in rows]
    return [r[:MAX_TABLE_COLS] for r in rows[:MAX_TABLE_ROWS]]


def _csv(path: Path, rel: str, title: str) -> IndexResult:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    body = _sheet_table(reader)
    markdown = file_header(rel, "csv", title) + "\n" + body + "\n"
    return IndexResult(status="ready", markdown=_capped(markdown), engine="csv", title=title)


def _html(path: Path, rel: str, title: str) -> IndexResult:
    from bs4 import BeautifulSoup
    from markdownify import markdownify

    raw = _read_text(path)
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    heading = ""
    if soup.title and soup.title.string:
        heading = soup.title.string.strip()
    body = markdownify(str(soup), heading_style="ATX", bullets="-").strip()
    heading = heading or _first_heading(body) or title
    markdown = file_header(rel, "html", heading) + "\n" + (body or "*(no text extracted)*") + "\n"
    return IndexResult(status="ready", markdown=_capped(markdown), engine="markdownify", title=heading)


def _rtf(path: Path, rel: str, title: str) -> IndexResult:
    from striprtf.striprtf import rtf_to_text

    raw = path.read_text(encoding="utf-8", errors="replace")
    try:
        text = (rtf_to_text(raw) or "").strip()
    except Exception as exc:
        raise ConvertError(f"Could not read this RTF file: {exc}") from exc
    markdown = file_header(rel, "rtf", title) + "\n" + (text or "*(no text extracted)*") + "\n"
    return IndexResult(status="ready", markdown=_capped(markdown), engine="striprtf", title=title)


def _image(path: Path, rel: str, title: str) -> IndexResult:
    if path.suffix.lower() in {".heic", ".heif"} and not _ensure_heif():
        raise ConvertError("HEIC support is not available on this machine.")
    try:
        from PIL import Image

        with Image.open(str(path)) as image:
            image.load()
            text = ocr_image(image)
            size = f"{image.width}×{image.height}"
    except ConvertError:
        raise
    except Exception as exc:
        raise ConvertError(f"Could not read this image: {exc}") from exc
    parts = [
        file_header(rel, "image", title),
        f"Filename: {path.name}",
        f"Size: {size}",
        "## OCR text",
        text or "*(no text found)*",
    ]
    engine = "rapidocr" if text else "pillow"
    return IndexResult(status="ready", markdown="\n\n".join(parts) + "\n", engine=engine, title=title)


def _ipynb(path: Path, rel: str, title: str) -> IndexResult:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConvertError(f"Could not read this notebook: {exc}") from exc
    parts = [file_header(rel, "ipynb", title)]
    for cell in data.get("cells") or []:
        src = cell.get("source") or ""
        if isinstance(src, list):
            src = "".join(src)
        src = str(src).strip()
        if not src:
            continue
        if cell.get("cell_type") == "markdown":
            parts.append(src)
        else:
            lang = (data.get("metadata") or {}).get("language_info", {}).get("name") or "python"
            parts.append(f"```{lang}\n{src}\n```")
    markdown = "\n\n".join(parts) + "\n"
    return IndexResult(status="ready", markdown=_capped(markdown), engine="ipynb", title=title)


def _plain(path: Path, rel: str, kind: str, title: str) -> IndexResult:
    text = _read_text(path)
    if kind == "json":
        try:
            text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    markdown = file_header(rel, kind, title) + "\n" + text + "\n"
    return IndexResult(status="ready", markdown=_capped(markdown), engine="text", title=title)


# ------------------------------------------------------------------ LibreOffice fallback


def soffice_bin() -> str | None:
    return shutil.which("soffice") or shutil.which("libreoffice")


def _via_soffice(path: Path, rel: str, kind: str, title: str) -> IndexResult:
    target = _SOFFICE_TO.get(path.suffix.lower())
    binary = soffice_bin()
    if not binary or not target:
        return IndexResult(
            status="needs_conversion",
            error="not indexed: needs conversion (LibreOffice is not installed)",
            title=title,
        )
    with tempfile.TemporaryDirectory(prefix="homebase-lo-") as tmp:
        outdir = Path(tmp)
        try:
            proc = subprocess.run(
                [binary, "--headless", "--norestore", "--convert-to", target, "--outdir", str(outdir), str(path)],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return IndexResult(
                status="failed",
                error=f"LibreOffice could not convert this file: {exc}",
                title=title,
            )
        converted = next(outdir.glob(f"*.{target}"), None)
        if converted is None or not converted.is_file():
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            hint = detail[-1] if detail else f"exit {proc.returncode}"
            return IndexResult(
                status="failed",
                error=f"LibreOffice could not convert this file ({hint}).",
                title=title,
            )
        result = _convert_uncached(converted, rel, kind_of("." + target) or kind, title)
        # Keep the original kind in the header line.
        markdown = result.markdown.replace(f"| Type: {kind_of('.' + target)} (original)", f"| Type: {kind} (original)", 1)
        return IndexResult(
            status=result.status,
            markdown=markdown,
            error=result.error,
            engine=f"soffice+{result.engine}" if result.engine else "soffice",
            title=result.title or title,
        )



_RANGE_RE = re.compile(r"^## (?:page|Slide) (\d+)\b", re.I)


def slice_range(text: str, start: int | None, end: int | None) -> tuple[str, str | None]:
    """Keep ## page N / ## Slide N sections in [start, end]. None means no bound.

    Returns (markdown, error). error is set when the file has markers but none
    fall in the requested range. If there are no page or slide headings, the
    original text is returned unchanged.
    """
    if start is None and end is None:
        return text, None
    lo = 1 if start is None else start
    hi = end
    preamble: list[str] = []
    sections: list[tuple[int, list[str]]] = []
    current_num: int | None = None
    current: list[str] = []
    seen = False
    for line in text.splitlines(keepends=True):
        match = _RANGE_RE.match(line.splitlines()[0] if line else "")
        if match:
            if not seen:
                preamble = current
                seen = True
            elif current_num is not None:
                sections.append((current_num, current))
            current_num = int(match.group(1))
            current = [line]
        else:
            current.append(line)
    if seen and current_num is not None:
        sections.append((current_num, current))
    if not seen:
        return text, None
    if hi is None:
        hi = max(num for num, _ in sections)
    chosen = ["".join(body) for num, body in sections if lo <= num <= hi]
    if not chosen:
        return "".join(preamble), f"No pages or slides in the range {lo}–{hi}."
    return "".join(preamble) + "".join(chosen), None
