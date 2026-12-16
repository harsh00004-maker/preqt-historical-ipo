"""Page-by-page and section-indexed parser for any SEBI/IPO PDF."""
from __future__ import annotations

import logging
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from pypdf import PdfReader

from ..sources.sebi_pdf import (
    _extract_page_with_ocr,
    _extract_page_with_pdftotext,
    _is_unreadable_text,
)

log = logging.getLogger(__name__)

_SECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("summary_of_offer", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?SUMMARY\s+OF\s+(?:THE\s+)?(?:OFFER|ISSUE)\b", re.I)),
    ("the_offer", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?THE\s+(?:OFFER|ISSUE)\b", re.I)),
    ("offer_structure", re.compile(r"^\s*(?:OFFER|ISSUE)\s+STRUCTURE\b", re.I)),
    ("general_information", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?GENERAL\s+INFORMATION\b", re.I)),
    ("capital_structure", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?CAPITAL\s+STRUCTURE\b", re.I)),
    ("objects_of_the_offer", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?OBJECTS\s+OF\s+THE\s+(?:OFFER|ISSUE)\b", re.I)),
    ("basis_for_issue_price", re.compile(r"^\s*BASIS\s+FOR\s+(?:THE\s+)?(?:OFFER|ISSUE)\s+PRICE\b", re.I)),
    ("industry_overview", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?INDUSTRY\s+OVERVIEW\b", re.I)),
    ("our_business", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?(?:OUR\s+BUSINESS|BUSINESS\s+OVERVIEW)\b", re.I)),
    ("our_management", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?OUR\s+MANAGEMENT\b", re.I)),
    ("our_promoter", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?OUR\s+PROMOTERS?(?:\s+AND\s+PROMOTER\s+GROUP)?\b", re.I)),
    ("restated_financial", re.compile(r"^\s*(?:SECTION\s+[IVX]+\s*[:\-]?\s*)?(?:RESTATED\s+FINANCIAL|FINANCIAL\s+(?:STATEMENTS|INFORMATION))\b", re.I)),
]

_TOC_HEADER_RE = re.compile(r"\bTABLE\s+OF\s+CONTENTS\b|\bCONTENTS\b", re.I)


@dataclass
class ParsedProspectus:
    """Section-indexed plain-text representation of any IPO PDF."""

    pages: list[str]
    sections: dict[str, tuple[int, int]] = field(default_factory=dict)
    toc_end: int = 0
    doc_type: str = "PDF"
    pdf_path: Optional[Path] = None

    @property
    def num_pages(self) -> int:
        return len(self.pages)

    def full_text(self, start_page: int = 0, end_page: Optional[int] = None) -> str:
        end = len(self.pages) if end_page is None else min(end_page, len(self.pages))
        return "\n".join(self.pages[start_page:end])

    def section_text(self, name: str, *, max_pages: int = 25) -> str:
        span = self.sections.get(name)
        if not span:
            return ""
        start, end = span
        end = min(end, start + max_pages, len(self.pages))
        return "\n".join(self.pages[start:end])

    def search(
        self,
        pattern: re.Pattern[str],
        *,
        section: Optional[str] = None,
        max_pages: int = 25,
    ) -> list[tuple[int, re.Match[str]]]:
        """Search ``section`` first (if located), falling back to all pages.

        Returns ``(1_based_page_number, match)`` tuples.
        """
        hits: list[tuple[int, re.Match[str]]] = []
        if section and section in self.sections:
            start, end = self.sections[section]
            end = min(end, start + max_pages, len(self.pages))
            for idx in range(start, end):
                for m in pattern.finditer(self.pages[idx]):
                    hits.append((idx + 1, m))
            if hits:
                return hits

        for idx in range(len(self.pages)):
            for m in pattern.finditer(self.pages[idx]):
                hits.append((idx + 1, m))
        return hits


def _extract_pages_text(
    pdf_path: Path,
    max_pages: Optional[int] = None,
    *,
    allow_ocr: bool = True,
    max_ocr_pages: int = 25,
) -> list[str]:
    """Extract per-page text (PyMuPDF/pypdf) with pdftotext + tesseract OCR fallback."""
    pages: list[str] = []
    used_fitz = False
    try:
        try:
            import pymupdf as fitz  # type: ignore[import-not-found]
        except ImportError:
            import fitz  # type: ignore[import-not-found]

        doc = fitz.open(str(pdf_path))
        try:
            limit = len(doc) if max_pages is None else min(len(doc), max_pages)
            pages = [doc[i].get_text("text") or "" for i in range(limit)]
            used_fitz = True
        finally:
            doc.close()
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        log.debug("fitz failed on %s (%s); falling back to pypdf", pdf_path, exc)

    if not used_fitz:
        reader = PdfReader(str(pdf_path))
        limit = len(reader.pages) if max_pages is None else min(len(reader.pages), max_pages)
        for i in range(limit):
            try:
                pages.append(reader.pages[i].extract_text() or "")
            except Exception:  # noqa: BLE001
                pages.append("")

    # Only run pdftotext/OCR if the PDF actually looks scanned or cid-garbled
    # (skip 1-line section divider pages in digital PDFs).
    sample = pages[: min(10, len(pages))]
    mostly_empty = bool(sample) and sum(1 for p in sample if len(p.strip()) < 40) > len(sample) // 2
    ocr_used = 0
    unreadable_indices = [
        i
        for i, txt in enumerate(pages)
        if "(cid:" in txt or (mostly_empty and _is_unreadable_text(txt))
    ]
    if unreadable_indices:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            for idx in unreadable_indices:
                poppler_txt = _extract_page_with_pdftotext(pdf_path, idx + 1)
                if not _is_unreadable_text(poppler_txt):
                    pages[idx] = poppler_txt
                    continue
                if allow_ocr and ocr_used < max_ocr_pages:
                    ocr_txt = _extract_page_with_ocr(pdf_path, idx + 1, tmp_dir)
                    if ocr_txt.strip():
                        pages[idx] = ocr_txt
                        ocr_used += 1
    return pages


def _detect_toc_end(pages: list[str]) -> int:
    """Find where the Table of Contents ends (within first 15 pages)."""
    toc_end = 0
    for idx in range(min(15, len(pages))):
        txt = pages[idx]
        if _TOC_HEADER_RE.search(txt) or txt.count("....") >= 4:
            toc_end = idx + 1
    return toc_end


def _index_sections(pages: list[str], toc_end: int) -> dict[str, tuple[int, int]]:
    """Build ``{section_name: (start_0idx, end_0idx)}`` from page headings."""
    found: list[tuple[str, int]] = []
    seen_names: set[str] = set()
    for idx in range(toc_end, len(pages)):
        head_lines = [ln.strip() for ln in pages[idx].splitlines()[:12] if ln.strip()]
        for ln in head_lines:
            for sec_name, rx in _SECTION_PATTERNS:
                if sec_name not in seen_names and rx.match(ln):
                    found.append((sec_name, idx))
                    seen_names.add(sec_name)
                    break

    sections: dict[str, tuple[int, int]] = {}
    for pos, (name, start) in enumerate(found):
        end = found[pos + 1][1] if pos + 1 < len(found) else len(pages)
        sections[name] = (start, max(start + 1, end))
    return sections


def parse_pdf(
    pdf_path: Path,
    *,
    doc_type: str = "PDF",
    max_pages: Optional[int] = None,
    allow_ocr: bool = True,
    max_ocr_pages: int = 25,
) -> ParsedProspectus:
    """Parse any IPO/SEBI PDF into a section-indexed :class:`ParsedProspectus`."""
    pages = _extract_pages_text(
        pdf_path,
        max_pages=max_pages,
        allow_ocr=allow_ocr,
        max_ocr_pages=max_ocr_pages,
    )
    toc_end = _detect_toc_end(pages)
    sections = _index_sections(pages, toc_end)
    return ParsedProspectus(
        pages=pages,
        sections=sections,
        toc_end=toc_end,
        doc_type=doc_type,
        pdf_path=pdf_path,
    )
