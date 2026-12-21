"""BSE-first official document discovery for Anchor Investor allocations."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urljoin

from selectolax.parser import HTMLParser

from .models import AnchorDocumentCandidate
from .utils import (
    BSE_HEADERS,
    BSE_HOME,
    BSE_ISSUE_DETAIL_API,
    BSE_LANDING_NG_API,
    IpoInputRecord,
    RateLimitedClient,
    parse_iso_date,
)

log = logging.getLogger(__name__)

_BSE_NOTICE_PAGE = "https://www.bseindia.com/markets/MarketInfo/DispNewNoticesCirculars.aspx"
_BSE_ANN_API = "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w"
_BSE_ATTACH_LIVE = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/"
_BSE_ATTACH_HIS = "https://www.bseindia.com/xml-data/corpfiling/AttachHis/"

_ANCHOR_TERMS = (
    "anchor investor",
    "anchor investors",
    "anchor allocation",
    "anchor investor allocation",
    "allocation to anchor",
    "anchor portion",
    "anchor bidding",
)


def _clean_company_query(name: str) -> str:
    cleaned = re.sub(r"\b(?:limited|ltd\.?|private|pvt\.?)\b", "", name, flags=re.I)
    return re.sub(r"\s+", " ", cleaned).strip()


def _extract_ipo_no_from_record(record: IpoInputRecord) -> Optional[str]:
    for sr in record.source_references:
        url = sr.get("source_url") or ""
        if sr.get("source") == "bse" and "IPONo=" in url:
            after = url.split("IPONo=", 1)[1].split("&", 1)[0].strip()
            if after.isdigit():
                return after
    return None


def _lookup_ipo_no_via_bse(http: RateLimitedClient, record: IpoInputRecord) -> Optional[str]:
    """Query BSE HomePage_Issues_BBS_Landing_ng by company name when IPONo is missing."""
    query = _clean_company_query(record.company_name)
    if not query:
        return None
    # Use first 2-3 significant words for broader BSE substring match
    words = [w for w in query.split() if len(w) >= 2]
    search_term = " ".join(words[:3]) if words else query
    try:
        resp = http.get(
            BSE_LANDING_NG_API,
            params={
                "flag": "2",
                "scrip_Name": search_term,
                "Start_DT": "",
                "end_dt": "",
                "IR_FLAG": "",
            },
            headers=BSE_HEADERS,
        )
        if resp.status_code >= 400 or not resp.text:
            return None
        data = resp.json()
        rows = data if isinstance(data, list) else data.get("Table", [])
        target_norm = _clean_company_query(record.company_name).lower()
        for item in rows:
            if not isinstance(item, dict):
                continue
            sname = _clean_company_query(str(item.get("Scrip_Name") or "")).lower()
            if not sname:
                continue
            if target_norm == sname or target_norm in sname or sname in target_norm:
                ipo_no = item.get("IPO_NO") or item.get("IPONo")
                if ipo_no is not None and str(ipo_no).strip().isdigit():
                    return str(ipo_no).strip()
    except Exception as exc:  # noqa: BLE001
        log.debug("BSE IPONo lookup failed for %s: %s", record.company_name, exc)
    return None


def _classify_notice_priority(subject: str) -> Optional[tuple[int, str]]:
    low = subject.lower()
    if any(term in low for term in _ANCHOR_TERMS) or "anchor" in low:
        return 1, "bse_notice"
    if "basis of allotment" in low:
        return 2, "bse_basis"
    if "allotment" in low or "public issue" in low:
        return 3, "bse_announcement"
    return None


def _fetch_notice_attachments(
    http: RateLimitedClient,
    notice_no: str,
) -> list[tuple[str, str]]:
    """Return ``(link_text, attachment_url)`` pairs from a BSE notice page."""
    page_url = f"{_BSE_NOTICE_PAGE}?page={notice_no}"
    try:
        resp = http.get(page_url, headers={"User-Agent": BSE_HEADERS["User-Agent"]})
        if resp.status_code >= 400 or not resp.text:
            return []
        tree = HTMLParser(resp.text)
        out: list[tuple[str, str]] = []
        for a in tree.css("a[href]"):
            href = (a.attributes.get("href") or "").strip()
            if not href:
                continue
            low = href.lower()
            if "downloadattach" in low or low.endswith(".pdf") or low.endswith(".zip"):
                full = urljoin(page_url, href)
                txt = (a.text(strip=True) or notice_no).strip()
                if all(u != full for _, u in out):
                    out.append((txt, full))
        return out
    except Exception as exc:  # noqa: BLE001
        log.debug("Failed fetching BSE notice %s: %s", notice_no, exc)
        return []


def _discover_from_bse_announcements(
    http: RateLimitedClient,
    record: IpoInputRecord,
) -> list[AnchorDocumentCandidate]:
    """Search BSE corporate announcements for Anchor / Basis of Allotment filings."""
    scrip = (record.exchange_symbol or "").strip()
    if not scrip or not scrip.isdigit():
        return []

    ref_date_str = record.open_date or record.listing_date or record.close_date
    if not ref_date_str:
        return []
    try:
        ref_dt = datetime.strptime(ref_date_str[:10], "%Y-%m-%d")
    except ValueError:
        return []

    prev_dt = (ref_dt - timedelta(days=10)).strftime("%Y%m%d")
    to_dt = (ref_dt + timedelta(days=20)).strftime("%Y%m%d")
    candidates: list[AnchorDocumentCandidate] = []
    try:
        resp = http.get(
            _BSE_ANN_API,
            params={
                "pageno": 1,
                "strCat": "-1",
                "strPrevDate": prev_dt,
                "strScrip": scrip,
                "strSearch": "P",
                "strToDate": to_dt,
                "strType": "C",
                "subcategory": "-1",
            },
            headers=BSE_HEADERS,
        )
        if resp.status_code >= 400 or not resp.text:
            return []
        rows = resp.json().get("Table", [])
        for row in rows:
            if not isinstance(row, dict):
                continue
            headline = str(row.get("HEADLINE") or row.get("NEWSSUB") or "").strip()
            attach = str(row.get("ATTACHMENTNAME") or "").strip()
            if not attach:
                continue
            classified = _classify_notice_priority(headline)
            if classified is None:
                continue
            priority, source = classified
            doc_dt = parse_iso_date(str(row.get("NEWS_DT") or "")[:10])
            attach_url = urljoin(_BSE_ATTACH_LIVE, attach)
            candidates.append(
                AnchorDocumentCandidate(
                    ipo_id=record.ipo_id,
                    company_name=record.company_name,
                    source=source,
                    priority=priority,
                    title=headline or attach,
                    url=attach_url,
                    document_date=doc_dt,
                )
            )
    except Exception as exc:  # noqa: BLE001
        log.debug("BSE announcements lookup failed for %s (%s): %s", record.company_name, scrip, exc)
    return candidates


def discover_anchor_documents(
    http: RateLimitedClient,
    record: IpoInputRecord,
    *,
    warmed: bool = False,
) -> list[AnchorDocumentCandidate]:
    """Discover official Anchor Investor documents for ``record`` in BSE-first priority order."""
    if not warmed:
        http.warm_session(BSE_HOME, headers={"User-Agent": BSE_HEADERS["User-Agent"]})

    candidates: list[AnchorDocumentCandidate] = []
    seen_urls: set[str] = set()

    def _add(cand: AnchorDocumentCandidate) -> None:
        if cand.url not in seen_urls:
            seen_urls.add(cand.url)
            candidates.append(cand)

    ipo_no = _extract_ipo_no_from_record(record) or _lookup_ipo_no_via_bse(http, record)
    if ipo_no:
        try:
            resp = http.get(BSE_ISSUE_DETAIL_API, params={"IPO_NO": ipo_no}, headers=BSE_HEADERS)
            if resp.status_code < 400 and resp.text:
                data = resp.json()
                notices = data.get("IPONO_4") or []
                for n in notices:
                    if not isinstance(n, dict):
                        continue
                    subject = str(n.get("SUBJECT") or "").strip()
                    notice_no = str(n.get("NOTICE_NO") or "").strip()
                    if not notice_no:
                        continue
                    classified = _classify_notice_priority(subject)
                    if classified is None:
                        continue
                    priority, source = classified
                    doc_dt = parse_iso_date(str(n.get("NOTICE_DATE") or "").split(" ")[0])
                    attachments = _fetch_notice_attachments(http, notice_no)
                    for txt, att_url in attachments:
                        _add(
                            AnchorDocumentCandidate(
                                ipo_id=record.ipo_id,
                                company_name=record.company_name,
                                source=source,
                                priority=priority,
                                title=f"{subject} ({txt})" if txt and txt != notice_no else subject,
                                url=att_url,
                                notice_no=notice_no,
                                document_date=doc_dt,
                                page_url=f"{_BSE_NOTICE_PAGE}?page={notice_no}",
                            )
                        )
        except Exception as exc:  # noqa: BLE001
            log.debug("BSE GetMkt_ISSUE_BBS_IPO failed for %s (IPONo=%s): %s", record.company_name, ipo_no, exc)

    # Secondary BSE corporate announcements check if no Priority 1 document yet
    if not any(c.priority == 1 for c in candidates):
        for c in _discover_from_bse_announcements(http, record):
            _add(c)

    # Fallback Priority 3: Chittorgarh IPO detail page anchor PDFs (useful for NSE-only SME IPOs)
    if not any(c.priority <= 3 for c in candidates):
        for c in _discover_from_chittorgarh(http, record):
            _add(c)

    # Fallback Priority 4: RHP / DRHP / Prospectus from existing record.documents
    if not any(c.priority <= 3 for c in candidates) and record.documents:
        for doc in record.documents:
            dt_low = str(doc.get("doc_type") or "").lower()
            doc_url = str(doc.get("url") or "")
            if doc_url and (dt_low in ("rhp", "drhp", "prospectus") or "rhp" in doc_url.lower()):
                _add(
                    AnchorDocumentCandidate(
                        ipo_id=record.ipo_id,
                        company_name=record.company_name,
                        source="rhp",
                        priority=4,
                        title=f"{doc.get('doc_type') or 'PDF'} (fallback)",
                        url=doc_url,
                    )
                )

    candidates.sort(key=lambda c: (c.priority, c.notice_no or "", c.url))
    return candidates


def _discover_from_chittorgarh(
    http: RateLimitedClient,
    record: IpoInputRecord,
) -> list[AnchorDocumentCandidate]:
    """Extract anchor investor PDF URLs from the IPO's Chittorgarh detail page."""
    urls_to_check: list[str] = []
    if record.detail_url and "chittorgarh.com" in record.detail_url.lower():
        urls_to_check.append(record.detail_url)
    for ref in record.source_references or []:
        ref_url = str(ref.get("url") or "").strip()
        if ref_url and "chittorgarh.com" in ref_url.lower() and ref_url not in urls_to_check:
            urls_to_check.append(ref_url)

    if not urls_to_check:
        return []

    from selectolax.parser import HTMLParser

    out: list[AnchorDocumentCandidate] = []
    seen: set[str] = set()
    for page_url in urls_to_check[:1]:
        try:
            resp = http.get(page_url, headers={"User-Agent": BSE_HEADERS["User-Agent"]})
            if resp.status_code >= 400 or not resp.text:
                continue
            html = resp.text
        except Exception as exc:  # noqa: BLE001
            log.debug("Chittorgarh fallback fetch failed for %s: %s", record.company_name, exc)
            continue

        pdf_candidates: list[tuple[str, str]] = []
        tree = HTMLParser(html)
        for a in tree.css("a[href]"):
            href = (a.attributes.get("href") or "").strip()
            if ".pdf" in href.lower():
                pdf_candidates.append((href, (a.text() or "").strip()))

        unescaped = html.replace("\\/", "/")
        for url in re.findall(r'https?://[^\s"\'<>\\]+\.pdf', unescaped, re.IGNORECASE):
            pdf_candidates.append((url, ""))

        for pdf_url, link_text in pdf_candidates:
            low_u = pdf_url.lower()
            low_t = link_text.lower()
            if "anchor" not in low_u and "anchor" not in low_t:
                continue
            if pdf_url in seen:
                continue
            seen.add(pdf_url)
            out.append(
                AnchorDocumentCandidate(
                    ipo_id=record.ipo_id,
                    company_name=record.company_name,
                    source="chittorgarh_anchor",
                    priority=3,
                    title=link_text or "Chittorgarh Anchor Investor PDF",
                    url=pdf_url,
                    page_url=page_url,
                )
            )
    return out
