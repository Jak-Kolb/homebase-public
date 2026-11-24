from __future__ import annotations

from pathlib import Path

import pytest
from docx import Document
from openpyxl import Workbook
from PIL import Image, ImageDraw
from pptx import Presentation
from pptx.util import Inches, Pt

from study_hub.convert import (
    convert_path,
    kind_of,
    reject_message,
    slice_range,
    soffice_bin,
)
from study_hub.notes import NoteError, NotesStore, clean_filename
from tests.test_notes import tiny_pdf


def _store(tmp_path: Path) -> NotesStore:
    return NotesStore(tmp_path / "notes", tmp_path / "cache")


def _convert(tmp_path: Path, name: str, data: bytes) -> str:
    store = _store(tmp_path)
    info = store.save_upload("Samples", name, data)
    return store.text(info.path)


def test_kind_and_reject_messages():
    assert kind_of(".pptx") == "pptx"
    assert kind_of(".PNG") == "image"
    assert "Executables" in (reject_message(".exe") or "")
    assert "Archives" in (reject_message(".zip") or "")
    assert reject_message(".md") is None
    with pytest.raises(NoteError, match="Executables"):
        clean_filename("virus.exe")
    with pytest.raises(NoteError, match="Archives"):
        clean_filename("notes.zip")
    with pytest.raises(NoteError, match="supported"):
        clean_filename("secret.foo")
    assert clean_filename("train_model.py") == "train_model.py"


def test_convert_markdown_and_text(tmp_path: Path):
    store = _store(tmp_path)
    store.save_upload("Samples", "note.md", b"# Hello\n\nBody text.\n")
    assert store.text("Samples/note.md").startswith("# Hello")
    assert store.info("Samples/note.md").index_status == "ready"
    store.save_upload("Samples", "plain.txt", b"just text")
    assert "just text" in store.text("Samples/plain.txt")


def test_convert_pdf(tmp_path: Path):
    text = _convert(tmp_path, "implant.pdf", tiny_pdf("Cochlear implant electrode arrays"))
    assert "## page 1" in text
    assert "Cochlear implant electrode arrays" in text
    assert "Type: pdf" in text
    assert list((tmp_path / "cache").glob("*.md"))


def test_convert_docx(tmp_path: Path):
    doc = Document()
    doc.add_heading("Auditory nerve", level=1)
    doc.add_paragraph("Myelination of the auditory nerve improves synchrony.")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Measure"
    table.cell(0, 1).text = "Value"
    table.cell(1, 0).text = "F1"
    table.cell(1, 1).text = "300 Hz"
    buf = Path(tmp_path / "src.docx")
    doc.save(buf)
    text = _convert(tmp_path, "nerve.docx", buf.read_bytes())
    assert "# Auditory nerve" in text
    assert "Myelination of the auditory nerve" in text
    assert "| Measure | Value |" in text
    assert "300 Hz" in text
    assert "Type: docx" in text


def test_convert_pptx(tmp_path: Path):
    prs = Presentation()
    blank = prs.slide_layouts[6] if len(prs.slide_layouts) > 6 else prs.slide_layouts[0]
    # Title + body layout if available, else blank with text boxes
    layout = prs.slide_layouts[0]
    slide = prs.slides.add_slide(layout)
    if slide.shapes.title is not None:
        slide.shapes.title.text = "Tonotopy"
    for shape in slide.shapes:
        if shape.has_text_frame and shape is not slide.shapes.title:
            shape.text_frame.text = "Frequency is mapped along the basilar membrane."
            break
    else:
        box = slide.shapes.add_textbox(Inches(0.5), Inches(2), Inches(8), Inches(2))
        box.text_frame.text = "Frequency is mapped along the basilar membrane."
    try:
        if slide.has_notes_slide or True:
            slide.notes_slide.notes_text_frame.text = "Mention characteristic frequency."
    except Exception:
        pass
    # Second slide with a table
    slide2 = prs.slides.add_slide(blank)
    rows, cols = 2, 2
    table = slide2.shapes.add_table(rows, cols, Inches(1), Inches(1), Inches(6), Inches(1.5)).table
    table.cell(0, 0).text = "CF"
    table.cell(0, 1).text = "Place"
    table.cell(1, 0).text = "high"
    table.cell(1, 1).text = "base"
    dest = tmp_path / "src.pptx"
    prs.save(dest)
    text = _convert(tmp_path, "tonotopy.pptx", dest.read_bytes())
    assert "## Slide 1:" in text
    assert "basilar membrane" in text
    assert "Notes: Mention characteristic frequency." in text
    assert "## Slide 2:" in text
    assert "| CF | Place |" in text


def test_convert_xlsx_and_csv(tmp_path: Path):
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Thresholds"
    sheet.append(["Level", "dB"])
    sheet.append(["soft", 20])
    sheet.append(["loud", 80])
    dest = tmp_path / "src.xlsx"
    wb.save(dest)
    text = _convert(tmp_path, "thresholds.xlsx", dest.read_bytes())
    assert "## Sheet: Thresholds" in text
    assert "| Level | dB |" in text
    assert "80" in text
    csv_text = _convert(tmp_path, "same.csv", b"Level,dB\nsoft,20\nloud,80\n")
    assert "| Level | dB |" in csv_text


def test_convert_html_rtf_json_python(tmp_path: Path):
    html = _convert(
        tmp_path,
        "page.html",
        b"<html><head><title>Unit quiz</title></head><body><h1>Unit quiz</h1><p>VOT is voice onset time.</p></body></html>",
    )
    assert "Unit quiz" in html and "voice onset time" in html
    rtf = _convert(tmp_path, "note.rtf", br"{\rtf1\ansi\deff0{\fonttbl{\f0 Times New Roman;}}\f0\fs24 Formants separate vowels.\par}")
    assert "Formants separate vowels." in rtf
    js = _convert(tmp_path, "meta.json", b'{"region":"cortex","n":3}')
    assert '"region": "cortex"' in js
    py = _convert(tmp_path, "train_model.py", b"def spike_rate(x):\n    return x * 2\n")
    assert "def spike_rate" in py
    assert "Type: code" in py


def test_convert_image_ocr(tmp_path: Path):
    image = Image.new("RGB", (400, 80), "white")
    ImageDraw.Draw(image).text((10, 20), "Formant F1", fill="black")
    dest = tmp_path / "src.png"
    image.save(dest)
    text = _convert(tmp_path, "formant.png", dest.read_bytes())
    assert "Filename: formant.png" in text
    assert "## OCR text" in text
    assert "Formant" in text


def test_legacy_office_without_soffice(tmp_path: Path):
    if soffice_bin():
        pytest.skip("LibreOffice is installed; needs-conversion path is not used")
    store = _store(tmp_path)
    info = store.save_upload("Samples", "old.doc", b"this is not a real Word file")
    result = store.index_now(info.path)
    assert result.status == "needs_conversion"
    assert "LibreOffice" in result.error
    with pytest.raises(NoteError, match="needs conversion"):
        store.text(info.path)


def test_trash_drops_derived_cache(tmp_path: Path):
    store = _store(tmp_path)
    store.save_upload("Samples", "implant.pdf", tiny_pdf("Cochlear implant electrode arrays"))
    store.text("Samples/implant.pdf")
    assert list((tmp_path / "cache").glob("*.md"))
    store.trash("Samples/implant.pdf")
    assert not list((tmp_path / "cache").glob("*.md"))


def test_search_finds_docx_and_pptx(tmp_path: Path):
    store = _store(tmp_path)
    # Reuse the constructors from the dedicated tests by saving already-built bytes.
    doc = Document()
    doc.add_heading("Auditory nerve", level=1)
    doc.add_paragraph("Myelination improves synchrony.")
    dpath = tmp_path / "n.docx"
    doc.save(dpath)
    store.save_upload("Papers", "nerve.docx", dpath.read_bytes())
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[0])
    if slide.shapes.title is not None:
        slide.shapes.title.text = "Place theory"
    ppath = tmp_path / "n.pptx"
    prs.save(ppath)
    store.save_upload("Papers", "place.pptx", ppath.read_bytes())
    hits = store.search("myelination synchrony")
    assert hits and hits[0].section.path.endswith("nerve.docx")
    hits = store.search("place theory")
    assert any(h.section.path.endswith("place.pptx") for h in hits)


def test_slice_range_pages_and_slides():
    text = "# Doc\n\n## page 1\n\nA\n\n## page 2\n\nB\n\n## page 3\n\nC\n"
    sliced, err = slice_range(text, 2, 3)
    assert err is None and "page 2" in sliced and "page 3" in sliced and "page 1" not in sliced
    slides = "# Deck\n\n## Slide 1: Intro\n\nHi\n\n## Slide 2: End\n\nBye\n"
    sliced, err = slice_range(slides, 1, 1)
    assert "Slide 1" in sliced and "Slide 2" not in sliced
    sliced, err = slice_range(text, 9, 10)
    assert err and "range" in err
