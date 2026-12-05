"""Native PDF text extraction with explicit OCR readiness status."""

from dataclasses import dataclass
from pathlib import Path

import pymupdf


@dataclass(frozen=True)
class ExtractedPage:
    page_number: int
    text: str
    ocr_status: str


@dataclass(frozen=True)
class ExtractedDocument:
    title: str
    author: str
    subject: str
    pages: tuple[ExtractedPage, ...]


def extract_pdf(path: str | Path) -> ExtractedDocument:
    """Extract native text using physical 1-based pages; never silently OCR."""
    source = Path(path)
    with pymupdf.open(source) as document:
        if document.needs_pass:
            raise ValueError(f"PDF requires a password: {source.name}")
        metadata = document.metadata or {}
        pages = []
        for index, page in enumerate(document, start=1):
            text = page.get_text("text").strip()
            has_images = bool(page.get_images(full=True))
            ocr_status = "not_needed" if text else ("available" if has_images else "disabled")
            pages.append(ExtractedPage(index, text, ocr_status))
        return ExtractedDocument(
            title=metadata.get("title") or "",
            author=metadata.get("author") or "",
            subject=metadata.get("subject") or "",
            pages=tuple(pages),
        )
