"""Compressed, range-friendly PDF copies for the Materials viewer.

Originals in the notes library are never modified. A viewing copy is written
under a sibling of notes_cache, keyed by the same path/mtime/size hash as the
Markdown cache, and is only used when it is meaningfully smaller than the
original. Images are downsampled to about 150 dpi and saved as JPEG (quality 70);
text and vector content stay in place so the copy remains selectable.

The copy is deliberately not linearized. qpdf linearization flattens the page tree
and puts each page dict next to that page's content, and pdf.js reads every page dict
on open (it checks the last page), so a linearized copy made the viewer fetch a range
from every page, close to the whole file, before showing page 1. Unlinearized with
object streams, all page dicts sit together in a few small compressed streams and the
first page needs only the xref, those streams, and its own content.
"""

from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path

from study_hub.convert import cache_key

log = logging.getLogger("study_hub.pdf_view")

VIEW_VERSION = 2  # 2: unlinearized + object streams (see module docstring)
JPEG_QUALITY = 70
TARGET_DPI = 150
MAX_WIDTH_PX = int(round(8.5 * TARGET_DPI))  # 1275; letter width
MAX_HEIGHT_PX = int(round(11 * TARGET_DPI))  # 1650; letter height
# Use the copy whenever it is no larger than the original: even without image savings
# its layout opens far faster in the range-loading viewer.
SKIP_FILTERS = {"/JBIG2Decode", "/CCITTFaxDecode"}


def view_paths(view_dir: Path, key: str) -> tuple[Path, Path]:
    return view_dir / f"{key}.pdf", view_dir / f"{key}.meta.json"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    tmp.write_bytes(data)
    tmp.replace(path)


def _write_meta(meta_path: Path, payload: dict) -> None:
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = meta_path.with_name(meta_path.name + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(meta_path)


def _is_useful(original_size: int, view_size: int) -> bool:
    return 0 < view_size <= original_size


def read_viewing_pdf(path: Path, view_dir: Path) -> Path | None:
    """Return a current, useful viewing copy, or None."""
    try:
        key = cache_key(path)
        original_size = path.stat().st_size
    except OSError:
        return None
    pdf_path, meta_path = view_paths(view_dir, key)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if meta.get("key") != key or int(meta.get("version") or 0) != VIEW_VERSION:
        return None
    if not meta.get("used"):
        return None
    if not pdf_path.is_file():
        return None
    if pdf_path.stat().st_size > original_size:
        return None
    return pdf_path


def drop_viewing(path: Path, view_dir: Path) -> None:
    try:
        key = cache_key(path)
    except OSError:
        return
    for item in view_paths(view_dir, key):
        try:
            item.unlink(missing_ok=True)
        except OSError:
            pass


def ensure_viewing_pdf(path: Path, view_dir: Path) -> Path | None:
    """Build or reuse a viewing copy. Returns the path only when it should be served."""
    cached = read_viewing_pdf(path, view_dir)
    if cached is not None:
        return cached
    try:
        key = cache_key(path)
        original_size = path.stat().st_size
    except OSError:
        return None
    pdf_path, meta_path = view_paths(view_dir, key)
    try:
        existing_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing_meta = None
    if (
        existing_meta
        and existing_meta.get("key") == key
        and int(existing_meta.get("version") or 0) == VIEW_VERSION
        and existing_meta.get("used") is False
    ):
        return None
    try:
        data, info = build_viewing_pdf(path)
    except Exception:
        log.exception("failed to build viewing copy for %s", path)
        return None
    payload = {
        "key": key,
        "version": VIEW_VERSION,
        "source": str(path),
        "original_size": original_size,
        "view_size": len(data),
        "used": False,
        **info,
    }
    if not _is_useful(original_size, len(data)):
        _write_meta(meta_path, payload)
        try:
            pdf_path.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    payload["used"] = True
    _atomic_write(pdf_path, data)
    _write_meta(meta_path, payload)
    return pdf_path


def build_viewing_pdf(path: Path) -> tuple[bytes, dict]:
    """Return compressed, object-stream PDF bytes and a small info dict. Raises on failure."""
    import pikepdf
    from pikepdf import Name, PdfImage
    from PIL import Image

    changed = 0
    skipped = 0
    with pikepdf.open(path) as pdf:
        seen: set[tuple] = set()
        for page in pdf.pages:
            for _, image in page.get_images().items():
                ident = getattr(image, "objgen", None)
                if ident in seen:
                    continue
                if ident is not None:
                    seen.add(ident)
                try:
                    if _recompress_image(image, PdfImage, Name, Image, pikepdf):
                        changed += 1
                    else:
                        skipped += 1
                except Exception:
                    skipped += 1
                    log.debug("skipped an image in %s", path.name, exc_info=True)
        dest = io.BytesIO()
        pdf.save(
            dest,
            linearize=False,
            compress_streams=True,
            object_stream_mode=pikepdf.ObjectStreamMode.generate,
        )
    data = dest.getvalue()
    info = {
        "engine": "pikepdf+jpeg",
        "linearized": b"/Linearized" in data[:4096],
        "images_changed": changed,
        "images_skipped": skipped,
        "pages": _page_count(path, data),
    }
    return data, info


def _page_count(path: Path, data: bytes) -> int:
    try:
        import pikepdf

        with pikepdf.open(io.BytesIO(data)) as pdf:
            return len(pdf.pages)
    except Exception:
        try:
            from pypdf import PdfReader

            return len(PdfReader(io.BytesIO(data)).pages)
        except Exception:
            return 0


def _filter_names(obj) -> list[str]:
    filt = obj.get("/Filter")
    if filt is None:
        return []
    try:
        return [str(item) for item in filt]
    except TypeError:
        return [str(filt)]


def _recompress_image(obj, PdfImage, Name, Image, pikepdf) -> bool:
    width = int(obj.get("/Width") or 0)
    height = int(obj.get("/Height") or 0)
    if width < 8 or height < 8:
        return False
    filters = _filter_names(obj)
    if any(name in SKIP_FILTERS for name in filters):
        return False
    if int(obj.get("/BitsPerComponent") or 8) == 1:
        return False
    pil = PdfImage(obj).as_pil_image()
    if pil.mode in {"RGBA", "LA"}:
        background = Image.new("RGB", pil.size, "white")
        if pil.mode == "LA":
            pil = pil.convert("RGBA")
        background.paste(pil, mask=pil.split()[-1])
        pil = background
    elif pil.mode == "P":
        pil = pil.convert("RGB")
    elif pil.mode == "CMYK":
        pil = pil.convert("RGB")
    elif pil.mode not in {"RGB", "L"}:
        pil = pil.convert("RGB")
    scale = 1.0
    if pil.width > MAX_WIDTH_PX:
        scale = min(scale, MAX_WIDTH_PX / pil.width)
    aspect = pil.height / max(pil.width, 1)
    # Tall figures are often many inches high; only cap height for page-like images.
    if pil.height > MAX_HEIGHT_PX and aspect <= 2.0:
        scale = min(scale, MAX_HEIGHT_PX / pil.height)
    if scale < 0.99:
        pil = pil.resize(
            (max(1, int(pil.width * scale)), max(1, int(pil.height * scale))),
            Image.Resampling.LANCZOS,
        )
    if pil.mode not in {"RGB", "L"}:
        pil = pil.convert("RGB")
    buf = io.BytesIO()
    pil.save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    data = buf.getvalue()
    orig_len = int(obj.get("/Length") or 0)
    if orig_len and len(data) >= int(orig_len * 0.95) and pil.size == (width, height) and "/DCTDecode" in filters:
        return False
    obj.write(data, filter=Name.DCTDecode)
    obj.Width = pil.width
    obj.Height = pil.height
    obj.ColorSpace = Name.DeviceGray if pil.mode == "L" else Name.DeviceRGB
    obj.BitsPerComponent = 8
    for key in ("/DecodeParms", "/SMask", "/Mask", "/Decode", "/Name", "/Intent", "/Metadata", "/OC", "/ID"):
        if key in obj:
            try:
                del obj[key]
            except Exception:
                pass
    return True


def first_page_bytes(data: bytes) -> int | None:
    """Length of the first-page hint in a linearized PDF (/E), if present."""
    head = data[:8192]
    if b"/Linearized" not in head:
        return None
    start = head.find(b"/E")
    if start < 0:
        return None
    chunk = head[start : start + 40].split()
    # /E <number>
    try:
        idx = chunk.index(b"/E")
        return int(chunk[idx + 1])
    except (ValueError, IndexError):
        return None
