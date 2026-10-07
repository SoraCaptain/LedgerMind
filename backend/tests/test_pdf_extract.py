"""pdf_extract — statement PDF text extraction (text layer / scanned / password).

Fixtures are generated with pymupdf itself (no external sample files, no
network): text-layer pages via insert_textbox, blank pages stand in for
scans, encryption via save(user_pw=...).
"""

import pymupdf
import pytest

from app.services.pdf_extract import extract_pdf_text

_STATEMENT_PAGE = (
    "HSBC Credit Card Statement\n"
    "Card No. **** **** **** 1234\n"
    "28/09/2026 28/09/2026 WECHAT PAY 128.00\n"
    "30/09/2026 30/09/2026 AMZN MKTPLACE 1234.00 CR\n"
    "Previous Balance 5000.00 New Balance 6106.00\n"
)


def _make_pdf(path, pages_text, password=None):
    doc = pymupdf.open()
    for txt in pages_text:
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(40, 40, 555, 800), txt, fontsize=9)
    if password:
        doc.save(
            path,
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=password,
            owner_pw=password,
        )
    else:
        doc.save(path)
    doc.close()


def test_text_layer_extracted(tmp_path):
    pdf = tmp_path / "stmt.pdf"
    _make_pdf(pdf, [_STATEMENT_PAGE, _STATEMENT_PAGE, "page three tail"])

    res = extract_pdf_text(pdf)

    assert not res.needs_pass
    assert not res.is_scanned
    assert not res.truncated
    assert res.pages == 3
    assert res.total_pages == 3
    assert "WECHAT PAY 128.00" in res.text
    assert "--- page 1/3 ---" in res.text and "--- page 3/3 ---" in res.text


def test_scanned_fallback_uses_ocr(tmp_path):
    pdf = tmp_path / "scan.pdf"
    _make_pdf(pdf, ["", ""])  # blank pages: no text layer at all

    def fake_ocr(png_bytes: bytes, page_no: int) -> str:
        assert png_bytes[:4] == b"\x89PNG"
        return f"OCR-CONTENT-{page_no}"

    res = extract_pdf_text(pdf, ocr_page_fn=fake_ocr)

    assert res.is_scanned
    assert "OCR-CONTENT-1" in res.text and "OCR-CONTENT-2" in res.text


def test_thin_text_without_ocr_fn_keeps_flag(tmp_path):
    pdf = tmp_path / "scan.pdf"
    _make_pdf(pdf, ["", ""])

    res = extract_pdf_text(pdf)

    assert res.is_scanned  # caller decides how to surface the low-quality text
    assert "OCR-CONTENT" not in res.text


def test_encrypted_needs_password(tmp_path):
    pdf = tmp_path / "enc.pdf"
    _make_pdf(pdf, [_STATEMENT_PAGE], password="900101")

    no_pw = extract_pdf_text(pdf)
    assert no_pw.needs_pass
    assert no_pw.text == ""

    wrong_pw = extract_pdf_text(pdf, password="nope")
    assert wrong_pw.needs_pass

    ok = extract_pdf_text(pdf, password="900101")
    assert not ok.needs_pass
    assert "WECHAT PAY 128.00" in ok.text


def test_max_pages_truncates(tmp_path):
    pdf = tmp_path / "big.pdf"
    _make_pdf(pdf, [f"page {i} content" for i in range(1, 6)])

    res = extract_pdf_text(pdf, max_pages=2)

    assert res.truncated
    assert res.pages == 2
    assert res.total_pages == 5
    assert "--- page 2/5 ---" in res.text
    assert "page 3 content" not in res.text


def test_max_pages_invalid_raises(tmp_path):
    pdf = tmp_path / "stmt.pdf"
    _make_pdf(pdf, [_STATEMENT_PAGE])

    with pytest.raises(ValueError, match="max_pages"):
        extract_pdf_text(pdf, max_pages=0)


def test_table_rows_keep_visual_order(tmp_path):
    """Two side-by-side columns inserted in REVERSE order (right block first)
    must still read left-then-right — the row integrity bank tables depend on
    (regression: default block order shattered rows into per-column lines)."""
    pdf = tmp_path / "table.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    # insert the amount column BEFORE the date column — block order would
    # emit amounts first; sort=True must restore the visual line order
    page.insert_textbox(pymupdf.Rect(400, 60, 550, 800), "128.00\n688.01", fontsize=9)
    page.insert_textbox(pymupdf.Rect(40, 60, 200, 800), "10AUG  08AUG\n10AUG  09AUG", fontsize=9)
    doc.save(pdf)
    doc.close()

    res = extract_pdf_text(pdf)

    lines = [" ".join(ln.split()) for ln in res.text.splitlines() if "AUG" in ln]
    assert lines == ["10AUG 08AUG 128.00", "10AUG 09AUG 688.01"]
