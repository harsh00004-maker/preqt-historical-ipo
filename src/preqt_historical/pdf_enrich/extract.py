"""Section-indexed and full-document regex/heuristic extractors for any IPO PDF."""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ..models import Exchange, FinancialRow, IssueType, Money, ObjectOfIssue
from ..sources.sebi_pdf import (
    extract_cover_metadata_from_text,
    extract_sections_metadata_from_text,
)
from .parse import ParsedProspectus

log = logging.getLogger(__name__)

_CR_IN_RUPEES = 1e7

_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

_DATE_MONTH_FIRST = re.compile(
    r"(?P<mon>[A-Za-z]{3,9})\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?\s*,?\s*(?P<year>\d{4})",
    re.IGNORECASE,
)
_DATE_DAY_FIRST = re.compile(
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+(?P<mon>[A-Za-z]{3,9})\s*,?\s*(?P<year>\d{4})",
    re.IGNORECASE,
)
_DATE_NUMERIC = re.compile(r"\b(?P<day>\d{1,2})[./-](?P<mon>\d{1,2})[./-](?P<year>(?:19|20)\d{2})\b")


@dataclass
class Extracted:
    value: Any
    page: Optional[int] = None
    confidence: float = 0.6


def _clean_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def _safe(fn: Callable[..., Optional[Extracted]], *args: Any) -> Optional[Extracted]:
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001
        log.debug("extractor %s failed: %s", getattr(fn, "__name__", fn), exc)
        return None


def _to_iso(text: str) -> Optional[str]:
    if not text:
        return None
    for rx in (_DATE_MONTH_FIRST, _DATE_DAY_FIRST):
        for m in rx.finditer(text):
            mon = _MONTHS.get(m.group("mon").lower())
            if not mon:
                continue
            day, year = int(m.group("day")), int(m.group("year"))
            if 1 <= day <= 31 and 1990 <= year <= 2100:
                return f"{year:04d}-{mon:02d}-{day:02d}"
    m = _DATE_NUMERIC.search(text)
    if m:
        day, mon, year = int(m.group("day")), int(m.group("mon")), int(m.group("year"))
        if 1 <= mon <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{mon:02d}-{day:02d}"
    return None


def _to_float(raw: str) -> Optional[float]:
    if not raw:
        return None
    cleaned = re.sub(r"[,`\s₹$]", "", raw).strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    try:
        return float(cleaned)
    except ValueError:
        return None


def _unit_to_cr(val: float, unit: Optional[str]) -> float:
    u = (unit or "").lower()
    if "million" in u or "mn" in u:
        return round(val / 10.0, 2)
    if "lakh" in u or "lac" in u:
        return round(val / 100.0, 2)
    return round(val, 2)


def _money_from_cr(cr: float, raw: str) -> Money:
    return Money(amount=round(cr * _CR_IN_RUPEES, 2), raw=raw)


# ---------------------------------------------------------------------------
# Date extractors
# ---------------------------------------------------------------------------

def _extract_date_by_label(pp: ParsedProspectus, pattern: re.Pattern[str]) -> Optional[Extracted]:
    hits = pp.search(pattern, section="the_offer")
    for page, m in hits:
        window = m.group(0)
        iso = _to_iso(window)
        if iso:
            return Extracted(value=iso, page=page, confidence=0.75)
    return None


_OPEN_DATE_RE = re.compile(
    r"(?:bid\s*/\s*(?:issue|offer)\s+opens\s+on|(?:issue|offer)\s+opens\s+on)\s*[:\-]?\s*(?:(?!closes\s+on)[\s\S]){0,60}",
    re.I,
)
_CLOSE_DATE_RE = re.compile(
    r"(?:bid\s*/\s*(?:issue|offer)\s+closes\s+on|(?:issue|offer)\s+closes\s+on)\s*[:\-]?\s*[\s\S]{0,80}",
    re.I,
)
_ALLOTMENT_RE = re.compile(
    r"(?:finalisation|finalization)\s+of\s+basis\s+of\s+allotment[\s\S]{0,100}",
    re.I,
)
_REFUND_RE = re.compile(
    r"(?:initiation\s+of\s+refunds?|unblocking\s+of\s+funds)[\s\S]{0,100}",
    re.I,
)
_CREDIT_RE = re.compile(
    r"credit\s+of\s+equity\s+shares\s+to\s+(?:depository\s+accounts|demat)[\s\S]{0,100}",
    re.I,
)
_LISTING_RE = re.compile(
    r"(?:commencement\s+of\s+trading|listing\s+of\s+equity\s+shares|expected\s+listing\s+date)[\s\S]{0,100}",
    re.I,
)


def extract_open_date(pp: ParsedProspectus) -> Optional[Extracted]:
    return _extract_date_by_label(pp, _OPEN_DATE_RE)


def extract_close_date(pp: ParsedProspectus) -> Optional[Extracted]:
    return _extract_date_by_label(pp, _CLOSE_DATE_RE)


def extract_allotment_date(pp: ParsedProspectus) -> Optional[Extracted]:
    return _extract_date_by_label(pp, _ALLOTMENT_RE)


def extract_refund_date(pp: ParsedProspectus) -> Optional[Extracted]:
    return _extract_date_by_label(pp, _REFUND_RE)


def extract_credit_date(pp: ParsedProspectus) -> Optional[Extracted]:
    return _extract_date_by_label(pp, _CREDIT_RE)


def extract_listing_date(pp: ParsedProspectus) -> Optional[Extracted]:
    return _extract_date_by_label(pp, _LISTING_RE)


# ---------------------------------------------------------------------------
# Offer structure, pricing, lot size, issue sizes
# ---------------------------------------------------------------------------

_ISSUE_TYPE_BB_RE = re.compile(r"\b100%\s+book\s+buil[dt]\b|\bbook[\s\-]+built\s+(?:issue|offer)\b", re.I)
_ISSUE_TYPE_FP_RE = re.compile(r"\bfixed\s+price\s+(?:issue|offer)\b", re.I)


def extract_issue_type(pp: ParsedProspectus) -> Optional[Extracted]:
    for page, _ in pp.search(_ISSUE_TYPE_BB_RE, section="the_offer"):
        return Extracted(value=IssueType.BOOK_BUILT, page=page, confidence=0.8)
    for page, _ in pp.search(_ISSUE_TYPE_FP_RE, section="the_offer"):
        return Extracted(value=IssueType.FIXED_PRICE, page=page, confidence=0.8)
    return None


def extract_listed_at(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"(?:proposed\s+to\s+be\s+listed\s+on|listed\s+on|designated\s+stock\s+exchange)[^\n]{0,160}",
        re.I,
    )
    for page, m in pp.search(rx, section="general_information"):
        txt = m.group(0).upper()
        exchanges: list[Exchange] = []
        if "NSE" in txt or "NATIONAL STOCK EXCHANGE" in txt:
            exchanges.append("NSE")
        if "BSE" in txt or "BOMBAY STOCK EXCHANGE" in txt:
            exchanges.append("BSE")
        if exchanges:
            return Extracted(value=exchanges, page=page, confidence=0.75)
    return None


def extract_lot_size(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"(?:minimum\s+(?:bid\s+)?lot|bid\s+lot|market\s+lot)\s*(?:size|of)?\s*[:\-]?\s*"
        r"(\d[\d,]*)\s*(?:equity\s+)?shares",
        re.I,
    )
    for page, m in pp.search(rx, section="the_offer"):
        val = _to_float(m.group(1))
        if val and 1 <= val <= 100000:
            return Extracted(value=int(val), page=page, confidence=0.75)
    return None


def extract_face_value(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(r"face\s+value\s+of\s+(?:rs\.?|₹|inr)?\s*(\d+(?:\.\d+)?)\s*(?:/-|each)?", re.I)
    for page, m in pp.search(rx, section="the_offer"):
        val = _to_float(m.group(1))
        if val and 1.0 <= val <= 1000.0:
            return Extracted(value=val, page=page, confidence=0.8)
    return None


def extract_price_band(pp: ParsedProspectus) -> tuple[Optional[Extracted], Optional[Extracted]]:
    rx = re.compile(
        r"price\s+band\s*(?:of|is|:)?\s*(?:rs\.?|₹|inr)?\s*(\d[\d,]*(?:\.\d+)?)\s*"
        r"(?:to|-|–)\s*(?:rs\.?|₹|inr)?\s*(\d[\d,]*(?:\.\d+)?)",
        re.I,
    )
    for page, m in pp.search(rx, section="the_offer"):
        low = _to_float(m.group(1))
        high = _to_float(m.group(2))
        if low and high and 1 <= low <= high <= 100000:
            return (
                Extracted(value=low, page=page, confidence=0.8),
                Extracted(value=high, page=page, confidence=0.8),
            )
    return None, None


def extract_issue_price_final(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"(?:offer|issue)\s+price\s*(?:has\s+been\s+fixed\s+at|of|is|:)\s*(?:rs\.?|₹|inr)\s*(\d[\d,]*(?:\.\d+)?)",
        re.I,
    )
    for page, m in pp.search(rx, section="the_offer"):
        val = _to_float(m.group(1))
        if val and 1 <= val <= 100000:
            return Extracted(value=val, page=page, confidence=0.75)
    return None


def _extract_size_cr(pp: ParsedProspectus, pattern: re.Pattern[str]) -> Optional[Extracted]:
    for page, m in pp.search(pattern, section="the_offer"):
        val = _to_float(m.group(1))
        unit = m.group(2) if m.lastindex and m.lastindex >= 2 else "crore"
        if val and val > 0:
            cr = _unit_to_cr(val, unit)
            if 0.1 <= cr <= 200000:
                return Extracted(
                    value=_money_from_cr(cr, f"₹{cr} Cr"),
                    page=page,
                    confidence=0.7,
                )
    return None


_TOTAL_SIZE_RE = re.compile(
    r"(?:total\s+(?:issue|offer)\s+size|aggregating\s+(?:up\s+to\s+)?(?:rs\.?|₹|inr))"
    r"[^\d]{0,25}(\d[\d,]*(?:\.\d+)?)\s*(crores?|cr\.?|lakhs?|lacs?|millions?|mn)?",
    re.I,
)
_FRESH_SIZE_RE = re.compile(
    r"fresh\s+(?:issue|offer)[^\n]{0,60}?(?:aggregating\s+(?:up\s+to\s+)?)?"
    r"(?:rs\.?|₹|inr)\s*(\d[\d,]*(?:\.\d+)?)\s*(crores?|cr\.?|lakhs?|lacs?|millions?|mn)",
    re.I,
)
_OFS_SIZE_RE = re.compile(
    r"offer\s+for\s+sale[^\n]{0,60}?(?:aggregating\s+(?:up\s+to\s+)?)?"
    r"(?:rs\.?|₹|inr)\s*(\d[\d,]*(?:\.\d+)?)\s*(crores?|cr\.?|lakhs?|lacs?|millions?|mn)",
    re.I,
)


def extract_issue_size_total(pp: ParsedProspectus) -> Optional[Extracted]:
    return _extract_size_cr(pp, _TOTAL_SIZE_RE)


def extract_fresh_issue_size(pp: ParsedProspectus) -> Optional[Extracted]:
    return _extract_size_cr(pp, _FRESH_SIZE_RE)


def extract_offer_for_sale_size(pp: ParsedProspectus) -> Optional[Extracted]:
    return _extract_size_cr(pp, _OFS_SIZE_RE)


# ---------------------------------------------------------------------------
# Reservations & Promoter Holdings
# ---------------------------------------------------------------------------

def _extract_pct(pp: ParsedProspectus, rx: re.Pattern[str], section: str) -> Optional[Extracted]:
    for page, m in pp.search(rx, section=section):
        val = _to_float(m.group(1))
        if val is not None and 0.0 <= val <= 100.0:
            return Extracted(value=round(val, 2), page=page, confidence=0.7)
    return None


def extract_qib_reservation(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(r"qib\s+(?:portion|category)[^\n%]{0,80}?(?:not\s+(?:less|more)\s+than\s+)?(\d{1,2}(?:\.\d+)?)\s*%", re.I)
    return _extract_pct(pp, rx, "offer_structure")


def extract_nii_reservation(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(r"non[\s\-]+institutional\s+(?:portion|bidders?|category)[^\n%]{0,80}?(\d{1,2}(?:\.\d+)?)\s*%", re.I)
    return _extract_pct(pp, rx, "offer_structure")


def extract_retail_reservation(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(r"retail\s+individual\s+(?:bidders?|investors?|portion)[^\n%]{0,80}?(\d{1,2}(?:\.\d+)?)\s*%", re.I)
    return _extract_pct(pp, rx, "offer_structure")


def extract_pre_issue_promoter_holding(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"pre[\s\-]*(?:issue|offer)\s+promoter(?:s)?(?:\s+and\s+promoter\s+group)?\s+(?:shareholding|holding)[^\n%]{0,60}?(\d{1,3}(?:\.\d+)?)\s*%",
        re.I,
    )
    return _extract_pct(pp, rx, "capital_structure")


def extract_post_issue_promoter_holding(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"post[\s\-]*(?:issue|offer)\s+promoter(?:s)?(?:\s+and\s+promoter\s+group)?\s+(?:shareholding|holding)[^\n%]{0,60}?(\d{1,3}(?:\.\d+)?)\s*%",
        re.I,
    )
    return _extract_pct(pp, rx, "capital_structure")


# ---------------------------------------------------------------------------
# Company / Promoter / Registrar / Objects / Financials
# ---------------------------------------------------------------------------

def extract_incorporation_year(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"(?:incorporated|originally\s+incorporated)\s+(?:in\s+india\s+)?on\s+[^\n]{0,50}?((?:19|20)\d{2})",
        re.I,
    )
    for page, m in pp.search(rx, section="general_information"):
        yr = int(m.group(1))
        if 1900 <= yr <= 2030:
            return Extracted(value=yr, page=page, confidence=0.8)
    return None


def extract_registered_office(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"registered\s+(?:and\s+corporate\s+)?office\s*[:\-]?\s*([^\n]{15,220})",
        re.I,
    )
    for page, m in pp.search(rx, section="general_information"):
        addr = _clean_ws(m.group(1))
        if len(addr) >= 15 and not addr.lower().startswith(("tel", "fax", "email", "website")):
            return Extracted(value=addr[:220], page=page, confidence=0.65)
    return None


def extract_company_website(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(r"\b(?:https?://)?(www\.[a-z0-9\-]+\.[a-z]{2,}(?:\.[a-z]{2,})?)\b", re.I)
    for page, m in pp.search(rx, section="general_information"):
        dom = m.group(1).lower()
        if any(skip in dom for skip in ("sebi.gov", "bseindia", "nseindia", "cdsl", "nsdl")):
            continue
        return Extracted(value=f"https://{dom}", page=page, confidence=0.7)
    return None


def extract_registrar(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"registrar\s+to\s+the\s+(?:issue|offer)\s*[:\-]?\s*\n?\s*([A-Z][A-Za-z0-9&.,\s]{3,80}?(?:Limited|Ltd\.?|Private\s+Limited))",
        re.I,
    )
    for page, m in pp.search(rx, section="general_information"):
        name = _clean_ws(m.group(1))
        if 5 <= len(name) <= 90:
            return Extracted(value=name, page=page, confidence=0.75)
    return None


def extract_promoters(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"(?:promoters?\s+of\s+(?:our|the)\s+company\s+(?:are|is)|our\s+promoters?\s*[:\-])\s*([^\n.]{5,240})",
        re.I,
    )
    for page, m in pp.search(rx, section="our_promoter"):
        raw = _clean_ws(m.group(1))
        parts = [p.strip(" ,;.") for p in re.split(r",|\band\b", raw) if len(p.strip(" ,;.")) >= 3]
        if parts and len(parts) <= 10:
            return Extracted(value=parts, page=page, confidence=0.65)
    return None


_PERIOD_RE = re.compile(
    r"(?:"
    r"(?:March|June|September|December)\s+\d{1,2}\s*,?\s*\d{4}"
    r"|(?:Fiscal|FY)\s*['’]?\d{2,4}(?:-\d{2,4})?"
    r"|\b\d{4}-\d{2,4}\b"
    r")",
    re.IGNORECASE,
)

_FIN_METRIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Revenue",
        re.compile(
            r"^(?:revenue\s+from\s+operations(?:\s*\(net\))?|income\s+from\s+operations|total\s+(?:income|revenue)|net\s+sales|turnover)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "PAT",
        re.compile(
            r"^(?:restated\s+)?(?:profit\s*(?:/\s*\(loss\)\s*)?(?:after\s+tax|for\s+the\s+(?:year|period))|net\s+profit(?:\s+after\s+tax)?|pat)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "Net Worth",
        re.compile(
            r"^(?:net\s+worth|networth|total\s+equity|shareholders['’]?\s*(?:funds?|equity)|equity\s+attributable\s+to\s+owners)\b",
            re.IGNORECASE,
        ),
    ),
    ("EBITDA", re.compile(r"^(?:ebitda|restated\s+ebitda)\b", re.IGNORECASE)),
    ("Total Borrowings", re.compile(r"^(?:total\s+(?:borrowings|debt))\b", re.IGNORECASE)),
)


_BARE_YEAR_RE = re.compile(r"^20[1-3]\d$")


def _detect_unit_multiplier(text: str) -> float:
    low = text.lower()
    if re.search(r"(?:₹|rs\.?|inr|amount[s]?)\s*(?:are\s+)?in\s*millions?\b", low) or "in million" in low:
        return 1e6
    if re.search(r"(?:₹|rs\.?|inr|amount[s]?)\s*(?:are\s+)?in\s*(?:lakhs?|lacs?)\b", low) or "in lakh" in low or "in lac" in low:
        return 1e5
    if re.search(r"(?:₹|rs\.?|inr|amount[s]?)\s*(?:are\s+)?in\s*thousands?\b", low) or "in thousand" in low:
        return 1e3
    return _CR_IN_RUPEES


def _parse_fin_number(token: str) -> Optional[float]:
    s = token.strip()
    if not s or s in ("-", "–", "—", "nil", "Nil", "NIL", "NA", "N/A"):
        return None
    if s.endswith("%"):
        return None
    if _BARE_YEAR_RE.fullmatch(s):
        return None
    neg = s.startswith("(") and s.endswith(")")
    if neg:
        s = s[1:-1].strip()
    s = s.replace(",", "")
    try:
        val = float(s)
    except ValueError:
        return None
    return -val if neg else val


def _parse_wrapped_financial_table(text: str) -> list[FinancialRow]:
    """Parse modern SEBI RHP financial summary tables where cells wrap across lines."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []

    best_rows: list[FinancialRow] = []
    for idx, line in enumerate(lines):
        if not re.match(r"^particulars\b", line, re.IGNORECASE):
            continue

        # Header window: join up to 22 lines until we hit a metric or non-year numeric line
        header_lines: list[str] = []
        body_start = idx + 1
        for j in range(idx + 1, min(idx + 22, len(lines))):
            cand = lines[j]
            if any(pat.match(cand) for _, pat in _FIN_METRIC_PATTERNS):
                body_start = j
                break
            if re.match(r"^\(?[0-9,]+(?:\.[0-9]+)?\)?$", cand) and not _BARE_YEAR_RE.fullmatch(cand):
                body_start = j
                break
            header_lines.append(cand)
            body_start = j + 1

        header_blob = " ".join(header_lines)
        periods = [re.sub(r"\s+", " ", p).strip() for p in _PERIOD_RE.findall(header_blob)]
        # Deduplicate periods while preserving order
        seen_p: set[str] = set()
        uniq_periods: list[str] = []
        for p in periods:
            if p not in seen_p:
                seen_p.add(p)
                uniq_periods.append(p)
        if len(uniq_periods) < 2:
            continue
        uniq_periods = uniq_periods[:4]
        n_cols = len(uniq_periods)

        context = "\n".join(lines[max(0, idx - 8) : min(len(lines), body_start + 1)])
        mult = _detect_unit_multiplier(context)

        rows: list[FinancialRow] = []
        seen_metrics: set[str] = set()
        k = body_start
        limit = min(body_start + 80, len(lines))
        while k < limit:
            cur = lines[k]
            if re.match(r"^particulars\b", cur, re.IGNORECASE):
                break
            matched_metric: Optional[str] = None
            for metric_name, pat in _FIN_METRIC_PATTERNS:
                if pat.match(cur) and metric_name not in seen_metrics:
                    matched_metric = metric_name
                    break
            if not matched_metric:
                k += 1
                continue

            # Check if numbers are on the same line after the label
            inline_nums = re.findall(r"\(?[0-9,]+(?:\.[0-9]+)?\)?%?", cur)
            # Filter out footnote refs like (5) or (1) if they are single digits in parens
            inline_vals = [
                t for t in inline_nums if not re.fullmatch(r"\(\d{1,2}\)", t)
            ]
            collected: list[str] = []
            if len(inline_vals) >= n_cols:
                collected = inline_vals[:n_cols]
                k += 1
            else:
                k += 1
                while k < limit and len(collected) < n_cols:
                    nxt = lines[k]
                    if any(pat.match(nxt) for _, pat in _FIN_METRIC_PATTERNS):
                        break
                    if re.fullmatch(r"(?:\(?[0-9,]+(?:\.[0-9]+)?\)?%?|-|–|—|nil|na|n/a)", nxt, re.IGNORECASE):
                        collected.append(nxt)
                    k += 1

            if len(collected) == n_cols:
                added = False
                for p, raw_tok in zip(uniq_periods, collected):
                    val = _parse_fin_number(raw_tok)
                    if val is not None:
                        rows.append(
                            FinancialRow(
                                period=p,
                                metric=matched_metric,
                                value=round(val * mult, 2),
                                raw=raw_tok,
                            )
                        )
                        added = True
                if added:
                    seen_metrics.add(matched_metric)

        if len(seen_metrics) >= 2 and len(rows) > len(best_rows):
            best_rows = rows
        elif not best_rows and rows:
            best_rows = rows

    return best_rows


def _extract_financials_with_pymupdf(pp: ParsedProspectus) -> list[FinancialRow]:
    """Use PyMuPDF ``find_tables()`` on financial summary pages for exact cell alignment."""
    if not pp.pdf_path or not pp.pdf_path.exists():
        return []
    try:
        import pymupdf
    except ImportError:
        return []

    target_pages: list[int] = []
    for idx, page_txt in enumerate(pp.pages):
        low = page_txt.lower()
        if (
            "summary of restated" in low
            or "summary of financial" in low
            or "reconciliation of net worth" in low
            or ("particulars" in low and ("revenue from operations" in low or "total income" in low))
        ):
            target_pages.append(idx)
    for sec in ("summary_of_offer", "restated_financial"):
        span = pp.sections.get(sec)
        if span:
            for p_idx in range(span[0], min(span[1], span[0] + 8)):
                if p_idx not in target_pages:
                    target_pages.append(p_idx)

    best_rows: list[FinancialRow] = []
    best_metrics = 0
    try:
        doc = pymupdf.open(str(pp.pdf_path))
    except Exception:
        return []

    try:
        for p_idx in target_pages[:15]:
            if p_idx >= len(doc):
                continue
            page = doc[p_idx]
            page_txt = pp.pages[p_idx] if p_idx < len(pp.pages) else ""
            mult = _detect_unit_multiplier(page_txt[:1500])
            try:
                tables = page.find_tables()
            except Exception:
                continue
            for tbl in tables.tables:
                grid = tbl.extract()
                if not grid or len(grid) < 3:
                    continue
                # Find header row containing period labels
                period_cols: list[tuple[int, str]] = []
                header_end_row = 0
                for r_i, row in enumerate(grid[:4]):
                    row_periods: list[tuple[int, str]] = []
                    for c_i, cell in enumerate(row):
                        if not cell:
                            continue
                        cell_s = re.sub(r"\s+", " ", str(cell)).strip()
                        m = _PERIOD_RE.search(cell_s)
                        if m:
                            row_periods.append((c_i, re.sub(r"\s+", " ", m.group(0)).strip()))
                    if len(row_periods) >= 2:
                        period_cols = row_periods[:4]
                        header_end_row = r_i + 1
                        # Check header rows for unit override
                        hdr_txt = " ".join(str(c or "") for r in grid[: r_i + 2] for c in r)
                        if any(u in hdr_txt.lower() for u in ("lakh", "lac", "million", "thousand", "crore")):
                            mult = _detect_unit_multiplier(hdr_txt)
                        break
                if len(period_cols) < 2:
                    continue

                rows: list[FinancialRow] = []
                seen_metrics: set[str] = set()
                for row in grid[header_end_row:]:
                    label = re.sub(r"\s+", " ", str(row[0] or "")).strip()
                    if not label:
                        continue
                    matched_metric: Optional[str] = None
                    for metric_name, pat in _FIN_METRIC_PATTERNS:
                        if pat.match(label) and metric_name not in seen_metrics:
                            matched_metric = metric_name
                            break
                    if not matched_metric:
                        continue
                    added = False
                    for c_i, period_lbl in period_cols:
                        if c_i >= len(row) or not row[c_i]:
                            continue
                        raw_tok = re.sub(r"\s+", " ", str(row[c_i])).strip()
                        val = _parse_fin_number(raw_tok)
                        if val is not None:
                            rows.append(
                                FinancialRow(
                                    period=period_lbl,
                                    metric=matched_metric,
                                    value=round(val * mult, 2),
                                    raw=raw_tok,
                                )
                            )
                            added = True
                    if added:
                        seen_metrics.add(matched_metric)

                if len(seen_metrics) > best_metrics or (
                    len(seen_metrics) == best_metrics and len(rows) > len(best_rows)
                ):
                    best_metrics = len(seen_metrics)
                    best_rows = rows
                    if best_metrics >= 3:
                        return best_rows
    finally:
        doc.close()

    return best_rows


def extract_financials(pp: ParsedProspectus) -> Optional[Extracted]:
    """Extract restated financials from Summary / Financial sections of the prospectus."""
    table_rows = _extract_financials_with_pymupdf(pp)
    if len({r.metric for r in table_rows}) >= 2:
        return Extracted(table_rows, confidence=0.85)

    candidate_texts: list[str] = []
    for sec in ("summary_of_offer", "restated_financial", "basis_for_issue_price"):
        txt = pp.section_text(sec, max_pages=15)
        if txt:
            candidate_texts.append(txt)

    # Also scan any pages explicitly titled Summary of Restated / Financial Information
    for idx, page in enumerate(pp.pages):
        low = page.lower()
        if (
            "summary of restated" in low
            or "summary of financial" in low
            or "reconciliation of net worth" in low
        ):
            chunk = "\n".join(pp.pages[idx : min(idx + 3, len(pp.pages))])
            candidate_texts.append(chunk)

    best: list[FinancialRow] = table_rows
    for txt in candidate_texts:
        rows = _parse_wrapped_financial_table(txt)
        if len(rows) > len(best):
            best = rows
            if len({r.metric for r in best}) >= 3:
                break

    if not best:
        return None
    return Extracted(best, confidence=0.75)


def extract_company_about(pp: ParsedProspectus) -> Optional[Extracted]:
    sec = pp.section_text("our_business", max_pages=3)
    if not sec:
        return None
    paras = [
        _clean_ws(p)
        for p in sec.split("\n\n")
        if len(_clean_ws(p)) >= 120 and "table of contents" not in p.lower()
    ]
    if paras:
        start, _ = pp.sections["our_business"]
        return Extracted(value=paras[0][:1200], page=start + 1, confidence=0.65)
    return None


def extract_industry(pp: ParsedProspectus) -> Optional[Extracted]:
    rx = re.compile(
        r"(?:operates?\s+in\s+the|engaged\s+in\s+(?:the\s+)?business\s+of|principally\s+engaged\s+in|speciali[sz]es?\s+in)\s+([A-Za-z0-9,&\s\-]{5,75}?)(?:\.|,|\bin\s+india|\band\s+)",
        re.I,
    )
    for sec in ("our_business", "summary_of_offer", None):
        for page, m in (pp.search(rx, section=sec) if sec else []):
            ind = _clean_ws(m.group(1))
            if 4 <= len(ind) <= 75:
                return Extracted(value=ind, page=page, confidence=0.6)
    # Fallback: scan first 5 pages (cover / summary)
    front = pp.full_text(0, min(5, pp.num_pages))
    m = rx.search(front)
    if m:
        ind = _clean_ws(m.group(1))
        if 4 <= len(ind) <= 75:
            return Extracted(value=ind, page=1, confidence=0.55)
    return None


# ---------------------------------------------------------------------------
# Financial & extras extractors (for Step 1..5 payloads)
# ---------------------------------------------------------------------------

def _extract_ratio(pp: ParsedProspectus, rx: re.Pattern[str], lo: float, hi: float) -> Optional[float]:
    for _, m in pp.search(rx, section="basis_for_issue_price"):
        val = _to_float(m.group(1))
        if val is not None and lo <= val <= hi:
            return round(val, 2)
    return None


def extract_extras(pp: ParsedProspectus) -> dict[str, str]:
    """Extract scalar financial highlights, share counts, cash flow, and BRLM info into ``extras``."""
    extras: dict[str, str] = {}

    # Sale type from cover page (Fresh Issue / Offer for Sale)
    cover = pp.full_text(0, min(3, pp.num_pages))
    has_fresh = bool(re.search(r"\bfresh\s+issue\b", cover, re.I))
    has_ofs = bool(re.search(r"\boffer\s+for\s+sale\b", cover, re.I)) and not bool(
        re.search(r"\bno\s+offer\s+for\s+sale\b", cover, re.I)
    )
    if has_fresh and has_ofs:
        extras["sale_type"] = "fresh_and_ofs"
    elif has_fresh:
        extras["sale_type"] = "fresh_only"
    elif has_ofs:
        extras["sale_type"] = "ofs_only"

    # Shareholding pre/post issue counts
    pre_shares = re.search(
        r"(?:pre[\s\-]*issue\s+equity\s+shares|equity\s+shares\s+outstanding\s+prior\s+to\s+the\s+issue)[^\d]{0,40}(\d[\d,]{4,})",
        pp.section_text("capital_structure", max_pages=6) or pp.full_text(0, 30),
        re.I,
    )
    if pre_shares:
        v = _to_float(pre_shares.group(1))
        if v and v >= 10000:
            extras["share_holding_pre_issue"] = str(int(v))

    post_shares = re.search(
        r"(?:post[\s\-]*issue\s+equity\s+shares|equity\s+shares\s+outstanding\s+after\s+the\s+issue)[^\d]{0,40}(\d[\d,]{4,})",
        pp.section_text("capital_structure", max_pages=6) or pp.full_text(0, 30),
        re.I,
    )
    if post_shares:
        v = _to_float(post_shares.group(1))
        if v and v >= 10000:
            extras["share_holding_post_issue"] = str(int(v))

    # Ratios from Basis for Issue Price
    pe = _extract_ratio(
        pp,
        re.compile(
            r"(?:p/e|price\s*/\s*earnings(?:\s*\(?p/e\)?)?)\s*(?:ratio|multiple)?[^\d]{0,45}(\d+(?:\.\d+)?)",
            re.I,
        ),
        0.5,
        500.0,
    )
    if pe is not None:
        extras["pe_ratio"] = str(pe)

    roe = _extract_ratio(pp, re.compile(r"(?:return\s+on\s+net\s+worth|ronw|roe)\s*[^\d]{0,30}(\d+(?:\.\d+)?)\s*%", re.I), -100.0, 200.0)
    if roe is not None:
        extras["roe"] = str(roe)

    roce = _extract_ratio(pp, re.compile(r"(?:return\s+on\s+capital\s+employed|roce)\s*[^\d]{0,30}(\d+(?:\.\d+)?)\s*%", re.I), -100.0, 200.0)
    if roce is not None:
        extras["roce"] = str(roce)

    # Cash flow summary (best effort)
    fin_txt = (
        pp.section_text("cash_flow", max_pages=10)
        or pp.section_text("restated_financial", max_pages=35)
        or pp.full_text(0, 60)
    )
    cf: dict[str, Any] = {}
    for key, label in (
        ("operating_in_cr", r"net\s+cash\s+(?:flow\s+)?(?:generated\s+from|from|used\s+in|\(used\s+in\))\s+operating\s+activities"),
        ("investing_in_cr", r"net\s+cash\s+(?:flow\s+)?(?:generated\s+from|from|used\s+in|\(used\s+in\))\s+investing\s+activities"),
        ("financing_in_cr", r"net\s+cash\s+(?:flow\s+)?(?:generated\s+from|from|used\s+in|\(used\s+in\))\s+financing\s+activities"),
    ):
        m = re.search(label + r"[\s\S]{0,60}?(\(?-?\d[\d,]*(?:\.\d+)?\)?)", fin_txt, re.I)
        if m:
            v = _to_float(m.group(1))
            if v is not None:
                cf[key] = round(v, 2)
    if cf:
        extras["cash_flow"] = json.dumps(cf)

    # Merchant banker SEBI registration number, category, website, headquarters
    gi_txt = pp.section_text("general_information", max_pages=10) or pp.full_text(0, 15)
    sebi_reg = re.search(r"\b(INM\d{9})\b", gi_txt, re.I)
    if sebi_reg:
        extras["merchant_banker_sebi_reg"] = sebi_reg.group(1).upper()
        # Look in a tight window around the BRLM's SEBI Regn No.
        start = max(0, sebi_reg.start() - 500)
        end = min(len(gi_txt), sebi_reg.end() + 400)
        mb_block = gi_txt[start:end]

        cat_m = re.search(r"\bCategory\s*[-–:]?\s*(I{1,3}|IV)\b", mb_block, re.I)
        extras["merchant_banker_category"] = f"Category {cat_m.group(1).upper()}" if cat_m else "Category I"

        for web_m in re.finditer(r"\b(?:https?://)?(www\.[a-z0-9\-]+\.[a-z]{2,}(?:\.[a-z]{2,})?)\b", mb_block, re.I):
            dom = web_m.group(1).lower()
            if not any(skip in dom for skip in ("sebi.gov", "bseindia", "nseindia", "cdsl", "nsdl")):
                extras["merchant_banker_website"] = f"https://{dom}"
                break

        city_m = re.search(
            r"\b(Mumbai|New\s+Delhi|Delhi|Bengaluru|Bangalore|Chennai|Kolkata|Hyderabad|Pune|Ahmedabad|Gurugram|Noida)\b",
            mb_block,
            re.I,
        )
        if city_m:
            extras["merchant_banker_headquarters"] = city_m.group(1).title()

    return extras


# ---------------------------------------------------------------------------
# Public orchestrator: combine baseline sebi_pdf + section extractors
# ---------------------------------------------------------------------------

def extract_fields(
    pp: ParsedProspectus,
    target_fields: Optional[list[str]] = None,
) -> dict[str, Extracted]:
    """Extract all available canonical fields from ``pp``."""
    results: dict[str, Extracted] = {}

    # 1. Run existing cover + section metadata parser on cover + key pages
    cover_txt = pp.full_text(0, min(4, pp.num_pages))
    meta = extract_cover_metadata_from_text(cover_txt)
    key_txt = "\n".join(
        filter(
            None,
            [
                cover_txt,
                pp.section_text("the_offer", max_pages=8),
                pp.section_text("offer_structure", max_pages=8),
                pp.section_text("objects_of_the_offer", max_pages=8),
                pp.section_text("capital_structure", max_pages=8),
                pp.section_text("our_promoter", max_pages=6),
                pp.section_text("restated_financial", max_pages=12),
                pp.section_text("our_business", max_pages=6),
                pp.section_text("general_information", max_pages=8),
            ],
        )
    )
    if len(key_txt) < 2000 and pp.num_pages > 4:
        key_txt = pp.full_text(0, min(45, pp.num_pages))
    extract_sections_metadata_from_text(key_txt, meta)

    def _put(field: str, val: Any, page: Optional[int] = None, conf: float = 0.65) -> None:
        if target_fields is not None and field not in target_fields:
            return
        if val is None or val == [] or val == "":
            return
        if field not in results:
            results[field] = Extracted(value=val, page=page, confidence=conf)

    # Map SebiPdfMetadata hits
    _put("issue_type", meta.issue_type, 1, 0.75)
    _put("listed_at", meta.listed_at, 1, 0.75)
    _put("face_value", meta.face_value, 1, 0.8)
    _put("open_date", meta.open_date, 1, 0.75)
    _put("close_date", meta.close_date, 1, 0.75)
    _put("allotment_date", meta.allotment_date, None, 0.7)
    _put("refund_date", meta.refund_date, None, 0.7)
    _put("credit_date", meta.credit_date, None, 0.7)
    _put("listing_date", meta.listing_date, None, 0.7)
    _put("price_band_low", meta.price_band_low, 1, 0.75)
    _put("price_band_high", meta.price_band_high, 1, 0.75)
    _put("issue_price_final", meta.issue_price_final, 1, 0.7)
    _put("lot_size", meta.lot_size, 1, 0.75)
    if meta.issue_size_cr:
        _put("issue_size_total", _money_from_cr(meta.issue_size_cr, f"₹{meta.issue_size_cr} Cr"), 1, 0.7)
    if meta.fresh_issue_size_cr:
        _put("fresh_issue_size", _money_from_cr(meta.fresh_issue_size_cr, f"₹{meta.fresh_issue_size_cr} Cr"), None, 0.7)
    if meta.offer_for_sale_size_cr:
        _put("offer_for_sale_size", _money_from_cr(meta.offer_for_sale_size_cr, f"₹{meta.offer_for_sale_size_cr} Cr"), None, 0.7)
    _put("qib_reservation", meta.qib_reservation, None, 0.7)
    _put("nii_reservation", meta.nii_reservation, None, 0.7)
    _put("retail_reservation", meta.retail_reservation, None, 0.7)
    _put("employee_reservation", meta.employee_reservation, None, 0.7)
    _put("promoters", meta.promoters, None, 0.65)
    _put("pre_issue_promoter_holding", meta.pre_issue_promoter_holding, None, 0.7)
    _put("post_issue_promoter_holding", meta.post_issue_promoter_holding, None, 0.7)
    _put("incorporation_year", meta.incorporation_year, 1, 0.75)
    _put("registered_office", meta.registered_office, 1, 0.7)
    _put("company_website", meta.company_website, 1, 0.7)
    _put("company_about", meta.company_about, None, 0.65)
    _put("industry", meta.industry, None, 0.65)
    _put("registrar", meta.registrar, 1, 0.75)
    _put("market_maker", meta.market_maker, 1, 0.7)
    _put("lead_managers", meta.lead_managers, 1, 0.75)
    _put("objects_of_issue", meta.objects_of_issue, None, 0.65)
    _put("financials", meta.financials, None, 0.65)

    # 2. Run section-indexed extractors for anything still missing
    dispatch: dict[str, Callable[[ParsedProspectus], Optional[Extracted]]] = {
        "issue_type": extract_issue_type,
        "listed_at": extract_listed_at,
        "open_date": extract_open_date,
        "close_date": extract_close_date,
        "allotment_date": extract_allotment_date,
        "refund_date": extract_refund_date,
        "credit_date": extract_credit_date,
        "listing_date": extract_listing_date,
        "face_value": extract_face_value,
        "lot_size": extract_lot_size,
        "issue_price_final": extract_issue_price_final,
        "issue_size_total": extract_issue_size_total,
        "fresh_issue_size": extract_fresh_issue_size,
        "offer_for_sale_size": extract_offer_for_sale_size,
        "qib_reservation": extract_qib_reservation,
        "nii_reservation": extract_nii_reservation,
        "retail_reservation": extract_retail_reservation,
        "pre_issue_promoter_holding": extract_pre_issue_promoter_holding,
        "post_issue_promoter_holding": extract_post_issue_promoter_holding,
        "incorporation_year": extract_incorporation_year,
        "registered_office": extract_registered_office,
        "company_website": extract_company_website,
        "registrar": extract_registrar,
        "promoters": extract_promoters,
        "company_about": extract_company_about,
        "industry": extract_industry,
        "financials": extract_financials,
    }
    for field, fn in dispatch.items():
        if target_fields is not None and field not in target_fields:
            continue
        if field in results:
            continue
        hit = _safe(fn, pp)
        if hit is not None:
            results[field] = hit

    if ("price_band_low" not in results or "price_band_high" not in results) and (
        target_fields is None or "price_band_low" in target_fields or "price_band_high" in target_fields
    ):
        low_ex, high_ex = extract_price_band(pp)
        if low_ex and "price_band_low" not in results:
            results["price_band_low"] = low_ex
        if high_ex and "price_band_high" not in results:
            results["price_band_high"] = high_ex

    return results
