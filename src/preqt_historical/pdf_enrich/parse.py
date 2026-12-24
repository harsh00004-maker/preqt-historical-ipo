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
    ("cash_flow", re.compile(r"^\s*(?:RESTATED\s+)?(?:STATEMENT\s+OF\s+)?CASH\s+FLOWS?\b", re.I)),
]

_TARGETED_SECTION_LIMITS: dict[str, int] = {
    "summary_of_offer": 12,
    "the_offer": 12,
    "offer_structure": 10,
    "general_information": 12,
    "capital_structure": 12,
    "objects_of_the_offer": 10,
    "basis_for_issue_price": 12,
    "industry_overview": 4,
    "our_business": 6,
    "our_promoter": 10,
    "restated_financial": 35,
    "cash_flow": 10,
}

_TOC_HEADER_RE = re.compile(r"\bTABLE\s+OF\s+CONTENTS\b|\bCONTENTS\b", re.I)
_TOC_LINE_RE = re.compile(r"^(.+?)\s*(?:\.{2,}|\s{2,}|[-–—])\s*(\d{1,4})\s*$")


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


def _match_section_name(title: str) -> Optional[str]:
    cleaned = re.sub(r"\s+", " ", title).strip()
    for sec_name, rx in _SECTION_PATTERNS:
        if rx.match(cleaned):
            return sec_name
    return None


def _sections_from_bookmarks(doc, limit: int) -> dict[str, tuple[int, int]]:
    """Map section names to 0-based page spans using PDF outline/bookmarks."""
    try:
        toc = doc.get_toc(simple=True) or []
    except Exception:  # noqa: BLE001
        return {}
    if not toc:
        return {}

    hits: list[tuple[str, int]] = []
    seen: set[str] = set()
    for _lvl, title, page_1idx in toc:
        if not isinstance(page_1idx, int) or page_1idx < 1 or page_1idx > limit:
            continue
        sec_name = _match_section_name(str(title))
        if sec_name and sec_name not in seen:
            hits.append((sec_name, page_1idx - 1))
            seen.add(sec_name)

    if not hits:
        return {}
    hits.sort(key=lambda x: x[1])
    sections: dict[str, tuple[int, int]] = {}
    for pos, (name, start) in enumerate(hits):
        end = hits[pos + 1][1] if pos + 1 < len(hits) else limit
        sections[name] = (start, max(start + 1, end))
    return sections


def _sections_from_toc_pages(front_pages: list[str], toc_end: int, limit: int) -> dict[str, tuple[int, int]]:
    """Parse Table of Contents lines in front pages to map section spans."""
    if toc_end <= 0:
        return {}
    raw_hits: list[tuple[str, int]] = []
    seen: set[str] = set()
    for idx in range(min(toc_end, len(front_pages))):
        for line in front_pages[idx].splitlines():
            m = _TOC_LINE_RE.match(line.strip())
            if not m:
                continue
            sec_name = _match_section_name(m.group(1))
            if not sec_name or sec_name in seen:
                continue
            printed_page = int(m.group(2))
            if 1 <= printed_page <= limit:
                raw_hits.append((sec_name, printed_page))
                seen.add(sec_name)

    if not raw_hits:
        return {}

    # Printed page 1 typically begins right after the TOC pages (or with a small front-matter offset)
    offset = max(0, toc_end - 1)
    hits = sorted(
        [(name, min(limit - 1, max(toc_end, pno - 1 + offset))) for name, pno in raw_hits],
        key=lambda x: x[1],
    )
    sections: dict[str, tuple[int, int]] = {}
    for pos, (name, start) in enumerate(hits):
        end = hits[pos + 1][1] if pos + 1 < len(hits) else limit
        sections[name] = (start, max(start + 1, end))
    return sections


def _select_target_pages(sections: dict[str, tuple[int, int]], limit: int) -> set[int]:
    """Select only cover, TOC, mapped section pages, and trailing declaration pages."""
    wanted: set[int] = set(range(min(20, limit)))
    wanted.update(range(max(0, limit - 5), limit))
    for sec_name, (start, end) in sections.items():
        cap = _TARGETED_SECTION_LIMITS.get(sec_name)
        if cap is None:
            continue
        # Include 2 pages before start in case printed-vs-PDF page offset shifts slightly
        win_start = max(0, start - 2)
        win_end = min(limit, end + 2, start + cap)
        wanted.update(range(win_start, win_end))
    return wanted


def _extract_pages_text(
    pdf_path: Path,
    max_pages: Optional[int] = None,
    *,
    allow_ocr: bool = True,
    max_ocr_pages: int = 25,
) -> tuple[list[str], dict[str, tuple[int, int]], int]:
    """Extract per-page text (PyMuPDF/pypdf) with TOC/bookmark-first targeted extraction."""
    pages: list[str] = []
    pre_sections: dict[str, tuple[int, int]] = {}
    pre_toc_end = 0
    used_fitz = False
    try:
        try:
            import pymupdf as fitz  # type: ignore[import-not-found]
        except ImportError:
            import fitz  # type: ignore[import-not-found]

        doc = fitz.open(str(pdf_path))
        try:
            limit = len(doc) if max_pages is None else min(len(doc), max_pages)
            front_count = min(18, limit)
            front_pages = [doc[i].get_text("text") or "" for i in range(front_count)]
            pre_toc_end = _detect_toc_end(front_pages)

            # Prefer PDF bookmarks; supplement/fallback to parsed TOC page numbers
            bm_sections = _sections_from_bookmarks(doc, limit)
            toc_sections = _sections_from_toc_pages(front_pages, pre_toc_end, limit)
            merged_sections = {**toc_sections, **bm_sections}

            # Use targeted extraction on larger PDFs (>= 40 pages) when at least 3 sections are located
            if limit >= 40 and len(merged_sections) >= 3:
                pre_sections = merged_sections
                wanted = _select_target_pages(merged_sections, limit)
                pages = [""] * limit
                for i in range(front_count):
                    pages[i] = front_pages[i]
                for i in sorted(wanted):
                    if i >= front_count:
                        pages[i] = doc[i].get_text("text") or ""
                target_indices = set(range(front_count)) | wanted
            else:
                pages = front_pages + [doc[i].get_text("text") or "" for i in range(front_count, limit)]
                target_indices = set(range(limit))
            used_fitz = True
        finally:
            doc.close()
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        log.debug("fitz failed on %s (%s); falling back to pypdf", pdf_path, exc)

    if not used_fitz:
        target_indices = None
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
        if (target_indices is None or i in target_indices)
        and ("(cid:" in txt or (mostly_empty and _is_unreadable_text(txt)))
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
    return pages, pre_sections, pre_toc_end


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
    pages, pre_sections, pre_toc_end = _extract_pages_text(
        pdf_path,
        max_pages=max_pages,
        allow_ocr=allow_ocr,
        max_ocr_pages=max_ocr_pages,
    )
    toc_end = pre_toc_end or _detect_toc_end(pages)
    heading_sections = _index_sections(pages, toc_end)
    sections = {**pre_sections, **heading_sections}
    return ParsedProspectus(
        pages=pages,
        sections=sections,
        toc_end=toc_end,
        doc_type=doc_type,
        pdf_path=pdf_path,
    )
