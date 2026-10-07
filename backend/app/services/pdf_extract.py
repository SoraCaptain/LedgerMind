"""PDF text extraction for statement reconciliation.

Digital bank e-statements carry a text layer — extracting it directly has
zero OCR misreads. Scanned PDFs (thin text layer) fall back to per-page
rendering handed to a caller-supplied OCR function, keeping this module
free of HTTP/LLM concerns. Password-protected statements surface as
``needs_pass``; the password itself is never logged or persisted.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pymupdf

# Per-page average below this means the text layer is missing/garbage and
# the pages are scans. Real statement pages carry hundreds of characters.
_MIN_CHARS_PER_PAGE = 50

# Renders for OCR: 180dpi keeps statement table rows legible at ~2× screen size.
_OCR_DPI = 180


@dataclass
class ExtractResult:
    text: str = ""
    pages: int = 0            # pages actually read (≤ total_pages)
    total_pages: int = 0
    needs_pass: bool = False  # encrypted and password missing/wrong
    is_scanned: bool = False  # text layer below threshold (OCR fallback ran when possible)
    truncated: bool = False   # page cap hit, tail skipped


def extract_pdf_text(
    path: str | Path,
    password: str | None = None,
    *,
    ocr_page_fn: Callable[[bytes, int], str] | None = None,
    max_pages: int = 12,
) -> ExtractResult:
    """Extract a statement PDF into one text blob.

    Args:
        path: PDF file on disk. A corrupt/invalid PDF raises (pymupdf
            RuntimeError) — callers surface it to the user instead of a
            silent empty result.
        password: Open password for encrypted statements; None/blank on an
            encrypted file, or a wrong value, returns needs_pass=True.
        ocr_page_fn: ``(png_bytes, page_number_1based) -> text`` for the
            scanned fallback (wired to the vLLM OCR path by the agent node);
            None keeps the thin text layer as-is and flags is_scanned.
        max_pages: page cap; beyond it the tail is skipped and truncated=True.

    Returns:
        ExtractResult with pages joined by ``--- page n/total ---`` markers.
    """
    if max_pages < 1:
        raise ValueError(f"max_pages must be >= 1, got {max_pages}")
    doc = pymupdf.open(path)
    try:
        if doc.needs_pass:
            if not password or not doc.authenticate(password):
                return ExtractResult(needs_pass=True, total_pages=doc.page_count)

        total = doc.page_count
        limit = min(total, max_pages)
        # sort=True reads in visual (top-then-left) order — bank tables keep
        # one row per line; the default block order shatters rows into
        # per-column fragments (verified against real HSBC/Hang Seng PDFs).
        page_texts = [doc[i].get_text("text", sort=True) for i in range(limit)]
        truncated = limit < total

        avg_chars = sum(len(t) for t in page_texts) / max(len(page_texts), 1)
        is_scanned = avg_chars < _MIN_CHARS_PER_PAGE
        if is_scanned and ocr_page_fn is not None:
            page_texts = [
                ocr_page_fn(doc[i].get_pixmap(dpi=_OCR_DPI).tobytes("png"), i + 1)
                for i in range(limit)
            ]

        text = "\n\n".join(
            f"--- page {n}/{total} ---\n\n{t.strip()}"
            for n, t in enumerate(page_texts, start=1)
        )
        return ExtractResult(
            text=text,
            pages=limit,
            total_pages=total,
            is_scanned=is_scanned,
            truncated=truncated,
        )
    finally:
        doc.close()
