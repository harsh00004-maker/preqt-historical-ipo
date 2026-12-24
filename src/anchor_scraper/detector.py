"""Document classification and IPO-level Anchor metadata detection."""
from __future__ import annotations

import logging
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import pymupdf

from .utils import extract_page_with_ocr, is_unreadable_text, to_float, to_iso

log = logging.getLogger(__name__)

_ALLOC_DOC_PHRASES = (
    "name of anchor investor",
    "no. of equity shares allocated",
    "number of equity shares allocated",
    "anchor investor allocation price",
    "finalized allocation",
    "finalised allocation",
    "following manner",
    "percentage of anchor investor portion",
    "total amount allocated",
)

_BID_DATE_RE = re.compile(
    r"(?:anchor\s*investor\s*(?:bid(?:ding)?|offer)\s*(?:date|period)|"
    r"meetings?\s*held\s*(?:today\s*,?\s*)?(?:on\s*)?)"
    r"[:\-]?\s*([A-Za-z]{3,9}\s*\d{1,2}\s*,?\s*\d{4}|\d{1,2}\s*[A-Za-z]{3,9}\s*,?\s*\d{4}|\d{1,2}[./-]\d{1,2}[./-]\d{4})",
    re.I,
)

_LETTER_DATE_RE = re.compile(
    r"(?:date\s*[:\-]?\s*)?"
    r"([A-Za-z]{3,9}\s*\d{1,2}\s*,?\s*20\d{2}|\d{1,2}(?:st|nd|rd|th)?\s*[A-Za-z]{3,9}\s*,?\s*20\d{2}|\d{1,2}[./-]\d{1,2}[./-]20\d{2})",
    re.I,
)

_ALLOC_PRICE_RE = re.compile(
    r"(?:anchor\s*investor\s*(?:allocation|offer|issue)\s*price\s*(?:of\s*)?|"
    r"at\s*(?:a\s*)?(?:price\s*of\s*)?)"
    r"(?:rs\.?|inr|₹|=|€|z|t)?\s*([\d,]+(?:\.\d{1,2})?)\s*/?-?\s*(?:per\s*equity\s*share)?",
    re.I,
)

_TOTAL_SHARES_RE = re.compile(
    r"(?:allocation\s*of\s*(?:an\s*)?aggregate\s*of|aggregate\s*allocation\s*of|"
    r"finali[sz]ed\s*(?:the\s*)?allocation\s*of(?:\s*an\s*aggregate\s*of)?)\s*"
    r"([\d,.]+)\s*equity\s*shares",
    re.I,
)

_TOTAL_INVESTOR_COUNT_RE = re.compile(
    r"(?:allocated\s*to|amongst|across)\s*(\d{1,4})\s*anchor\s*investors?\b",
    re.I,
)


@dataclass
class AnchorDocumentAnalysis:
    is_final_allocation_doc: bool
    doc_kind: str  # "final_allocation" | "process_or_generic" | "non_anchor"
    pages_text: list[str]
    is_scanned: bool
    pages_tsv: list[list[dict[str, Any]]] = field(default_factory=list)
    document_date: Optional[str] = None
    anchor_bidding_date: Optional[str] = None
    anchor_allocation_price: Optional[float] = None
    total_anchor_shares: Optional[float] = None
    reported_investor_count: Optional[int] = None
    reason: str = ""


def _is_signature_only_page(text: str) -> bool:
    """Return True when page text is only a digital-signature stamp over a scanned image."""
    low = text.lower()
    if "digitally signed by" not in low:
        return False
    if len(text.strip()) < 1200 and not any(k in low for k in ("anchor", "equity", "shares", "investor")):
        return True
    # Strip typical X.509 signature lines and check if real content remains
    non_sig = [
        ln
        for ln in text.splitlines()
        if ln.strip()
        and not any(
            k in ln.lower()
            for k in ("digitally signed", "dn:", "serialnumber=", "postalcode=", "2.5.4.", "email=", "date:")
        )
    ]
    return is_unreadable_text("\n".join(non_sig)) or len(" ".join(non_sig).strip()) < 150


def read_pdf_pages(
    pdf_path: Path,
    *,
    max_pages: int = 40,
    max_ocr_pages: int = 25,
) -> tuple[list[str], list[list[dict[str, Any]]], bool]:
    """Read per-page text with PyMuPDF, running parallel tesseract TSV OCR on scanned pages."""
    doc = pymupdf.open(str(pdf_path))
    try:
        total = len(doc)
        limit = min(total, max_pages)
        pages = [doc[i].get_text("text") or "" for i in range(limit)]
        pages_tsv: list[list[dict[str, Any]]] = [[] for _ in pages]
        unreadable = [
            i
            for i, t in enumerate(pages)
            if is_unreadable_text(t) or "(cid:" in t or _is_signature_only_page(t)
        ]
        # Populate TSV-format word boxes from PyMuPDF for readable pages (exact coords for hybrid/borderless PDFs)
        scale = 200.0 / 72.0
        for i in range(limit):
            if i not in unreadable:
                words = doc[i].get_text("words") or []
                pages_tsv[i] = [
                    {
                        "left": int(w[0] * scale),
                        "top": int(w[1] * scale),
                        "width": max(1, int((w[2] - w[0]) * scale)),
                        "height": max(1, int((w[3] - w[1]) * scale)),
                        "text": str(w[4]),
                    }
                    for w in words
                    if len(w) >= 5 and str(w[4]).strip()
                ]
    finally:
        doc.close()

    is_scanned = bool(pages) and len(unreadable) > len(pages) // 2

    if unreadable and max_ocr_pages > 0:
        targets = unreadable[:max_ocr_pages]
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
                futures = {
                    pool.submit(extract_page_with_ocr, pdf_path, idx + 1, tmp_dir): idx
                    for idx in targets
                }
                for fut, idx in futures.items():
                    ocr_txt, tsv_words = fut.result()
                    if ocr_txt.strip():
                        pages[idx] = ocr_txt
                    if tsv_words:
                        pages_tsv[idx] = tsv_words

    return pages, pages_tsv, is_scanned


def analyze_anchor_document(
    pdf_path: Path,
    *,
    fallback_doc_date: Optional[str] = None,
    max_pages: int = 40,
) -> AnchorDocumentAnalysis:
    """Classify PDF and extract header-level Anchor Investor metadata."""
    pages_text, pages_tsv, is_scanned = read_pdf_pages(pdf_path, max_pages=max_pages)
    pages_text = [t.replace("\xa0", " ") for t in pages_text]
    full_low = " ".join("\n".join(pages_text).lower().split())

    if "anchor" not in full_low:
        return AnchorDocumentAnalysis(
            is_final_allocation_doc=False,
            doc_kind="non_anchor",
            pages_text=pages_text,
            pages_tsv=pages_tsv,
            is_scanned=is_scanned,
            reason="Document does not mention Anchor Investors",
        )

    compact_low = re.sub(r"\s+", "", full_low)
    phrase_hits = sum(
        1 for p in _ALLOC_DOC_PHRASES if p in full_low or p.replace(" ", "") in compact_low
    )
    has_table_cols = (
        ("sr." in full_low or "s.no" in full_low or "no." in full_low or "srno" in compact_low)
        and (
            "equity shares" in full_low
            or "equityshares" in compact_low
            or "shares allocated" in full_low
            or "sharesallocated" in compact_low
            or "no.ofequity" in compact_low
            or "amount" in full_low
        )
    )
    has_anchor_context = any(k in full_low for k in ("anchor", "investor", "bidder", "mutual fund"))
    is_final = phrase_hits >= 2 or (phrase_hits >= 1 and has_table_cols) or (is_scanned and has_table_cols and has_anchor_context)

    if not is_final:
        return AnchorDocumentAnalysis(
            is_final_allocation_doc=False,
            doc_kind="process_or_generic",
            pages_text=pages_text,
            pages_tsv=pages_tsv,
            is_scanned=is_scanned,
            reason=f"Generic/process mention only (phrase_hits={phrase_hits}, has_table_cols={has_table_cols})",
        )

    head_text = "\n".join(pages_text[:2])

    doc_date = fallback_doc_date
    for line in (pages_text[0].splitlines()[:20] if pages_text else []):
        m_dt = _LETTER_DATE_RE.search(line)
        if m_dt:
            iso = to_iso(m_dt.group(1))
            if iso:
                doc_date = iso
                break

    bid_date = None
    m_bid = _BID_DATE_RE.search(head_text)
    if m_bid:
        bid_date = to_iso(m_bid.group(1))
    if not bid_date:
        bid_date = doc_date

    alloc_price = None
    m_px = _ALLOC_PRICE_RE.search(head_text)
    if m_px:
        val = to_float(m_px.group(1))
        if val and 1.0 <= val <= 100000.0:
            alloc_price = val

    total_shares = None
    m_sh = _TOTAL_SHARES_RE.search(head_text)
    if m_sh:
        val = to_float(m_sh.group(1))
        if val and val >= 1000:
            total_shares = val

    reported_count = None
    m_cnt = _TOTAL_INVESTOR_COUNT_RE.search(head_text)
    if m_cnt:
        cnt = int(m_cnt.group(1))
        if 1 <= cnt <= 2000:
            reported_count = cnt

    return AnchorDocumentAnalysis(
        is_final_allocation_doc=True,
        doc_kind="final_allocation",
        pages_text=pages_text,
        pages_tsv=pages_tsv,
        is_scanned=is_scanned,
        document_date=doc_date,
        anchor_bidding_date=bid_date,
        anchor_allocation_price=alloc_price,
        total_anchor_shares=total_shares,
        reported_investor_count=reported_count,
    )
