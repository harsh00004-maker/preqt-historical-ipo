"""Lightweight cover-page metadata extraction from SEBI DRHP/RHP PDFs."""
from __future__ import annotations

import hashlib
import io
import logging
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from pypdf import PdfReader

from ..http import RateLimitedClient
from ..models import FinancialRow, IssueType, ObjectOfIssue
from .base import parse_float, parse_iso_date

log = logging.getLogger(__name__)

_COMPANY_SUFFIX_RE = re.compile(
    r"(?:LIMITED|LTD\.?|PRIVATE\s+LIMITED|PVT\.?\s*LTD\.?|BANK|PARIBAS|LLP|CORPORATION)\s*$",
    re.IGNORECASE,
)
_CONTACT_OR_ADDR_RE = re.compile(
    r"^(?:tel|telefax|ph\.?|phones?|mob\.?|mobile|fax|e-?mail|website|url|contact\s+person|"
    r"investor\s+grievance|sebi\s+regn?|ambi\s+regn?|uin\s*:|cin\b|"
    r"regd\.?\s+office|corporate\s+office|issue\s+(?:program|programme|schedule|opens|closes)|"
    r"bid\s*/\s*issue|section\b|contents\b|part\s+[ivx]+\b)",
    re.IGNORECASE,
)
_ADDRESS_HINT_RE = re.compile(
    r"(?:\b\d{3}\s*\d{3}\b|\bmumbai\b|\bdelhi\b|\bbengaluru\b|\bchennai\b|\bkolkata\b|\bhyderabad\b|"
    r"\bpune\b|\bahmedabad\b|^\s*india\s*$|,\s*india\b|\bfloor\b|\btower\b|\bmarg\b|\broad\b|\bplot\s+no\b|"
    r"\bmidc\b|\bannexe\b|\bcentre\b|\bcenter\b|\bbhavan\b|\bhouse\b|\bpark\b|\bavenue\b|\bstreet\b)",
    re.IGNORECASE,
)
_REGISTRAR_NAME_RE = re.compile(
    r"(?:\bmcs\b|\blink\s*intime\b|\bintime\b|\bkarvy\b|\bkfintech\b|\bbigshare\b|"
    r"\bcameo\b|\bskyline\b|\bmaheshwari\b|\bpurva\b|\balankit\b|\bbeetal\b|"
    r"\bsatellite\b|\bmas\s+services\b|\bintegrated\s+registry\b|\bsharex\b|\bdatamatics\b)",
    re.IGNORECASE,
)


@dataclass
class SebiPdfMetadata:
    lead_managers: list[str] = field(default_factory=list)
    registrar: Optional[str] = None
    market_maker: Optional[str] = None
    listed_at: list[str] = field(default_factory=list)
    issue_type: Optional[IssueType] = None
    face_value: Optional[float] = None
    incorporation_year: Optional[int] = None
    registered_office: Optional[str] = None
    company_website: Optional[str] = None
    company_about: Optional[str] = None
    industry: Optional[str] = None
    open_date: Optional[str] = None
    close_date: Optional[str] = None
    allotment_date: Optional[str] = None
    refund_date: Optional[str] = None
    credit_date: Optional[str] = None
    listing_date: Optional[str] = None
    price_band_low: Optional[float] = None
    price_band_high: Optional[float] = None
    issue_price_final: Optional[float] = None
    lot_size: Optional[int] = None
    issue_size_cr: Optional[float] = None
    fresh_issue_size_cr: Optional[float] = None
    offer_for_sale_size_cr: Optional[float] = None
    qib_reservation: Optional[float] = None
    nii_reservation: Optional[float] = None
    retail_reservation: Optional[float] = None
    employee_reservation: Optional[float] = None
    promoters: list[str] = field(default_factory=list)
    pre_issue_promoter_holding: Optional[float] = None
    post_issue_promoter_holding: Optional[float] = None
    objects_of_issue: list[ObjectOfIssue] = field(default_factory=list)
    financials: list[FinancialRow] = field(default_factory=list)
    doc_type: Optional[str] = None


def _extract_entities_from_block(block: str) -> list[str]:
    """Extract organization names from a SEBI cover-page contact block."""
    # Split lines where two organizations sit side-by-side on one line (e.g. BRLM + Registrar)
    split_block = re.sub(
        r"(\b(?:LIMITED|LTD\.))\s+(?=[A-Z][A-Za-z0-9&.,\s]{2,}?\b(?:LIMITED|LTD\.?))",
        r"\1\n",
        block,
        flags=re.IGNORECASE,
    )
    entities: list[str] = []
    buf: list[str] = []

    def _flush() -> None:
        if not buf:
            return
        candidate = re.sub(r"\s+", " ", " ".join(buf)).strip(" ,;-")
        buf.clear()
        if (
            4 <= len(candidate) <= 100
            and _COMPANY_SUFFIX_RE.search(candidate)
            and not re.search(
                r"(?:@|www\.|https?://|\bph\s*:|\btel\s*:|\bsebi\s+regn?|\bissue\s+(?:program|schedule|opens))",
                candidate,
                re.I,
            )
        ):
            if candidate not in entities:
                entities.append(candidate)

    for raw_line in split_block.splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        line = re.sub(r"^(?:\d+[.)]\s*|[•\-*]\s+)", "", line)
        if not line:
            _flush()
            continue
        if _CONTACT_OR_ADDR_RE.match(line):
            _flush()
            continue
        if _ADDRESS_HINT_RE.search(line) or re.match(r"^\d", line):
            buf.clear()
            continue

        buf.append(line)
        if _COMPANY_SUFFIX_RE.search(line):
            _flush()

    _flush()
    return entities


def extract_cover_metadata_from_text(text: str) -> SebiPdfMetadata:
    """Parse Lead Managers, Registrar, and Exchanges from SEBI cover-page text."""
    meta = SebiPdfMetadata()
    if not text:
        return meta

    # 0. Doc type, issue type, face value, incorporation year, issuer office & website
    header_end = re.search(
        r"^\s*(?:LISTING|GENERAL\s+RISKS|BOOK\s+RUNNING\s+LEAD|LEAD\s+MANAGER)\b",
        text,
        re.IGNORECASE | re.MULTILINE,
    )
    issuer_scope = text[: header_end.start()] if header_end else text[:3500]

    if re.search(r"\bDraft\s+Red\s+Herring\s+Prospectus\b|\bDraft\s+Prospectus\b", issuer_scope, re.I):
        meta.doc_type = "DRHP"
    elif re.search(r"\bRed\s+Herring\s+Prospectus\b|\bProspectus\b", issuer_scope, re.I):
        meta.doc_type = "RHP"

    if re.search(r"book\s+build(?:ing)?", issuer_scope, re.I):
        meta.issue_type = IssueType.BOOK_BUILT
    elif re.search(r"fixed\s+price", issuer_scope, re.I):
        meta.issue_type = IssueType.FIXED_PRICE

    fv_m = re.search(
        r"face\s+value\s+of\s+(?:Rs\.?|₹)\s*([0-9]+(?:\.[0-9]+)?)",
        issuer_scope,
        re.IGNORECASE,
    ) or re.search(
        r"equity\s+shares\s+of\s+(?:Rs\.?|₹)\s*([0-9]+(?:\.[0-9]+)?)\s*(?:/-)?\s*each",
        issuer_scope,
        re.IGNORECASE,
    )
    if fv_m:
        try:
            meta.face_value = float(fv_m.group(1))
        except ValueError:
            pass

    inc_m = re.search(
        r"(?:originally\s+)?incorporated\s+(?:on|in)\s+[^.\n]{0,60}?\b((?:19|20)\d{2})\b",
        issuer_scope,
        re.IGNORECASE,
    )
    if inc_m:
        meta.incorporation_year = int(inc_m.group(1))

    reg_off_m = re.search(
        r"(?:Registered(?:\s+and\s+Corporate)?\s+Office|Head\s+Office(?:\s+and\s+Corporate\s+Office)?)\s*:\s*([^\n]+)",
        issuer_scope,
        re.IGNORECASE,
    )
    if reg_off_m:
        meta.registered_office = re.sub(r"\s+", " ", reg_off_m.group(1)).strip(" ;,")

    web_m = re.search(
        r"\bWebsite\s*:\s*((?:https?://)?(?:www\.)?[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(?:/[^\s,;]*)?)",
        issuer_scope,
        re.IGNORECASE,
    )
    if web_m:
        meta.company_website = web_m.group(1).strip(" .;,")

    # Reservation percentages (QIB / NII / Retail)
    qib_m = re.search(
        r"(?:not\s+more\s+than|up\s+to|at\s+least)?\s*(\d{1,2}(?:\.\d+)?)\s*%\s+of\s+the\s+(?:net\s+)?(?:issue|offer)[^.\n]{0,80}?(?:QIB|Qualified\s+Institutional)",
        text,
        re.IGNORECASE,
    )
    if qib_m:
        meta.qib_reservation = float(qib_m.group(1))
    nii_m = re.search(
        r"(?:not\s+less\s+than|at\s+least)?\s*(\d{1,2}(?:\.\d+)?)\s*%\s+of\s+the\s+(?:net\s+)?(?:issue|offer)[^.\n]{0,80}?(?:Non[- ]Institutional|NII)",
        text,
        re.IGNORECASE,
    )
    if nii_m:
        meta.nii_reservation = float(nii_m.group(1))
    ret_m = re.search(
        r"(?:not\s+less\s+than|at\s+least)?\s*(\d{1,2}(?:\.\d+)?)\s*%\s+of\s+the\s+(?:net\s+)?(?:issue|offer)[^.\n]{0,80}?Retail\s+Individual",
        text,
        re.IGNORECASE,
    )
    if ret_m:
        meta.retail_reservation = float(ret_m.group(1))

    # 1. Proposed stock exchanges from LISTING section
    listing_m = re.search(
        r"^\s*LISTING\s*$(.+?)(?:^\s*(?:BOOK\s+RUNNING\s+LEAD|LEAD\s+MANAGER|GENERAL\s+RISKS)\b|\Z)",
        text,
        re.IGNORECASE | re.DOTALL | re.MULTILINE,
    )
    listing_scope = listing_m.group(1) if listing_m else text
    exchanges: list[str] = []
    if re.search(r"National\s+Stock\s+Exchange|\bNSE\b", listing_scope, re.IGNORECASE):
        exchanges.append("NSE")
    if re.search(r"Bombay\s+Stock\s+Exchange|\bBSE\b", listing_scope, re.IGNORECASE):
        exchanges.append("BSE")
    meta.listed_at = exchanges

    # 2. Lead Managers / BRLMs & Registrar block (match section heading line(s), not prose mentions)
    brlm_m = re.search(
        r"^\s*(?:REGISTRAR\s+TO\s+THE\s+ISSUE\s*)?"
        r"(?:(?:JOINT\s+)?GLOBAL\s+CO[- ]?ORDINATORS?\s+(?:AND|&)\s+)?"
        r"(?:BOOK\s+RUNNING\s+LEAD\s+MANAGERS?|LEAD\s+MANAGERS?)"
        r"(?:\s+TO\s+THE\s+ISSUE)?"
        r"(?:\s*\([^)\n]{1,30}\))?"
        r"(?:\s*(?:CO[- ]?BOOK\s+RUNNING\s+LEAD\s+MANAGERS?\s+)?REGISTRAR\s+TO\s+THE\s+ISSUE(?:\s*\([^)\n]{1,30}\))?)?[ \t]*$"
        r"(.+?)"
        r"(?:^\s*(?:(?:BID\s*/\s*)?ISSUE\s+PROGRAM(?:ME)?|ISSUE\s+SCHEDULE|BID\s*/\s*ISSUE\s+OPENS|BANKERS\s+TO\s+THE\s+ISSUE|"
        r"STATUTORY\s+AUDITORS|TABLE\s+OF\s+CONTENTS)\b|\Z)",
        text,
        re.IGNORECASE | re.DOTALL | re.MULTILINE,
    )
    if not brlm_m:
        return meta

    block = brlm_m.group(1)
    # Check if REGISTRAR TO THE ISSUE appears as a separate sub-section below BRLMs
    reg_split = re.split(r"\bREGISTRAR\s+TO\s+THE\s+ISSUE\b", block, maxsplit=1, flags=re.IGNORECASE)
    if len(reg_split) == 2 and reg_split[0].strip():
        brlm_block, reg_block = reg_split
        meta.lead_managers = [
            e for e in _extract_entities_from_block(brlm_block) if not _REGISTRAR_NAME_RE.search(e)
        ]
        reg_entities = _extract_entities_from_block(reg_block)
        if reg_entities:
            meta.registrar = reg_entities[0]
    else:
        # Side-by-side column header ("BOOK RUNNING LEAD MANAGERS  REGISTRAR TO THE ISSUE")
        cleaned_block = re.sub(r"\bREGISTRAR\s+TO\s+THE\s+ISSUE\b", "", block, flags=re.IGNORECASE)
        for entity in _extract_entities_from_block(cleaned_block):
            if _REGISTRAR_NAME_RE.search(entity) and meta.registrar is None:
                meta.registrar = entity
            else:
                meta.lead_managers.append(entity)

    return meta


def _parse_amount_cr(val_str: str, unit: Optional[str]) -> Optional[float]:
    val = parse_float(val_str)
    if val is None:
        return None
    u = (unit or "").lower()
    if "lakh" in u or "lac" in u:
        return round(val / 100.0, 4)
    if "million" in u:
        return round(val / 10.0, 4)
    return round(val, 4)


def _extract_date_near(text: str, label_pattern: str) -> Optional[str]:
    m = re.search(
        rf"{label_pattern}[^\n:]{{0,35}}[:\-]?\s*([A-Za-z]{{3,9}}\s+\d{{1,2}},\s*\d{{4}}|\d{{1,2}}[/-][A-Za-z0-9]{{2,9}}[/-]\d{{2,4}}|\d{{1,2}}\s+[A-Za-z]{{3,9}}\s+\d{{4}})",
        text,
        re.IGNORECASE,
    )
    if not m:
        return None
    return parse_iso_date(m.group(1))


def extract_sections_metadata_from_text(text: str, meta: Optional[SebiPdfMetadata] = None) -> SebiPdfMetadata:
    """Extract extended prospectus fields (dates, pricing, size, promoters, objects, financials)."""
    if meta is None:
        meta = extract_cover_metadata_from_text(text)
    if not text:
        return meta

    # Dates from Issue Programme / Schedule (covers both RHP "OPENS" and Final Prospectus "OPENED")
    if not meta.open_date:
        meta.open_date = _extract_date_near(text, r"(?:Bid\s*/\s*)?Issue\s+Open(?:s|ed)\s+On")
    if not meta.close_date:
        meta.close_date = _extract_date_near(text, r"(?:Bid\s*/\s*)?Issue\s+Close(?:s|d)\s+On")
    if not meta.allotment_date:
        meta.allotment_date = _extract_date_near(text, r"Finali[sz]ation\s+of\s+Basis\s+of\s+Allotment")
    if not meta.refund_date:
        meta.refund_date = _extract_date_near(text, r"Initiation\s+of\s+Refunds?")
    if not meta.credit_date:
        meta.credit_date = _extract_date_near(text, r"Credit\s+of\s+(?:Equity\s+)?Shares")
    if not meta.listing_date:
        meta.listing_date = _extract_date_near(text, r"(?:Commencement\s+of\s+Trading|Listing\s+Date)")

    # Price band & final issue price (covers both modern ":" and historical "of" / Floor-Cap formats)
    pb_m = re.search(
        r"Price\s+Band\s*(?:of|:|-)?\s*(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)\s*(?:to|-|–)\s*(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)",
        text,
        re.IGNORECASE,
    ) or re.search(
        r"Floor\s+Price\s*(?:of|:|-)?\s*(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)\s*(?:and|to|,)\s*Cap\s+Price\s*(?:of|:|-)?\s*(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)",
        text,
        re.IGNORECASE,
    )
    if pb_m:
        if meta.price_band_low is None:
            meta.price_band_low = parse_float(pb_m.group(1))
        if meta.price_band_high is None:
            meta.price_band_high = parse_float(pb_m.group(2))

    if meta.issue_price_final is None:
        ip_m = re.search(
            r"(?:Issue|Offer)\s+Price\s*[:\-]?\s*(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)\s*(?:per\s+(?:Equity\s+)?Share)?",
            text,
            re.IGNORECASE,
        ) or re.search(
            r"\bat\s+a\s+price\s+of\s+(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)\b",
            text,
            re.IGNORECASE,
        )
        if ip_m:
            meta.issue_price_final = parse_float(ip_m.group(1))

    # Lot size
    if meta.lot_size is None:
        lot_m = re.search(
            r"(?:Minimum\s+)?(?:Bid|Market)\s+Lot\s*[:\-]?\s*([0-9,]+)\s+(?:Equity\s+)?Shares",
            text,
            re.IGNORECASE,
        )
        if lot_m:
            val = parse_float(lot_m.group(1))
            if val is not None and val > 0:
                meta.lot_size = int(val)

    # Issue size / Fresh issue / Offer for sale
    if meta.issue_size_cr is None:
        sz_m = re.search(
            r"(?:Total\s+)?(?:Issue|Offer)\s+(?:Size|aggregating\s+(?:up\s+)?to)\s*[:\-]?\s*(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)\s*(crores?|crs?|lakhs?|lacs?|millions?)?",
            text,
            re.IGNORECASE,
        ) or re.search(
            r"\baggregating\s+(?:up\s+to\s+|to\s+)?(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)\s*(crores?|crs?|lakhs?|lacs?|millions?)",
            text,
            re.IGNORECASE,
        )
        if sz_m:
            meta.issue_size_cr = _parse_amount_cr(sz_m.group(1), sz_m.group(2))

    if meta.fresh_issue_size_cr is None:
        fr_m = re.search(
            r"Fresh\s+Issue[^.\n]{0,100}?aggregating\s+(?:up\s+to\s+|to\s+)?(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)\s*(crores?|crs?|lakhs?|lacs?|millions?)?",
            text,
            re.IGNORECASE,
        )
        if fr_m:
            meta.fresh_issue_size_cr = _parse_amount_cr(fr_m.group(1), fr_m.group(2))

    if meta.offer_for_sale_size_cr is None:
        ofs_m = re.search(
            r"Offer\s+for\s+Sale[^.\n]{0,100}?aggregating\s+(?:up\s+to\s+|to\s+)?(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)\s*(crores?|crs?|lakhs?|lacs?|millions?)?",
            text,
            re.IGNORECASE,
        )
        if ofs_m:
            meta.offer_for_sale_size_cr = _parse_amount_cr(ofs_m.group(1), ofs_m.group(2))

    # Employee reservation & Market Maker
    if meta.employee_reservation is None:
        emp_m = re.search(
            r"(?:up\s+to|not\s+more\s+than)?\s*(\d{1,2}(?:\.\d+)?)\s*%\s+of\s+the\s+(?:post[- ]issue|net\s+)?(?:issue|offer)[^.\n]{0,60}?Employee",
            text,
            re.IGNORECASE,
        )
        if emp_m:
            meta.employee_reservation = float(emp_m.group(1))

    if meta.market_maker is None:
        mm_m = re.search(
            r"Market\s+Maker\s*[:\-]\s*([A-Za-z0-9 &.,()-]+?(?:Limited|Ltd\.?|Private\s+Limited|Pvt\.?\s*Ltd\.?))",
            text,
            re.IGNORECASE,
        )
        if mm_m:
            meta.market_maker = re.sub(r"\s+", " ", mm_m.group(1)).strip(" .;,")

    # Promoters & Promoter holding
    if not meta.promoters:
        prom_m = re.search(
            r"(?:Our\s+Promoters?\s+(?:are|is)|Promoters?\s+of\s+(?:our|the)\s+Company\s*[:\-])\s*([^\n.]{4,200})",
            text,
            re.IGNORECASE,
        )
        if prom_m:
            raw_p = re.sub(r"\s+", " ", prom_m.group(1)).strip(" .;,")
            parts = [p.strip() for p in re.split(r"\s*,\s*|\s+and\s+", raw_p) if len(p.strip()) >= 3]
            meta.promoters = parts[:10]

    if meta.pre_issue_promoter_holding is None:
        pre_m = re.search(
            r"Pre[- ](?:Issue|Offer)\s+Promoter[^%\n]{0,60}?(\d{1,3}(?:\.\d+)?)\s*%",
            text,
            re.IGNORECASE,
        )
        if pre_m:
            meta.pre_issue_promoter_holding = float(pre_m.group(1))

    if meta.post_issue_promoter_holding is None:
        post_m = re.search(
            r"Post[- ](?:Issue|Offer)\s+Promoter[^%\n]{0,60}?(\d{1,3}(?:\.\d+)?)\s*%",
            text,
            re.IGNORECASE,
        ) or re.search(
            r"Promoters?\s+(?:will\s+)?(?:continue\s+to\s+)?(?:own|hold)\s+(?:approximately\s+)?(\d{1,3}(?:\.\d+)?)\s*%",
            text,
            re.IGNORECASE,
        )
        if post_m:
            meta.post_issue_promoter_holding = float(post_m.group(1))

    # Industry & Company About
    if meta.industry is None:
        ind_m = re.search(
            r"Industry\s*(?:Sector|Classification)?\s*[:\-]\s*([A-Za-z0-9 &,/()-]{3,80})",
            text,
            re.IGNORECASE,
        )
        if ind_m:
            meta.industry = re.sub(r"\s+", " ", ind_m.group(1)).strip(" .;,")

    if meta.company_about is None:
        abt_m = re.search(
            r"(?:OVERVIEW\s+OF\s+OUR\s+BUSINESS|OUR\s+BUSINESS)\s*\n+([^\n]{40,500})",
            text,
            re.IGNORECASE,
        )
        if abt_m:
            meta.company_about = re.sub(r"\s+", " ", abt_m.group(1)).strip()

    # Objects of the Issue
    if not meta.objects_of_issue:
        obj_sec = re.search(
            r"OBJECTS\s+OF\s+THE\s+(?:ISSUE|OFFER)(.{20,1800}?)(?:^\s*(?:BASIS\s+FOR|SUMMARY|STATEMENT\s+OF)\b|\Z)",
            text,
            re.IGNORECASE | re.DOTALL | re.MULTILINE,
        )
        if obj_sec:
            objs: list[ObjectOfIssue] = []
            for m in re.finditer(
                r"(?:^\s*(?:\d+\.|[ivx]+\.|•|-)\s+)([^\n]{8,140})",
                obj_sec.group(1),
                re.MULTILINE,
            ):
                title = re.sub(r"\s+", " ", m.group(1)).strip(" .;,")
                amt_m = re.search(r"(?:₹|Rs\.?)\s*([0-9,]+(?:\.[0-9]+)?)\s*(crores?|crs?|lakhs?|lacs?)?", title, re.I)
                amt_cr = _parse_amount_cr(amt_m.group(1), amt_m.group(2)) if amt_m else None
                objs.append(
                    ObjectOfIssue(
                        purpose=title,
                        amount=(amt_cr * 1e7) if amt_cr is not None else None,
                    )
                )
                if len(objs) >= 6:
                    break
            meta.objects_of_issue = objs

    # Restated Financials (FY / Fiscal rows)
    if not meta.financials:
        fin_rows: list[FinancialRow] = []
        seen_periods: set[str] = set()
        for m in re.finditer(
            r"\b((?:FY|Fiscal)\s*\d{2,4}(?:-\d{2,4})?)\s+([0-9,]+(?:\.[0-9]+)?)\s+([0-9,]+(?:\.[0-9]+)?)\s+([0-9,]+(?:\.[0-9]+)?)",
            text,
            re.IGNORECASE,
        ):
            period = re.sub(r"\s+", " ", m.group(1)).strip()
            if period in seen_periods:
                continue
            seen_periods.add(period)
            for metric, raw_val in (
                ("Revenue", m.group(2)),
                ("PAT", m.group(3)),
                ("Net Worth", m.group(4)),
            ):
                val = parse_float(raw_val)
                if val is not None:
                    fin_rows.append(
                        FinancialRow(
                            period=period,
                            metric=metric,
                            value=val * 1e7,
                            raw=raw_val,
                        )
                    )
            if len(seen_periods) >= 3:
                break
        meta.financials = fin_rows

    # Column-per-year financials fallback (e.g. "March 31, 2005  March 31, 2004" or "FY2025  FY2024")
    if not meta.financials:
        fin_rows = []
        lines = text.splitlines()
        for i, line in enumerate(lines):
            periods = re.findall(
                r"(?:March\s+31,\s*\d{4}|(?:FY|Fiscal)\s*\d{2,4}(?:-\d{2,4})?|\d{4}-\d{2,4})",
                line,
                re.IGNORECASE,
            )
            if len(periods) < 2:
                continue
            periods = [re.sub(r"\s+", " ", p).strip() for p in periods[:3]]
            window = "\n".join(lines[i + 1 : i + 25])
            for metric, row_re in (
                ("Revenue", r"^\s*(?:Total\s+(?:Income|Revenue)|Revenue\s+from\s+Operations)\s+(.+)$"),
                ("PAT", r"^\s*(?:Profit\s+(?:after|for\s+the)\s+(?:tax|year|period)|Net\s+Profit|PAT)\s+(.+)$"),
                ("Net Worth", r"^\s*(?:Net\s+[Ww]orth|Total\s+Equity|Shareholders['’]?\s+Funds?)\s+(.+)$"),
            ):
                rm = re.search(row_re, window, re.IGNORECASE | re.MULTILINE)
                if not rm:
                    continue
                nums = re.findall(r"[0-9,]+(?:\.[0-9]+)?", rm.group(1))
                for p, raw_val in zip(periods, nums):
                    val = parse_float(raw_val)
                    if val is not None:
                        fin_rows.append(
                            FinancialRow(
                                period=p,
                                metric=metric,
                                value=val * 1e7,
                                raw=raw_val,
                            )
                        )
            if fin_rows:
                break
        meta.financials = fin_rows

    return meta


_SECTION_PAGE_HINTS = re.compile(
    r"(?:ISSUE\s+PROGRAMME|ISSUE\s+SCHEDULE|THE\s+ISSUE|ISSUE\s+STRUCTURE|"
    r"OBJECTS\s+OF\s+THE\s+(?:ISSUE|OFFER)|OUR\s+PROMOTERS|CAPITAL\s+STRUCTURE|"
    r"SUMMARY\s+OF\s+FINANCIAL|SELECTED\s+FINANCIAL|RESTATED|OUR\s+BUSINESS|MARKET\s+MAKER)",
    re.IGNORECASE,
)

_TOC_ENTRY_RE = re.compile(
    r"(?:ISSUE\s+PROGRAMME|THE\s+ISSUE|ISSUE\s+STRUCTURE|OBJECTS\s+OF\s+THE\s+(?:ISSUE|OFFER)|"
    r"OUR\s+PROMOTERS|CAPITAL\s+STRUCTURE|SUMMARY\s+OF\s+FINANCIAL|SELECTED\s+FINANCIAL|RESTATED\s+FINANCIAL|"
    r"OUR\s+BUSINESS|INDUSTRY\s+OVERVIEW)[^\n\d]{0,30}[.\s…_-]{2,}(\d{1,4})\b",
    re.IGNORECASE,
)


def _is_unreadable_text(text: str) -> bool:
    """Return True if extracted PDF text is empty, cid-garbled, or mostly non-ASCII noise."""
    stripped = (text or "").strip()
    if len(stripped) < 40:
        return True
    if stripped.count("(cid:") >= 3:
        return True
    alnum = sum(1 for ch in stripped if ch.isalnum() or ch.isspace())
    return (alnum / max(len(stripped), 1)) < 0.55


def _extract_page_with_pdftotext(pdf_path: Path, page_num_1based: int) -> str:
    """Fallback text extraction for a single page using Poppler's pdftotext."""
    if not shutil.which("pdftotext"):
        return ""
    try:
        res = subprocess.run(
            ["pdftotext", "-f", str(page_num_1based), "-l", str(page_num_1based), "-layout", str(pdf_path), "-"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return res.stdout if res.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def _extract_page_with_ocr(pdf_path: Path, page_num_1based: int, tmp_dir: Path) -> str:
    """OCR fallback for scanned PDF pages using pdftoppm + tesseract (when installed)."""
    if not (shutil.which("pdftoppm") and shutil.which("tesseract")):
        return ""
    try:
        img_prefix = tmp_dir / f"page_{page_num_1based}"
        render = subprocess.run(
            ["pdftoppm", "-png", "-r", "200", "-f", str(page_num_1based), "-l", str(page_num_1based), "-singlefile", str(pdf_path), str(img_prefix)],
            capture_output=True,
            timeout=20,
            check=False,
        )
        img_file = img_prefix.with_suffix(".png")
        if render.returncode != 0 or not img_file.exists():
            return ""
        ocr = subprocess.run(
            ["tesseract", str(img_file), "stdout", "--psm", "6"],
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        return ocr.stdout if ocr.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def _extract_page_text_resilient(
    reader: Any,
    page_idx_0based: int,
    pdf_path: Optional[Path] = None,
    tmp_dir: Optional[Path] = None,
    *,
    allow_ocr: bool = False,
    fitz_doc: Any = None,
) -> str:
    """Extract text from a page via PyMuPDF/pypdf, falling back to pdftotext and optional OCR."""
    if fitz_doc is not None:
        txt = fitz_doc[page_idx_0based].get_text("text") or ""
    else:
        txt = reader.pages[page_idx_0based].extract_text() or ""
    if not _is_unreadable_text(txt) or pdf_path is None:
        return txt
    poppler_txt = _extract_page_with_pdftotext(pdf_path, page_idx_0based + 1)
    if not _is_unreadable_text(poppler_txt):
        return poppler_txt
    if allow_ocr and tmp_dir is not None:
        ocr_txt = _extract_page_with_ocr(pdf_path, page_idx_0based + 1, tmp_dir)
        if ocr_txt.strip():
            return ocr_txt
    return poppler_txt or txt


def _discover_toc_target_pages(toc_texts: list[str], total_pages: int) -> set[int]:
    """Parse Table of Contents page numbers and return 0-based page indices (+roman offset window)."""
    targets: set[int] = set()
    for txt in toc_texts:
        for m in _TOC_ENTRY_RE.finditer(txt):
            toc_pg = int(m.group(1))
            if 1 <= toc_pg <= total_pages:
                for offset in range(0, 7):
                    idx = toc_pg - 1 + offset
                    if 0 <= idx < total_pages:
                        targets.add(idx)
    return targets


def extract_cover_metadata(pdf_bytes: bytes, *, max_pages: int = 2, max_scan_pages: int = 45) -> SebiPdfMetadata:
    """Extract cover-page and key interior section metadata from raw SEBI PDF bytes."""
    fitz_doc = None
    reader = None
    try:
        import fitz  # type: ignore[import-not-found]

        fitz_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        total_pages = len(fitz_doc)
    except Exception:  # noqa: BLE001
        fitz_doc = None
        reader = PdfReader(io.BytesIO(pdf_bytes))
        total_pages = len(reader.pages)

    try:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp_dir = Path(tmp_str)
            pdf_path = tmp_dir / "doc.pdf"
            pdf_path.write_bytes(pdf_bytes)

            cover_chunks: list[str] = []
            for idx in range(min(max_pages, total_pages)):
                txt = _extract_page_text_resilient(
                    reader, idx, pdf_path, tmp_dir, allow_ocr=True, fitz_doc=fitz_doc
                )
                if txt:
                    cover_chunks.append(txt)
            meta = extract_cover_metadata_from_text("\n".join(cover_chunks))

            # Read TOC pages (up to page 8) to jump to late sections (Objects, Financials, Promoters)
            toc_chunks: list[str] = []
            for idx in range(max_pages, min(8, total_pages)):
                txt = _extract_page_text_resilient(
                    reader, idx, pdf_path, tmp_dir, allow_ocr=False, fitz_doc=fitz_doc
                )
                if txt:
                    toc_chunks.append(txt)
            toc_targets = _discover_toc_target_pages(toc_chunks, total_pages)

            scan_indices = sorted(
                set(range(max_pages, min(max_scan_pages, total_pages))) | toc_targets
            )
            section_chunks: list[str] = []
            for idx in scan_indices:
                txt = _extract_page_text_resilient(
                    reader,
                    idx,
                    pdf_path,
                    tmp_dir,
                    allow_ocr=(idx in toc_targets),
                    fitz_doc=fitz_doc,
                )
                if txt and _SECTION_PAGE_HINTS.search(txt):
                    section_chunks.append(txt)
            all_chunks = cover_chunks + section_chunks
            if all_chunks:
                extract_sections_metadata_from_text("\n".join(all_chunks), meta)
            return meta
    finally:
        if fitz_doc is not None:
            fitz_doc.close()


_DEFAULT_PDF_CACHE_DIR = Path("data/cache/pdfs")


def fetch_and_parse_sebi_pdf(
    http: RateLimitedClient,
    pdf_url: str,
    *,
    cache_dir: Optional[Path] = _DEFAULT_PDF_CACHE_DIR,
    headers: Optional[dict[str, str]] = None,
) -> SebiPdfMetadata:
    """Download a SEBI PDF (with local disk cache) and extract cover-page + section metadata."""
    try:
        pdf_bytes: Optional[bytes] = None
        cache_path: Optional[Path] = None
        if cache_dir is not None:
            digest = hashlib.sha1(pdf_url.encode("utf-8")).hexdigest()
            cache_path = cache_dir / f"{digest}.pdf"
            if cache_path.exists() and cache_path.stat().st_size > 0:
                pdf_bytes = cache_path.read_bytes()

        if pdf_bytes is None:
            resp = http.get(pdf_url, headers=headers or {})
            if resp.status_code >= 400 or not resp.content:
                return SebiPdfMetadata()
            pdf_bytes = resp.content
            if pdf_bytes[:4] == b"PK\x03\x04" or pdf_url.lower().endswith(".zip"):
                import zipfile
                with zipfile.ZipFile(io.BytesIO(pdf_bytes)) as zf:
                    pdfs = [n for n in zf.namelist() if n.lower().endswith(".pdf") and not n.startswith("__MACOSX")]
                    non_gid = [n for n in pdfs if not any(t in n.lower() for t in ("gid", "gip", "general_information"))]
                    pool = non_gid or pdfs
                    if not pool:
                        return SebiPdfMetadata()
                    pool.sort(key=lambda n: (0 if "rhp" in n.lower() else 1, -zf.getinfo(n).file_size))
                    pdf_bytes = zf.read(pool[0])
            if cache_path is not None:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_bytes(pdf_bytes)

        return extract_cover_metadata(pdf_bytes)
    except Exception as exc:  # noqa: BLE001
        log.debug("SEBI PDF parse failed for %s: %s", pdf_url, exc)
        return SebiPdfMetadata()
