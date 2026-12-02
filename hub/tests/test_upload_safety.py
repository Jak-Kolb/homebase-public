import io
import zipfile
from pathlib import Path

import pytest

from homebase import convert
from tests.conftest import origin_for, signup


async def test_uploaded_svg_is_downloaded_never_inline(client):
    from homebase.server import NOTES

    assert (await signup(client, "owner", "1111")).status == 201
    store = client.server.app[NOTES]
    store.create_subject("Pics")
    (store.root / "Pics" / "logo.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
    resp = await client.get("/api/notes/raw", params={"path": "Pics/logo.svg"})
    assert resp.status == 200
    assert resp.headers["Content-Disposition"].startswith("attachment")
    assert "default-src 'none'" in resp.headers["Content-Security-Policy"]


def test_zip_bomb_office_file_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(convert, "MAX_UNZIPPED_BYTES", 1024)
    bomb = tmp_path / "big.docx"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", "0" * 100_000)
    with pytest.raises(convert.ConvertError, match="unpacks to"):
        convert.check_zip_size(bomb)


def test_conversion_runs_in_a_child_process(tmp_path, monkeypatch):
    monkeypatch.delenv("HOMEBASE_CONVERT_IN_PROCESS", raising=False)
    src = tmp_path / "notes.py"
    src.write_text("print('hello')\n")
    result = convert.convert_path(src, "S/notes.py", tmp_path / "cache")
    assert result.status == "ready" and "hello" in result.markdown
    damaged = tmp_path / "broken.docx"
    damaged.write_bytes(b"not a zip at all")
    bad = convert.convert_path(damaged, "S/broken.docx", tmp_path / "cache")
    assert bad.status == "failed" and "damaged" in bad.error
